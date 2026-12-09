"""Onboarding: `bx add` and `bx rm` edit the identity registry safely.

Lock order (same as `bx up`): identity lock first, then the registry lock. `up` re-checks the registry entry under
the identity lock before it launches, so a removed identity never starts a browser.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import apps, contract, ensure as ens, proc, registry
from .contract import ERROR, OK, USAGE, Identity, Result
from .lock import identity_lock
from .registry import fail

APPS = apps.CANDIDATES
# Chrome 136+ ignores --remote-debugging-port on its default user data dir.
DEFAULT_DATA_DIRS = tuple(f"~/Library/Application Support/{d}" for d in (
    "Google/Chrome", "Google/Chrome Beta", "Google/Chrome Dev", "Google/Chrome Canary", "Chromium"))
PORT_RANGE = range(9222, 9300)
MARKER = ".bx-identity.json"
INCOMPLETE = ".bx-adoption-incomplete.json"  # present while a binding change is not reconciled
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def profile_root() -> Path:
    """Where new profiles go: BX_PROFILES, else ~/Library/Application Support/bx/profiles."""
    return Path(os.environ.get("BX_PROFILES", "~/Library/Application Support/bx/profiles")).expanduser()


@contextmanager
def registry_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_raw(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {"version": 1, "default": None, "identities": []}
    except (OSError, ValueError) as exc:
        raise fail(ERROR, f"cannot read registry {path}: {exc}")
    if not isinstance(raw, dict) or not isinstance(raw.get("identities", []), list):
        raise fail(ERROR, f"registry {path} has an unexpected shape")
    raw.setdefault("identities", [])
    return raw


def write_atomic(path: Path, raw: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".identities.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(raw, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_marker(marker: Path, slug: str, email: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".bx-identity.", dir=str(marker.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps({"slug": slug, "email": email}))
        os.replace(tmp, marker)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def backup_marker(marker: Path) -> tuple[Path, int] | None:
    """A private (0600, unique name) copy of the current marker, and its mode; None when there is no marker."""
    try:
        data, mode = marker.read_bytes(), stat.S_IMODE(marker.stat().st_mode)
    except FileNotFoundError:
        return None
    fd, tmp = tempfile.mkstemp(prefix=".bx-identity.bak.", dir=str(marker.parent))
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return Path(tmp), mode


def restore_marker(marker: Path, backup: tuple[Path, int] | None) -> None:
    """Put the previous binding back by atomic rename (keeping its mode). Raises when it cannot: a binding that
    could not be reconciled must never be trusted silently."""
    try:
        if backup is None:
            marker.unlink(missing_ok=True)
        else:
            os.chmod(backup[0], backup[1])
            os.replace(backup[0], marker)
    except OSError as exc:
        raise fail(ERROR, f"could not restore the previous binding in {marker}: {exc}",
                   f"{marker} may name the wrong identity: fix or delete it by hand before using this profile")


def mark_incomplete(directory: Path, old: bytes | None, slug: str, email: str) -> Path:
    """Durably record that the binding is about to change, BEFORE it changes."""
    path = directory / INCOMPLETE
    fd, tmp = tempfile.mkstemp(prefix=".bx-adoption.", dir=str(directory))
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"previous": old.decode(errors="replace") if old is not None else None,
                             "proposed": {"slug": slug, "email": email}}))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def drop_backup(backup: tuple[Path, int] | None) -> None:
    if backup is not None:
        try:
            backup[0].unlink()
        except OSError:
            pass


def to_identity(item: dict) -> Identity:
    known = Identity.__dataclass_fields__
    ident = Identity(**{k: v for k, v in item.items() if k in known})
    ident.port = int(ident.port)
    return ident


def resolve_app(app: str) -> str:
    path = APPS.get(app.lower(), app)
    if not os.path.isabs(path):
        raise fail(USAGE, f"--app {app!r} must be chrome, canary, chromium or an absolute .app path")
    return path


def free_port(used: set[int]) -> int:
    for port in PORT_RANGE:
        if port in used:
            continue
        try:
            if not proc.listeners(port):
                return port
        except proc.ProcUnknown:
            continue  # unknown occupancy: do not pick it
    raise fail(ERROR, f"no free port in {PORT_RANGE.start}-{PORT_RANGE.stop - 1}", "pass --port N")


def _chain(path: str) -> list[str]:
    out = [path]
    while os.path.dirname(out[-1]) != out[-1]:
        out.append(os.path.dirname(out[-1]))
    return out


def _identities(path: str) -> set[tuple[int, int]]:
    """(device, inode) of the path and of every existing ancestor: names that spell the same place agree."""
    ids = set()
    for p in _chain(path):
        try:
            st = os.stat(p)
        except OSError:
            continue
        ids.add((st.st_dev, st.st_ino))
    return ids


def _own_identity(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def overlaps(target: str, root: str) -> bool:
    """True when target is root, inside it, or contains it. Uses filesystem identity, so symlinks and
    case variants on a case-insensitive volume cannot hide an overlap, even for a leaf that does not exist yet."""
    mine, theirs = _own_identity(target), _own_identity(root)
    if theirs is not None and theirs in _identities(target):
        return True  # root is target or one of its ancestors: target is inside root
    if mine is not None and mine in _identities(root):
        return True  # target is root or one of its ancestors: target contains root
    a, b = target.casefold(), root.casefold()  # roots that do not exist yet: compare by name, ignoring case
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def check_data_dir(path: str) -> str:
    """Refuse Chrome's default data dirs, anything inside them and anything containing them."""
    real = os.path.realpath(os.path.expanduser(path))
    for d in DEFAULT_DATA_DIRS:
        root = os.path.realpath(os.path.expanduser(d))
        if overlaps(real, root):
            raise fail(USAGE, f"{path} is, or overlaps, Chrome's default user data dir ({d})",
                       "Chrome 136+ blocks remote debugging there; use a separate dir")
    return real


def check_adoption(data_dir: str, slug: str, email: str, adopt: bool) -> bool:
    """True when the dir must be created. Refuses a non-empty existing dir unless its marker matches or --adopt."""
    p = Path(data_dir)
    if not p.exists():
        return True
    if (p / INCOMPLETE).exists():  # a previous binding change never finished: nobody may reuse this dir automatically
        raise fail(USAGE, f"{data_dir} has an incomplete adoption ({INCOMPLETE}); its identity binding is unreconciled",
                   f"check {MARKER} by hand, then delete {INCOMPLETE}; --adopt does not override this")
    if not p.is_dir():
        raise fail(USAGE, f"{data_dir} exists and is not a directory")
    if not any(p.iterdir()):
        return False
    try:
        marker = json.loads((p / MARKER).read_text())
    except (OSError, ValueError):
        marker = {}
    if marker.get("slug") == slug and str(marker.get("email", "")).lower() == email.lower():
        return False
    if adopt:
        return False
    raise fail(USAGE, f"{data_dir} already holds a browser profile that bx did not create for {slug} <{email}>",
               "it may contain someone's signed-in session; pick another --profile-dir, or pass --adopt to take it over")


def check_inputs(ns) -> None:
    bad = []
    if not registry.SLUG_RE.match(ns.slug):
        bad.append(f"invalid slug {ns.slug!r} (lowercase letters, digits, - and _; at most 32)")
    if not EMAIL_RE.match(ns.email.strip()) or ns.email != ns.email.strip():
        bad.append(f"invalid email {ns.email!r}")
    for a in ns.alias or []:
        if not a.strip() or a != a.strip() or re.search(r"\s", a) or len(a) > 64:
            bad.append(f"invalid alias {a!r} (no blanks or spaces)")
    if ns.port is not None and not 1024 <= ns.port <= 65535:
        bad.append(f"port {ns.port} out of range 1024-65535")
    if bad:
        raise fail(USAGE, "; ".join(bad), "nothing was written")


def add(ns) -> Result:
    check_inputs(ns)
    cfg = contract.config_path()
    data_dir = check_data_dir(ns.profile_dir or str(profile_root() / ns.slug))
    ident = Identity(slug=ns.slug, cls=ns.cls, email=ns.email, app=resolve_app(ns.app), user_data_dir=data_dir,
                     port=ns.port or 0, aliases=list(ns.alias or []),
                     cdp_policy="always" if ns.cls == "ai" else "on-demand")
    ens.test_mode(ident)  # the headless test write boundary applies before any file, lock included, is created
    with registry_lock(cfg):
        raw = read_raw(cfg)
        used_ports = {int(i.get("port", 0)) for i in raw["identities"]}
        if ns.port is not None:
            if ns.port in used_ports:
                raise fail(USAGE, f"port {ns.port} is used by another identity")
            try:
                busy = proc.listeners(ns.port)
            except proc.ProcUnknown:
                raise fail(USAGE, f"cannot tell whether port {ns.port} is free (lsof failed)", "retry, or pick another port")
            if busy:
                raise fail(USAGE, f"something already listens on port {ns.port}")
        else:
            ident.port = free_port(used_ports)
        create = check_adoption(data_dir, ident.slug, ident.email, ns.adopt)
        item = {"slug": ident.slug, "cls": ident.cls, "email": ident.email, "aliases": ident.aliases,
                "app": ident.app, "user_data_dir": ident.user_data_dir, "port": ident.port,
                "cdp_policy": ident.cdp_policy, "login_patterns": [], "notes": ""}
        trial = dict(raw, identities=[*raw["identities"], item])
        if ns.default:
            trial["default"] = ident.slug
        reg = registry.Registry(trial.get("default"), [to_identity(it) for it in trial["identities"]])
        bad = [m for slugs, m in registry.validate_tagged(reg)[0] if ident.slug in slugs or not slugs]
        if bad:
            raise fail(USAGE, "; ".join(bad), "nothing was written")
        if create:  # only a directory bx just created is ever chmodded
            Path(data_dir).mkdir(parents=True, exist_ok=True)
            os.chmod(data_dir, 0o700)
        marker = Path(data_dir) / MARKER
        backup = backup_marker(marker)
        indicator = mark_incomplete(Path(data_dir), marker.read_bytes() if backup else None, ident.slug, ident.email)
        try:
            write_marker(marker, ident.slug, ident.email)  # always bind the dir to the identity being registered
        except BaseException:
            drop_backup(backup)
            indicator.unlink(missing_ok=True)  # nothing changed
            raise
        try:
            write_atomic(cfg, trial)
        except BaseException:
            restore_marker(marker, backup)  # raises if it cannot: the indicator then stays and blocks reuse
            indicator.unlink(missing_ok=True)
            raise
        drop_backup(backup)
        indicator.unlink(missing_ok=True)
    return Result(OK, f"added {ident.slug} {ident.cls} {ident.email} port={ident.port} profile={ident.user_data_dir} "
                      f"cdp_policy={ident.cdp_policy}",
                  {"slug": ident.slug, "port": ident.port, "user_data_dir": ident.user_data_dir,
                   "cdp_policy": ident.cdp_policy},
                  f"next: bx open {ident.slug} URL (or bx read), then bx handoff {ident.slug} if it says AUTH_REQUIRED")


def rm(ns) -> Result:
    cfg = contract.config_path()
    first = next((it for it in read_raw(cfg)["identities"] if str(it.get("slug", "")).lower() == ns.slug.lower()), None)
    if first is None:
        raise fail(contract.UNKNOWN_IDENTITY, f"no identity with slug {ns.slug!r}")
    slug = str(first.get("slug", ""))
    if not registry.SLUG_RE.match(slug):
        raise fail(USAGE, f"invalid slug {slug!r} in the registry", "edit the registry by hand")
    ens.test_mode(to_identity(first))  # test write boundary before the identity lock or the registry lock exists
    with identity_lock(slug):  # same order as `bx up`: identity lock, then registry lock
        ident = registry.fresh_identity(slug)  # the generation validated under the lock; the same one `up` uses
        ens.test_mode(ident)
        with registry_lock(cfg):
            state = ens.probe(ident).state
            if state != ens.ABSENT and not ns.force:
                raise fail(contract.POLICY_DENIED, f"{ident.slug} browser is running (state {state})",
                           "close it yourself (bx down), or pass --force to remove the entry only; bx never kills it")
            raw = read_raw(cfg)
            keep = [i for i in raw["identities"] if i.get("slug") != slug]
            if len(keep) == len(raw["identities"]):
                raise fail(contract.UNKNOWN_IDENTITY, f"{slug} is no longer registered")
            raw["identities"] = keep
            if raw.get("default") == slug:
                raw["default"] = None
            write_atomic(cfg, raw)
    return Result(OK, f"removed {ident.slug}; profile kept at {ident.user_data_dir}", {"slug": ident.slug})
