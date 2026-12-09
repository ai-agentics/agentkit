"""Identity registry: load, resolve a selector, validate, and per-identity state paths."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import contract
from .contract import ERROR, USAGE, Identity, Result

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


class BxError(Exception):
    """Raised anywhere below the CLI; the CLI prints `result` and exits with its code."""

    def __init__(self, result: Result):
        super().__init__(result.to_text())
        self.result = result


def fail(status: str, message: str, hint: str = "", **data) -> BxError:
    return BxError(Result(status, message, data, hint))


@dataclass
class Registry:
    default: str | None = None
    identities: list[Identity] = field(default_factory=list)


def load(path: Path | None = None) -> Registry:
    path = path or contract.config_path()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        raise fail(USAGE, f"no registry at {path}", "create it (see docs/spec.md, Files and environment)")
    except (OSError, ValueError) as exc:
        raise fail(ERROR, f"cannot read registry {path}: {exc}")
    known = {f.name for f in fields(Identity)}
    identities = []
    for item in raw.get("identities", []):
        ident = Identity(**{k: v for k, v in item.items() if k in known})
        ident.port = int(ident.port)
        if not SLUG_RE.match(str(ident.slug)):
            raise fail(ERROR, f"invalid slug {ident.slug!r} in registry", "use lowercase letters, digits, - and _")
        identities.append(ident)
    return Registry(raw.get("default"), identities)


def resolve(reg: Registry, selector: str | None) -> Identity:
    selector = selector or os.environ.get("BX_ID") or reg.default
    if not selector:
        raise fail(contract.USAGE, "no identity selected", "pass SEL, --id SEL or set BX_ID")
    hits = [i for i in reg.identities if i.matches(selector)]
    if not hits:
        known = ", ".join(i.slug for i in reg.identities) or "none"
        raise fail(contract.UNKNOWN_IDENTITY, f"no identity matches {selector!r}", f"known: {known}")
    if len(hits) > 1:
        raise fail(contract.AMBIGUOUS_IDENTITY, f"{selector!r} matches {', '.join(i.slug for i in hits)}",
                   "use the slug")
    return hits[0]


def validate_tagged(reg: Registry) -> tuple[list[tuple[list[str], str]], list[str]]:
    """Return ([(slugs involved, error)], warnings). `validate` flattens it for doctor."""
    errors: list[tuple[list[str], str]] = []
    warns: list[str] = []
    seen: dict[str, dict[str, str]] = {k: {} for k in ("slug", "email", "alias", "port", "data dir")}

    def note(kind: str, key: str, slug: str) -> None:
        if key in seen[kind]:
            errors.append(([seen[kind][key], slug], f"duplicate {kind} {key!r}: {seen[kind][key]} and {slug}"))
        else:
            seen[kind][key] = slug

    for i in reg.identities:
        def err(msg: str, i=i) -> None:
            errors.append(([i.slug], f"{i.slug}: {msg}"))

        note("slug", i.slug.lower(), i.slug)
        if i.email:
            note("email", i.email.lower(), i.slug)
        for a in i.aliases:
            note("alias", a.lower(), i.slug)
        note("port", str(i.port), i.slug)
        note("data dir", os.path.realpath(i.user_data_dir), i.slug)
        if i.cls not in contract.CLASSES:
            err(f"cls {i.cls!r} not in {contract.CLASSES}")
        if i.cdp_policy not in contract.CDP_POLICIES:
            err(f"cdp_policy {i.cdp_policy!r} not in {contract.CDP_POLICIES}")
        if not os.path.isabs(i.app) or not os.path.isdir(i.app):
            err(f"app {i.app!r} is not an installed absolute .app path")
        else:
            from . import proc
            exe = proc.app_exe(i.app)
            if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
                err(f"app {i.app!r} has no executable at {exe}")
        if not os.path.isabs(i.user_data_dir):
            err("user_data_dir must be absolute")
        if not 1024 <= i.port <= 65535:
            err(f"port {i.port} out of range")
        for pat in i.login_patterns:
            try:
                re.compile(pat)
            except re.error as exc:
                err(f"bad login pattern {pat!r}: {exc}")
        if i.cls == "work" and i.cdp_policy == "always":
            warns.append(f"{i.slug}: work identity with cdp_policy=always keeps a debug port open; prefer on-demand")
        if i.cls == "ai" and i.cdp_policy == "on-demand":
            warns.append(f"{i.slug}: ai identity with on-demand policy; always is the usual choice")
    selectors: dict[str, list[tuple[str, str]]] = {}
    for i in reg.identities:  # a selector (slug, email or alias) must name exactly one identity
        for kind, value in (("slug", i.slug), ("email", i.email), *(("alias", a) for a in i.aliases)):
            if value and value.strip():
                selectors.setdefault(value.strip().lower(), []).append((i.slug, kind))
    for sel, owners in selectors.items():
        slugs = sorted({o[0] for o in owners})
        kinds = {o[1] for o in owners}
        if len(slugs) > 1 and len(kinds) > 1:  # same-kind clashes are reported above
            errors.append((slugs, f"selector {sel!r} is a {' and a '.join(sorted(kinds))} of {', '.join(slugs)}"))
    for i in reg.identities:
        for a in i.aliases:
            owner = seen["slug"].get(a.lower())
            if owner and owner != i.slug:
                errors.append(([i.slug, owner], f"alias {a!r} of {i.slug} equals slug of {owner}"))
    if reg.default and reg.default not in {i.slug for i in reg.identities}:
        errors.append(([], f"default {reg.default!r} is not a registered slug"))
    path = contract.config_path()
    try:
        if path.stat().st_mode & 0o077:
            warns.append(f"{path} is readable by others; run chmod 600")
    except OSError:
        pass
    return errors, warns


def validate(reg: Registry) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for doctor."""
    errors, warns = validate_tagged(reg)
    return [m for _, m in errors], warns


def require_valid(reg: Registry, identity: Identity) -> None:
    """Refuse a mutating command when the selected identity (or a collision with it) is misconfigured."""
    bad = [m for slugs, m in validate_tagged(reg)[0] if identity.slug in slugs]
    if bad:
        raise fail(USAGE, f"registry invalid for {identity.slug}: " + "; ".join(bad), "fix it (bx doctor lists all)")


def ident_dir(slug: str, *sub: str) -> Path:
    """State dir for one identity (mode 700), created on demand."""
    root = contract.state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    d = root / slug
    d.mkdir(exist_ok=True, mode=0o700)
    for s in sub:
        d = d / s
        d.mkdir(exist_ok=True, mode=0o700)
    return d


def fresh_identity(slug: str) -> Identity:
    """Re-read and validate the registry now and return the current generation of one identity.

    Call it under the identity lock, before any policy decision. The slug is checked before it can name a lock or
    state path. A missing or invalid entry is refused, so a removed identity never launches.
    """
    if not SLUG_RE.match(str(slug)):
        raise fail(USAGE, f"invalid slug {slug!r}", "use lowercase letters, digits, - and _")
    reg = load()
    current = next((i for i in reg.identities if i.slug == slug), None)
    if current is None:
        raise fail(contract.UNKNOWN_IDENTITY, f"{slug} is no longer registered", "run bx ids; register it with bx add")
    bad = [m for slugs, m in validate_tagged(reg)[0] if slug in slugs]
    if bad:
        raise fail(USAGE, f"registry invalid for {slug}: " + "; ".join(bad), "fix it (bx doctor lists all)")
    return current


def assert_current(identity: Identity) -> Identity:
    """Require the caller's identity to equal the current registered generation in every field."""
    current = fresh_identity(identity.slug)
    if current != identity:
        raise fail(contract.UNKNOWN_IDENTITY, f"{identity.slug} was changed in the registry while this command ran",
                   "run the command again")
    return current
