"""bx command line: argument parsing, dispatch and output."""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

from . import cdp, contract, driver, ensure as ens, handoff as hand, lease as ls, proc, read as rd, registry
from .contract import (DEP_MISSING, ERROR, NOT_READY, OK, POLICY_DENIED, USAGE, Identity, Result)
from .lock import identity_lock
from .registry import BxError, fail

MAXREST = {"up": 0, "focus": 0, "down": 0, "open": 1, "read": 1, "ab": 0, "handoff": 0, "release": 0,
           "status": 0, "lh": 0, "trace": 0}


def emit(result: Result, as_json: bool, text: str | None = None) -> int:
    print(result.to_json() if as_json else (text if text is not None and result.status == OK else result.to_text()))
    return result.exit_code


COMMANDS = {"ids": "list identities", "status": "facts about one or all browsers",
            "doctor": "check registry, dependencies and overlap", "up": "ensure the browser runs (invisible)",
            "focus": "bring the browser to the front", "down": "close a verified browser",
            "open": "navigate the run's lease tab", "read": "typed read of a page",
            "ab": "run agent-browser on the lease tab (args after --)",
            "handoff": "ask the human to sign in, then wait", "release": "drop the lease",
            "lh": "Lighthouse (perf module)", "trace": "DevTools trace (perf module)",
            "add": "register an identity (SLUG --email EMAIL ...)", "rm": "unregister an identity (SLUG)"}


def cmd_parser(cmd: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=f"bx {cmd}", description=COMMANDS[cmd])
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p.add_argument("--id", help="identity selector (slug, email or alias)")
    p.add_argument("pos", nargs="*", help="[SEL] args")
    lease = lambda: p.add_argument("--lease", default="main", help="lease name (default main)")
    if cmd == "add":
        p.add_argument("--email", required=True)
        p.add_argument("--app", default="chrome", help="chrome, canary, chromium or an absolute .app path")
        p.add_argument("--port", type=int)
        p.add_argument("--profile-dir")
        p.add_argument("--cls", default="personal", choices=contract.CLASSES)
        p.add_argument("--alias", action="append")
        p.add_argument("--default", action="store_true")
        p.add_argument("--adopt", action="store_true", help="reuse an existing non-empty profile dir that bx did not create")
    elif cmd == "rm":
        p.add_argument("--force", action="store_true")
    elif cmd == "up":
        p.add_argument("--confirm", action="store_true")
    elif cmd == "down":
        p.add_argument("--force", action="store_true")
    elif cmd == "focus":
        lease()
    elif cmd == "ab":
        lease()
        p.add_argument("--raw", action="store_true", help="agent-browser output unchanged")
        p.add_argument("--observe", action="store_true", help="print the page change after a page-changing command")
        p.add_argument("--max-bytes", type=int, default=12000, help="budget of the whole compact reply (default 12000)")
        p.add_argument("--fold-min", type=int, default=80, help="fold landmarks when the snapshot has more lines (80)")
        p.add_argument("--full-page", action="store_true", help="never fold landmark regions")
        p.add_argument("--settle-ms", type=int, default=300, help="observe: wait this long for a navigation to start")
    elif cmd == "open":
        lease()
        p.add_argument("--wait-ms", type=int, default=15000)
    elif cmd == "read":
        lease()
        for opt in ("row", "grep", "within", "expect", "value-after", "account", "record"):
            p.add_argument(f"--{opt}")
        p.add_argument("--max-bytes", type=int, default=2000)
        p.add_argument("--wait-ms", type=int, default=15000)
        p.add_argument("--account-grace-ms", type=int, default=1000)
        p.add_argument("--confirm", action="store_true")
    elif cmd == "handoff":
        lease()
        p.add_argument("--reason", default="")
        p.add_argument("--success")
        p.add_argument("--account")
        p.add_argument("--wait", type=float, default=300.0)
        p.add_argument("--focus", action="store_true")
    elif cmd == "release":
        lease()
        p.add_argument("--close", action="store_true")
    return p


def pick(reg: registry.Registry, ns: argparse.Namespace, pos: list[str]) -> tuple[Identity, list[str]]:
    """Split positionals into the identity selector and the rest."""
    maxrest = MAXREST[ns.cmd]
    explicit = ns.id or os.environ.get("BX_ID")
    if ns.id or len(pos) > maxrest:
        sel, rest = (ns.id, pos) if ns.id else (pos[0], pos[1:])
    elif pos and maxrest and any(i.matches(pos[0]) for i in reg.identities) and len(pos) == maxrest and not ns.id:
        sel, rest = pos[0], pos[1:]  # `read SEL` without a URL
    else:
        sel, rest = explicit, pos
    return registry.resolve(reg, sel), rest


# ---- commands -------------------------------------------------------------------------------------------

def cmd_ids(reg: registry.Registry, ns) -> tuple[Result, str | None]:
    lines = [f"{i.slug} {i.cls} {i.email} {i.port} {ens.probe(i).state}" for i in reg.identities]
    return Result(OK, "\n".join(lines), {"identities": lines}), "\n".join(lines)


def _user_name(identity: Identity) -> str:
    try:
        info = json.loads(Path(identity.user_data_dir, "Local State").read_text())["profile"]["info_cache"]
        return next(iter(info.values())).get("user_name", "") or ""
    except (OSError, ValueError, KeyError, StopIteration, AttributeError):
        return ""


def _live_pages(identity: Identity, p: ens.Probe) -> set[str] | None:
    """Page ids on a verified connection; None when unknown."""
    async def go() -> set[str]:
        async with ens.verified(identity, p) as b:
            return {t["targetId"] for t in await b.pages()}
    try:
        return asyncio.run(go())
    except (cdp.CdpError, OSError):
        return None


def status_line(identity: Identity) -> tuple[str, dict]:
    try:
        allow = ens.test_mode(identity)
    except BxError:
        allow = False
    p = ens.probe(identity)
    own = proc.verify_owner(identity, allow_headless=allow)
    argv = own.argv
    path = proc.pidpath(own.pid) if own.pid else None
    kind = own.image if own.ok else ("native" if path and os.path.realpath(path) == proc.exe_real(identity) else "")
    exe_ok = bool(kind)
    vals = proc.data_dir_values(argv or [])
    dir_ok = bool(vals) and os.path.isabs(vals[-1]) and os.path.realpath(vals[-1]) == os.path.realpath(identity.user_data_dir)
    pages = _live_pages(identity, p) if p.state == ens.READY else None
    leases = []
    for lease, _gen in ls.all_leases(identity.slug):
        if p.state == ens.UNKNOWN or (p.state == ens.READY and pages is None):
            live = "unknown"
        elif p.state != ens.READY:
            live = "stale"
        elif pages is None:
            live = "unknown"
        else:
            live = ls.classify((lease, 0), p.instance_id, pages)
            live = "live" if live == "valid" else "stale"
        leases.append(f"{lease.run}/{lease.name}:{lease.target_id[:8]}:{live}")
    data = {"slug": identity.slug, "state": p.state, "pid": p.pid, "exe_match": exe_ok, "exe_image": kind, "data_dir_match": dir_ok,
            "headless": own.headless, "listener": f"127.0.0.1:{identity.port}" if own.ok else "",
            "instance": p.instance_id, "user_name": _user_name(identity), "leases": leases, "detail": p.detail}
    line = (f"{identity.slug} state={p.state} pid={p.pid or '-'} exe={'ok(updated-clone)' if kind == 'clone' else 'ok' if exe_ok else 'no'} "
            f"data_dir={'match' if dir_ok else 'no'} listener={data['listener'] or '-'} "
            f"instance={p.instance_id[:8] or '-'} user_name={data['user_name'] or '-'} "
            f"leases={','.join(leases) or '-'}")
    return line, data


def cmd_status(reg: registry.Registry, ns) -> tuple[Result, str | None]:
    if ns.pos or ns.id:
        targets = [pick(reg, ns, ns.pos)[0]]
    else:
        targets = reg.identities
    pairs = [status_line(i) for i in targets]
    msg = "\n".join(line for line, _ in pairs)
    return Result(OK, msg, {"identities": [d for _, d in pairs]}), msg


def _dep_lines(write_state_ok: bool = True) -> list[tuple[str, str]]:
    out = []
    import importlib.metadata
    try:
        out.append(("ok", f"websockets {importlib.metadata.version('websockets')}"))
    except importlib.metadata.PackageNotFoundError:
        out.append(("ERR", "websockets missing (run bx through uv)"))
    ab = driver.find_agent_browser() if write_state_ok else None  # it caches in the state dir
    out.append(("ok", f"agent-browser {driver.AB_VERSION} via {' '.join(ab)}") if ab
               else ("WARN", f"agent-browser {driver.AB_VERSION} not found (bx ab needs it)"))
    for tool in ("node", "bunx", "lsof", "osascript"):
        out.append(("ok", f"{tool} {shutil.which(tool)}") if shutil.which(tool) else ("WARN", f"{tool} not on PATH"))
    if proc.pidpath(os.getpid()) is None or proc.argv_exact(os.getpid()) is None:
        out.append(("ERR", "proc_pidpath or KERN_PROCARGS2 unavailable: ownership checks will refuse everything"))
    return out


def cmd_doctor(reg: registry.Registry, ns) -> tuple[Result, str | None]:
    errors, warns = registry.validate(reg)
    for i in reg.identities:
        try:
            own = proc.verify_owner(i, allow_headless=ens.test_mode(i))
        except BxError:
            own = None
        if own and own.ok and own.image == "clone":
            warns.append(f"{i.slug}: browser updated on disk; restart the identity to apply the update")
        for other in proc.other_profiles(i):
            warns.append(f"{i.slug}: {os.path.basename(i.app)} also runs profile {other} (channel overlap)")
    state_ok = True
    for i in reg.identities:  # the test scope guard also covers the state writes doctor can cause
        try:
            ens.test_mode(i)
        except BxError as exc:
            errors.append(f"{i.slug}: {exc.result.message}")
            state_ok = False
    deps = _dep_lines(state_ok)
    errors += [m for k, m in deps if k == "ERR"]
    warns += [m for k, m in deps if k == "WARN"]
    lines = [f"ERR {m}" for m in errors] + [f"WARN {m}" for m in warns] + [f"ok {m}" for k, m in deps if k == "ok"]
    head = f"{len(reg.identities)} identities, {len(errors)} errors, {len(warns)} warnings"
    res = Result(OK if not errors else ERROR, "\n".join([head, *lines]), {"errors": errors, "warnings": warns})
    return res, None


def cmd_up(identity: Identity, rest, ns) -> Result:
    return ens.up_result(identity, ens.ensure(identity, ns.confirm))


def cmd_down(identity: Identity, rest, ns) -> Result:
    with identity_lock(identity.slug):
        p = ens.probe(identity)
        if p.state == ens.ABSENT:
            return Result(OK, f"{identity.slug} already down", {"state": "absent"})
        if p.state != ens.READY:
            raise p.error(identity)
        if identity.cdp_policy == "always" and not ns.force:
            raise fail(POLICY_DENIED, f"{identity.slug} has cdp_policy=always", f"bx down {identity.slug} --force")

        async def go() -> None:
            async with ens.verified(identity, p) as b:  # PID proven on this very connection
                try:
                    await b.call("Browser.close", timeout=5)
                except cdp.CdpError:
                    pass  # the connection may drop as the browser exits
        try:
            asyncio.run(go())
        except cdp.CdpError as exc:
            raise ens.cdp_fail(exc)
        for _ in range(200):  # the verified process itself must exit, not merely free the port
            if not proc.alive(p.pid):
                break
            time.sleep(0.1)
        else:
            return Result(NOT_READY, f"{identity.slug} pid {p.pid} did not exit after Browser.close", {"pid": p.pid})
        return Result(OK, f"closed {identity.slug} pid={p.pid}", {"pid": p.pid})


def cmd_focus(identity: Identity, rest, ns) -> Result:
    p = ens.probe(identity)
    if p.state != ens.READY:
        raise p.error(identity)

    async def go() -> Result:
        async with ens.verified(identity, p) as b:
            cur = ls.load(identity.slug, ns.lease)
            target = None
            if cur:
                try:
                    ids = {t["targetId"] for t in await b.pages()}
                except cdp.CdpError as exc:
                    raise ens.cdp_fail(exc)
                state = ls.classify(cur, b.instance, ids)
                if state != "valid":
                    return Result(contract.LEASE_GONE, f"lease {ns.lease} is gone ({state})", {},
                                  f"bx open {identity.slug} URL")
                target = cur[0].target_id
            res = await driver.focus_instance(b, p.pid, target)
            if res.status == OK:
                res = Result(OK, f"focused {identity.slug} pid={p.pid} tab={(target or '-')[:8]}",
                             {"pid": p.pid, "target": target})
            return res
    try:
        return asyncio.run(go())
    except cdp.CdpError as exc:
        raise ens.cdp_fail(exc)


def _tag(res: Result, held: ls.Held) -> Result:
    res.data["lease_how"] = held.how
    if held.how == "renewed":
        res.message += "\n(lease tab renewed: the old tab was gone)"
    return res


def cmd_open(identity: Identity, rest, ns) -> Result:
    if not rest:
        raise fail(USAGE, "open needs a URL", "bx open SEL URL")
    if ns.wait_ms <= 0:
        raise fail(USAGE, "--wait-ms must be positive")

    async def work(b, held: ls.Held) -> Result:
        res = await rd.open_work(b, held.lease.target_id, identity, rest[0], ns.wait_ms)
        if res.status != OK:
            return _tag(res, held)
        ls.update_url(held, res.data["url"])
        return _tag(Result(OK, f"lease={ns.lease} target={held.lease.target_id[:8]} "
                           f"url={rd.short_url(res.data['url'])} title={res.data['title']}",
                           {**res.data, "lease": ns.lease, "target": held.lease.target_id, "how": held.how}), held)
    return ls.run_leased(identity, ns.lease, "renew", work)


def cmd_read(identity: Identity, rest, ns) -> Result:
    if ns.grep is not None and (ns.row is not None or ns.value_after is not None):
        raise fail(USAGE, "--grep cannot be combined with --row or --value-after", "use one extraction")
    if ns.record is not None and (ns.row is None or ns.grep is not None):
        raise fail(USAGE, "--record needs --row and cannot be combined with --grep", "bx read SEL URL --record CSS --row RE")
    if ns.max_bytes < rd.MIN_BYTES:
        raise fail(USAGE, f"--max-bytes must be at least {rd.MIN_BYTES}")
    if ns.wait_ms <= 0:
        raise fail(USAGE, "--wait-ms must be positive")
    o = rd.ReadOpts(rest[0] if rest else None, ns.row, ns.grep, ns.within, ns.value_after, ns.record, ns.account, ns.expect,
                    ns.max_bytes, ns.wait_ms, ns.account_grace_ms)

    async def work(b, held: ls.Held) -> Result:
        res = await rd.read_work(b, held.lease.target_id, identity, o)
        if res.data.get("url"):
            ls.update_url(held, res.data["url"])
        res.data["lease"] = ns.lease
        return _tag(res, held)
    # a continuation read needs its lease; renewal happens only on an explicit navigation
    return ls.run_leased(identity, ns.lease, "renew" if o.url else "existing", work, confirm=ns.confirm)


def cmd_handoff(identity: Identity, rest, ns) -> Result:
    async def work(b, held: ls.Held):
        return await hand.start(b, held, identity, ns.reason, ns.success, ns.account, ns.focus)
    started = ls.run_leased(identity, ns.lease, "existing", work)  # lease lock held only for this phase
    if isinstance(started, hand.Waiting):
        return hand.wait(identity, started, ns.success, ns.account, ns.wait)  # passive, no lock
    return started


def cmd_release(identity: Identity, rest, ns) -> Result:
    msg = ls.release(identity, ns.lease, ns.close)
    driver.forget(identity, ns.lease, ls.raw_run())  # the observe baseline holds page content: never outlive the lease
    return Result(OK, msg, {"lease": ns.lease})


def cmd_ab(identity: Identity, ab_args: list[str], ns) -> Result | int:
    if not ab_args:
        raise fail(USAGE, "ab needs agent-browser args after --", "bx ab SEL -- snapshot")
    bad = driver.check_args(ab_args)
    if bad:
        raise fail(USAGE, f"bx ab: {bad}", "use bx open/read/release for tabs and sessions")
    if ns.max_bytes < 32:
        raise fail(USAGE, "--max-bytes must be at least 32", "bx ab SEL --max-bytes 6000 -- snapshot -i")

    async def work(b, held: ls.Held):
        # Full ownership verification runs on every call (listener PID, socket peer PID, instance, lease target):
        # a cached receipt cannot prove who owns the port NOW. bx never closes a tab it has no exact receipt for:
        # agent-browser's own blank tab (opened when a session first attaches) is left alone.
        base = driver.bind(identity, held.lease, b.ws_url, ab_args)
        if isinstance(base, Result):
            return base
        ls.bump(held)  # an `ab` command may navigate: a handoff that started earlier must see the lease change
        return driver.run_ab(identity, held.lease, base, ab_args, raw=ns.raw, max_bytes=ns.max_bytes,
                             observe=ns.observe or os.environ.get("BX_AB_OBSERVE") == "1", settle_ms=ns.settle_ms,
                             fold_min=ns.fold_min, full_page=ns.full_page)
    return ls.run_leased(identity, ns.lease, "create", work)


def cmd_perf(identity: Identity, cmd: str, argv: list[str]) -> Result:
    """Attach-only: an already-ready verified endpoint is required; nothing is launched, patched or created."""
    try:
        from .perf.context import PerfContext
        mod = importlib.import_module(f"{__package__}.perf.{cmd}")
    except ImportError:
        return Result(DEP_MISSING, f"bx {cmd} is not available", {}, "the perf module failed to load; run bx doctor")
    live = ens.probe(identity)
    if live.state != ens.READY:
        if live.state == ens.ABSENT:
            raise fail(contract.RUNNING_NO_CDP, f"{identity.slug} is not running", f"bx up {identity.slug} first")
        raise live.error(identity)

    async def connect() -> tuple[str, str]:
        async with ens.verified(identity, live) as b:  # the probed instance must be the connected one
            return b.ws_url, b.instance
    try:
        ws_url, instance = asyncio.run(connect())
    except cdp.CdpError as exc:
        raise ens.cdp_fail(exc)
    kwargs = {}
    if "instance_id" in getattr(PerfContext, "__dataclass_fields__", {}):
        kwargs["instance_id"] = instance
    ctx = PerfContext(identity=identity, ws_url=ws_url, port=identity.port,
                      reports_dir=registry.ident_dir(identity.slug, "reports"), **kwargs)
    return mod.run(argv, ctx)


def perf_main(reg: registry.Registry, cmd: str, args: list[str]) -> int:
    """lh and trace own their options: take only --json and --id here, pass everything else through."""
    as_json, sel, rest, i = False, None, [], 0
    while i < len(args):
        if args[i] == "--json":
            as_json = True
        elif args[i] == "--id" and i + 1 < len(args):
            sel, i = args[i + 1], i + 1
        else:
            rest.append(args[i])
        i += 1
    if sel is None and rest and not rest[0].startswith("-") and any(x.matches(rest[0]) for x in reg.identities):
        sel, rest = rest[0], rest[1:]
    try:
        identity = registry.resolve(reg, sel)
        registry.require_valid(reg, identity)
        ens.test_mode(identity)
        return emit(cmd_perf(identity, cmd, rest), as_json)
    except BxError as exc:
        return emit(exc.result, as_json)


DISPATCH = {"up": cmd_up, "down": cmd_down, "focus": cmd_focus, "open": cmd_open, "read": cmd_read,
            "handoff": cmd_handoff, "release": cmd_release}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help") or argv[0] not in COMMANDS:
        print("usage: bx COMMAND [SEL] [options]\n" + "\n".join(f"  {k:8} {v}" for k, v in COMMANDS.items()))
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    cmd, args = argv[0], argv[1:]
    as_json = "--json" in args
    ab_args: list[str] = []
    if cmd == "ab" and "--" in args:
        i = args.index("--")
        args, ab_args = args[:i], args[i + 1:]
    try:
        if cmd in ("add", "rm"):
            from . import onboard
            ns = cmd_parser(cmd).parse_intermixed_args(args)
            if len(ns.pos) != 1:
                raise fail(USAGE, f"usage: bx {cmd} SLUG [options]")
            ns.slug = ns.pos[0]
            return emit((onboard.add if cmd == "add" else onboard.rm)(ns), ns.json)
        reg = registry.load()
        if cmd in ("lh", "trace"):
            return perf_main(reg, cmd, args)
        ns = cmd_parser(cmd).parse_intermixed_args(args)
        ns.cmd = cmd
        if cmd in ("ids", "status", "doctor"):
            res, text = {"ids": cmd_ids, "status": cmd_status, "doctor": cmd_doctor}[cmd](reg, ns)
            return emit(res, ns.json, text)
        identity, rest = pick(reg, ns, ns.pos)
        registry.require_valid(reg, identity)
        ens.test_mode(identity)  # before any state access, release included
        if cmd == "ab":
            out = cmd_ab(identity, ab_args, ns)
            return out if isinstance(out, int) else emit(out, ns.json)
        return emit(DISPATCH[cmd](identity, rest, ns), ns.json)
    except BxError as exc:
        return emit(exc.result, as_json)
    except cdp.CdpError as exc:
        return emit(Result(ERROR, str(exc)), as_json)
    except contract.NoSession as exc:
        return emit(Result(USAGE, str(exc), {}, "set BX_RUN=<a name unique to this session>"), as_json)
    except Exception as exc:  # never a stack trace by default
        if os.environ.get("BX_DEBUG") == "1":
            raise
        return emit(Result(ERROR, f"{type(exc).__name__}: {exc}", {}, "BX_DEBUG=1 shows the trace"), as_json)
