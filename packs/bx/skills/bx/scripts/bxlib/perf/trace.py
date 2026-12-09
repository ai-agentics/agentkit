"""DevTools performance trace runner (official chrome-devtools CLI)."""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from ..contract import AUTH_REQUIRED, DEP_MISSING, ERROR, NOT_READY, OK, USAGE, Result, run_key
from .context import PerfContext
from .lh import (
    argv_exact,
    cdp_call,
    chrome_main_pids,
    ensure_perf_node,
    ident_tmp_dir,
    kill_proc_group,
    make_unique_report_paths,
    perf_node_cache_dir,
    proc_ppid,
    reap_stale_profiles,
    signal_exit_guard,
    verify_ctx_endpoint,
)

DEFAULT_TRACE_TIMEOUT_SEC = 30.0


def _devtools_bin() -> Path:
    return perf_node_cache_dir() / "node_modules" / ".bin" / "chrome-devtools"


def _agent_browser_bin() -> Path | None:
    p = perf_node_cache_dir() / "node_modules" / ".bin" / "agent-browser"
    if p.is_file() and os.access(p, os.X_OK):
        return p
    return None


def _build_plugin_env(ctx: PerfContext, plugin_dir: Path) -> dict[str, str]:
    plugin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        plugin_dir.chmod(0o700)
    cfg = {
        "wsEndpoint": ctx.ws_url,
        "usageStatistics": False,
        "performanceCrux": False,
        "filesystemRoot": [str(ctx.reports_dir.resolve())],
    }
    cfg_path = plugin_dir / "cd4a.config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    with contextlib.suppress(OSError):
        cfg_path.chmod(0o600)
    env = dict(os.environ)
    env["PLUGIN_DATA"] = str(plugin_dir)
    env["CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS"] = "1"
    env["CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS"] = "1"
    return env


def _run_devtools_proc(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_sec: float = 90.0,
    tracked_pids: set[int] | None = None,
) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if tracked_pids is not None:
        tracked_pids.add(proc.pid)
    try:
        out, err = proc.communicate(timeout=timeout_sec)
        return proc.returncode, out or "", err or ""
    except subprocess.TimeoutExpired:
        kill_proc_group(proc)
        return -1, "", f"Timed out after {timeout_sec}s"
    except BaseException:
        kill_proc_group(proc)
        raise


def _run_devtools(
    args: list[str],
    session_id: str,
    check_status_first: bool = True,
    env: dict[str, str] | None = None,
    timeout_sec: float = 90.0,
    tracked_pids: set[int] | None = None,
) -> tuple[int, str, str]:
    cache_dir = perf_node_cache_dir()
    cli = _devtools_bin()
    use_env = env or dict(os.environ)
    if check_status_first:
        st_rc, st_out, st_err = _run_devtools_proc(
            [str(cli), "status", "--sessionId", session_id],
            cwd=cache_dir,
            env=use_env,
            timeout_sec=15.0,
            tracked_pids=tracked_pids,
        )
        if st_rc != 0 or "daemon is running" not in st_out:
            return 1, "", st_err.strip() or f"Session {session_id} daemon is not running (refusing to auto-start)"
        if tracked_pids is not None:
            m_pid = re.search(r"\bpid=(\d+)\b", st_out)
            if m_pid:
                tracked_pids.add(int(m_pid.group(1)))
    return _run_devtools_proc(
        [str(cli), *args, "--sessionId", session_id],
        cwd=cache_dir,
        env=use_env,
        timeout_sec=timeout_sec,
        tracked_pids=tracked_pids,
    )


def _is_descended_from(pid: int, ancestor_pids: set[int]) -> bool:
    if not ancestor_pids:
        return False
    visited: set[int] = set()
    cur: int | None = pid
    for _ in range(32):
        if cur is None or cur <= 1 or cur in visited:
            return False
        if cur in ancestor_pids:
            return True
        visited.add(cur)
        cur = proc_ppid(cur)
    return False


def _has_devtools_or_puppeteer_profile(pid: int) -> bool:
    argv = argv_exact(pid)
    if not argv:
        return False
    for arg in argv:
        if arg.startswith("--user-data-dir="):
            udd = arg[len("--user-data-dir="):]
            if any(k in udd for k in ("chrome-devtools-mcp", "puppeteer_dev_chrome_profile", "puppeteer")):
                return True
    return False


def _attributed_new_chrome_pids(before_pids: set[int], daemon_pids: set[int]) -> set[int]:
    attributed: set[int] = set()
    for pid in chrome_main_pids() - before_pids:
        if _is_descended_from(pid, daemon_pids) or _has_devtools_or_puppeteer_profile(pid):
            attributed.add(pid)
    return attributed


_AB_ALLOWED_CMDS = frozenset({
    "click", "dblclick", "fill", "type", "press", "hover", "focus",
    "select", "check", "uncheck", "scroll", "drag", "wait",
})
_AB_ALLOWED_BOOL_FLAGS = frozenset({"--clear", "--human"})
_AB_ALLOWED_VALUE_FLAGS = frozenset({
    "--button", "--modifiers", "--delay", "--by", "--selector", "-s",
    "--url", "--load", "--text", "--timeout", "--state",
})
_AB_VALID_WAIT_STATES = frozenset({"visible", "hidden", "attached", "detached"})


def _check_ab_args(user_argv: list[str]) -> str | None:
    """Fail-closed allowlist of page-interaction commands; option values are never parsed as commands."""
    if not user_argv:
        return "Empty --ab command"
    cmd = user_argv[0]
    if cmd.startswith("-"):
        return f"Flag {cmd} is not allowed before command in --ab"
    if cmd not in _AB_ALLOWED_CMDS:
        return f"Command `{cmd}` is not allowed in --ab (allowed: {', '.join(sorted(_AB_ALLOWED_CMDS))})"
    i = 1
    while i < len(user_argv):
        tok = user_argv[i]
        if tok == "--":
            break
        if tok.startswith("-"):
            flag, has_eq, val = tok.partition("=")
            if flag in _AB_ALLOWED_BOOL_FLAGS:
                if has_eq and val.lower() not in ("true", "false"):
                    return f"Invalid boolean value for {flag} in --ab"
                i += 1
            elif flag in _AB_ALLOWED_VALUE_FLAGS:
                if not has_eq:
                    if i + 1 >= len(user_argv):
                        return f"Flag {flag} requires a value in --ab"
                    val = user_argv[i + 1]
                    i += 2
                else:
                    i += 1
                if flag == "--state" and (cmd != "wait" or val not in _AB_VALID_WAIT_STATES):
                    return "Flag --state in --ab is only allowed on wait with visible|hidden|attached|detached"
            else:
                return f"Flag {flag} is not allowed in --ab"
        else:
            i += 1
    return None


def _parse_trace_args(argv: list[str]) -> tuple[dict[str, Any] | None, Result | None]:
    url: str | None = None
    reload_flag = True
    ab_args: str | None = None
    timeout_sec: float | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--reload":
            reload_flag = True
            i += 1
        elif arg == "--no-reload":
            reload_flag = False
            i += 1
        elif arg.startswith("--reload="):
            val = arg.split("=", 1)[1].lower()
            reload_flag = val not in ("false", "0", "no")
            i += 1
        elif arg == "--ab" and i + 1 < len(argv):
            ab_args = argv[i + 1]
            i += 2
        elif arg.startswith("--ab="):
            ab_args = arg.split("=", 1)[1]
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
        elif arg.startswith("-"):
            return None, Result(USAGE, f"Unknown flag for bx trace: {arg}")
        else:
            if url is not None:
                return None, Result(USAGE, f"Unexpected argument: {arg}")
            url = arg
            i += 1

    if not url:
        return None, Result(USAGE, "Missing URL for bx trace")
    if timeout_sec is not None and timeout_sec <= 0:
        return None, Result(USAGE, f"--timeout must be > 0 (got {timeout_sec})")
    if ab_args is not None:
        try:
            ab_tokens = shlex.split(ab_args)
        except ValueError as exc:
            return None, Result(USAGE, f"bx trace --ab: invalid quoting ({exc})")
        bad_ab = _check_ab_args(ab_tokens)
        if bad_ab:
            return None, Result(USAGE, f"bx trace --ab: {bad_ab}")
    return {"url": url, "reload": reload_flag, "ab": ab_args, "timeout_sec": timeout_sec}, None


def _extract_long_tasks(trace_path: Path, target_id: str | None = None, traced_url: str | None = None) -> list[dict[str, Any]]:
    if not trace_path.is_file():
        return []
    try:
        if trace_path.name.endswith(".gz"):
            with gzip.open(trace_path, "rt", encoding="utf-8") as f:
                raw = json.load(f)
        else:
            raw = json.loads(trace_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    events = raw.get("traceEvents") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(events, list):
        return []

    # 1. Identify CrRendererMain threads and the main traced frame's (pid, tid, nav_start_ts)
    cr_main_threads: set[tuple[int, int]] = set()
    target_threads: set[tuple[int, int]] = set()
    nav_start_ts = 0

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ph = ev.get("ph")
        name = ev.get("name")
        pid = ev.get("pid")
        tid = ev.get("tid")
        args = ev.get("args") or {}
        if ph == "M" and name == "thread_name" and args.get("name") == "CrRendererMain" and isinstance(pid, int) and isinstance(tid, int):
            cr_main_threads.add((pid, tid))
        data = args.get("data") or {}
        if name == "TracingStartedInBrowser" and isinstance(data.get("frames"), list):
            for fr in data["frames"]:
                if not isinstance(fr, dict):
                    continue
                fr_url = fr.get("url") or ""
                fr_pid = fr.get("processId")
                if not isinstance(fr_pid, int) or fr_url.startswith("chrome-extension://"):
                    continue
                if target_id and fr.get("frame") == target_id:
                    for p, t in cr_main_threads:
                        if p == fr_pid:
                            target_threads.add((p, t))
                elif not target_id and fr_url and fr_url != "about:blank":
                    if not traced_url or fr_url.rstrip("/") == traced_url.rstrip("/"):
                        for p, t in cr_main_threads:
                            if p == fr_pid:
                                target_threads.add((p, t))
        elif name in ("CommitLoad", "FrameCommittedInBrowser"):
            fr_url = data.get("url") or ""
            fr_pid = data.get("processId") or pid
            fr_id = data.get("frame") or data.get("page")
            if fr_url and fr_url != "about:blank" and not fr_url.startswith("chrome-extension://"):
                if (target_id and fr_id == target_id) or (
                    not target_id and (not traced_url or fr_url.rstrip("/") == traced_url.rstrip("/") or urllib.parse.urlparse(fr_url).hostname == urllib.parse.urlparse(traced_url).hostname)
                ):
                    ts = ev.get("ts") or 0
                    if ts > nav_start_ts:
                        nav_start_ts = int(ts)
                    if isinstance(fr_pid, int):
                        for p, t in cr_main_threads:
                            if p == fr_pid:
                                target_threads.add((p, t))

    # Also match by EvaluateScript / FunctionCall URL on CrRendererMain
    if not target_threads and traced_url:
        host = urllib.parse.urlparse(traced_url).hostname or ""
        for ev in events:
            if not isinstance(ev, dict):
                continue
            pid, tid = ev.get("pid"), ev.get("tid")
            if (pid, tid) in cr_main_threads and ev.get("name") in ("EvaluateScript", "FunctionCall", "ResourceSendRequest"):
                u = ((ev.get("args") or {}).get("data") or {}).get("url") or ""
                if host and host in u:
                    target_threads.add((pid, tid))

    if not target_threads:
        target_threads = cr_main_threads
    target_pids: set[int] = {p for p, _t in target_threads}

    # Collect RunTask events >= 50ms, child FunctionCall/EvaluateScript events, and V8 CPU profile samples
    raw_run_tasks: list[tuple[int, int, int, int, dict[str, Any]]] = []
    script_events: list[tuple[int, int, int, int, str, str]] = []
    profile_nodes: dict[tuple[int, str], dict[int, tuple[str, str]]] = {}
    profile_cur_ts: dict[tuple[int, str], int] = {}
    profile_samples: list[tuple[int, int, int, str, str]] = []
    skip_fn_names = {"", "(root)", "(program)", "(idle)", "(garbage collector)"}

    for ev in events:
        if not isinstance(ev, dict):
            continue
        pid, tid = ev.get("pid"), ev.get("tid")
        if not isinstance(pid, int) or pid not in target_pids:
            continue
        name = ev.get("name")
        ph = ev.get("ph")
        args = ev.get("args") or {}
        data = args.get("data") or {}
        prof_id = str(ev.get("id") or "default")
        pkey = (pid, prof_id)

        if ph == "P" and name == "Profile":
            st = data.get("startTime") or ev.get("ts")
            if isinstance(st, (int, float)):
                profile_cur_ts[pkey] = int(st)
            continue

        if ph == "P" and name == "ProfileChunk":
            if pkey not in profile_cur_ts and isinstance(ev.get("ts"), (int, float)):
                profile_cur_ts[pkey] = int(ev["ts"])
            cpu_prof = data.get("cpuProfile") or {}
            nodes = cpu_prof.get("nodes") or []
            if isinstance(nodes, list) and nodes:
                nmap = profile_nodes.setdefault(pkey, {})
                for nd in nodes:
                    if not isinstance(nd, dict):
                        continue
                    nid = nd.get("id")
                    cf = nd.get("callFrame") or {}
                    if isinstance(nid, int) and isinstance(cf, dict):
                        fn = str(cf.get("functionName") or "").strip()
                        u = str(cf.get("url") or "").strip()
                        nmap[nid] = (fn, u)
            samples = cpu_prof.get("samples") or []
            deltas = data.get("timeDeltas") or []
            if isinstance(samples, list) and samples:
                cur_t = profile_cur_ts.get(pkey, int(ev.get("ts") or 0))
                nmap = profile_nodes.get(pkey) or {}
                for idx, sid in enumerate(samples):
                    dt = int(deltas[idx]) if (isinstance(deltas, list) and idx < len(deltas) and isinstance(deltas[idx], (int, float))) else 1000
                    cur_t += dt
                    fn, u = nmap.get(sid, ("", ""))
                    if fn not in skip_fn_names and not u.startswith(("chrome-extension://", "pptr:")):
                        profile_samples.append((pid, cur_t, max(dt, 1), fn, u))
                profile_cur_ts[pkey] = cur_t
            continue

        if (pid, tid) not in target_threads:
            continue
        ts = ev.get("ts")
        dur = ev.get("dur")
        if not isinstance(ts, (int, float)) or not isinstance(dur, (int, float)):
            continue
        if nav_start_ts and (ts + dur) < nav_start_ts:
            continue
        if name == "RunTask" and dur >= 50_000:
            raw_run_tasks.append((int(pid), int(tid), int(ts), int(dur), ev))
        elif name in ("FunctionCall", "EvaluateScript") and dur >= 1_000:
            fn = str(data.get("functionName") or "").strip()
            u = str(data.get("url") or data.get("scriptName") or "").strip()
            if not u.startswith(("chrome-extension://", "pptr:")):
                script_events.append((int(pid), int(tid), int(ts), int(dur), fn, u))

    # Filter to top-level RunTask events on the traced main thread (including script-less long tasks)
    raw_run_tasks.sort(key=lambda x: (x[2], -x[3]))
    top_tasks: list[dict[str, Any]] = []
    last_end_by_thread: dict[tuple[int, int], int] = {}
    for pid, tid, ts, dur, _ev in raw_run_tasks:
        prev_end = last_end_by_thread.get((pid, tid), -1)
        if ts < prev_end:
            continue
        last_end_by_thread[(pid, tid)] = ts + dur

        children = [
            (sdur, sfn, surl)
            for spid, stid, sts, sdur, sfn, surl in script_events
            if spid == pid and stid == tid and sts >= ts and (sts + sdur) <= (ts + dur + 1000)
        ]
        children.sort(key=lambda x: x[0], reverse=True)
        best_fn = ""
        best_url = ""
        for _sdur, sfn, surl in children:
            if sfn and not best_fn:
                best_fn = sfn
            if surl and not best_url:
                best_url = surl
            if best_fn and best_url:
                break

        if not best_fn:
            sample_weights: dict[tuple[str, str], int] = {}
            for spid, sts, sdt, sfn, surl in profile_samples:
                if spid == pid and ts <= sts <= (ts + dur + 2000):
                    sample_weights[(sfn, surl)] = sample_weights.get((sfn, surl), 0) + sdt
            if sample_weights:
                (top_fn, top_url), _ = max(sample_weights.items(), key=lambda kv: kv[1])
                best_fn = top_fn
                if top_url and not best_url:
                    best_url = top_url

        if best_fn and best_url:
            detail = f"{best_fn} ({best_url})"
        elif best_fn or best_url:
            detail = best_fn or best_url
        else:
            detail = "RunTask"

        dur_ms = round(dur / 1000.0, 1)
        entry: dict[str, Any] = {
            "name": "RunTask",
            "duration_ms": dur_ms,
            "detail": detail,
        }
        if best_fn:
            entry["function"] = best_fn
        if best_url:
            entry["url"] = best_url
        top_tasks.append(entry)

    top_tasks.sort(key=lambda x: x["duration_ms"], reverse=True)
    return top_tasks[:5]


def _project_trace_summary(
    trace_summary_md: str,
    insight_texts: dict[str, str],
    long_tasks: list[dict[str, Any]],
    trace_file: Path,
) -> tuple[str, dict[str, Any]]:
    lcp_val = "n/a"
    cls_val = "n/a"
    inp_val = None
    lcp_parts: list[str] = []

    for raw_line in trace_summary_md.splitlines():
        line = raw_line.strip().replace("\u00a0", " ")
        if line.startswith("- LCP:"):
            m = re.search(r"- LCP:\s*([^,]+)", line)
            if m:
                lcp_val = m.group(1).strip()
        elif line.startswith("- CLS:"):
            m = re.search(r"- CLS:\s*([^,]+)", line)
            if m:
                cls_val = m.group(1).strip()
        elif line.startswith("- INP:"):
            m = re.search(r"- INP:\s*([^,]+)", line)
            if m:
                inp_val = m.group(1).strip()
        elif any(line.startswith(f"- {k}:") for k in ("TTFB", "Load delay", "Load duration", "Render delay", "Resource load delay", "Resource load duration", "Element render delay")):
            part = line.lstrip("- ").split(", bounds:")[0].strip()
            lcp_parts.append(part)

    # Render-blocking
    rb_text = (insight_texts.get("RenderBlocking") or "").replace("\u00a0", " ")
    rb_summary = "none"
    if rb_text and "no network requests that are render-blocking" not in rb_text.lower():
        urls = re.findall(r"https?://[^\s)\]]+", rb_text)
        urls = [u for u in urls if "developer.chrome.com" not in u and "web.dev" not in u]
        rb_summary = ", ".join(urls[:3]) if urls else "detected"

    # CLS culprits (only under "- Impacted elements:")
    cls_text = (insight_texts.get("CLSCulprits") or "").replace("\u00a0", " ")
    cls_culprits: list[str] = []
    in_impacted = False
    for raw_ln in cls_text.splitlines():
        s_ln = raw_ln.strip()
        if s_ln.startswith("- Impacted elements:"):
            in_impacted = True
            continue
        if in_impacted:
            if raw_ln.startswith("  - ") or raw_ln.startswith("    - "):
                elem = s_ln[2:].strip()
                if elem and elem not in cls_culprits:
                    cls_culprits.append(elem)
            else:
                in_impacted = False
    cls_summary = f"score={cls_val}" + (f" culprits=[{', '.join(cls_culprits[:4])}]" if cls_culprits else "")

    # INP / interaction latency
    inp_text = (insight_texts.get("INPBreakdown") or "").replace("\u00a0", " ")
    if not inp_val and inp_text:
        m = re.search(r"longest interaction.*?(\d+\s*ms)", inp_text, re.I | re.S)
        if m:
            inp_val = m.group(1)

    lines = [
        f"lcp={lcp_val}" + (f" ({', '.join(lcp_parts)})" if lcp_parts else ""),
        f"render_blocking: {rb_summary}",
        f"layout_shift: {cls_summary}",
    ]
    if inp_val:
        lines.append(f"interaction_latency: {inp_val}")
    if long_tasks:
        lt_parts: list[str] = []
        for t in long_tasks[:3]:
            base = f"{t['name']} {t['duration_ms']}ms"
            det = t.get("detail")
            lt_parts.append(f"{base} ({det})" if (det and det != "RunTask") else base)
        lines.append("long_tasks: " + ", ".join(lt_parts))
    lines.append(f"trace: {trace_file}")

    structured = {
        "lcp": lcp_val,
        "lcp_breakdown": lcp_parts,
        "render_blocking": rb_summary,
        "cls": cls_val,
        "layout_shift_culprits": cls_culprits,
        "interaction_latency": inp_val,
        "long_tasks": long_tasks,
        "trace": str(trace_file),
    }
    return "\n".join(lines[:30]), structured


def _run_ab_pinned_background(
    ctx: PerfContext,
    target_id: str,
    target_url: str,
    ab_cmd: str,
) -> Result | None:
    ab_bin = _agent_browser_bin()
    if not ab_bin:
        return Result(
            status=DEP_MISSING,
            message="Pinned agent-browser@0.45.0 binary not found in perf-node cache",
            hint="Run `bx lh` or `bx trace` to populate the perf-node cache.",
        )
    rkey = run_key()[:16]
    h = hashlib.sha256(f"{ctx.identity.slug}:{rkey}:trace".encode()).hexdigest()[:12]
    ab_session = f"bx-trace-{ctx.identity.slug}-{h}"
    sock_dir = Path.home() / ".agent-browser"
    sock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target_file = sock_dir / f"{ab_session}.target"
    try:
        # Pre-seed the pinned target file so agent-browser binds directly to our background audit tab
        # without running `tab <id>` (which calls Target.activateTarget and steals tab visibility).
        target_file.write_text(
            json.dumps({"targetId": target_id, "url": target_url, "pinned": True}),
            encoding="utf-8",
        )
        with contextlib.suppress(OSError):
            target_file.chmod(0o600)

        user_argv = shlex.split(ab_cmd)
        bad_ab = _check_ab_args(user_argv)
        if bad_ab:
            return Result(USAGE, f"bx trace --ab: {bad_ab}")
        proc = subprocess.Popen(
            [str(ab_bin), "--session", ab_session, "--cdp", ctx.ws_url, "--pin-tab", *user_argv],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            kill_proc_group(proc)
            return Result(NOT_READY, "agent-browser interaction timed out after 60s")
        except BaseException:
            kill_proc_group(proc)
            raise

        if proc.returncode != 0:
            return Result(ERROR, f"agent-browser interaction failed: {(err or out or '').strip()[:240]}")
        return None
    finally:
        with contextlib.suppress(Exception):
            subprocess.run(
                [str(ab_bin), "--session", ab_session, "close"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        for ext in (".target", ".lock", ".settings", ".sock"):
            with contextlib.suppress(OSError):
                (sock_dir / f"{ab_session}{ext}").unlink(missing_ok=True)


def _navigate_audit_page(
    page_id: int,
    url: str,
    nav_timeout_ms: int,
    session_id: str,
    plugin_env: dict[str, str],
    tracked_pids: set[int],
) -> tuple[str | None, Result | None]:
    proc_timeout = max(nav_timeout_ms / 1000.0 + 15.0, 45.0)
    t0 = time.monotonic()
    rc, nav_out, serr = _run_devtools(
        [
            "navigate_page",
            str(page_id),
            "--type",
            "url",
            "--url",
            url,
            "--timeout",
            str(nav_timeout_ms),
            "--output-format=json",
        ],
        session_id,
        env=plugin_env,
        timeout_sec=proc_timeout,
        tracked_pids=tracked_pids,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    if rc != 0:
        err_txt = serr.strip() or nav_out.strip()
        if rc == -1 or "timeout" in err_txt.lower() or elapsed_ms >= nav_timeout_ms * 0.9:
            return None, Result(
                NOT_READY,
                f"chrome-devtools navigate_page timed out: {err_txt}",
                hint="Increase --timeout <seconds> if the page loads slowly.",
            )
        return None, Result(ERROR, f"chrome-devtools navigate_page failed: {err_txt}")

    final_url = url
    nav_msg = ""
    with contextlib.suppress(Exception):
        nav_json = json.loads(nav_out)
        nav_msg = str(nav_json.get("message") or "")
        pages = nav_json.get("pages") or []
        sel = next((p for p in pages if p.get("id") == page_id or p.get("selected")), None)
        if sel and sel.get("url"):
            final_url = str(sel["url"])
        elif nav_json.get("navigatedToUrl"):
            final_url = str(nav_json["navigatedToUrl"])

    if "Unable to navigate in the selected page:" in nav_msg:
        if "timeout" in nav_msg.lower() or elapsed_ms >= nav_timeout_ms * 0.9:
            return None, Result(
                NOT_READY,
                f"Navigation timed out after {nav_timeout_ms}ms: {nav_msg}",
                hint="Increase --timeout <seconds> if the page loads slowly.",
            )
        return None, Result(ERROR, f"chrome-devtools navigate_page failed: {nav_msg}")

    return final_url, None


def run(argv: list[str], ctx: PerfContext, timeout_sec: float = DEFAULT_TRACE_TIMEOUT_SEC) -> Result:
    parsed, err = _parse_trace_args(argv)
    if err:
        return err
    assert parsed is not None

    dep_err = ensure_perf_node()
    if dep_err:
        return dep_err

    before_pids = chrome_main_pids()
    daemon_pids: set[int] = set()
    attributed_new_pids: set[int] = set()

    ep_err = verify_ctx_endpoint(ctx)
    if ep_err:
        return ep_err

    reap_stale_profiles(ctx)

    url: str = parsed["url"]
    ab_cmd: str | None = parsed["ab"]
    reload_flag: bool = False if ab_cmd else bool(parsed["reload"])
    effective_timeout: float = float(parsed["timeout_sec"]) if parsed.get("timeout_sec") is not None else float(timeout_sec)
    nav_timeout_ms: int = max(1, int(round(effective_timeout * 1000.0)))

    (trace_file,) = make_unique_report_paths(ctx.reports_dir, url, (".trace.json.gz",))
    succeeded = False

    session_id = str(uuid.uuid4())
    cache_dir = perf_node_cache_dir()
    cli = _devtools_bin()
    target_id: str | None = None
    plugin_dir = ident_tmp_dir(ctx) / f"cd4a-{session_id}"
    plugin_env = _build_plugin_env(ctx, plugin_dir)

    with signal_exit_guard():
        try:
            # Create our own background audit tab at a unique marker URL so we never match a user tab
            marker_url = f"about:blank#bx-trace-{session_id}"
            created = cdp_call(ctx.ws_url, "Target.createTarget", {"url": marker_url, "background": True})
            target_id = created.get("targetId")
            if not target_id:
                return Result(ERROR, "Failed to create background audit tab")

            # Start explicit session attached via verified --wsEndpoint with usageStatistics and performanceCrux off
            start_rc, start_out, start_err = _run_devtools_proc(
                [
                    str(cli),
                    "start",
                    "--sessionId",
                    session_id,
                    f"--wsEndpoint={ctx.ws_url}",
                    "--usageStatistics=false",
                    "--performanceCrux=false",
                    "--idleTimeout=300s",
                    f"--workspace={ctx.reports_dir.resolve()}",
                ],
                cwd=cache_dir,
                env=plugin_env,
                timeout_sec=30.0,
                tracked_pids=daemon_pids,
            )
            if start_rc != 0:
                return Result(
                    NOT_READY if start_rc == -1 else ERROR,
                    f"Failed to start chrome-devtools session: {start_err.strip() or start_out.strip()}",
                )

            # Find our exact audit tab by unique marker_url (never fall back to list position)
            rc, out, serr = _run_devtools(
                ["list_pages", "--output-format=json"],
                session_id,
                env=plugin_env,
                tracked_pids=daemon_pids,
            )
            if rc != 0:
                return Result(NOT_READY if rc == -1 else ERROR, f"chrome-devtools list_pages failed: {serr.strip() or out.strip()}")
            pages_data = json.loads(out)
            pages = pages_data.get("pages") or []
            matching_pages = [p for p in pages if p.get("url") == marker_url]
            if len(matching_pages) != 1:
                return Result(
                    ERROR,
                    f"Expected exactly 1 audit page matching {marker_url}, found {len(matching_pages)}",
                )
            page_id = matching_pages[0].get("id")
            if page_id is None:
                return Result(ERROR, "Audit page entry had no pageId")

            # Select the audit tab (without bringToFront)
            rc, out, serr = _run_devtools(
                ["select_page", str(page_id), "--output-format=json"],
                session_id,
                env=plugin_env,
                tracked_pids=daemon_pids,
            )
            if rc != 0:
                return Result(NOT_READY if rc == -1 else ERROR, f"chrome-devtools select_page failed: {serr.strip() or out.strip()}")

            if ab_cmd or not reload_flag:
                final_url_opt, nav_err = _navigate_audit_page(
                    page_id, url, nav_timeout_ms, session_id, plugin_env, daemon_pids
                )
                if nav_err is not None:
                    return nav_err
                final_url = final_url_opt or url

                if ctx.identity.is_login_url(final_url):
                    return Result(
                        status=AUTH_REQUIRED,
                        message=f"Redirected to sign-in URL: {final_url}",
                        data={"url": url, "final_url": final_url},
                        hint=f"Sign in on identity '{ctx.identity.slug}' or run `bx handoff {ctx.identity.slug}`.",
                    )

                rc, out, serr = _run_devtools(
                    [
                        "performance_start_trace",
                        str(page_id),
                        "--reload",
                        "false",
                        "--autoStop",
                        "false",
                        "--output-format=json",
                    ],
                    session_id,
                    env=plugin_env,
                    tracked_pids=daemon_pids,
                )
                if rc != 0:
                    return Result(NOT_READY if rc == -1 else ERROR, f"performance_start_trace failed: {serr.strip() or out.strip()}")

                if ab_cmd:
                    ab_err = _run_ab_pinned_background(ctx, target_id, final_url, ab_cmd)
                    if ab_err is not None:
                        return ab_err
                else:
                    time.sleep(1.5)

                rc, trace_out, serr = _run_devtools(
                    [
                        "performance_stop_trace",
                        str(page_id),
                        "--filePath",
                        str(trace_file),
                        "--output-format=json",
                    ],
                    session_id,
                    env=plugin_env,
                    tracked_pids=daemon_pids,
                )
                if rc != 0:
                    return Result(NOT_READY if rc == -1 else ERROR, f"performance_stop_trace failed: {serr.strip() or trace_out.strip()}")
            else:
                # Start trace on about:blank marker tab, then navigate with configurable nav_timeout_ms
                rc, out, serr = _run_devtools(
                    [
                        "performance_start_trace",
                        str(page_id),
                        "--reload",
                        "false",
                        "--autoStop",
                        "false",
                        "--output-format=json",
                    ],
                    session_id,
                    env=plugin_env,
                    tracked_pids=daemon_pids,
                )
                if rc != 0:
                    return Result(NOT_READY if rc == -1 else ERROR, f"performance_start_trace failed: {serr.strip() or out.strip()}")

                final_url_opt, nav_err = _navigate_audit_page(
                    page_id, url, nav_timeout_ms, session_id, plugin_env, daemon_pids
                )
                if nav_err is not None:
                    return nav_err
                final_url = final_url_opt or url

                if ctx.identity.is_login_url(final_url):
                    return Result(
                        status=AUTH_REQUIRED,
                        message=f"Redirected to sign-in URL: {final_url}",
                        data={"url": url, "final_url": final_url},
                        hint=f"Sign in on identity '{ctx.identity.slug}' or run `bx handoff {ctx.identity.slug}`.",
                    )

                # Allow post-load layout shifts and LCP paint events to settle before stopping trace
                time.sleep(1.0)

                rc, trace_out, serr = _run_devtools(
                    [
                        "performance_stop_trace",
                        str(page_id),
                        "--filePath",
                        str(trace_file),
                        "--output-format=json",
                    ],
                    session_id,
                    env=plugin_env,
                    tracked_pids=daemon_pids,
                )
                if rc != 0:
                    return Result(NOT_READY if rc == -1 else ERROR, f"performance_stop_trace failed: {serr.strip() or trace_out.strip()}")

            if trace_file.is_file():
                with contextlib.suppress(OSError):
                    trace_file.chmod(0o600)

            trace_json = json.loads(trace_out)
            trace_summary_md = trace_json.get("traceSummary") or ""
            m_set = re.search(r"## insight set id:\s*(\S+)", trace_summary_md)
            insight_set_id = m_set.group(1) if m_set else "NAVIGATION_0"

            insight_texts: dict[str, str] = {}
            for ins_name in ("LCPBreakdown", "RenderBlocking", "CLSCulprits", "INPBreakdown"):
                irc, iout, _ = _run_devtools(
                    ["performance_analyze_insight", str(page_id), insight_set_id, ins_name, "--output-format=json"],
                    session_id,
                    env=plugin_env,
                    tracked_pids=daemon_pids,
                )
                if irc == 0 and iout.strip():
                    with contextlib.suppress(Exception):
                        ij = json.loads(iout)
                        if ij.get("traceInsight"):
                            insight_texts[ins_name] = ij["traceInsight"]

            long_tasks = _extract_long_tasks(trace_file, target_id=target_id, traced_url=final_url)
            summary_text, structured = _project_trace_summary(trace_summary_md, insight_texts, long_tasks, trace_file)
            structured["url"] = url
            structured["final_url"] = final_url
            structured["session_id"] = session_id

            attributed_new_pids |= _attributed_new_chrome_pids(before_pids, daemon_pids)
            if attributed_new_pids:
                return Result(
                    ERROR,
                    f"Safety violation: DevTools daemon spawned Chrome main process(es): {sorted(attributed_new_pids)}",
                )

            succeeded = True
            res_obj = Result(status=OK, message=f"url={url}\n{summary_text}", data=structured)
        finally:
            attributed_new_pids |= _attributed_new_chrome_pids(before_pids, daemon_pids)
            with contextlib.suppress(Exception):
                _run_devtools_proc(
                    [str(cli), "stop", "--sessionId", session_id],
                    cwd=cache_dir,
                    env=plugin_env,
                    timeout_sec=15.0,
                    tracked_pids=daemon_pids,
                )
            shutil.rmtree(plugin_dir, ignore_errors=True)
            if target_id:
                with contextlib.suppress(Exception):
                    cdp_call(ctx.ws_url, "Target.closeTarget", {"targetId": target_id})
            if not succeeded:
                trace_file.unlink(missing_ok=True)

        attributed_new_pids |= _attributed_new_chrome_pids(before_pids, daemon_pids)
        if attributed_new_pids:
            trace_file.unlink(missing_ok=True)
            return Result(
                ERROR,
                f"Safety violation: DevTools daemon spawned Chrome main process(es): {sorted(attributed_new_pids)}",
            )
        return res_obj


if __name__ == "__main__":
    import sys
    from ..contract import Identity

    # Standalone test entry: `python -m bxlib.perf.trace <ws_url> <port> <app> <user_data_dir> <reports_dir> <url> [flags...]`
    if len(sys.argv) < 7:
        print("USAGE ws_url port app user_data_dir reports_dir url [flags...]")
        raise SystemExit(2)
    _ident = Identity("standalone", "ai", "standalone@example.com", sys.argv[3], sys.argv[4], int(sys.argv[2]))
    _ctx = PerfContext(_ident, sys.argv[1], int(sys.argv[2]), Path(sys.argv[5]))
    _res = run(sys.argv[6:], _ctx)
    print(_res.to_text())
    raise SystemExit(_res.exit_code)
