"""Ensure: make an identity's browser run, invisibly, or say exactly why it cannot.

Probe states (probe = lsof listener + kernel exe path + KERN_PROCARGS2 argv + strict /json/version):

  state           observation                                           action                  next
  --------------  ----------------------------------------------------  ----------------------  ------------------------
  unknown         a fact could not be read (lsof, proc_pidpath, argv,   report NOT_READY,
                  an unreadable process of this app, a foreign-host
                  SingletonLock, process list, ...)       (terminal, retryable;
                  process list, SingletonLock)                          change nothing          never patch or launch)
  absent          no listener AND profile provably unused (no process   launch (class work      launch_inflight
                  has the canonical data dir, no unreadable process of  needs --confirm)
                  this app, SingletonLock absent or dead on THIS host)
  launch_inflight record <state>/<slug>/launch.json written under the  poll 0.25 s until       ready | port_conflict |
                  lock BEFORE the launcher is dispatched; survives a    record age >            wrong_identity | unknown |
                  caller that dies; a fresh record forbids a second     LAUNCH_WAIT             timeout (below)
                  dispatch                                              record cleared on end
  ready           one loopback listener, owner verified, strict         verify PID on the CDP   (terminal, success)
                  /json/version                                         connection; if the
                                                                        browser lists zero
                                                                        pages, create a window
                                                                        (background)
  port_conflict   listener not loopback-only, several PIDs, or the      report, touch nothing   (terminal)
                  executable is not this identity's app
  running_no_cdp  profile in use (process or live SingletonLock) but    report, touch nothing   (terminal; while
                  no verified CDP listener                                                      launch_inflight: poll)
  wrong_identity  listener is this app but another profile, relative    report, touch nothing   (terminal)
                  or missing --user-data-dir, or headless (headless is
                  accepted only in test mode)

  launch receipt: kept when the launcher times out (unknown dispatch outcome); cleared on a proved terminal state (ready, port_conflict, wrong_identity), also one left by a dead
  holder; cleared when its window passed and the probe is still absent (no process can come anymore); KEPT on an
  uncertain timeout (running_no_cdp, unknown) so nobody dispatches a second launch blindly. Timeout outcomes:
  still absent -> ERROR "launch produced no process"; running_no_cdp -> RUNNING_NO_CDP.

Browser identity on actions: every mutating action runs on ONE websocket opened from the strict /json/version
URL; on that connection SystemInfo.getProcessInfo must list the verified listener PID as the `browser` process,
otherwise the action aborts (IdentityChanged). Target enumeration uses that connection; a failed enumeration is
`unknown` (retryable) and never means "zero pages".

Launch is `open -n -g -a <app> --args ...` with no URL (test mode: direct headless spawn, see test_mode).
The per-identity flock is held by `ensure`; `ensure_locked` is for callers that already hold it.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass

from . import cdp, contract, proc, registry
from .contract import (ERROR, NOT_READY, OK, POLICY_DENIED, PORT_CONFLICT, RUNNING_NO_CDP, WRONG_IDENTITY, Identity,
                       Result)
from .lock import identity_lock
from .registry import BxError, fail, ident_dir

ABSENT, READY, UNKNOWN = "absent", "ready", "unknown"
PORT_CONFLICT_S, RUNNING_NO_CDP_S, WRONG_IDENTITY_S = "port_conflict", "running_no_cdp", "wrong_identity"
LAUNCH_WAIT = 40.0
STATE_STATUS = {PORT_CONFLICT_S: PORT_CONFLICT, RUNNING_NO_CDP_S: RUNNING_NO_CDP, WRONG_IDENTITY_S: WRONG_IDENTITY,
                UNKNOWN: NOT_READY}


@dataclass
class Probe:
    state: str
    pid: int | None = None
    ws_url: str = ""
    instance_id: str = ""
    detail: str = ""

    def error(self, identity: Identity) -> BxError:
        hint = {
            PORT_CONFLICT_S: f"another process holds port {identity.port}; free it or change the registry port",
            RUNNING_NO_CDP_S: f"{identity.slug} runs without CDP; close it yourself, then bx up {identity.slug}",
            WRONG_IDENTITY_S: f"port {identity.port} serves another profile; bx will not touch it",
            UNKNOWN: "a process fact is unreadable; nothing was changed, retry",
        }.get(self.state, "")
        return fail(STATE_STATUS.get(self.state, ERROR), f"{identity.slug} {self.state}: {self.detail}", hint,
                    state=self.state, pid=self.pid)


def cdp_fail(exc: Exception) -> BxError:
    if isinstance(exc, cdp.IdentityChanged):
        return fail(WRONG_IDENTITY, str(exc), "the browser behind the port changed; nothing was done, retry")
    return fail(NOT_READY, f"unknown: {exc}", "retry; nothing was changed")


DARWIN_USER_TEMP_DIR = 65537  # confstr(_CS_DARWIN_USER_TEMP_DIR); python's confstr_names lacks the name


def trusted_temp_roots() -> list[str]:
    """The actual per-user OS temp dir (macOS). Unavailable means no trusted root: test mode fails closed."""
    try:
        root = os.confstr(DARWIN_USER_TEMP_DIR)
    except (AttributeError, ValueError, OSError):
        return []
    return [os.path.realpath(root)] if root else []


def test_mode(identity: Identity) -> bool:
    """True when headless test launches are allowed. Raises POLICY_DENIED when the test env is set but unsafe.

    Requires BX_TEST_HEADLESS=1 and BX_TEST_ROOT: a private (mode 700, own, non-symlink) directory strictly below
    the OS temp location, with the registry, the state dir and the profile as distinct strict descendants of it.
    """
    if os.environ.get("BX_TEST_HEADLESS") != "1":
        return False

    def deny(why: str) -> BxError:
        return fail(POLICY_DENIED, f"BX_TEST_HEADLESS refused: {why}", "unset BX_TEST_HEADLESS for real identities")

    raw = os.environ.get("BX_TEST_ROOT")
    if not raw:
        raise deny("BX_TEST_ROOT is not set")
    try:
        st = os.lstat(raw)
    except OSError:
        raise deny("BX_TEST_ROOT does not exist")
    root = os.path.realpath(raw)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise deny("BX_TEST_ROOT must be a private (700) directory you own, not a symlink")
    if not any(root.startswith(t + os.sep) for t in trusted_temp_roots()):
        raise deny("BX_TEST_ROOT is not below the OS temp dir")
    paths = [os.path.realpath(p) for p in (contract.config_path(), contract.state_dir(), identity.user_data_dir)]
    if len(set(paths)) != 3 or not all(p.startswith(root + os.sep) for p in paths):
        raise deny("registry, state and profile must be distinct descendants of BX_TEST_ROOT")
    return True


def probe(identity: Identity) -> Probe:
    allow = test_mode(identity)
    own = proc.verify_owner(identity, allow_headless=allow)
    if own.code == "unknown":
        return Probe(UNKNOWN, own.pid, detail=own.reason)
    if own.code == "absent":
        used, why = proc.profile_in_use(identity)
        if used is None:
            return Probe(UNKNOWN, detail=why)
        if used:
            return Probe(RUNNING_NO_CDP_S, detail=f"{why}; no CDP listener on port {identity.port}")
        return Probe(ABSENT)
    if not own.ok:
        return Probe(own.code, own.pid, detail=own.reason)
    info = cdp.version_info(identity.port)
    if not info:
        return Probe(RUNNING_NO_CDP_S, own.pid, detail=f"pid {own.pid} listens but /json/version is not valid")
    ws = info["webSocketDebuggerUrl"]
    return Probe(READY, own.pid, ws, cdp.instance_id(ws))


def _patch_restore(identity: Identity) -> None:
    """Session restore on. Only called when the profile is provably unused."""
    path = os.path.join(identity.user_data_dir, "Default", "Preferences")
    try:
        with open(path) as fh:
            prefs = json.load(fh)
        session = prefs.setdefault("session", {})
        if session.get("restore_on_startup") == 1:
            return
        session["restore_on_startup"] = 1
        tmp = f"{path}.bx-{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(prefs, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except (OSError, ValueError):
        pass


def _launch(identity: Identity, headless: bool) -> None:
    flags = [f"--user-data-dir={identity.user_data_dir}", f"--remote-debugging-port={identity.port}",
             "--no-first-run", "--no-default-browser-check"]
    if headless:
        # Disposable test profile only (test_mode() proved it): a mock keychain avoids macOS Keychain prompts.
        # Real identities never get this flag: they need the real keychain to keep their logins.
        os.makedirs(identity.user_data_dir, exist_ok=True)
        subprocess.Popen([proc.app_exe(identity.app), "--headless=new", "--use-mock-keychain", *flags], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["open", "-n", "-g", "-a", identity.app, "--args", *flags], check=True, timeout=30)


def _launch_record(slug: str):
    return ident_dir(slug) / "launch.json"


def _load_launch(slug: str) -> float | None:
    try:
        return float(json.loads(_launch_record(slug).read_text())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _clear_launch(slug: str) -> None:
    try:
        _launch_record(slug).unlink()
    except FileNotFoundError:
        pass


def _wait_launch(identity: Identity, deadline: float) -> Probe:
    """launch_inflight: poll until a terminal probe or the deadline; the last probe is returned."""
    state = probe(identity)
    while time.monotonic() < deadline and state.state in (ABSENT, RUNNING_NO_CDP_S, UNKNOWN):
        time.sleep(0.25)
        state = probe(identity)
    return state


def ensure_process_locked(identity: Identity, confirm: bool = False) -> Probe:
    """Process-level ensure (no CDP): returns a READY probe or raises BxError. Caller holds the identity lock."""
    registry.assert_current(identity)  # fresh generation under the identity lock, before any policy check
    headless = test_mode(identity)
    state = probe(identity)
    started = _load_launch(identity.slug)
    age = time.time() - started if started is not None else None
    if age is not None and (age > LAUNCH_WAIT + 5 or (age >= LAUNCH_WAIT and state.state == ABSENT)):
        _clear_launch(identity.slug)  # expired, or proved: the launch window passed and no process exists
        age = None
    launched = False
    if age is not None and state.state in (ABSENT, RUNNING_NO_CDP_S, UNKNOWN):
        # a previous holder dispatched a launch and died or timed out: reconcile, never dispatch twice
        state = _wait_launch(identity, time.monotonic() + max(0.0, LAUNCH_WAIT - age))
        launched = True
    elif state.state == ABSENT:
        if identity.cls == "work" and not confirm:
            raise fail(POLICY_DENIED, f"{identity.slug} is a work identity", f"run bx up {identity.slug} --confirm")
        _patch_restore(identity)
        _launch_record(identity.slug).write_text(json.dumps({"at": time.time(), "port": identity.port}))
        try:
            _launch(identity, headless)
        except subprocess.TimeoutExpired:
            pass  # the launcher may have accepted the request: unknown outcome, keep the receipt and reconcile below
        except (OSError, subprocess.SubprocessError) as exc:
            _clear_launch(identity.slug)  # the launcher itself failed: nothing was dispatched
            raise fail(ERROR, f"launch failed: {exc}")
        launched = True
        state = _wait_launch(identity, time.monotonic() + LAUNCH_WAIT)
    if state.state in (READY, PORT_CONFLICT_S, WRONG_IDENTITY_S):
        _clear_launch(identity.slug)  # a proved terminal state ends any launch receipt, ours or a dead holder's
    if launched and state.state == ABSENT:
        raise fail(ERROR, f"launch of {identity.slug} produced no process",
                   "the browser exited or never started; check the app, then bx up again")
    if state.state != READY:  # an uncertain timeout keeps the receipt: nobody dispatches a second launch blindly
        raise state.error(identity)
    state.detail = "launched" if launched else "ready"
    return state


def verified(identity: Identity, state: Probe) -> cdp.VerifiedBrowser:
    return cdp.VerifiedBrowser(identity.port, state.pid or -1, expected_instance=state.instance_id)


async def ensure_page(b: cdp.Browser) -> None:
    """Zero pages (proven by a successful enumeration) get one background window; unknown creates nothing."""
    try:
        pages = await b.pages()
    except cdp.CdpError as exc:
        raise cdp_fail(exc)
    if not pages:
        await b.call("Target.createTarget", {"url": "about:blank", "newWindow": True, "background": True})


def ensure_locked(identity: Identity, confirm: bool = False) -> Probe:
    state = ensure_process_locked(identity, confirm)

    async def go() -> None:
        async with verified(identity, state) as b:
            await ensure_page(b)
    try:
        asyncio.run(go())
    except cdp.CdpError as exc:
        raise cdp_fail(exc)
    return state


def ensure(identity: Identity, confirm: bool = False) -> Probe:
    with identity_lock(identity.slug):
        return ensure_locked(identity, confirm)


def up_result(identity: Identity, state: Probe) -> Result:
    return Result(OK, f"{state.detail} {identity.slug} port={identity.port} pid={state.pid}",
                  {"state": state.detail, "pid": state.pid, "port": identity.port, "instance": state.instance_id})
