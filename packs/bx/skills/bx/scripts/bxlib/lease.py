"""Tab leases: a run only touches tabs bx created for it.

Owner tuple: (slug, run, name) with the raw, unnormalized run key. The file name is the sha256 of the JSON tuple
(collision-free); the tuple is stored inside and validated on every load, so a mismatched file is rejected, never
adopted. Files hold {"owner", "gen", "lease"}; `gen` rises on every write.

Locks, always taken in this order: per-lease flock (use, update, release, ab) -> per-identity flock (ensure,
lease creation, last-page-safe close). Unrelated leases never block each other except inside the identity lock.

Lease state table (observation -> action -> next), evaluated on the verified connection (SystemInfo proves the
PID, Target.getTargets lists pages); mode = how the caller treats a lost lease:

  state           observation                                         existing        create (ab)     renew (open/read URL)
  --------------  --------------------------------------------------  --------------  --------------  ---------------------
  unknown         page enumeration or probe failed                    NOT_READY, no   NOT_READY, no   NOT_READY, no mutation
                                                                      mutation        mutation
  absent          no lease file for the owner tuple                   LEASE_GONE      create tab      create tab
  valid           file owner matches, instance id equals the live     reuse           reuse           reuse
                  browser's, target is in the page list
  stale_instance  instance id differs (browser restarted)             LEASE_GONE      LEASE_GONE      drop file, create (how=renewed)
  target_gone     same instance, enumeration succeeded, target not    LEASE_GONE      LEASE_GONE      drop file, create (how=renewed)
                  in the page list
  created         Target.createTarget {about:blank, background:true}  write file (gen 1), becomes valid

Closing (release --close, under lease lock -> identity lock): reconcile the instance-bound pending set against the
live pages, count pages without it, keep the last one; persist the pending intent atomically BEFORE dispatching
Target.closeTarget; then wait (bounded) until the target is gone on the verified connection. Unconfirmed (or a
failed confirmation) leaves the intent in place and reports "close requested, not confirmed", never "closed".
An unreadable pending file is `unknown`: nothing is closed.

`how` reports the path taken: created | reused | renewed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
import fcntl
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable, Iterator

from . import cdp, contract
from .contract import LEASE_GONE, NOT_READY, USAGE, ERROR, Identity, Lease
from .ensure import ABSENT, READY, Probe, cdp_fail, ensure_page, ensure_process_locked, probe, verified
from .lock import identity_lock
from .registry import NAME_RE, fail, ident_dir


@dataclass
class Held:
    lease: Lease
    gen: int
    how: str
    probe: Probe


def raw_run() -> str:
    return os.environ.get("BX_RUN") or contract.session_key()


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise fail(USAGE, f"bad lease name {name!r}", "use letters, digits, . _ -")
    return name


def owner_of(slug: str, name: str, run: str | None = None) -> list[str]:
    return [slug, run if run is not None else raw_run(), check_name(name)]


def owner_key(owner: list[str]) -> str:
    return hashlib.sha256(json.dumps(owner, separators=(",", ":")).encode()).hexdigest()[:32]


def _path(slug: str, name: str):
    return ident_dir(slug, "leases") / f"{owner_key(owner_of(slug, name))}.json"


@contextmanager
def lease_lock(slug: str, name: str, timeout: float = 120.0) -> Iterator[None]:
    fd = os.open(_path(slug, name).with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    from .contract import LOCKED
                    raise fail(LOCKED, f"lease {name} is in use by another bx command", "retry in a moment")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read(path, expect_owner: list[str] | None) -> tuple[Lease, int] | None:
    try:
        raw = json.loads(path.read_text())
        lease = Lease(**raw["lease"])
        owner = raw["owner"]
        gen = int(raw["gen"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError):
        raise fail(ERROR, f"lease file {path.name} is unreadable", "bx release it or remove the file")
    stored = [lease.slug, lease.run, lease.name]
    if owner != stored or path.stem != owner_key(owner) or (expect_owner is not None and owner != expect_owner):
        raise fail(ERROR, f"lease file {path.name} does not match its owner tuple", "remove the file; it was not adopted")
    return lease, gen


def load(slug: str, name: str) -> tuple[Lease, int] | None:
    return _read(_path(slug, name), owner_of(slug, name))


def _write(path, lease: Lease, gen: int) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".lease-", suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump({"owner": [lease.slug, lease.run, lease.name], "gen": gen, "lease": asdict(lease)}, fh)
    os.replace(tmp, path)


def create(lease: Lease) -> int:
    _write(_path(lease.slug, lease.name), lease, 1)
    return 1


def update_url(held: Held, url: str) -> bool:
    """Conditional update (caller holds the lease lock): only when owner, instance, target and gen still match."""
    cur = load(held.lease.slug, held.lease.name)
    if not cur:
        return False
    lease, gen = cur
    if gen != held.gen or (lease.instance_id, lease.target_id) != (held.lease.instance_id, held.lease.target_id):
        return False
    lease.url = url
    _write(_path(lease.slug, lease.name), lease, gen + 1)
    held.lease, held.gen = lease, gen + 1
    return True


def bump(held: "Held") -> bool:
    """Advance the generation without changing anything else (caller holds the lease lock). Used before commands
    that may navigate the lease tab (`ab`), so a waiting handoff sees the lease was repurposed."""
    cur = load(held.lease.slug, held.lease.name)
    if not cur:
        return False
    lease, gen = cur
    if gen != held.gen or (lease.instance_id, lease.target_id) != (held.lease.instance_id, held.lease.target_id):
        return False
    _write(_path(lease.slug, lease.name), lease, gen + 1)
    held.gen = gen + 1
    return True


def drop(slug: str, name: str, gen: int | None = None) -> bool:
    cur = load(slug, name)
    if not cur or (gen is not None and cur[1] != gen):
        return False
    _path(slug, name).unlink(missing_ok=True)
    return True


def all_leases(slug: str) -> list[tuple[Lease, int]]:
    out = []
    for p in sorted(ident_dir(slug, "leases").glob("*.json")):
        try:
            hit = _read(p, None)
        except Exception:
            continue
        if hit:
            out.append(hit)
    return out


def classify(cur: tuple[Lease, int] | None, instance: str, page_ids: set[str]) -> str:
    if cur is None:
        return "absent"
    if cur[0].instance_id != instance:
        return "stale_instance"
    return "valid" if cur[0].target_id in page_ids else "target_gone"


async def open_lease(identity: Identity, name: str, mode: str, confirm: bool = False):
    """Resolve the lease on one verified connection. Caller holds the lease lock. Returns (browser, Held)."""
    cur = load(identity.slug, name)
    with identity_lock(identity.slug):
        if mode == "existing":
            live = probe(identity)
            if live.state == ABSENT:
                raise fail(LEASE_GONE, f"{identity.slug} is not running; lease {name} is gone",
                           f"run bx open {identity.slug} URL to start a new lease tab")
            if live.state != READY:
                raise live.error(identity)
        else:
            live = ensure_process_locked(identity, confirm)
        b = verified(identity, live)
        try:
            await b.__aenter__()
        except cdp.CdpError as exc:
            raise cdp_fail(exc)
        try:
            if mode != "existing":
                await ensure_page(b)
            try:
                ids = {t["targetId"] for t in await b.pages()}
            except cdp.CdpError as exc:
                raise cdp_fail(exc)
            state = classify(cur, b.instance, ids)
            if state == "valid":
                assert cur
                return b, Held(cur[0], cur[1], "reused", live)
            if state != "absent" and mode != "renew":
                raise fail(LEASE_GONE, f"lease {name} is gone ({state})",
                           f"run bx open {identity.slug} URL to start a new lease tab", state=state)
            if state == "absent" and mode == "existing":
                raise fail(LEASE_GONE, f"no lease {name} for {identity.slug}",
                           f"run bx open {identity.slug} URL first", state=state)
            if state != "absent":
                drop(identity.slug, name)
            try:
                res = await b.call("Target.createTarget", {"url": "about:blank", "background": True})
            except cdp.CdpError as exc:
                raise cdp_fail(exc)
            lease = Lease(identity.slug, raw_run(), name, res["targetId"], b.instance, time.time())
            return b, Held(lease, create(lease), "created" if state == "absent" else "renewed", live)
        except BaseException:
            await b.__aexit__(None, None, None)
            raise


def run_leased(identity: Identity, name: str, mode: str, work: Callable[[cdp.VerifiedBrowser, Held], Awaitable[Any]],
               confirm: bool = False):
    """Hold the lease lock, resolve the lease on a verified connection, run `work` on that same connection."""
    check_name(name)
    with lease_lock(identity.slug, name):
        async def go():
            b, held = await open_lease(identity, name, mode, confirm)
            try:
                return await work(b, held)
            finally:
                await b.__aexit__(None, None, None)
        try:
            return asyncio.run(go())
        except cdp.CdpError as exc:
            raise cdp_fail(exc)


def _pending(slug: str, instance: str) -> set[str]:
    """Pending-close intents for this browser instance. Missing file = none; unreadable = unknown (no close)."""
    path = ident_dir(slug) / "pending-close.json"
    try:
        raw = json.loads(path.read_text())
        if raw["instance"] != instance:
            return set()  # another browser instance: those targets no longer exist
        return {str(t) for t in raw["targets"]}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError, KeyError):
        raise fail(NOT_READY, "pending-close state is unreadable; nothing was closed",
                   f"inspect or remove {path}")


def _save_pending(slug: str, instance: str, ids: set[str]) -> None:
    """Atomic write (temp file + replace), so a crash never leaves a half-written intent."""
    path = ident_dir(slug) / "pending-close.json"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pending-", suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump({"instance": instance, "targets": sorted(ids)}, fh)
    os.replace(tmp, path)


def release(identity: Identity, name: str, close: bool) -> str:
    """Drop the lease; with close, also close its tab unless it is the last page. Returns a note."""
    with lease_lock(identity.slug, name):
        cur = load(identity.slug, name)
        if cur is None:
            return "no lease " + name
        lease, gen = cur
        note = ""
        if close:
            with identity_lock(identity.slug):
                live = probe(identity)
                if live.state == READY and live.instance_id == lease.instance_id:
                    async def go() -> str:
                        async with verified(identity, live) as b:
                            ids = [t["targetId"] for t in await b.pages()]
                            pending = _pending(identity.slug, live.instance_id) & set(ids)  # reconcile: gone = done
                            _save_pending(identity.slug, live.instance_id, pending)
                            if lease.target_id not in ids:
                                return " (tab already gone)"
                            if lease.target_id in pending:
                                return " (close pending, not confirmed)"
                            if len([i for i in ids if i not in pending]) <= 1:
                                return " (kept: last page)"
                            # the intent is durable BEFORE the close is dispatched: a crash or a failed confirmation
                            # leaves it excluded from every later count
                            pending = pending | {lease.target_id}
                            _save_pending(identity.slug, live.instance_id, pending)
                            await b.call("Target.closeTarget", {"targetId": lease.target_id})
                            for _ in range(30):  # wait, bounded, for the target to really disappear
                                if lease.target_id not in {t["targetId"] for t in await b.pages()}:
                                    _save_pending(identity.slug, live.instance_id, pending - {lease.target_id})
                                    return " (tab closed)"
                                await asyncio.sleep(0.1)
                            return " (close requested, not confirmed)"
                    try:
                        note = asyncio.run(go())
                    except cdp.CdpError as exc:
                        raise cdp_fail(exc)
                elif live.state not in (READY, ABSENT):
                    raise live.error(identity)
        drop(identity.slug, name, gen)
        return f"released {name}{note}"
