"""Human sign-in handoff: claim and notify once under the lease lock, then wait WITHOUT the lock.

Phase 1 (lease lock held, `start`): capture the receipt (instance, target, generation), sample the tab, decide the
evidence mode, notify once, optionally focus. Phase 2 (`wait`): between polls NO lock is held; every poll takes the
lease lock briefly and, under it, checks the receipt, enumerates targets, samples and decides. A released lease, a
replaced lease, ANY change of the lease generation (another command navigated it), a restarted browser or a closed
tab is LEASE_GONE before the tab is read, so a release that wins is never followed by a read of the old tab.

Evidence (never a guess): the page is an http(s) page (never about:blank or an error page), fully loaded, not a
sign-in URL (judged on the FULL URL), and
  - `--success` matches the URL or the page text and/or `--account` matches the page text, when given; or
  - with neither: the tab was ON a sign-in URL when the handoff started, and the SAME generation left it.
An already-loaded non-sign-in page without any requested evidence is NOT_READY (nothing is notified).
The notification carries the slug, the email and approved URL parts only; a failed notifier is an immediate error.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
import time
from dataclasses import dataclass

from . import cdp, contract, registry
from . import ensure as ens
from . import lease as ls
from .contract import ERROR, LEASE_GONE, NOT_READY, OK, USAGE, Identity, Lease, Result, notify_cmd
from .driver import focus_instance
from .ensure import cdp_fail
from .read import ReadOpts, make_args, sample, short_url

POLL_S = 1.0


@dataclass
class Waiting:
    lease: Lease
    gen: int
    pid: int
    saw_login: bool
    notified: bool
    href: str


def notify(identity: Identity, url: str, reason: str) -> str | None:
    """None on success, else the failure text."""
    msg = f"{identity.slug} ({identity.email}) at {short_url(url)}" + (f": {reason}" if reason else "")
    try:
        r = subprocess.run([*notify_cmd(), "bx: sign-in needed", msg], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return None if r.returncode == 0 else f"notifier exit {r.returncode}"


def full(st: dict) -> str:
    return st.get("href_full", st.get("href", ""))


def is_done(identity: Identity, st: dict, success: str | None, account: str | None, saw_login: bool) -> bool:
    if st.get("kind") != "state":
        return False
    if st.get("login") or identity.is_login_url(full(st)) or st["ready"] != "complete" or st.get("scope") != "ok":
        return False
    if not full(st).lower().startswith(("http://", "https://")):
        return False  # about:blank, chrome-error:// and friends attest nothing
    if success is None and account is None:
        return saw_login  # observed transition from a sign-in URL
    if success is not None:
        try:
            by_url = re.search(success, full(st), re.I) is not None
        except re.error:
            by_url = False
        if not (st.get("expect") or by_url):
            return False
    return account is None or bool(st.get("account"))


def _login(identity: Identity, st: dict) -> bool:
    return bool(st.get("login") or identity.is_login_url(full(st)))


async def start(b: cdp.VerifiedBrowser, held: ls.Held, identity: Identity, reason: str, success: str | None,
                account: str | None, focus: bool) -> Result | Waiting:
    lease = held.lease
    args = make_args(identity, ReadOpts(expect=success, account=account), False)
    sid = await b.attach(lease.target_id)
    try:
        st = await sample(b, sid, args, time.monotonic() + 10)
    finally:
        await b.detach(sid)
    if st.get("kind") in ("usage", "error"):
        return Result(ERROR if st["kind"] == "error" else USAGE, st["error"])
    saw_login = _login(identity, st)
    if is_done(identity, st, success, account, saw_login):
        return Result(OK, f"already signed in url={short_url(st['href'])}", {"url": st["href"], "notified": False})
    if success is None and account is None and not saw_login:
        return Result(NOT_READY, f"the lease tab is at {short_url(st.get('href', ''))}, not on a sign-in URL",
                      {"url": st.get("href", ""), "notified": False},
                      "pass --success RE or --account RE so there is evidence to wait for")
    failure = notify(identity, st.get("href", ""), reason)  # claimed once, under the lease lock
    if failure:
        return Result(ERROR, f"notification failed: {failure}", {"notified": False}, "fix BX_NOTIFY_CMD")
    if focus:
        res = await focus_instance(b, held.probe.pid, lease.target_id)
        if res.status != OK:
            return res
    return Waiting(lease, held.gen, held.probe.pid, saw_login, True, st.get("href", ""))


def _gone(why: str) -> Result:
    return Result(LEASE_GONE, why, {"notified": True}, "bx open SEL URL starts a new lease tab")


async def _wait(identity: Identity, w: Waiting, success: str | None, account: str | None,
                wait: float) -> Result:
    live = ens.probe(identity)
    if live.state != ens.READY or live.instance_id != w.lease.instance_id:
        return _gone("the browser restarted during the handoff")
    args = make_args(identity, ReadOpts(expect=success, account=account), False)
    deadline = time.monotonic() + wait
    st: dict = {"href": w.href}
    async with ens.verified(identity, live) as b:
        sid = None
        try:
            while time.monotonic() < deadline:
                try:
                    with ls.lease_lock(identity.slug, w.lease.name, timeout=5):  # brief: receipt, sample, decision
                        cur = ls.load(identity.slug, w.lease.name)
                        if cur is None:
                            return _gone("the lease was released during the handoff")
                        if (cur[0].target_id, cur[0].instance_id, cur[1]) != (w.lease.target_id, w.lease.instance_id, w.gen):
                            return _gone(f"the lease changed (generation {w.gen} -> {cur[1]}) during the handoff")
                        if w.lease.target_id not in {t["targetId"] for t in await b.pages()}:
                            return _gone("the lease tab was closed during the handoff")
                        if sid is None:
                            sid = await b.attach(w.lease.target_id)
                        st = await sample(b, sid, args, deadline)
                        w.saw_login = w.saw_login or _login(identity, st)
                        if is_done(identity, st, success, account, w.saw_login):
                            return Result(OK, f"signed in url={short_url(st['href'])}",
                                          {"url": st["href"], "notified": True})
                except registry.BxError as exc:
                    if exc.result.status != contract.LOCKED:
                        raise  # a busy lease is retried at the next poll
                except cdp.CdpError:
                    sid = None  # unknown or mid-navigation is not "gone"
                await asyncio.sleep(POLL_S)
        finally:
            if sid:
                await b.detach(sid)
    return Result(NOT_READY, f"still not signed in after {int(wait)} s at {short_url(st.get('href', ''))}",
                  {"url": st.get("href", ""), "notified": True}, "ask the human, then run bx handoff again")


def wait(identity: Identity, w: Waiting, success: str | None, account: str | None, seconds: float) -> Result:
    try:
        return asyncio.run(_wait(identity, w, success, account, seconds))
    except cdp.CdpError as exc:
        raise cdp_fail(exc)
