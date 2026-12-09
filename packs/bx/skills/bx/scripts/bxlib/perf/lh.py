"""Lighthouse performance runner (modes: retained and baseline)."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.util
import fcntl
import hashlib
import json
import math
import os
import plistlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterator

from ..contract import AUTH_REQUIRED, DEP_MISSING, ERROR, NOT_READY, OK, USAGE, Result, run_key, state_dir
from .context import PerfContext
from .summary import format_lh_summary

PERF_NODE_SRC = Path(__file__).resolve().parents[2] / "perf-node"
REQUIRED_PACKAGES = ("lighthouse", "puppeteer-core", "chrome-devtools-mcp", "agent-browser")
MIN_NODE_VERSION = (22, 19, 0)
DEFAULT_TIMEOUT_SEC = 180.0
_LIBPROC = None
_PROC_PIDTBSDINFO = 3


class _ProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _libproc() -> Any:
    global _LIBPROC
    if _LIBPROC is None and os.uname().sysname == "Darwin":
        try:
            _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        except OSError:
            _LIBPROC = False
    return _LIBPROC or None


def pidpath(pid: int) -> str | None:
    lib = _libproc()
    if not lib:
        return None
    try:
        buf = ctypes.create_string_buffer(4096)
        n = lib.proc_pidpath(pid, buf, 4096)
        return buf.value.decode(errors="surrogateescape") if n > 0 else None
    except Exception:
        return None


def argv_exact(pid: int) -> list[str] | None:
    if os.uname().sysname == "Darwin":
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
            _, _, rest = raw[4:].partition(b"\0")
            parts = rest.lstrip(b"\0").split(b"\0")[:argc]
            return [p.decode(errors="surrogateescape") for p in parts] if argc and len(parts) == argc else None
        except Exception:
            return None
    return None


def all_pids() -> list[int]:
    lib = _libproc()
    if lib:
        try:
            n = lib.proc_listallpids(None, 0)
            if n > 0:
                arr = (ctypes.c_int * (n + 256))()
                got = lib.proc_listallpids(arr, ctypes.sizeof(arr))
                if got > 0:
                    return [p for p in arr if p > 0]
        except Exception:
            pass
    out = subprocess.run(["ps", "-ax", "-o", "pid="], capture_output=True, text=True).stdout or ""
    return [int(x.strip()) for x in out.splitlines() if x.strip().isdigit()]


def _proc_bsdinfo(pid: int) -> tuple[int, float] | None:
    if pid <= 0:
        return None
    lib = _libproc()
    if lib:
        try:
            info = _ProcBsdInfo()
            got = lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
            if got == ctypes.sizeof(info):
                start_sec = float(info.pbi_start_tvsec) + float(info.pbi_start_tvusec) / 1_000_000.0
                return int(info.pbi_ppid), start_sec
        except Exception:
            pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=2).stdout or ""
        s = out.strip()
        if s.isdigit():
            return int(s), 0.0
    except Exception:
        pass
    return None


def proc_ppid(pid: int) -> int | None:
    res = _proc_bsdinfo(pid)
    return res[0] if res is not None else None


def proc_start_time(pid: int) -> float | None:
    res = _proc_bsdinfo(pid)
    return res[1] if (res is not None and res[1] > 0) else None


def chrome_main_pids() -> set[int]:
    """Return PIDs of all main Chrome/Chromium browser processes."""
    mains: set[int] = set()
    for pid in all_pids():
        argv = argv_exact(pid)
        if argv is not None:
            if any(a.startswith("--type=") for a in argv):
                continue
            exe = pidpath(pid) or (argv[0] if argv else "")
            if "chrome_crashpad_handler" in exe:
                continue
            if any(k in exe for k in ("Chrome", "Chromium", "Brave")):
                mains.add(pid)
    return mains


def resolve_chrome_binary(app_path: str) -> str:
    p = Path(app_path)
    if p.is_file() and os.access(p, os.X_OK):
        return str(p)
    try:
        with open(p / "Contents" / "Info.plist", "rb") as fh:
            name = plistlib.load(fh)["CFBundleExecutable"]
        exe = p / "Contents" / "MacOS" / name
        if exe.is_file() and os.access(exe, os.X_OK):
            return str(exe)
    except Exception:
        pass
    macos_dir = p / "Contents" / "MacOS"
    if macos_dir.is_dir():
        for child in sorted(macos_dir.iterdir()):
            if child.is_file() and os.access(child, os.X_OK):
                return str(child)
    raise FileNotFoundError(f"Cannot resolve Chrome executable under {app_path}")


def ident_tmp_dir(ctx: PerfContext) -> Path:
    """Private 0700 temp directory for this identity under <state>/<slug>/tmp/ (or sibling of reports_dir)."""
    if ctx.reports_dir.name == "reports":
        d = ctx.reports_dir.parent / "tmp"
    else:
        d = state_dir() / ctx.identity.slug / "tmp"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        d.chmod(0o700)
    except OSError:
        pass
    return d


def _owner_process_alive(pid: int, start_time: float | None) -> bool:
    if pid <= 0 or not _pid_alive(pid):
        return False
    if start_time is not None:
        cur_start = proc_start_time(pid)
        if cur_start is not None and abs(cur_start - float(start_time)) >= 1.0:
            return False
    return True


@contextlib.contextmanager
def acquire_baseline_profile(tmp_base: Path) -> Iterator[Path]:
    """Create a mode-0700 baseline profile dir with an owner record and an exclusive flock held for the run."""
    tmp_profile = Path(tempfile.mkdtemp(prefix="bx-baseline-profile-", dir=str(tmp_base)))
    os.chmod(tmp_profile, 0o700)
    owner_path = tmp_profile / ".bx-owner.json"
    fd = os.open(str(owner_path), os.O_CREAT | os.O_RDWR, 0o600)
    with contextlib.suppress(OSError):
        os.set_inheritable(fd, False)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    owner_record = {
        "pid": os.getpid(),
        "start_time": proc_start_time(os.getpid()),
        "run_key": run_key(),
    }
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, json.dumps(owner_record).encode("utf-8"))
    with contextlib.suppress(OSError):
        os.fsync(fd)
    try:
        yield tmp_profile
    finally:
        shutil.rmtree(tmp_profile, ignore_errors=True)
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _profile_unused(real: str) -> tuple[bool, str]:
    """(True, "") only when no process uses the profile and every relevant process could be read.

    A process whose argv cannot be read is relevant when it belongs to this user (signals to it are allowed) and is
    alive: it might be a browser on this profile, so the answer is unknown, not "unused".
    """
    pids = all_pids()
    if not pids:
        return False, "the process list could not be read"
    unreadable = 0
    for pid in pids:
        argv = argv_exact(pid)
        if argv is None:
            try:
                os.kill(pid, 0)  # allowed only for a live process of this user
            except OSError:
                continue
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            if state.startswith("Z"):
                continue  # a zombie holds no profile
            unreadable += 1
            continue
        udds = [a[len("--user-data-dir="):] for a in argv if a.startswith("--user-data-dir=")]
        if udds and os.path.realpath(udds[-1]) == real:
            return False, f"process {pid} still uses it"
    if unreadable:
        held, why = _singleton_held(real)
        if held is not False:
            return False, why or f"{unreadable} process(es) of this user could not be inspected"
    return True, ""


def _singleton_held(real: str) -> tuple[bool | None, str]:
    """Whether a Chrome holds the profile, from its SingletonLock link ("<host>-<pid>"); None means unknown.

    Chrome keeps this link in every user data dir it has open, so it proves non-use without reading other
    processes. No link, or a link to a dead pid on this host, means no Chrome holds the profile."""
    try:
        target = os.readlink(os.path.join(real, "SingletonLock"))
    except FileNotFoundError:
        return False, ""
    except OSError as exc:
        return None, f"profile lock unreadable ({exc.strerror})"
    host, sep, pid_s = target.rpartition("-")
    if not sep or not pid_s.isdigit() or int(pid_s) <= 0:
        return None, "profile lock has an unknown format"
    if host != socket.gethostname():
        return None, "profile lock belongs to another host"
    try:
        os.kill(int(pid_s), 0)
    except ProcessLookupError:
        return False, ""
    except OSError:
        pass
    return True, f"process {pid_s} holds the profile lock"


def reap_stale_profiles(ctx: PerfContext) -> list[str]:
    """Delete a baseline profile dir only with positive ownership AND proven non-use; otherwise keep and report.

    Positive ownership: a readable owner record, a free owner lock and an owner process that is gone (pid plus start
    time). Proven non-use: no process uses the dir, and either every process of this user was readable or the
    profile has no live Chrome SingletonLock. Never signals a
    process. Returns one note per kept directory (also printed to stderr)."""
    kept: list[str] = []
    tmp_root = ident_tmp_dir(ctx)
    try:
        entries = list(tmp_root.iterdir())
    except OSError:
        return kept

    def keep(entry: Path, why: str) -> None:
        note = f"kept {entry.name}: {why}"
        kept.append(note)
        print(f"bx: {note}", file=sys.stderr)

    for entry in entries:
        if not entry.is_dir() or not entry.name.startswith("bx-baseline-profile-"):
            continue
        owner_path = entry / ".bx-owner.json"
        lock_fd: int | None = None
        try:
            try:
                lock_fd = os.open(str(owner_path), os.O_RDWR)
                os.set_inheritable(lock_fd, False)
            except FileNotFoundError:
                if time.time() - entry.stat().st_mtime >= 5.0:
                    keep(entry, "no owner record, so ownership is not proven")  # a run may be starting
                continue
            except OSError as exc:
                keep(entry, f"owner record unreadable ({exc.strerror})")
                continue
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue  # actively held by another run
            try:
                info = json.loads(os.pread(lock_fd, 4096, 0).decode("utf-8", errors="strict").strip() or "null")
                opid, ostart = info["pid"], info["start_time"]
                if (not isinstance(opid, int) or isinstance(opid, bool) or opid <= 0
                        or not isinstance(ostart, (int, float)) or isinstance(ostart, bool)
                        or not math.isfinite(ostart) or ostart <= 0):
                    raise ValueError("pid and start_time must be a positive integer and a finite positive number")
            except (ValueError, KeyError, TypeError, UnicodeDecodeError):
                keep(entry, "owner record malformed, so ownership is not proven")
                continue
            if _owner_process_alive(opid, float(ostart)):
                continue
            unused, why = _profile_unused(os.path.realpath(entry))
            if not unused:
                keep(entry, why)
                continue
            shutil.rmtree(entry, ignore_errors=True)
        finally:
            if lock_fd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(lock_fd)
    return kept


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_proc_group(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    pgid = None
    with contextlib.suppress(OSError):
        pgid = os.getpgid(proc.pid)
    if pgid and pgid != os.getpgrp():
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    else:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=3)
        return
    except subprocess.TimeoutExpired:
        pass
    if pgid and pgid != os.getpgrp():
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=2)


@contextlib.contextmanager
def signal_exit_guard() -> Iterator[None]:
    """Install SIGINT/SIGTERM/SIGHUP handlers that raise SystemExit so `finally` blocks run."""
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    prev_hup = signal.getsignal(signal.SIGHUP)

    def _handler(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGHUP, _handler)
    except ValueError:
        # Not on main thread
        yield
        return
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGHUP, prev_hup)


def perf_node_cache_dir() -> Path:
    lock_bytes = (PERF_NODE_SRC / "bun.lock").read_bytes()
    runner_bytes = (PERF_NODE_SRC / "lh-runner.mjs").read_bytes()
    digest = hashlib.sha256(lock_bytes + runner_bytes).hexdigest()[:12]
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return base / "bx" / "perf-node" / digest


def _check_node_version(node_bin: str) -> Result | None:
    try:
        proc = subprocess.run([node_bin, "--version"], capture_output=True, text=True, timeout=10)
        raw = (proc.stdout or proc.stderr or "").strip().lstrip("v")
        parts = tuple(int(x) for x in raw.split(".")[:3])
        if parts < MIN_NODE_VERSION:
            return Result(
                status=DEP_MISSING,
                message=f"Node.js {raw} is too old; Lighthouse 13.7 requires >= 22.19.0",
                hint="Upgrade Node.js to >= 22.19.0.",
            )
    except Exception as exc:
        return Result(
            status=DEP_MISSING,
            message=f"Failed to check node --version: {exc}",
            hint="Ensure node (>= 22.19.0) is installed on PATH.",
        )
    return None


def ensure_perf_node() -> Result | None:
    node_bin = shutil.which("node")
    bun_bin = shutil.which("bun")
    if not node_bin:
        return Result(
            status=DEP_MISSING,
            message="node not found on PATH",
            hint="Install node (>= 22.19.0) to run bx perf commands.",
        )
    ver_err = _check_node_version(node_bin)
    if ver_err:
        return ver_err

    cache_dir = perf_node_cache_dir()
    cache_dir.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        cache_dir.parent.chmod(0o700)
    lock_path = cache_dir.parent / f".{cache_dir.name}.lock"
    with open(lock_path, "w", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                cache_dir.chmod(0o700)
            for fname in ("package.json", "bun.lock", "lh-runner.mjs"):
                src = PERF_NODE_SRC / fname
                if src.is_file():
                    shutil.copy2(src, cache_dir / fname)
            nm = cache_dir / "node_modules"
            if all((nm / pkg / "package.json").is_file() for pkg in REQUIRED_PACKAGES):
                return None
            if not bun_bin:
                return Result(
                    status=DEP_MISSING,
                    message="perf-node cache is not installed and bun is not on PATH",
                    hint=f"Install bun and run `bun install --frozen-lockfile` in {cache_dir}.",
                )
            cmd = [bun_bin, "install", "--frozen-lockfile"]
            try:
                proc = subprocess.run(cmd, cwd=str(cache_dir), capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                return Result(
                    status=DEP_MISSING,
                    message="Timed out installing perf-node dependencies with bun",
                    hint=f"Run `{' '.join(cmd)}` in {cache_dir}",
                )
            if proc.returncode != 0 or not all((nm / pkg / "package.json").is_file() for pkg in REQUIRED_PACKAGES):
                return Result(
                    status=DEP_MISSING,
                    message=f"Failed to install perf-node dependencies: {(proc.stderr or proc.stdout or '').strip()[:240]}",
                    hint=f"Run `{' '.join(cmd)}` in {cache_dir}",
                )
            return None
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def verify_ctx_endpoint(ctx: PerfContext) -> Result | None:
    if not ctx.ws_url or not ctx.ws_url.startswith("ws://127.0.0.1:"):
        return Result(ERROR, "Missing or unverified browser WebSocket endpoint")
    parsed = urllib.parse.urlparse(ctx.ws_url)
    if parsed.hostname != "127.0.0.1" or not parsed.port or parsed.port != ctx.port:
        return Result(ERROR, f"WebSocket endpoint port ({parsed.port}) does not match context port ({ctx.port})")
    if ctx.instance_id:
        ws_tail = parsed.path.rsplit("/", 1)[-1]
        if ws_tail != ctx.instance_id:
            return Result(ERROR, f"WebSocket instance id ({ws_tail}) does not match expected instance ({ctx.instance_id})")
    try:
        cdp_call(ctx.ws_url, "Browser.getVersion")
    except Exception as exc:
        return Result(ERROR, f"Browser endpoint unreachable ({exc})")
    return None


async def _cdp_call(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    import websockets

    async with websockets.connect(ws_url, max_size=50 * 1024 * 1024, open_timeout=5, close_timeout=2) as ws:
        req: dict[str, Any] = {"id": 1, "method": method, "params": params or {}}
        if session_id:
            req["sessionId"] = session_id
        await ws.send(json.dumps(req))
        while True:
            raw = await ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}


def cdp_call(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    return asyncio.run(_cdp_call(ws_url, method, params, session_id))


async def _get_url_cookies_on_owned_tab(ws_url: str, target_url: str) -> list[dict[str, Any]]:
    import websockets

    parsed = urllib.parse.urlparse(target_url)
    host = parsed.hostname or ""
    if not host:
        return []
    async with websockets.connect(ws_url, max_size=50 * 1024 * 1024, open_timeout=5, close_timeout=2) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank", "background": True}}))
        tid = None
        while True:
            m = json.loads(await ws.recv())
            if m.get("id") == 1:
                tid = (m.get("result") or {}).get("targetId")
                break
        if not tid:
            return []
        try:
            await ws.send(json.dumps({"id": 2, "method": "Target.attachToTarget", "params": {"targetId": tid, "flatten": True}}))
            sid = None
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == 2:
                    sid = (m.get("result") or {}).get("sessionId")
                    break
            await ws.send(json.dumps({"id": 3, "sessionId": sid, "method": "Network.getCookies", "params": {"urls": [target_url]}}))
            cookies = []
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == 3:
                    cookies = (m.get("result") or {}).get("cookies") or []
                    break
            out: list[dict[str, Any]] = []
            for c in cookies:
                if c.get("partitionKey"):
                    # Skip cross-site partitioned cookies so they never become first-party cookies
                    pk = c["partitionKey"]
                    top_site = pk.get("topLevelSite") if isinstance(pk, dict) else str(pk)
                    if isinstance(pk, dict) and pk.get("hasCrossSiteAncestor"):
                        continue
                    if top_site and urllib.parse.urlparse(top_site).hostname != host:
                        continue
                param: dict[str, Any] = {
                    "name": c["name"],
                    "value": c["value"],
                    "path": c.get("path", "/"),
                    "secure": bool(c.get("secure", False)),
                    "httpOnly": bool(c.get("httpOnly", False)),
                }
                if c.get("name", "").startswith("__Host-"):
                    param["url"] = f"{parsed.scheme or 'https'}://{host}{c.get('path', '/')}"
                    param["secure"] = True
                    param["path"] = "/"
                elif str(c.get("domain") or "").startswith("."):
                    param["domain"] = c["domain"]
                else:
                    param["url"] = f"{parsed.scheme or 'http'}://{c.get('domain') or host}{c.get('path', '/')}"
                if c.get("sameSite"):
                    param["sameSite"] = c["sameSite"]
                if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0:
                    param["expires"] = c["expires"]
                out.append(param)
            return out
        finally:
            await ws.send(json.dumps({"id": 99, "method": "Target.closeTarget", "params": {"targetId": tid}}))
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.recv(), timeout=1.0)


def get_cookies_for_url(ws_url: str, target_url: str) -> list[dict[str, Any]]:
    return asyncio.run(_get_url_cookies_on_owned_tab(ws_url, target_url))


def _copy_site_cookies(src_ws_url: str, dst_ws_url: str, target_url: str) -> int:
    matched = get_cookies_for_url(src_ws_url, target_url)
    if matched:
        cdp_call(dst_ws_url, "Storage.setCookies", {"cookies": matched})
    return len(matched)


def make_unique_report_paths(reports_dir: Path, url: str, exts: tuple[str, ...]) -> list[Path]:
    reports_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        reports_dir.chmod(0o700)
    host = re.sub(r"[^A-Za-z0-9._-]", "_", urllib.parse.urlparse(url).hostname or "site")
    rkey = run_key()[:16]
    while True:
        ts = time.strftime("%Y%m%d-%H%M%S")
        rand = secrets.token_hex(3)
        stem = f"{ts}-{rkey}-{rand}-{host}"
        paths = [reports_dir / f"{stem}{ext}" for ext in exts]
        created: list[Path] = []
        try:
            for p in paths:
                fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                created.append(p)
            return paths
        except FileExistsError:
            for p in created:
                p.unlink(missing_ok=True)


def _parse_lh_args(argv: list[str]) -> tuple[dict[str, Any] | None, Result | None]:
    url: str | None = None
    mode = "retained"
    preset = "mobile"
    runs = 1
    with_cookies = False
    warm = False
    cats = ["performance"]
    timeout_sec: float | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1]
            i += 2
        elif arg.startswith("--mode="):
            mode = arg.split("=", 1)[1]
            i += 1
        elif arg == "--preset" and i + 1 < len(argv):
            preset = argv[i + 1]
            i += 2
        elif arg.startswith("--preset="):
            preset = arg.split("=", 1)[1]
            i += 1
        elif arg == "--runs" and i + 1 < len(argv):
            try:
                runs = int(argv[i + 1])
            except ValueError:
                return None, Result(USAGE, f"Invalid --runs value: {argv[i + 1]}")
            i += 2
        elif arg.startswith("--runs="):
            try:
                runs = int(arg.split("=", 1)[1])
            except ValueError:
                return None, Result(USAGE, f"Invalid --runs value: {arg}")
            i += 1
        elif arg == "--timeout" and i + 1 < len(argv):
            try:
                timeout_sec = float(argv[i + 1])
            except ValueError:
                return None, Result(USAGE, f"Invalid --timeout value: {argv[i + 1]}")
            i += 2
        elif arg.startswith("--timeout="):
            try:
                timeout_sec = float(arg.split("=", 1)[1])
            except ValueError:
                return None, Result(USAGE, f"Invalid --timeout value: {arg}")
            i += 1
        elif arg == "--with-cookies":
            with_cookies = True
            i += 1
        elif arg == "--warm":
            warm = True
            i += 1
        elif arg == "--cats" and i + 1 < len(argv):
            cats = [c.strip() for c in argv[i + 1].split(",") if c.strip()]
            i += 2
        elif arg.startswith("--cats="):
            cats = [c.strip() for c in arg.split("=", 1)[1].split(",") if c.strip()]
            i += 1
        elif arg.startswith("-"):
            return None, Result(USAGE, f"Unknown flag for bx lh: {arg}")
        else:
            if url is not None:
                return None, Result(USAGE, f"Unexpected argument: {arg}")
            url = arg
            i += 1

    if not url:
        return None, Result(USAGE, "Missing URL for bx lh")
    if mode not in ("retained", "baseline"):
        return None, Result(USAGE, f"Invalid --mode '{mode}' (expected retained|baseline)")
    if preset not in ("mobile", "desktop"):
        return None, Result(USAGE, f"Invalid --preset '{preset}' (expected mobile|desktop)")
    if runs < 1 or runs > 5:
        return None, Result(USAGE, f"--runs must be between 1 and 5 (got {runs})")
    if timeout_sec is not None and timeout_sec <= 0:
        return None, Result(USAGE, f"--timeout must be > 0 (got {timeout_sec})")
    if not cats:
        cats = ["performance"]
    if "performance" not in cats:
        cats.insert(0, "performance")

    return {
        "url": url,
        "mode": mode,
        "preset": preset,
        "runs": runs,
        "with_cookies": with_cookies,
        "warm": warm,
        "categories": cats,
        "timeout_sec": timeout_sec,
    }, None


def _run_node_lh(
    ws_url: str,
    url: str,
    preset: str,
    categories: list[str],
    disable_storage_reset: bool,
    json_path: Path,
    html_path: Path,
    bypass_cache: bool = False,
    target_id: str | None = None,
    mode: str = "retained",
    executable_path: str | None = None,
    user_data_dir: str | None = None,
    cookies: list[dict[str, Any]] | None = None,
    throttling_method: str = "simulate",
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    final_json_path: Path | None = None,
    final_html_path: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    runner = shutil.which("node")
    if not runner:
        return None, "Missing node runtime", "DEP_MISSING"
    payload = {
        "mode": mode,
        "wsUrl": ws_url,
        "targetId": target_id,
        "executablePath": executable_path,
        "userDataDir": user_data_dir,
        "cookies": cookies or [],
        "url": url,
        "preset": preset,
        "categories": categories,
        "disableStorageReset": disable_storage_reset,
        "bypassCache": bypass_cache,
        "throttlingMethod": throttling_method,
        "jsonPath": str(json_path),
        "htmlPath": str(html_path),
        "finalJsonPath": str(final_json_path or json_path),
        "finalHtmlPath": str(final_html_path or html_path),
    }
    cache_dir = perf_node_cache_dir()
    proc = subprocess.Popen(
        [runner, str(cache_dir / "lh-runner.mjs")],
        cwd=str(cache_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _read_pipe(pipe: Any, sink: list[str]) -> None:
        try:
            if pipe is not None:
                sink.append(pipe.read())
        except Exception:
            pass

    t_out = threading.Thread(target=_read_pipe, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_read_pipe, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        # Keep proc.stdin open while lh-runner.mjs runs so it receives EOF immediately if parent dies.
        rc = proc.wait(timeout=timeout_sec)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        stdout_str = "".join(out_chunks)
        stderr_str = "".join(err_chunks)
    except subprocess.TimeoutExpired:
        kill_proc_group(proc)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        return None, f"Lighthouse timed out after {timeout_sec}s", "TIMEOUT"
    except BaseException:
        kill_proc_group(proc)
        raise
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                if pipe is not None:
                    pipe.close()

    out_lines = [ln.strip() for ln in (stdout_str or "").splitlines() if ln.strip()]
    if not out_lines:
        return None, (stderr_str or "").strip() or f"lh-runner exited with {rc}", "ERROR"
    try:
        res = json.loads(out_lines[-1])
    except Exception:
        return None, (stderr_str or "").strip() or out_lines[-1], "ERROR"
    if not res.get("ok"):
        return res, res.get("error") or "Lighthouse runner failed", res.get("runtimeErrorCode") or "ERROR"
    return res, None, None


def _failed_report_path_for(final_json: Path) -> Path:
    name = final_json.name
    if name.endswith(".report.json"):
        name = name[: -len(".report.json")] + ".failed.report.json"
    else:
        name = f"{final_json.stem}.failed.report.json"
    return final_json.with_name(name)


def _preserve_failed_lhr(src_json: Path, final_json: Path) -> Path | None:
    try:
        if not src_json.is_file() or src_json.stat().st_size == 0:
            return None
        dst = _failed_report_path_for(final_json)
        if src_json.resolve() == final_json.resolve():
            os.replace(str(src_json), str(dst))
        else:
            shutil.copyfile(src_json, dst)
        with contextlib.suppress(OSError):
            dst.chmod(0o600)
        return dst
    except Exception:
        return None


def _map_lh_failure(
    err_msg: str | None,
    err_code: str | None,
    mode: str,
    res: dict[str, Any] | None = None,
    failed_report: Path | None = None,
) -> Result:
    rt_code = err_code or "ERROR"
    rt_msg = err_msg or "Lighthouse runner failed"
    warnings: list[str] = []

    if isinstance(res, dict):
        rt_obj = res.get("runtimeError")
        if isinstance(rt_obj, dict):
            if rt_obj.get("code"):
                rt_code = str(rt_obj["code"])
            if rt_obj.get("message"):
                rt_msg = str(rt_obj["message"])
        rw = res.get("runWarnings")
        if isinstance(rw, list):
            warnings = [str(w).strip() for w in rw if str(w).strip()][:3]

    if failed_report and failed_report.is_file():
        with contextlib.suppress(Exception):
            lhr_obj = json.loads(failed_report.read_text(encoding="utf-8"))
            lhr_rt = lhr_obj.get("runtimeError")
            if isinstance(lhr_rt, dict):
                if lhr_rt.get("code"):
                    rt_code = str(lhr_rt["code"])
                if lhr_rt.get("message"):
                    rt_msg = str(lhr_rt["message"])
            if not warnings and isinstance(lhr_obj.get("runWarnings"), list):
                warnings = [str(w).strip() for w in lhr_obj["runWarnings"] if str(w).strip()][:3]

    diag_parts = [f"{rt_code}: {rt_msg}"]
    if err_code and err_code != rt_code:
        diag_parts.insert(0, f"{err_code}: {err_msg or ''}".strip(": "))
    if warnings:
        diag_parts.append("warnings=[" + "; ".join(warnings[:3]) + "]")
    diag_str = " | ".join(diag_parts)[:300]

    msg = f"Lighthouse {mode} run failed ({diag_str})"
    if failed_report:
        msg += f" failed_report={failed_report}"

    data: dict[str, Any] = {"mode": mode, "error_code": err_code or rt_code}
    if failed_report:
        data["failed_report"] = str(failed_report)
    if warnings:
        data["run_warnings"] = warnings[:3]

    if (err_code or rt_code) in ("TIMEOUT", "NO_FCP", "PAGE_HUNG"):
        return Result(NOT_READY, msg, data=data)
    return Result(ERROR, msg, data=data)


def run(argv: list[str], ctx: PerfContext, timeout_sec: float = DEFAULT_TIMEOUT_SEC) -> Result:
    parsed, err = _parse_lh_args(argv)
    if err:
        return err
    assert parsed is not None

    dep_err = ensure_perf_node()
    if dep_err:
        return dep_err

    ep_err = verify_ctx_endpoint(ctx)
    if ep_err:
        return ep_err

    reap_stale_profiles(ctx)

    url: str = parsed["url"]
    mode: str = parsed["mode"]
    preset: str = parsed["preset"]
    runs: int = parsed["runs"]
    with_cookies: bool = parsed["with_cookies"]
    warm: bool = parsed["warm"]
    categories: list[str] = parsed["categories"]
    effective_timeout: float = float(parsed["timeout_sec"]) if parsed.get("timeout_sec") is not None else float(timeout_sec)

    final_json, final_html = make_unique_report_paths(ctx.reports_dir, url, (".report.json", ".report.html"))
    succeeded = False

    with signal_exit_guard():
        try:
            if mode == "retained":
                cache_mode = "warm" if warm else "bypassed"
                target_id: str | None = None
                try:
                    created = cdp_call(ctx.ws_url, "Target.createTarget", {"url": "about:blank", "background": True})
                    target_id = created.get("targetId")
                    if not target_id:
                        return Result(ERROR, "Failed to create background Lighthouse audit tab")

                    res, run_err, err_code = _run_node_lh(
                        ws_url=ctx.ws_url,
                        url=url,
                        preset=preset,
                        categories=categories,
                        disable_storage_reset=True,
                        json_path=final_json,
                        html_path=final_html,
                        bypass_cache=not warm,
                        target_id=target_id,
                        mode="retained",
                        throttling_method="simulate",
                        timeout_sec=effective_timeout,
                    )
                    final_url = (res or {}).get("finalUrl") or url
                    if ctx.identity.is_login_url(final_url):
                        final_json.unlink(missing_ok=True)
                        final_html.unlink(missing_ok=True)
                        return Result(
                            status=AUTH_REQUIRED,
                            message=f"Redirected to sign-in URL: {final_url}",
                            data={"url": url, "final_url": final_url, "mode": mode},
                            hint=f"Sign in on identity '{ctx.identity.slug}' or run `bx handoff {ctx.identity.slug}`.",
                        )
                    if run_err or not res or not res.get("ok"):
                        failed_rep = _preserve_failed_lhr(final_json, final_json)
                        return _map_lh_failure(run_err, err_code, mode, res=res, failed_report=failed_rep)

                    lhr = json.loads(final_json.read_text(encoding="utf-8"))
                    summary_text, summary_data = format_lh_summary(
                        lhr,
                        mode,
                        preset,
                        str(final_json),
                        extra_note=f"cache={cache_mode} throttling=simulate",
                    )
                    summary_data.update({
                        "mode": mode,
                        "cache": cache_mode,
                        "throttling": "simulate",
                        "preset": preset,
                        "url": url,
                        "final_url": final_url,
                        "html_report": str(final_html),
                    })
                    succeeded = True
                    return Result(status=OK, message=summary_text, data=summary_data)
                finally:
                    if target_id:
                        with contextlib.suppress(Exception):
                            cdp_call(ctx.ws_url, "Target.closeTarget", {"targetId": target_id})

            # baseline mode (launches disposable headless Chrome via --remote-debugging-pipe inside lh-runner.mjs)
            try:
                chrome_bin = resolve_chrome_binary(ctx.identity.app)
            except Exception as exc:
                return Result(ERROR, str(exc))

            tmp_base = ident_tmp_dir(ctx)
            tmp_reports_dir = Path(tempfile.mkdtemp(prefix="bx-lh-runs-", dir=str(tmp_base)))
            os.chmod(tmp_reports_dir, 0o700)
            run_records: list[tuple[float, Path, Path, str, int]] = []
            try:
                cookies_to_copy = get_cookies_for_url(ctx.ws_url, url) if with_cookies else []
                for r_idx in range(runs):
                    with acquire_baseline_profile(tmp_base) as tmp_profile:
                        r_json = tmp_reports_dir / f"run-{r_idx}.json"
                        r_html = tmp_reports_dir / f"run-{r_idx}.html"
                        res, run_err, err_code = _run_node_lh(
                            ws_url="",
                            url=url,
                            preset=preset,
                            categories=categories,
                            disable_storage_reset=True if with_cookies else False,
                            json_path=r_json,
                            html_path=r_html,
                            bypass_cache=False,
                            mode="baseline",
                            executable_path=chrome_bin,
                            user_data_dir=str(tmp_profile),
                            cookies=cookies_to_copy,
                            throttling_method="simulate",
                            timeout_sec=effective_timeout,
                            final_json_path=final_json,
                            final_html_path=final_html,
                        )
                        final_url = (res or {}).get("finalUrl") or url
                        if ctx.identity.is_login_url(final_url):
                            return Result(
                                status=AUTH_REQUIRED,
                                message=f"Redirected to sign-in URL: {final_url}",
                                data={"url": url, "final_url": final_url, "mode": mode},
                                hint="Pass --with-cookies if the page requires authentication.",
                            )
                        if run_err or not res or not res.get("ok"):
                            failed_rep = _preserve_failed_lhr(r_json, final_json)
                            return _map_lh_failure(run_err, err_code, mode, res=res, failed_report=failed_rep)
                        lhr_i = json.loads(r_json.read_text(encoding="utf-8"))
                        sc_raw = ((lhr_i.get("categories") or {}).get("performance") or {}).get("score")
                        if not isinstance(sc_raw, (int, float)):
                            failed_rep = _preserve_failed_lhr(r_json, final_json)
                            return _map_lh_failure(
                                "Lighthouse returned null performance score",
                                "NO_SCORE",
                                mode,
                                res=res,
                                failed_report=failed_rep,
                            )
                        run_records.append((float(sc_raw), r_json, r_html, final_url, len(cookies_to_copy)))

                run_records.sort(key=lambda x: x[0])
                median_idx = len(run_records) // 2
                _, med_json, med_html, med_final_url, med_cookies = run_records[median_idx]
                shutil.copyfile(med_json, final_json)
                shutil.copyfile(med_html, final_html)
                final_json.chmod(0o600)
                final_html.chmod(0o600)

                lhr = json.loads(final_json.read_text(encoding="utf-8"))
                notes: list[str] = ["throttling=simulate"]
                if runs > 1:
                    notes.append(f"runs={runs}(median)")
                if with_cookies:
                    notes.append(f"cookies=copied({med_cookies} target-site cookies)")
                extra_note = " ".join(notes)
                summary_text, summary_data = format_lh_summary(lhr, mode, preset, str(final_json), extra_note=extra_note)
                summary_data.update({
                    "mode": mode,
                    "throttling": "simulate",
                    "preset": preset,
                    "runs": runs,
                    "with_cookies": with_cookies,
                    "copied_cookies": med_cookies if with_cookies else 0,
                    "url": url,
                    "final_url": med_final_url,
                    "html_report": str(final_html),
                })
                succeeded = True
                return Result(status=OK, message=summary_text, data=summary_data)
            finally:
                shutil.rmtree(tmp_reports_dir, ignore_errors=True)
        finally:
            for placeholder in (final_json, final_html):
                with contextlib.suppress(OSError):
                    if placeholder.is_file() and (not succeeded or placeholder.stat().st_size == 0):
                        placeholder.unlink(missing_ok=True)


if __name__ == "__main__":
    import sys
    from ..contract import Identity

    # Standalone test entry: `python -m bxlib.perf.lh <ws_url> <port> <app> <user_data_dir> <reports_dir> <url> [flags...]`
    if len(sys.argv) < 7:
        print("USAGE ws_url port app user_data_dir reports_dir url [flags...]")
        raise SystemExit(2)
    _ident = Identity("standalone", "ai", "standalone@example.com", sys.argv[3], sys.argv[4], int(sys.argv[2]))
    _ctx = PerfContext(_ident, sys.argv[1], int(sys.argv[2]), Path(sys.argv[5]))
    _res = run(sys.argv[6:], _ctx)
    print(_res.to_text())
    raise SystemExit(_res.exit_code)
