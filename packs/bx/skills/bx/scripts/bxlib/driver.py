"""agent-browser driver (`bx ab`) and focus (`bx focus`).

`ab` boundary: bx owns the connection, the session and the tab. The arguments the agent passes may not change the
session or the connection, manage tabs, or disable the pin (see check_args: an allowlist). The verified browser websocket URL is
passed (not a port), the session name is a hash of (slug, run, lease, browser instance), bind + action run under the
lease lock, and the backend's active target is checked against the lease target before every action.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass

from . import cdp, compact, contract, fold
from .contract import DEP_MISSING, ERROR, LEASE_GONE, OK, USAGE, Identity, Lease, Result
from .registry import ident_dir

AB_VERSION = "0.45.0"


def _version(cmd: list[str]) -> str:
    try:
        out = subprocess.run([*cmd, "--version"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\d+\.\d+\.\d+", out.stdout + out.stderr)
    return m.group(0) if m else ""


def find_agent_browser() -> list[str] | None:
    """The pinned agent-browser command; the version check runs once and is cached in the state dir."""
    cache = contract.state_dir() / "agent-browser.json"
    try:
        hit = json.loads(cache.read_text())
        first = (hit.get("cmd") or [""])[0]
        if hit.get("version") == AB_VERSION and (first == "bunx" or (os.path.isabs(first) and os.access(first, os.X_OK))):
            return hit["cmd"]
    except (OSError, ValueError):
        pass
    candidates = []
    if shutil.which("agent-browser"):
        candidates.append([shutil.which("agent-browser")])
    if shutil.which("bunx"):
        candidates.append(["bunx", f"agent-browser@{AB_VERSION}"])
    for cmd in candidates:
        if _version(cmd) == AB_VERSION:
            contract.state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
            cache.write_text(json.dumps({"cmd": cmd, "version": AB_VERSION}))
            return cmd
    return None


# Allowlist grammar for agent-browser 0.45.0 (its --help): tab-local actions only. The command is the FIRST token;
# no global option may precede it (bx owns the session, the connection and the tab). Unknown command or option fails
# closed (USAGE). Option values are never parsed as commands.
TAB_LOCAL = {"open", "goto", "navigate", "back", "forward", "reload", "click", "dblclick", "hover", "focus", "check",
             "uncheck", "drag", "scroll", "scrollintoview", "tap", "type", "fill", "press", "keyboard", "select",
             "upload", "screenshot", "snapshot", "eval", "wait", "find", "get", "is", "read", "highlight", "console",
             "errors", "dialog", "frame", "mouse"}
SUBCOMMANDS = {"diff": {"snapshot", "screenshot"}, "network": {"requests"}}  # cookies: context-wide, not tab-local
OPTIONS_OK = {"--json", "--by", "--exact", "--full", "--baseline", "--selector", "--depth", "--timeout", "--text",
              "--clear", "--filter", "--interactive", "--compact", "--annotate", "-i", "-c", "-d", "-s", "--bail",
              "--omit-command"}
BATCH_ONLY = {"--bail", "--omit-command", "--json"}
NEGATIVE_NUMBER = re.compile(r"^-\d+(\.\d+)?$")


def _split(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def check_args(args: list[str], depth: int = 0) -> str | None:
    """Reason to reject agent-browser args, or None. Allowlist: see TAB_LOCAL. Nested batch input is checked alike."""
    if not args:
        return "no command"
    cmd, rest = args[0], args[1:]
    if cmd.startswith("-"):
        return f"{cmd} before the command is reserved for bx (it controls the session or the connection)"
    if cmd == "batch":
        if depth:
            return "nested batch is not allowed"
        items = [t for t in rest if not t.startswith("-")]
        flags = [t for t in rest if t.startswith("-")]
        if any(f not in BATCH_ONLY for f in flags):
            return f"batch option {next(f for f in flags if f not in BATCH_ONLY)} is not allowed"
        if not items:
            return "batch needs its commands as arguments (stdin is closed)"
        for item in items:
            bad = check_args(_split(item), depth + 1)
            if bad:
                return f"in batch: {bad}"
        return None
    if cmd in SUBCOMMANDS:
        if not rest or rest[0] not in SUBCOMMANDS[cmd]:
            return f"`{' '.join([cmd, *rest[:1]])}` is not tab-local (allowed: {cmd} {sorted(SUBCOMMANDS[cmd])})"
    elif cmd == "storage":
        if not rest or rest[0] not in ("local", "session") or (len(rest) > 1 and rest[1] != "get"):
            return "storage is allowed read-only: storage local|session [get KEY]"
    elif cmd not in TAB_LOCAL:
        return f"`{cmd}` is not an allowed tab-local command (see SKILL.md)"
    for t in rest:
        if t.startswith("-") and t not in OPTIONS_OK and not NEGATIVE_NUMBER.match(t) and t.split("=", 1)[0] not in OPTIONS_OK:
            return f"option {t} is not allowed"
    return None


def session_name(identity: Identity, lease: Lease) -> str:
    h = hashlib.sha256(json.dumps([lease.slug, lease.run, lease.name, lease.instance_id]).encode()).hexdigest()[:20]
    return f"bx-{identity.slug}-{h}"


def _find_active(node, out: list[dict]) -> None:
    if isinstance(node, dict):
        if any(node.get(k) is True for k in ("active", "current", "selected")):
            out.append(node)
        for v in node.values():
            _find_active(v, out)
    elif isinstance(node, list):
        for v in node:
            _find_active(v, out)


def active_target(base: list[str]) -> tuple[str | None, str]:
    """(active CDP target id, raw output) from `tab list --json`; None when it cannot be determined."""
    r = subprocess.run([*base, "tab", "list", "--json"], capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    raw = (r.stdout + r.stderr).strip()
    try:
        found: list[dict] = []
        _find_active(json.loads(r.stdout), found)
    except ValueError:
        return None, raw
    for t in found:
        for k in ("targetId", "target_id", "cdpTargetId", "id"):
            if isinstance(t.get(k), str) and len(t[k]) >= 16:
                return t[k], raw
    return None, raw


def bind(identity: Identity, lease: Lease, ws_url: str, args: list[str]) -> list[str] | Result:
    """Validate the args, bind the agent-browser session to the lease tab and confirm it. Returns the base command.

    Caller holds the lease lock. agent-browser opens a blank tab of its own when a session first attaches; the caller
    closes tabs that appeared during this call (see cli.cmd_ab).
    """
    bad = check_args(args)
    if bad:
        return Result(USAGE, f"bx ab: {bad}", {}, "use bx open/read/release for tabs and sessions")
    cmd = find_agent_browser()
    if cmd is None:
        return Result(DEP_MISSING, f"agent-browser {AB_VERSION} not found", {},
                      f"install it (bun add -g agent-browser@{AB_VERSION}) or put bunx on PATH")
    base = [*cmd, "--session", session_name(identity, lease), "--cdp", ws_url, "--pin-tab"]
    # `tab <id>` clears agent-browser's ref map, so it runs only when the session's active tab is not already the
    # lease tab (a new session, or after the tab changed); otherwise refs from the last snapshot stay valid.
    active, raw = active_target(base)
    if active != lease.target_id:
        r = subprocess.run([*base, "tab", lease.target_id], capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return Result(ERROR, f"could not bind session to lease tab: {(r.stdout + r.stderr).strip()[:300]}")
        active, raw = active_target(base)
    if active != lease.target_id:
        return Result(ERROR, f"agent-browser active tab is not the lease tab ({(active or 'unknown')[:8]})",
                      {"raw": raw[:300]}, "nothing was run")
    return base


def run(base: list[str], args: list[str]) -> int:
    sys.stdout.flush()
    return subprocess.run([*base, *args], stdin=subprocess.DEVNULL).returncode


def _ab(base: list[str], args: list[str]) -> tuple[int, str, str]:
    r = subprocess.run([*base, *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=600)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def _json(base: list[str], args: list[str]) -> tuple[int, dict | list | None, str, str]:
    """Run with an internal --json (never visible to the agent: check_args already passed on the agent's args)."""
    rc, out, err = _ab(base, ["--json", *args])
    try:
        return rc, json.loads(out), out, err
    except ValueError:
        return rc, None, out, err


def _state_key(identity: Identity, lease: Lease, session: str) -> dict:
    return {"slug": identity.slug, "run": lease.run, "lease": lease.name, "session": session,
            "instance": lease.instance_id, "target": lease.target_id}


def state_path(identity: Identity, session: str):
    return ident_dir(identity.slug, "ab") / f"{session}.json"


def _owned(slug: str, run: str, lease_name: str):
    """Baselines of exactly this owner (slug, run, lease). Files of other runs, and files whose owner cannot be read,
    are never touched."""
    for p in ident_dir(slug, "ab").glob("*.json"):
        k = (compact.load_state(p) or {}).get("key")
        if isinstance(k, dict) and (k.get("slug"), k.get("run"), k.get("lease")) == (slug, run, lease_name):
            yield p


def forget(identity: Identity, lease_name: str, run: str) -> None:
    """Delete this owner's baselines (release). Runs under the owner's lease lock, like every baseline write."""
    from . import lease as ls
    with ls.lease_lock(identity.slug, lease_name):
        for p in _owned(identity.slug, run, lease_name):
            p.unlink(missing_ok=True)


def _save(identity: Identity, key: dict, path, state: dict) -> None:
    """Caller holds the owner's lease lock. Older instances/tabs of the same owner are dropped; nobody else's."""
    for p in _owned(identity.slug, key["run"], key["lease"]):
        if p != path:
            p.unlink(missing_ok=True)
    compact.store(path, state)


DOC_JS = "[location.href, String(performance.timeOrigin), document.readyState]"
QUIET_JS = ("new Promise(r=>{let t;const d=setTimeout(()=>{o.disconnect();r(0)},1000);"
            "const done=()=>{o.disconnect();clearTimeout(d);r(1)};"
            "const o=new MutationObserver(()=>{clearTimeout(t);t=setTimeout(done,150)});"
            "o.observe(document,{subtree:true,childList:true,attributes:true,characterData:true});t=setTimeout(done,150)})")


def _eval(base: list[str], js: str):
    rc, data, _, _ = _json(base, ["eval", js])
    if rc != 0 or not isinstance(data, dict) or not data.get("success"):
        return None
    return compact.payload(["eval"], data.get("data"))


def _doc(base: list[str]) -> list | None:
    """[href, document token, readyState] of the lease tab, or None while the document is unloading or unreachable."""
    v = _eval(base, DOC_JS)
    return v if isinstance(v, list) and len(v) == 3 else None


def settle(base: list[str], before: list | None, nav_window: float = 0.3, load_limit: float = 10.0) -> bool:
    """Wait until the page the action produced is ready to snapshot; False when it was still changing.

    before = _doc() taken before the action. Poll up to nav_window s for a navigation start (href or document token
    changed, the document unreachable, or readyState not complete); if one started, wait up to load_limit s for a
    complete document whose identity differs from `before`; then wait for a DOM-quiet window (150 ms without
    mutations, at most 1 s) so same-document (SPA) updates are in.
    """
    t0, navigated, loaded = time.monotonic(), False, True
    while True:
        cur = _doc(base)
        if cur is None or (before and (cur[0] != before[0] or cur[1] != before[1])) or cur[2] != "complete":
            navigated = True
            break
        if time.monotonic() - t0 >= nav_window:
            break
        time.sleep(0.05)
    if navigated:
        loaded, t1 = False, time.monotonic()
        while time.monotonic() - t1 < load_limit:
            cur = _doc(base)
            if cur is not None and cur[2] == "complete" and (not before or cur[:2] != before[:2]):
                loaded = True
                break
            time.sleep(0.1)
    return _eval(base, QUIET_JS) == 1 and loaded


@dataclass
class FoldOpts:
    """Landmark folding for explicit and observed `snapshot -i` (fold.py). prefix: how the agent addresses bx."""
    min: int = fold.FOLD_MIN
    prefix: str = "bx ab"


def _regions(base: list[str]):
    v = _eval(base, fold.REGIONS_JS)
    return fold.parse(v) if v is not None else None


def _view_batch(base: list[str], steps: list[str]):
    """Run steps between url/title reads in ONE agent-browser call. Returns (url, title, step results), "moved" when
    the url or title changed during the call, or None when any step failed."""
    rc, data, _, _ = _json(base, ["batch", "get url", "get title", *steps, "get url", "get title"])
    if not isinstance(data, list) or len(data) != len(steps) + 4 or not all(x.get("success") for x in data):
        return None
    u0, t0, u1, t1 = _text(data[0], "url"), _text(data[1], "title"), _text(data[-2], "url"), _text(data[-1], "title")
    if (u0, t0) != (u1, t1):
        return "moved"
    return u0, t0, data[2:-2]


def _snap(step: dict) -> str | None:
    s = (step.get("result") or {}).get("snapshot")
    return s if isinstance(s, str) else None


def _sample(base: list[str], snap_args: list[str], fold_opts: FoldOpts | None = None, budget: int = 12000) -> dict | None:
    """One coherent view {url, title, snapshot (raw, the last one agent-browser took), lines (printed), proj}.

    The unscoped snapshot is taken first and alone: a small page costs exactly one. Only a large page with a plain `-i`
    snapshot goes on to scope its landmarks (fold.py) and ends with another unscoped snapshot, so the engine's ref map
    and `diff snapshot` baseline are those of the whole page; the folded view is built from the engine's refs and
    printed only when every ref in it exists in that last snapshot."""
    full_cmd = shlex.join(["snapshot", *snap_args])
    foldable = fold_opts is not None and _canon(snap_args) == "-i"
    for _ in range(2):
        a = _view_batch(base, [full_cmd])
        if a is None:
            return None
        if a == "moved":
            continue
        url, title, (step,) = a
        snap = _snap(step)
        if snap is None:
            return None
        res = {"url": url, "title": title, "snapshot": snap, "lines": _lines(snap), "proj": _canon(snap_args),
               "keep": []}
        if not foldable or len(res["lines"]) <= fold_opts.min:
            return res
        regs = fold.plan(_regions(base))
        if not regs:
            return res
        b = _view_batch(base, [*[shlex.join(["snapshot", "-i", "-s", r.sel]) for r in regs], full_cmd])
        if b is None or b == "moved":  # the engine's state is now a scope: take the whole page again, unfolded
            again = _view_batch(base, [full_cmd])
            if not isinstance(again, tuple) or _snap(again[2][0]) is None:
                return None  # `res` predates the failed sequence: never print or store its refs as current
            url, title, (step,) = again
            return {"url": url, "title": title, "snapshot": _snap(step), "lines": _lines(_snap(step)),
                    "proj": _canon(snap_args), "keep": []}
        url2, title2, results = b
        final = _snap(results[-1])
        if (url2, title2) != (url, title) or final is None:
            continue
        full_lines = _lines(final)
        scoped = {r.sel: _lines(_snap(s) or "") for r, s in zip(regs, results[:-1])}
        view = fold.build(regs, scoped, full_lines, fold_opts.prefix, budget, fold_opts.min)
        res.update(snapshot=final, lines=full_lines, url=url2, title=title2)
        if view is not None:
            res.update(lines=view.lines, proj=view.proj, keep=view.keep)
        return res
    return None


def _text(step: dict, key: str) -> str:
    res = step.get("result")
    v = res.get(key) if isinstance(res, dict) else None
    return v if isinstance(v, str) else json.dumps(v)


def _lines(snapshot: str) -> list[str]:
    if not snapshot.strip():
        return []
    return (compact.render_snapshot(snapshot) or snapshot.rstrip("\n")).split("\n")


def _canon(args: list[str]) -> str:
    return " ".join({"--interactive": "-i", "--compact": "-c", "--depth": "-d", "--selector": "-s"}.get(a, a) for a in args)


def _batch_items(args: list[str]) -> list[list[str]]:
    return [_split(t) for t in args[1:] if not t.startswith("-")]


NAVIGATING = {"open", "goto", "navigate", "back", "forward", "reload"}
STALE_REF = re.compile(r"Unknown ref|no longer loaded|is stale", re.I)
STALE_HINT = ("hint: refs belong to one document; navigating, reloading or `open` invalidates them. "
              "Run `snapshot -i` and use the new refs")


def run_ab(identity: Identity, lease: Lease, base: list[str], args: list[str], raw: bool = False, observe: bool = False,
           max_bytes: int | None = 12000, settle_ms: int = 300, fold_min: int = fold.FOLD_MIN,
           full_page: bool = False) -> int:
    """Run args on the bound session. Caller holds the lease lock and has passed check_args(args).

    Compact output (default): snapshot lines, `OK` for actions, TOON for JSON-shaped results, batch summaries, one
    byte budget for the whole reply. `raw`, or an agent-supplied --json, prints agent-browser's output unchanged
    (and drops the observe baseline when it ran a snapshot: the agent saw something the baseline does not know).
    Principle: when unsure, print the raw text; savings come second. observe: after a page-changing command (a
    batch that ran any step), settle, then print the change against the last snapshot (compact.observe has the
    state table).
    """
    session = base[base.index("--session") + 1] if "--session" in base else session_name(identity, lease)
    key = _state_key(identity, lease, session)
    path = state_path(identity, session)
    cmd = args[0]
    prefix = f"bx ab {identity.slug}" + (f" --lease {lease.name}" if lease.name != "main" else "")
    fold_opts = None if full_page else FoldOpts(fold_min, prefix)
    items = _batch_items(args) if cmd == "batch" else []
    snapshots = cmd == "snapshot" or any(i[:1] == ["snapshot"] for i in items)
    if raw or "--json" in args:
        rc = run(base, args)
        if snapshots:
            path.unlink(missing_ok=True)
        return rc
    sys.stdout.flush()
    reply, rc, err = compact.Reply(), 0, ""
    before = _doc(base) if observe and cmd in compact.PAGE_CHANGING else None
    ran = False  # something may have changed on the page
    what = "the action ran"
    if cmd == "snapshot":
        sample = _sample(base, args[1:], fold_opts, max_bytes or 10 ** 9)
        if sample is None:  # no coherent sample: print what agent-browser says, keep no baseline
            path.unlink(missing_ok=True)
            rc, out, err = _ab(base, args)
            reply.body.append(out.rstrip("\n"))
        else:
            keep = sample.get("keep") or []
            reply.body.append("\n".join(sample["lines"][:len(sample["lines"]) - len(keep)]))
            reply.keep += keep  # bx-generated recovery lines: the reply never clips them
            _save(identity, key, path, {"key": key, "proj": sample["proj"], "url": sample["url"],
                                        "title": sample["title"], "lines": sample["lines"]})
    elif cmd == "batch" or compact.is_json_shaped(args):
        rc, data, out, err = _json(base, args)
        if data is None:
            sys.stdout.write(out)
            sys.stderr.write(err)
            return rc
        if cmd == "batch":
            steps = data if isinstance(data, list) else []
            reply = compact.render_batch(items, steps)
            ran = reply.done > 0  # parked (pending) and failed steps changed nothing we know of
            what = f"{reply.done} step(s) ran"
            rc = rc or (1 if reply.pending or reply.failed or len(steps) < len(items) else 0)
            if snapshots:
                path.unlink(missing_ok=True)  # a mid-batch snapshot has no coherent url/title: no baseline
        elif data.get("success"):
            if data.get("warning"):
                reply.status.append(f"⚠ {data['warning']}")
            value = compact.payload(args, data.get("data"))
            reply.body.append(compact.value_text(args, value))
        else:
            print(f"✗ {data.get('error')}", file=sys.stderr)
            if STALE_REF.search(str(data.get("error"))):
                print(STALE_HINT, file=sys.stderr)
            return rc or 1
    else:
        rc, out, err = _ab(base, args)
        text = out.rstrip("\n")
        lines = text.split("\n")
        if lines[-1:] == [compact.DONE] and all(x.startswith("⚠") for x in lines[:-1]):
            reply.status += lines[:-1] + ["OK"]  # engine warnings stay visible
            done_ack = True
        else:
            done_ack = False
            if text:
                reply.body.append(text)
        ran = rc == 0 and (done_ack or text.startswith("✓"))
        if observe and cmd in compact.PAGE_CHANGING and rc == 0 and not ran:
            reply.status.append("not observed: the command did not report a completed action")
    if observe and cmd in compact.PAGE_CHANGING and ran:
        quiet = settle(base, before, nav_window=settle_ms / 1000)
        cur = _sample(base, ["-i"], fold_opts, max_bytes or 10 ** 9)
        if cur is None:
            path.unlink(missing_ok=True)
            reply.status.append(f"view unavailable: {what} (do not repeat {'it' if what == 'the action ran' else 'them'}); run `snapshot -i` to see the page")
        else:
            status, body, new = compact.observe(compact.load_state(path), key, cur["proj"],
                                                {"url": cur["url"], "title": cur["title"], "lines": cur["lines"]}, quiet)
            _save(identity, key, path, new)
            reply.status += status
            keep = list(cur.get("keep") or [])
            for line in body:  # a full folded view carries bx's own directory lines: those stay protected
                if line in keep:
                    keep.remove(line)
                    reply.keep.append(line)
                else:
                    reply.body.append(line)
    observed = observe and cmd in compact.PAGE_CHANGING and ran
    if rc == 0 and not observed and (cmd in NAVIGATING or any(i[:1] and i[0] in NAVIGATING for i in items)):
        reply.status.append("refs reset: run `snapshot -i` before using refs")  # a new document has new refs
    if rc != 0 and STALE_REF.search("\n".join([*reply.status, *reply.body, err])):
        reply.status.append(STALE_HINT)
    text = reply.render(max_bytes)
    if text:
        print(text)
    sys.stderr.write(err)
    return rc


FOCUS_JS = """ObjC.import('AppKit');
const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(%d);
if (!app) { 'gone'; } else { app.activateWithOptions(3) ? 'ok' : 'refused'; }"""


async def focus_instance(b: cdp.Browser, pid: int | None, target_id: str | None) -> Result:
    """Activate the browser by PID (NSRunningApplication) and the lease tab; OK only when both succeeded."""
    if pid:
        r = subprocess.run(["osascript", "-l", "JavaScript", "-e", FOCUS_JS % pid], capture_output=True, text=True)
        out = (r.stdout + r.stderr).strip()
        if r.returncode != 0 or out.splitlines()[-1:] != ["ok"]:
            return Result(ERROR, f"could not activate pid {pid}: {out[:120] or 'no answer'}")
    if target_id:
        try:
            await b.call("Target.activateTarget", {"targetId": target_id})
        except cdp.CdpError as exc:
            if "No target" in str(exc):
                return Result(LEASE_GONE, f"lease tab {target_id[:8]} is gone", {}, "bx open SEL URL")
            return Result(ERROR, f"could not activate the tab: {exc}")
    return Result(OK, "focused")
