"""Shared contract for bx: data records, status codes, exit codes and paths (see docs/spec.md)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CLASSES = ("ai", "personal", "work")
CDP_POLICIES = ("always", "on-demand")

# Status codes. The first token of every default output line.
OK = "OK"
NO_MATCH = "NO_MATCH"
AMBIGUOUS = "AMBIGUOUS"
NOT_READY = "NOT_READY"
AUTH_REQUIRED = "AUTH_REQUIRED"
WRONG_ACCOUNT = "WRONG_ACCOUNT"
AMBIGUOUS_IDENTITY = "AMBIGUOUS_IDENTITY"
UNKNOWN_IDENTITY = "UNKNOWN_IDENTITY"
PORT_CONFLICT = "PORT_CONFLICT"
RUNNING_NO_CDP = "RUNNING_NO_CDP"
WRONG_IDENTITY = "WRONG_IDENTITY"
LEASE_GONE = "LEASE_GONE"
LOCKED = "LOCKED"
POLICY_DENIED = "POLICY_DENIED"
DEP_MISSING = "DEP_MISSING"
USAGE = "USAGE"
ERROR = "ERROR"

EXIT: dict[str, int] = {
    OK: 0,
    ERROR: 1,
    USAGE: 2,
    UNKNOWN_IDENTITY: 2,
    AMBIGUOUS_IDENTITY: 2,
    NOT_READY: 3,
    LEASE_GONE: 3,
    AUTH_REQUIRED: 4,
    WRONG_ACCOUNT: 4,
    NO_MATCH: 5,
    AMBIGUOUS: 5,
    PORT_CONFLICT: 6,
    RUNNING_NO_CDP: 6,
    WRONG_IDENTITY: 6,
    LOCKED: 6,
    POLICY_DENIED: 6,
    DEP_MISSING: 7,
}

# URL patterns that mean "signed out" for any identity, in addition to Identity.login_patterns.
COMMON_LOGIN_PATTERNS = (
    r"/ap/signin",
    r"accounts\.google\.com/(v3/)?signin",
    r"login\.microsoftonline\.com",
    r"/(sign[-_]?in|log[-_]?in)(\b|/|\?|$)",
)


@dataclass
class Identity:
    slug: str
    cls: str
    email: str
    app: str
    user_data_dir: str
    port: int
    cdp_policy: str = "always"
    aliases: list[str] = field(default_factory=list)
    login_patterns: list[str] = field(default_factory=list)
    notes: str = ""

    def matches(self, selector: str) -> bool:
        s = selector.strip().lower()
        return s in {self.slug.lower(), self.email.lower(), *(a.lower() for a in self.aliases)}

    def is_login_url(self, url: str) -> bool:
        return any(re.search(p, url, re.I) for p in (*self.login_patterns, *COMMON_LOGIN_PATTERNS))


@dataclass
class Lease:
    slug: str
    run: str
    name: str
    target_id: str
    instance_id: str
    created_at: float
    url: str = ""


@dataclass
class Result:
    status: str
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    hint: str = ""

    @property
    def exit_code(self) -> int:
        return EXIT.get(self.status, 1)

    def to_text(self) -> str:
        line = f"{self.status} {self.message}".rstrip()
        return f"{line}\nhint: {self.hint}" if self.hint else line

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), ensure_ascii=False)


def config_path() -> Path:
    return Path(os.environ.get("BX_CONFIG", "~/.config/bx/identities.json")).expanduser()


def state_dir() -> Path:
    return Path(os.environ.get("BX_STATE", "~/.local/state/bx")).expanduser()


# Processes that only pass a command along. The session key is the nearest ancestor that is none of these.
_PASS_THROUGH = {"sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "env", "uv", "uvx", "bx", "sudo", "time",
                 "timeout", "nohup", "xargs", "script"}


def _ps(pid: int) -> tuple[int, str, str] | None:
    """(ppid, command name, start time) of one process, or None when it cannot be read."""
    import subprocess
    try:
        r = subprocess.run(["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    parts = r.stdout.strip().split(None, 6)
    if r.returncode != 0 or len(parts) < 7 or not parts[0].isdigit():
        return None
    return int(parts[0]), os.path.basename(parts[6]).lstrip("-"), " ".join(parts[1:6])


def ancestors(pid: int | None = None) -> list[tuple[int, str, str]]:
    """[(pid, name, start time)] from the caller's parent up to (not including) init."""
    out: list[tuple[int, str, str]] = []
    cur = os.getppid() if pid is None else pid
    while cur > 1 and len(out) < 40:
        info = _ps(cur)
        if info is None:
            break
        ppid, name, started = info
        out.append((cur, name, started))
        cur = ppid
    return out


class NoSession(Exception):
    """No safe per-session lease key could be derived; the caller must set BX_RUN."""


# Session ids exported by agent harnesses (Copilot CLI and pi verified; AGENT_SESSION_ID is a generic hook).
# All that are set are combined, so nested sessions stay distinct. Harnesses that export none (for example Claude Code) use the terminal session.
SESSION_ENV = ("COPILOT_AGENT_SESSION_ID", "PI_SESSION_ID", "AGENT_SESSION_ID")


def _controlling_tty() -> str | None:
    """Device name of the controlling terminal (for example ttys003), or None when there is none."""
    import subprocess
    try:
        os.close(os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY))  # fails when the process has no controlling tty
        r = subprocess.run(["ps", "-o", "tty=", "-p", str(os.getpid())], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    name = r.stdout.strip()
    return name if r.returncode == 0 and name and name not in ("?", "??", "-") else None


def session_key(chain: list[tuple[int, str, str]] | None = None, *, environ=None, tty: str | None = "auto") -> str:
    """A key that is stable for one agent or terminal session and differs between independent sessions.

    In order: (1) every explicit harness session id in the environment, combined (sorted name=value); (2) the terminal session: the session id
    (and its start time) of the calling shell plus the controlling tty device, so two sibling terminals differ;
    (3) with no terminal, the nearest ancestor that is not a shell or launcher (the agent process). When none of
    these exists, isolation cannot be established and NoSession is raised: set BX_RUN.
    """
    env = os.environ if environ is None else environ
    present = [f"{name.lower()}={env[name]}" for name in sorted(SESSION_ENV) if env.get(name)]
    if present:  # all ids together: a child session with its own id plus an inherited outer id stays distinct
        return "env-" + "+".join(present)
    device = _controlling_tty() if tty == "auto" else tty
    if device:
        try:
            sid = os.getsid(0)
        except OSError:
            sid = 0
        info = _ps(sid) if sid else None
        started = re.sub(r"[^0-9A-Za-z]", "", info[2]) if info else "0"
        return f"tty-{os.path.basename(device)}-s{sid}-{started}"
    chain = ancestors() if chain is None else chain
    pick = next((a for a in chain if a[1].lower() not in _PASS_THROUGH), None)
    if pick is None:
        raise NoSession("cannot tell which agent or terminal session this is")
    return f"p{pick[0]}-{re.sub(r'[^0-9A-Za-z]', '', pick[2])}"


def run_key() -> str:
    """Lease owner of this caller: BX_RUN when set (use it to share or split leases on purpose), else the session key."""
    raw = os.environ.get("BX_RUN") or session_key()
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)[:64]


def notify_cmd() -> list[str]:
    return (os.environ.get("BX_NOTIFY_CMD") or "kabu send").split()
