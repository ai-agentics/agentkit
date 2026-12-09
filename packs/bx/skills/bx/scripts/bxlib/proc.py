"""Process facts: listeners, kernel-verified executable and argv, and the ownership check.

Ownership check (docs/spec.md, Safety invariants 2): the single PID that listens only on loopback has the
identity's exact executable (kernel `proc_pidpath`, after realpath) and an exact absolute `--user-data-dir=` value
(NUL-delimited argv from sysctl KERN_PROCARGS2) equal, after realpath, to the identity's data dir. Formatted `ps`
text is never used to authorize anything. When a fact cannot be read the answer is `unknown` (retryable, no
mutation), never a guess.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

from . import contract
from .contract import Identity

LOOPBACK = {"127.0.0.1", "[::1]", "localhost"}
UDD = "--user-data-dir="
_LIBPROC = None


class ProcUnknown(Exception):
    """A process fact could not be read; callers treat it as `unknown`, not as absence."""


def _libproc():
    global _LIBPROC
    if _LIBPROC is None:
        _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    return _LIBPROC


def pidpath(pid: int) -> str | None:
    """Kernel executable path of a PID (proc_pidpath); None when unreadable or gone."""
    if sys.platform != "darwin":
        return None
    try:
        buf = ctypes.create_string_buffer(4096)
        n = _libproc().proc_pidpath(pid, buf, 4096)
        return buf.value.decode(errors="surrogateescape") if n > 0 else None
    except (OSError, AttributeError):
        return None


def argv_exact(pid: int) -> list[str] | None:
    """Exact argv from sysctl KERN_PROCARGS2 (macOS); None when unreadable."""
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, pid)
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], "little")
        _, _, rest = raw[4:].partition(b"\0")  # skip the executable path
        parts = rest.lstrip(b"\0").split(b"\0")[:argc]
        return [p.decode(errors="surrogateescape") for p in parts] if argc and len(parts) == argc else None
    except (OSError, AttributeError, TypeError):
        return None


def all_pids() -> list[int] | None:
    try:
        lib = _libproc()
        n = lib.proc_listallpids(None, 0)
        if n <= 0:
            return None
        arr = (ctypes.c_int * (n + 256))()
        got = lib.proc_listallpids(arr, ctypes.sizeof(arr))
        return [p for p in arr if p > 0] if got > 0 else None
    except (OSError, AttributeError):
        return None


def _lsof() -> str:
    return shutil.which("lsof") or "/usr/sbin/lsof"


def app_exe(app: str) -> str:
    """Absolute path of the main executable inside an .app bundle."""
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as fh:
            name = plistlib.load(fh)["CFBundleExecutable"]
    except (OSError, KeyError, plistlib.InvalidFileException):
        name = os.path.basename(app.rstrip("/")).removesuffix(".app")
    return os.path.join(app, "Contents", "MacOS", name)


def listeners(port: int) -> list[tuple[int, str]]:
    """(pid, address) for every TCP listener on the port. Raises ProcUnknown when lsof itself fails."""
    try:
        r = subprocess.run([_lsof(), "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcUnknown(f"lsof failed: {exc}")
    if r.returncode not in (0, 1) or (r.returncode == 1 and r.stderr.strip()):
        raise ProcUnknown(f"lsof exit {r.returncode}: {r.stderr.strip()[:100]}")
    found: list[tuple[int, str]] = []
    pid = 0
    for line in r.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            found.append((pid, line[1:].rsplit(":", 1)[0]))
    return found


def exe_real(identity: Identity) -> str:
    return os.path.realpath(app_exe(identity.app))


def switches(argv: list[str]) -> list[str]:
    """Chrome switches only: argv after the executable, up to the first `--` terminator."""
    out = []
    for a in argv[1:]:
        if a == "--":
            break
        out.append(a)
    return out


def bundle_info(app: str) -> tuple[str, str]:
    """(CFBundleIdentifier, CFBundleExecutable) of the registered app; '' when unreadable."""
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as fh:
            info = plistlib.load(fh)
        return str(info.get("CFBundleIdentifier", "")), str(info.get("CFBundleExecutable", ""))
    except (OSError, plistlib.InvalidFileException):
        return "", ""


def user_x_dir() -> str | None:
    """The per-user Darwin 'X' directory (sibling of the per-user temp dir T under /private/var/folders/a/b/)."""
    try:
        t = os.confstr(65537).rstrip("/")
    except (AttributeError, ValueError, OSError):
        return None
    return os.path.realpath(os.path.join(os.path.dirname(t), "X")) if t else None


def _private(path: str) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return st.st_uid == os.getuid() and not (st.st_mode & 0o022)


def clone_image_ok(identity: Identity, path: str) -> bool:
    """A running image from Chrome's code-sign clone of THIS app after an on-disk update:
    <X>/<bundle id>.code_sign_clone/code_sign_clone.<token>/<AppName>.app.bundle/Contents/MacOS/<executable>,
    with X owned by this user and not group/world writable. Any other location is refused."""
    bundle_id, exe_name = bundle_info(identity.app)
    xdir = user_x_dir()
    if not (bundle_id and exe_name and xdir and _private(xdir)):
        return False
    app_name = os.path.basename(identity.app.rstrip("/")).removesuffix(".app")
    real = os.path.realpath(path)
    if not real.startswith(xdir + os.sep):
        return False
    rel = real[len(xdir) + 1:]
    pat = (rf"{re.escape(bundle_id)}\.code_sign_clone/code_sign_clone\.[A-Za-z0-9]+/"
           rf"{re.escape(app_name)}\.app\.bundle/Contents/MacOS/{re.escape(exe_name)}")
    return re.fullmatch(pat, rel) is not None and _private(os.path.join(xdir, bundle_id + ".code_sign_clone"))


_PROOF: dict[tuple, str] = {}


def _codesign(args: list[str], timeout: float = 30.0) -> tuple[int, str]:
    """Run codesign; ProcUnknown when it cannot run or times out."""
    try:
        r = subprocess.run(["/usr/bin/codesign", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcUnknown(f"codesign failed: {exc}")
    return r.returncode, r.stdout + r.stderr


def _signer(target: str) -> dict[str, str]:
    """Identifier, TeamIdentifier, CDHash and Executable of a path or a PID (`codesign -dvvv`)."""
    rc, out = _codesign(["-dvvv", target])
    if rc != 0:
        raise ProcUnknown(f"codesign -dvvv failed for {target}")
    keys = ("Identifier=", "TeamIdentifier=", "CDHash=", "Executable=")
    return {k: v.strip() for k, v in (l.split("=", 1) for l in out.splitlines() if l.startswith(keys))}


def _start_time(pid: int) -> str:
    """Process start time (distinguishes a reused PID); '' when unavailable."""
    try:
        r = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip()


def clone_signer_proof(identity: Identity, path: str, pid: int) -> tuple[str, str]:
    """('ok' | 'bad' | 'unknown', detail). The proof is bound to the LOADED code and the CURRENT requirement:
      - the registered app's designated requirement is read now (never cached);
      - the running process (`codesign -dvvv <pid>`) reports its CDHash; the validated clone executable on disk must
        have the same CDHash, and the process must satisfy the requirement dynamically (`codesign -v -R=req <pid>`);
      - the clone bundle verifies against the requirement (--deep, --strict=symlinks), and Identifier and
        TeamIdentifier equal the registered app's;
      - cache key = (pid, process start time, running CDHash, sha256 of the requirement text); positive proofs only.
    `--strict=symlinks` is kept; the sideband strictness is not (real clones carry FinderInfo xattrs). Any fact that is
    unavailable fails closed (unknown)."""
    bundle = path.split("/Contents/MacOS/")[0]
    try:
        rc, out = _codesign(["-d", "-r-", identity.app])
        req = next((l.split("=>", 1)[1].strip() for l in out.splitlines() if l.startswith("designated =>")), "")
        if rc != 0 or not req:
            return "unknown", f"cannot read the registered requirement: {out.strip()[:120]}"
        running = _signer(str(pid))
        start = _start_time(pid)
        if not (running.get("CDHash") and running.get("Identifier") and start):
            return "unknown", "running code identity unavailable"
        # codesign reports either the clone path (kernel image) or the registered executable for the same process;
        # anything else is not this app. The binding to the loaded code is the CDHash comparison below.
        reported = os.path.realpath(running.get("Executable", ""))
        if reported not in {os.path.realpath(path), exe_real(identity)}:
            return "bad", f"running Executable {running.get('Executable')!r} is neither the image nor the registered app"
        fields = {"pid": pid, "start": start, "cdhash": running["CDHash"],
                  "req_sha256": hashlib.sha256(req.encode()).hexdigest()}
        key = json.dumps(list(fields.values()))
        if _PROOF.get(key) == "ok":
            return "ok", "cached"
        cache = contract.state_dir() / "clone-proof.json"
        try:
            rec = json.loads(cache.read_text()).get(key)
            # a record counts only when it is a dict with result == "ok" and the very same key fields
            if isinstance(rec, dict) and rec.get("result") == "ok" and all(rec.get(k) == v for k, v in fields.items()):
                _PROOF[key] = "ok"
                return "ok", "cached"
        except (OSError, ValueError, AttributeError):
            pass  # malformed or unreadable: a miss, re-verify
        rc, o1 = _codesign(["--verify", "--strict=symlinks", f"-R={req}", str(pid)])  # the loaded code itself
        if rc != 0:
            return "bad", f"process verification failed (rc {rc}): {o1.strip()[:160]}"
        rc, o2 = _codesign(["--verify", "--deep", "--strict=symlinks", f"-R={req}", bundle])
        if rc != 0:
            return "bad", f"clone bundle verification failed (rc {rc}): {o2.strip()[:160]}"
        mine, disk = _signer(identity.app), _signer(path)
    except ProcUnknown as exc:
        return "unknown", str(exc)
    if disk.get("CDHash") != running["CDHash"]:
        return "bad", f"CDHash on disk {disk.get('CDHash')} is not the running {running['CDHash']}"
    if not mine.get("Identifier") or mine.get("Identifier") != running.get("Identifier") or \
            mine.get("TeamIdentifier") != running.get("TeamIdentifier"):
        return "bad", f"signer differs: {mine} vs {running.get('Identifier')}/{running.get('TeamIdentifier')}"
    _PROOF[key] = "ok"
    try:
        known = {}
        try:
            known = json.loads(cache.read_text())
            if not isinstance(known, dict):
                known = {}
        except (OSError, ValueError):
            pass
        known[key] = {"result": "ok", **fields}
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = cache.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(known))
        os.replace(tmp, cache)
    except OSError:
        pass
    return "ok", "verified"


def image_kind(identity: Identity, path: str) -> str:
    """'native' (the registered executable), 'clone' (its updated code-sign clone) or '' (anything else)."""
    if os.path.realpath(path) == exe_real(identity):
        return "native"
    return "clone" if clone_image_ok(identity, path) else ""


def data_dir_values(argv: list[str]) -> list[str]:
    """Every --user-data-dir value among the real switches (positional arguments after `--` are not switches)."""
    return [a[len(UDD):] for a in switches(argv) if a.startswith(UDD)]


def is_headless(argv: list[str]) -> bool:
    return any(a.startswith("--headless") for a in switches(argv))


@dataclass
class Ownership:
    ok: bool
    code: str  # ok | absent | port_conflict | wrong_identity | unknown
    pid: int | None = None
    reason: str = ""
    headless: bool = False
    argv: list[str] | None = None
    image: str = ""  # native | clone (updated on disk, still running from the code-sign clone)


def verify_owner(identity: Identity, allow_headless: bool = False) -> Ownership:
    try:
        ls = listeners(identity.port)
        # A spawning helper can briefly inherit Chrome's listening socket. Never
        # ignore it: wait for a fresh, unambiguous snapshot or fail closed.
        for delay in (0.1, 0.2, 0.4, 0.8):
            if len({p for p, _ in ls}) <= 1 or any(a not in LOOPBACK for _, a in ls):
                break
            time.sleep(delay)
            ls = listeners(identity.port)
    except ProcUnknown as exc:
        return Ownership(False, "unknown", reason=str(exc))
    if not ls:
        return Ownership(False, "absent", reason="no listener")
    pids = {p for p, _ in ls}
    bad = sorted({a for _, a in ls if a not in LOOPBACK})
    if bad:
        return Ownership(False, "port_conflict", min(pids), f"listener on non-loopback address {bad[0]}")
    if len(pids) > 1:
        who = ", ".join(f"{p} {os.path.basename(pidpath(p) or '?')} on {a}" for p, a in sorted(set(ls)))
        return Ownership(False, "port_conflict", min(pids), f"several processes listen on port {identity.port}: {who}")
    pid = next(iter(pids))
    path = pidpath(pid)
    if path is None:
        return Ownership(False, "unknown", pid, f"cannot read the executable of pid {pid} (proc_pidpath)")
    argv = argv_exact(pid)
    if argv is None:
        return Ownership(False, "unknown", pid, f"cannot read argv of pid {pid} (KERN_PROCARGS2)")
    image = image_kind(identity, path)
    if image == "clone" and argv[0] not in {app_exe(identity.app), exe_real(identity)}:
        image = ""  # a clone only counts when it was started as the registered executable
    if not image:
        return Ownership(False, "port_conflict", pid, f"pid {pid} is not {identity.app}")
    if image == "clone":  # shaped like the update clone: prove the signer before trusting it
        proof, why = clone_signer_proof(identity, path, pid)
        if proof == "unknown":
            return Ownership(False, "unknown", pid, f"cannot prove the signer of the updated clone of pid {pid}: {why}")
        if proof == "bad":
            return Ownership(False, "port_conflict", pid, f"pid {pid} runs an unverified clone image ({why})")
    headless = is_headless(argv)
    vals = data_dir_values(argv)
    if len(vals) != 1 or not os.path.isabs(vals[0]):
        return Ownership(False, "wrong_identity", pid,
                         f"pid {pid} has no single absolute --user-data-dir ({len(vals)} given)", headless, argv)
    if os.path.realpath(vals[0]) != os.path.realpath(identity.user_data_dir):
        return Ownership(False, "wrong_identity", pid, f"pid {pid} runs another profile", headless, argv)
    if headless and not allow_headless:
        return Ownership(False, "wrong_identity", pid, f"pid {pid} is headless", headless, argv)
    return Ownership(True, "ok", pid, headless=headless, argv=argv, image=image)


def singleton_pid(data_dir: str) -> tuple[int | None, bool]:
    """(host pid in the profile's SingletonLock, readable). (None, True) = no lock; (None, False) = unreadable or a
    lock held on another host (its PID means nothing here)."""
    link = os.path.join(data_dir, "SingletonLock")
    try:
        target = os.readlink(link)
    except FileNotFoundError:
        return None, True
    except OSError:
        return None, False
    host, _, tail = target.rpartition("-")
    if not tail.isdigit() or host not in {socket.gethostname(), os.uname().nodename}:
        return None, False
    return int(tail), True


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def procname(pid: int) -> str:
    """Kernel process name (proc_name); '' when unavailable."""
    try:
        buf = ctypes.create_string_buffer(256)
        n = _libproc().proc_name(pid, buf, 256)
        return buf.value.decode(errors="replace") if n > 0 else ""
    except (OSError, AttributeError):
        return ""


def _same_user_alive(pid: int) -> bool:
    """True when the PID exists and signals are allowed (same user); a PID of another user or a gone PID is False."""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def profile_in_use(identity: Identity) -> tuple[bool | None, str]:
    """Is any process using this profile dir? (True|False|None=unknown, reason). Unknown means: do not mutate.

    A process of this app whose argv cannot be read, or a SingletonLock from another host, is unknown: it may be a
    browser that is starting and has not installed its lock yet.
    """
    mine = os.path.realpath(identity.user_data_dir)
    exe = exe_real(identity)
    pids = all_pids()
    if pids is None:
        return None, "cannot list processes"
    for pid in pids:
        if pid == os.getpid():
            continue
        path = pidpath(pid)
        argv = argv_exact(pid)
        if argv is None:
            if path and image_kind(identity, path):
                return None, f"pid {pid} runs {os.path.basename(exe)} but its argv is unreadable"
            name = procname(pid)
            base = os.path.basename(exe)
            if path is None and name and (base.startswith(name) or name.startswith(base[:15])) and _same_user_alive(pid):
                return None, f"pid {pid} ({name}) looks like this browser but its facts are unavailable"
            continue
        for v in data_dir_values(argv):
            if os.path.isabs(v) and os.path.realpath(v) == mine:
                return True, f"pid {pid} uses the profile"
    host, readable = singleton_pid(mine)
    if not readable:
        return None, "profile SingletonLock is unreadable or belongs to another host"
    if host is not None and alive(host):
        return True, f"profile SingletonLock points to live pid {host}"
    return False, ""


def peer_pid(local_port: int, my_pid: int) -> int | None:
    """PID that owns the other end of our established loopback connection (kernel view through lsof)."""
    try:
        r = subprocess.run([_lsof(), "-nP", f"-iTCP@127.0.0.1:{local_port}", "-sTCP:ESTABLISHED", "-Fpn"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    pid, peers = 0, set()
    for line in r.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid and pid != my_pid and f"->127.0.0.1:{local_port}" in line:
            peers.add(pid)
    return next(iter(peers)) if len(peers) == 1 else None


def other_profiles(identity: Identity) -> list[str]:
    """Data dirs of main processes of this app that are not the identity's (doctor overlap warning)."""
    mine = os.path.realpath(identity.user_data_dir)
    exe = exe_real(identity)
    found = []
    for pid in all_pids() or []:
        path = pidpath(pid)
        if not path or not image_kind(identity, path):
            continue
        argv = argv_exact(pid)
        if argv and not any(a.startswith("--type=") for a in switches(argv)):
            vals = data_dir_values(argv)
            d = os.path.realpath(vals[-1]) if vals else "(default profile)"
            if d != mine:
                found.append(d)
    return found
