"""Tests for bx performance orchestration (Lighthouse and DevTools trace)."""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "skills" / "bx" / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(SCRIPT_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from bxlib.contract import AUTH_REQUIRED, ERROR, NOT_READY, OK, USAGE, Identity
from bxlib.perf.context import PerfContext
from bxlib import proc
from bxlib.perf import lh, summary, trace
from fixtures.perf_fixture import DisposableIdentityBrowser, PerfFixtureServer, pick_free_port


def _parse_seconds_or_ms(val: str) -> float:
    val = val.replace("\u00a0", " ").strip()
    m_ms = re.search(r"([\d,.]+)\s*ms", val, re.I)
    if m_ms:
        return float(m_ms.group(1).replace(",", ""))
    m_s = re.search(r"([\d,.]+)\s*s\b", val, re.I)
    if m_s:
        return float(m_s.group(1).replace(",", "")) * 1000.0
    return 0.0


class TestPerfOrchestration(unittest.TestCase):
    server: PerfFixtureServer
    browser: DisposableIdentityBrowser
    seed_target_id: str
    fg_initial_size: tuple[int, int]

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = PerfFixtureServer()
        cls.server.start()
        cls.browser = DisposableIdentityBrowser()
        cls.browser.start()

        # Activate a foreground sentinel tab on /seed that plants cookie, localStorage,
        # Cache Storage, Service Worker, and HTTP disk cache sentinels.
        created = cls.browser.cdp("Target.createTarget", {"url": f"{cls.server.base_url}/seed", "background": False})
        cls.seed_target_id = created["targetId"]
        cls.browser.cdp("Target.activateTarget", {"targetId": cls.seed_target_id})

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            txt = cls.browser.eval_on_target(cls.seed_target_id, "document.getElementById('seed-status')?.textContent")
            if txt == "seeded:alive-local-storage-123":
                break
            time.sleep(0.1)

        # Close the initial about:blank tab if any so seed_target_id is the primary user tab
        for t in (cls.browser.cdp("Target.getTargets").get("targetInfos") or []):
            if t.get("type") == "page" and t.get("targetId") != cls.seed_target_id and t.get("url") == "about:blank":
                cls.browser.cdp("Target.closeTarget", {"targetId": t["targetId"]})

        cls.browser.cdp("Target.activateTarget", {"targetId": cls.seed_target_id})
        dims = cls.browser.eval_on_target(cls.seed_target_id, "[window.innerWidth, window.innerHeight]")
        cls.fg_initial_size = (int(dims[0]), int(dims[1]))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.stop()
        cls.server.stop()

    def _make_ctx(self, ws_url: str | None = None, port: int | None = None, instance_id: str = "") -> PerfContext:
        ident = Identity(
            slug="perf-test",
            cls="ai",
            email="perf@example.com",
            app=self.browser.app_path,
            user_data_dir=str(self.browser.user_data_dir),
            port=port if port is not None else self.browser.port,
        )
        return PerfContext(
            identity=ident,
            ws_url=ws_url if ws_url is not None else self.browser.ws_url,
            port=port if port is not None else self.browser.port,
            reports_dir=self.browser.reports_dir,
            instance_id=instance_id,
        )

    def _page_target_ids(self) -> set[str]:
        res = self.browser.cdp("Target.getTargets")
        return {
            t["targetId"]
            for t in (res.get("targetInfos") or [])
            if t.get("type") == "page" and not t.get("url", "").startswith("devtools://")
        }

    def _assert_sentinels_intact(self) -> None:
        # 1. Cookie sentinel
        cookies = self.browser.cdp("Storage.getCookies").get("cookies") or []
        cookie_map = {c["name"]: c["value"] for c in cookies}
        self.assertEqual(cookie_map.get("bx_sentinel_cookie"), "alive-cookie-456")

        # 2. localStorage, Cache Storage, Service Worker, and foreground tab state
        state = self.browser.eval_on_target(
            self.seed_target_id,
            """(async () => {
                const ls = localStorage.getItem('bx_sentinel_ls');
                const c = await caches.open('bx-sentinel-cache');
                const resp = await c.match('/sentinel-cache-entry');
                const cs = resp ? await resp.text() : null;
                const regs = ('serviceWorker' in navigator) ? await navigator.serviceWorker.getRegistrations() : [];
                const sw = regs.length > 0;
                return {
                    ls,
                    cs,
                    sw,
                    vis: document.visibilityState,
                    w: window.innerWidth,
                    h: window.innerHeight,
                    path: location.pathname,
                };
            })()""",
        )
        self.assertEqual(state["ls"], "alive-local-storage-123")
        self.assertEqual(state["cs"], "alive-cache-storage-789")
        self.assertTrue(state["sw"], "Expected Service Worker registration sentinel to survive")
        self.assertEqual(state["vis"], "visible", "Foreground sentinel tab lost visibility")
        self.assertEqual((state["w"], state["h"]), self.fg_initial_size, "Foreground sentinel tab viewport changed")
        self.assertEqual(state["path"], "/seed", "Foreground sentinel tab URL changed")

        # 3. HTTP disk cache sentinel: loading /cached-asset.png in the sentinel tab must not hit the HTTP server again
        hits_before = getattr(self.server.httpd, "cached_asset_hits", 0)
        self.browser.eval_on_target(
            self.seed_target_id,
            """(async () => {
                await new Promise((resolve) => {
                    const img = new Image();
                    img.onload = resolve;
                    img.onerror = resolve;
                    img.src = '/cached-asset.png';
                });
                return true;
            })()""",
        )
        hits_after = getattr(self.server.httpd, "cached_asset_hits", 0)
        self.assertEqual(hits_before, hits_after, "HTTP cache sentinel was evicted; /cached-asset.png hit server again")

    def _run_while_watching_foreground(self, fn: Any) -> Any:
        observed: list[tuple[str, int, int, str]] = []
        stop_flag = False

        def watcher() -> None:
            while not stop_flag:
                try:
                    st = self.browser.eval_on_target(
                        self.seed_target_id,
                        "[document.visibilityState, window.innerWidth, window.innerHeight, location.pathname]",
                    )
                    if isinstance(st, list) and len(st) == 4:
                        observed.append((str(st[0]), int(st[1]), int(st[2]), str(st[3])))
                except Exception:
                    pass
                time.sleep(0.15)

        t = threading.Thread(target=watcher, daemon=True)
        t.start()
        try:
            res = fn()
        finally:
            stop_flag = True
            t.join(timeout=2.0)

        for vis, w, h, path in observed:
            self.assertEqual(vis, "visible", f"Foreground tab became hidden during command: {observed}")
            self.assertEqual((w, h), self.fg_initial_size, f"Foreground tab size changed during command: {observed}")
            self.assertEqual(path, "/seed", f"Foreground tab navigated during command: {observed}")
        return res

    def test_summary_line_budget(self) -> None:
        summary_py = SCRIPT_DIR / "bxlib" / "perf" / "summary.py"
        lines = summary_py.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 30, f"summary.py has {len(lines)} lines (must be <= 30)")

    def test_missing_endpoint_errors_without_launching_browser(self) -> None:
        dead_port = pick_free_port(9550, 9599)
        while dead_port == self.browser.port:
            dead_port = pick_free_port(9550, 9599)
        ctx = self._make_ctx(ws_url=f"ws://127.0.0.1:{dead_port}/devtools/browser/fake-uuid", port=dead_port)

        # No browser may be launched. The machine-wide set of Chrome PIDs is NOT a valid witness (any concurrent test,
        # eval or the user's own browser changes it), so record the launch attempts of this process instead, and look
        # only for new Chrome mains that carry the port this test handed over.
        launches: list[list[str]] = []
        real_popen, real_run = subprocess.Popen, subprocess.run

        def spy_popen(args, *a, **k):
            launches.append([str(x) for x in (args if isinstance(args, (list, tuple)) else [args])])
            return real_popen(args, *a, **k)

        def spy_run(args, *a, **k):
            launches.append([str(x) for x in (args if isinstance(args, (list, tuple)) else [args])])
            return real_run(args, *a, **k)
        before = lh.chrome_main_pids()
        with mock.patch.object(subprocess, "Popen", spy_popen), mock.patch.object(subprocess, "run", spy_run):
            res_lh = lh.run([f"{self.server.base_url}/"], ctx)
            res_tr = trace.run([f"{self.server.base_url}/"], ctx)
        after = lh.chrome_main_pids()

        self.assertEqual(res_lh.status, ERROR)
        self.assertEqual(res_tr.status, ERROR)
        launching = [c for c in launches if any(("remote-debugging-port" in x or "user-data-dir" in x
                                                  or "Chrome" in x or x == "open") for x in c)]
        self.assertEqual(launching, [], "a browser launch was attempted")
        mine = []
        for pid in after - before:
            argv = proc.argv_exact(pid) or []
            if any(f"--remote-debugging-port={dead_port}" == a for a in argv):
                mine.append(pid)
        self.assertEqual(mine, [], "a Chrome main with the dead port appeared")

        # Also verify port mismatch and instance_id mismatch are rejected
        bad_port_ctx = self._make_ctx(ws_url=self.browser.ws_url, port=dead_port)
        self.assertEqual(lh.run([f"{self.server.base_url}/"], bad_port_ctx).status, ERROR)
        bad_inst_ctx = self._make_ctx(instance_id="wrong-instance-uuid")
        self.assertEqual(lh.run([f"{self.server.base_url}/"], bad_inst_ctx).status, ERROR)

    def test_lh_retained_score_lcp_and_sentinels(self) -> None:
        ctx = self._make_ctx()
        prime_tab = self.browser.cdp("Target.createTarget", {"url": f"{self.server.base_url}/", "background": True})["targetId"]
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                done = self.browser.eval_on_target(
                    prime_tab,
                    "Boolean(document.getElementById('lcp-hero-img')?.complete && document.getElementById('lcp-hero-img')?.naturalWidth > 0)",
                )
                if done:
                    break
                time.sleep(0.1)

            tabs_before = self._page_target_ids()
            self.assertIn(self.seed_target_id, tabs_before)
            self.assertIn(prime_tab, tabs_before)

            res = self._run_while_watching_foreground(
                lambda: lh.run([f"{self.server.base_url}/", "--mode", "retained", "--preset", "mobile"], ctx)
            )
            self.assertEqual(res.status, OK, f"lh retained failed: {res.to_text()}")

            score = res.data.get("score")
            self.assertIsInstance(score, int)
            self.assertGreaterEqual(score, 0)
            self.assertLessEqual(score, 100)
            self.assertIn("mode=retained cache=bypassed", res.message)
            self.assertIn("throttling=simulate", res.message)

            # Even after priming in another tab, retained cold-network LCP is >= 1.5s
            lcp_display = res.data["metrics"]["LCP"]
            lcp_ms = _parse_seconds_or_ms(lcp_display)
            self.assertGreaterEqual(lcp_ms, 1500.0, f"Expected LCP >= 1500ms after cache prime, got {lcp_display} ({lcp_ms}ms)")

            json_report = Path(res.data["report"])
            html_report = Path(res.data["html_report"])
            self.assertTrue(json_report.is_file())
            self.assertTrue(html_report.is_file())
            self.assertEqual(json_report.stat().st_mode & 0o777, 0o600)
            self.assertEqual(html_report.stat().st_mode & 0o777, 0o600)
            lhr_raw = json_report.read_text(encoding="utf-8")
            self.assertIn("lcp-hero-img", lhr_raw)

            # Verify priming tab HTTP cache stayed warm
            cached_ms = self.browser.eval_on_target(
                prime_tab,
                "(async () => { const t0 = performance.now(); const i = new Image(); const p = new Promise(r => { i.onload = r; i.onerror = r; }); i.src = '/hero.png?delay=1600'; await p; return performance.now() - t0; })()",
            )
            self.assertIsInstance(cached_ms, (int, float))
            self.assertLess(float(cached_ms), 500.0, f"Expected priming tab HTTP cache to stay warm (<500ms), got {cached_ms}ms")

            # Verify --warm flag labels mode=retained cache=warm
            res_warm = lh.run([f"{self.server.base_url}/", "--mode", "retained", "--preset", "mobile", "--warm"], ctx)
            self.assertEqual(res_warm.status, OK)
            self.assertIn("mode=retained cache=warm", res_warm.message)
            self.assertEqual(res_warm.data.get("cache"), "warm")

            tabs_after = self._page_target_ids()
            self.assertEqual(tabs_before, tabs_after)
            self._assert_sentinels_intact()
        finally:
            self.browser.cdp("Target.closeTarget", {"targetId": prime_tab})

    def test_lh_signin_url_returns_auth_required(self) -> None:
        ctx = self._make_ctx()
        res = lh.run([f"{self.server.base_url}/signin", "--mode", "retained"], ctx)
        self.assertEqual(res.status, AUTH_REQUIRED)
        self.assertNotIn("score", res.data)

    def test_lh_error_pages_404_and_500_fail_without_score(self) -> None:
        ctx = self._make_ctx()
        for path in ("/404", "/500"):
            res = lh.run([f"{self.server.base_url}{path}", "--mode", "retained", "--preset", "desktop"], ctx)
            self.assertEqual(res.status, ERROR, f"Expected ERROR on {path}, got {res.to_text()}")
            self.assertNotIn("score", res.data)
            self.assertIn("ERRORED_DOCUMENT_REQUEST", res.message)
            self.assertIn("warnings=", res.message)
            failed_rep = Path(res.data["failed_report"])
            self.assertTrue(failed_rep.name.endswith(".failed.report.json"))
            self.assertEqual(failed_rep.parent, self.browser.reports_dir)
            self.assertTrue(failed_rep.is_file())
            self.assertGreater(failed_rep.stat().st_size, 0)
            self.assertEqual(failed_rep.stat().st_mode & 0o777, 0o600)
            lhr_failed = json.loads(failed_rep.read_text(encoding="utf-8"))
            self.assertEqual((lhr_failed.get("runtimeError") or {}).get("code"), "ERRORED_DOCUMENT_REQUEST")
            # Zero-byte placeholders must be removed
            for f in self.browser.reports_dir.iterdir():
                if f.is_file():
                    self.assertGreater(f.stat().st_size, 0, f"Zero-byte placeholder left behind: {f}")

        res_base = lh.run([f"{self.server.base_url}/404", "--mode", "baseline", "--preset", "desktop", "--runs", "2"], ctx)
        self.assertEqual(res_base.status, ERROR)
        self.assertNotIn("score", res_base.data)
        self.assertIn("ERRORED_DOCUMENT_REQUEST", res_base.message)
        base_failed_rep = Path(res_base.data["failed_report"])
        self.assertTrue(base_failed_rep.name.endswith(".failed.report.json"))
        self.assertTrue(base_failed_rep.is_file())
        self.assertEqual(base_failed_rep.stat().st_mode & 0o777, 0o600)

        # Also verify NO_SCORE with >3 warnings bounds diagnostic detail to 300 chars and keeps first 3 warnings
        dummy_json, dummy_html = lh.make_unique_report_paths(self.browser.reports_dir, f"{self.server.base_url}/", (".report.json", ".report.html"))
        try:
            dummy_json.write_text(
                json.dumps({
                    "runtimeError": {"code": "NO_SCORE", "message": "Lighthouse returned null performance score"},
                    "runWarnings": ["warn-1 " + ("x" * 90), "warn-2 " + ("y" * 90), "warn-3 " + ("z" * 90), "warn-4-excluded"],
                }),
                encoding="utf-8",
            )
            saved_fail = lh._preserve_failed_lhr(dummy_json, dummy_json)
            self.assertIsNotNone(saved_fail)
            assert saved_fail is not None
            self.assertTrue(saved_fail.name.endswith(".failed.report.json"))
            self.assertEqual(saved_fail.stat().st_mode & 0o777, 0o600)
            mapped = lh._map_lh_failure("Lighthouse returned null performance score", "NO_SCORE", "retained", failed_report=saved_fail)
            self.assertEqual(mapped.status, ERROR)
            self.assertIn("NO_SCORE", mapped.message)
            self.assertIn("warn-1", mapped.message)
            self.assertNotIn("warn-4-excluded", mapped.message)
            self.assertEqual(len(mapped.data.get("run_warnings") or []), 3)
        finally:
            dummy_json.unlink(missing_ok=True)
            dummy_html.unlink(missing_ok=True)

    def test_lh_timeout_and_sigint_close_audit_tab(self) -> None:
        ctx = self._make_ctx()
        tabs_before = self._page_target_ids()
        reports_before = set(self.browser.reports_dir.iterdir())

        # 1. Production timeout path through timeout_sec (no subprocess.run monkeypatching)
        res_t = lh.run([f"{self.server.base_url}/slow", "--mode", "retained"], ctx, timeout_sec=4.0)

        self.assertEqual(res_t.status, NOT_READY)
        self.assertEqual(self._page_target_ids(), tabs_before)
        # N6: report placeholders removed when run did not succeed
        self.assertEqual(set(self.browser.reports_dir.iterdir()), reports_before)

        # 2. SIGINT case: spawn `bx lh` in a subprocess and send SIGINT while running
        code = (
            f"import sys; sys.path.insert(0, {str(SCRIPT_DIR)!r}); "
            "from pathlib import Path; from bxlib.contract import Identity; "
            "from bxlib.perf.context import PerfContext; from bxlib.perf import lh; "
            f"ident = Identity('perf-test', 'ai', 'perf@example.com', {self.browser.app_path!r}, {str(self.browser.user_data_dir)!r}, {self.browser.port}); "
            f"ctx = PerfContext(ident, {self.browser.ws_url!r}, {self.browser.port}, Path({str(self.browser.reports_dir)!r})); "
            f"lh.run(['{self.server.base_url}/slow', '--mode', 'retained'], ctx)"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if len(self._page_target_ids()) > len(tabs_before):
                break
            time.sleep(0.2)
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=15)
        time.sleep(0.5)
        self.assertEqual(self._page_target_ids(), tabs_before)
        # N6: 0-byte placeholders removed on signal
        self.assertEqual(set(self.browser.reports_dir.iterdir()), reports_before)

    def test_lh_baseline_with_and_without_cookies_and_sigterm_cleanup(self) -> None:
        ctx = self._make_ctx()
        # Plant a cross-site partitioned CHIPS cookie and verify it is NOT copied as unpartitioned
        self.browser.cdp(
            "Storage.setCookies",
            {
                "cookies": [
                    {
                        "name": "bx_chips_cross",
                        "value": "should-not-leak",
                        "url": f"{self.server.base_url}/",
                        "secure": True,
                        "sameSite": "None",
                        "partitionKey": {"topLevelSite": "https://other.example", "hasCrossSiteAncestor": True},
                    }
                ]
            },
        )
        copied_list = lh.get_cookies_for_url(self.browser.ws_url, f"{self.server.base_url}/protected")
        copied_names = {c["name"] for c in copied_list}
        self.assertIn("bx_auth", copied_names)
        self.assertNotIn("bx_chips_cross", copied_names)

        # Without --with-cookies, /protected redirects to /signin -> AUTH_REQUIRED
        res_no_cookies = lh.run([f"{self.server.base_url}/protected", "--mode", "baseline", "--preset", "desktop"], ctx)
        self.assertEqual(res_no_cookies.status, AUTH_REQUIRED)

        # With --with-cookies, /protected succeeds and summary states cookies were copied
        res_cookies = lh.run(
            [f"{self.server.base_url}/protected", "--mode", "baseline", "--preset", "desktop", "--with-cookies"],
            ctx,
        )
        self.assertEqual(res_cookies.status, OK, f"baseline with-cookies failed: {res_cookies.to_text()}")
        self.assertIsInstance(res_cookies.data.get("score"), int)
        self.assertIn("cookies=copied", res_cookies.message)
        self.assertGreaterEqual(res_cookies.data.get("copied_cookies", 0), 1)

        # N2, N5, N7: Spawn --with-cookies baseline on /slow, inspect `ps` to ensure no cookie value in command line,
        # then test SIGTERM cleanup and SIGKILL parent-death (stdin EOF) cleanup.
        tmp_dir = lh.ident_tmp_dir(ctx)
        tmp_real = os.path.realpath(tmp_dir)

        def owned_baseline_pids() -> set[int]:
            found: set[int] = set()
            for p in lh.chrome_main_pids():
                argv = lh.argv_exact(p) or []
                for a in argv:
                    if a.startswith("--user-data-dir="):
                        udd = os.path.realpath(a[len("--user-data-dir="):])
                        if udd.startswith(tmp_real):
                            found.add(p)
            return found

        code = (
            f"import sys; sys.path.insert(0, {str(SCRIPT_DIR)!r}); "
            "from pathlib import Path; from bxlib.contract import Identity; "
            "from bxlib.perf.context import PerfContext; from bxlib.perf import lh; "
            f"ident = Identity('perf-test', 'ai', 'perf@example.com', {self.browser.app_path!r}, {str(self.browser.user_data_dir)!r}, {self.browser.port}); "
            f"ctx = PerfContext(ident, {self.browser.ws_url!r}, {self.browser.port}, Path({str(self.browser.reports_dir)!r})); "
            f"lh.run(['{self.server.base_url}/slow', '--mode', 'baseline', '--with-cookies'], ctx)"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        seen_runner_ps = False
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            ps_out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True).stdout or ""
            runner_lines = [ln for ln in ps_out.splitlines() if "lh-runner.mjs" in ln]
            if runner_lines and list(tmp_dir.glob("bx-baseline-profile-*")):
                seen_runner_ps = True
                for ln in runner_lines:
                    self.assertNotIn("valid-session-token", ln, f"Cookie value leaked in ps output: {ln}")
                    self.assertNotIn("alive-cookie-456", ln, f"Cookie value leaked in ps output: {ln}")
                    self.assertNotIn("bx_auth", ln, f"Cookie name leaked in ps output: {ln}")
                break
            time.sleep(0.15)
        self.assertTrue(seen_runner_ps, "Expected to observe running lh-runner.mjs in ps")
        os.kill(proc.pid, signal.SIGTERM)
        proc.wait(timeout=15)
        deadline_term = time.monotonic() + 5.0
        while time.monotonic() < deadline_term:
            if not list(tmp_dir.glob("bx-baseline-profile-*")) and not owned_baseline_pids():
                break
            time.sleep(0.15)
        self.assertEqual(list(tmp_dir.glob("bx-baseline-profile-*")), [])
        self.assertEqual(owned_baseline_pids(), set())

        # N7: SIGKILL on parent Python process mid-Lighthouse-run (after /slow request has reached the server)
        # triggers stdin EOF in lh-runner.mjs, closing its browser and removing the copied-cookie profile.
        slow_before = getattr(self.server.httpd, "slow_hits", 0)
        proc_kill = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if (
                list(tmp_dir.glob("bx-baseline-profile-*"))
                and owned_baseline_pids()
                and getattr(self.server.httpd, "slow_hits", 0) > slow_before
            ):
                break
            time.sleep(0.15)
        self.assertGreater(
            getattr(self.server.httpd, "slow_hits", 0),
            slow_before,
            "Expected Lighthouse to reach /slow before SIGKILL",
        )
        os.kill(proc_kill.pid, signal.SIGKILL)
        proc_kill.wait(timeout=5)
        deadline_eof = time.monotonic() + 5.0
        while time.monotonic() < deadline_eof:
            if not list(tmp_dir.glob("bx-baseline-profile-*")) and not owned_baseline_pids():
                break
            time.sleep(0.15)
        self.assertEqual(list(tmp_dir.glob("bx-baseline-profile-*")), [])
        self.assertEqual(owned_baseline_pids(), set())

        self._assert_sentinels_intact()

    def test_reaper_never_signals_a_process_that_uses_a_stale_profile(self) -> None:
        ctx = self._make_ctx()
        tmp_dir = lh.ident_tmp_dir(ctx)
        stale = tmp_dir / "bx-baseline-profile-in-use"
        stale.mkdir(mode=0o700, exist_ok=True)
        (stale / ".bx-owner.json").write_text(json.dumps({"pid": 999999, "start_time": 1.0, "run_key": "dead"}))
        # a process whose argv names the stale profile, but that bx never proved to be its own
        user = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={stale}"])
        try:
            with mock.patch.object(os, "kill", wraps=os.kill) as kill:
                lh.reap_stale_profiles(ctx)
            self.assertIsNone(user.poll(), "the reaper signalled a process it could not prove was bx's")
            self.assertTrue(stale.is_dir(), "a profile still in use must be skipped, not deleted")
            self.assertFalse([c for c in kill.call_args_list if c.args[0] == user.pid and c.args[1] != 0])
        finally:
            user.kill()
            user.wait()
            import shutil
            shutil.rmtree(stale, ignore_errors=True)

    def _stale(self, tmp_dir, name, owner):
        d = tmp_dir / f"bx-baseline-profile-{name}"
        d.mkdir(mode=0o700, exist_ok=True)
        if owner is not None:
            (d / ".bx-owner.json").write_text(owner)
        old = time.time() - 3600
        os.utime(d, (old, old))
        return d

    def test_reaper_keeps_and_reports_when_ownership_or_non_use_is_not_proven(self) -> None:
        import shutil
        ctx = self._make_ctx()
        tmp_dir = lh.ident_tmp_dir(ctx)
        dead = json.dumps({"pid": 999999, "start_time": 1.0, "run_key": "dead"})
        no_owner = self._stale(tmp_dir, "noowner", None)
        garbage = self._stale(tmp_dir, "garbage", "{not json")
        nostart = self._stale(tmp_dir, "nostart", json.dumps({"pid": 999999, "start_time": None}))
        unreadable = self._stale(tmp_dir, "unreadable", dead)
        provable = self._stale(tmp_dir, "provable", dead)
        host = socket.gethostname()
        os.symlink(f"{host}-{os.getpid()}", unreadable / "SingletonLock")   # a live Chrome would hold this
        os.symlink(f"{host}-{os.getpid()}", provable / "SingletonLock")
        unlocked = self._stale(tmp_dir, "unlocked", dead)                    # no Chrome holds it
        dead_lock = self._stale(tmp_dir, "deadlock", dead)
        os.symlink(f"{host}-999999", dead_lock / "SingletonLock")            # crashed Chrome left a stale link
        foreign = self._stale(tmp_dir, "foreignlock", dead)
        os.symlink("another-host.example-123", foreign / "SingletonLock")
        impossible = [self._stale(tmp_dir, f"imp{i}", rec) for i, rec in enumerate((
            json.dumps({"pid": 0, "start_time": 0}), json.dumps({"pid": -5, "start_time": 1.0}),
            json.dumps({"pid": 999999, "start_time": 0}), json.dumps({"pid": 999999, "start_time": -1.0}),
            json.dumps({"pid": True, "start_time": 1.0}), '{"pid": 999999, "start_time": NaN}',
            '{"pid": 999999, "start_time": Infinity}', json.dumps({"pid": 1.5, "start_time": 1.0})))]
        try:
            # a live same-user process whose argv cannot be read might be a browser on any profile
            real_argv = lh.argv_exact
            me = os.getpid()
            with mock.patch.object(lh, "argv_exact", lambda pid: None if pid == me else real_argv(pid)), \
                    mock.patch.object(lh, "all_pids", lambda: [me]), \
                    mock.patch.object(lh.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "S\n", "")), \
                    mock.patch("sys.stderr"):
                kept = lh.reap_stale_profiles(ctx)
            self.assertTrue(no_owner.is_dir() and garbage.is_dir() and nostart.is_dir(), kept)
            self.assertTrue(unreadable.is_dir() and provable.is_dir(), "unreadable process plus a live profile lock: kept")
            self.assertTrue(foreign.is_dir(), "a lock from another host is unknown: kept")
            self.assertFalse(unlocked.exists(), "no profile lock proves no Chrome holds it, even with an unreadable process")
            self.assertFalse(dead_lock.exists(), "a lock naming a dead pid proves no Chrome holds it")
            self.assertGreaterEqual(len(kept), 5, kept)
            # positive ownership (dead owner, free lock) and proven non-use (no process uses it): deleted
            with mock.patch.object(lh, "all_pids", lambda: [os.getpid()]), \
                    mock.patch.object(lh, "argv_exact", lambda pid: ["python"]):
                kept = lh.reap_stale_profiles(ctx)
            self.assertFalse(provable.exists())
            self.assertFalse(unreadable.exists())
            self.assertTrue(no_owner.is_dir() and garbage.is_dir() and nostart.is_dir(), "no proof of ownership: kept")
            self.assertGreaterEqual(len(kept), 3 + len(impossible), kept)
            self.assertTrue(all(d.is_dir() for d in impossible), "impossible owner records are kept, never trusted as dead")
        finally:
            for d in (no_owner, garbage, nostart, unreadable, provable, unlocked, dead_lock, foreign, *impossible):
                shutil.rmtree(d, ignore_errors=True)

    def test_concurrent_runs_and_reaper_owner_lock(self) -> None:
        ctx = self._make_ctx()
        tmp_dir = lh.ident_tmp_dir(ctx)

        # 1. Verify reaper rules: only removes profiles whose lock is free AND whose owner process is gone
        with lh.acquire_baseline_profile(tmp_dir) as active_prof:
            owner_file = active_prof / ".bx-owner.json"
            self.assertTrue(owner_file.is_file())
            owner_info = json.loads(owner_file.read_text(encoding="utf-8"))
            self.assertEqual(owner_info["pid"], os.getpid())
            self.assertIsNotNone(owner_info["start_time"])
            self.assertTrue(owner_info["run_key"])

            # Profile with free lock but live owner process must NOT be reaped
            live_unlocked_prof = tmp_dir / "bx-baseline-profile-live-unlocked"
            live_unlocked_prof.mkdir(mode=0o700, exist_ok=True)
            (live_unlocked_prof / ".bx-owner.json").write_text(json.dumps(owner_info), encoding="utf-8")

            # Profile with free lock and dead owner process MUST be reaped
            dead_unlocked_prof = tmp_dir / "bx-baseline-profile-dead-unlocked"
            dead_unlocked_prof.mkdir(mode=0o700, exist_ok=True)
            (dead_unlocked_prof / ".bx-owner.json").write_text(
                json.dumps({"pid": 999999, "start_time": 1.0, "run_key": "dead"}),
                encoding="utf-8",
            )

            lh.reap_stale_profiles(ctx)
            self.assertTrue(active_prof.is_dir(), "Active locked profile was wrongly reaped")
            self.assertTrue(live_unlocked_prof.is_dir(), "Unlocked profile with live owner was wrongly reaped")
            self.assertFalse(dead_unlocked_prof.exists(), "Stale profile with free lock and dead owner was not reaped")

            import shutil
            shutil.rmtree(live_unlocked_prof, ignore_errors=True)

        # 2. Two overlapping runs on the same identity both succeed
        results: dict[str, Any] = {}

        def run_a() -> None:
            results["a"] = lh.run(
                [f"{self.server.base_url}/protected", "--mode", "baseline", "--preset", "desktop", "--with-cookies"],
                ctx,
            )

        t_a = threading.Thread(target=run_a)
        t_a.start()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if list(tmp_dir.glob("bx-baseline-profile-*")):
                break
            time.sleep(0.1)
        # Start Run B while Run A's baseline browser and profile are active
        res_b = lh.run([f"{self.server.base_url}/", "--mode", "retained", "--preset", "desktop"], ctx)
        t_a.join(timeout=60.0)
        self.assertEqual(res_b.status, OK, f"Concurrent Run B failed: {res_b.to_text()}")
        self.assertIn("a", results)
        self.assertEqual(results["a"].status, OK, f"Concurrent Run A failed (killed by Run B?): {results['a'].to_text()}")

    def test_trace_finds_layout_shift_and_long_task_and_protects_user_tabs_and_ab(self) -> None:
        ctx = self._make_ctx()

        # Open a user tab already on the exact traced URL `/` and another tab with typed text
        same_url_tab = self.browser.cdp("Target.createTarget", {"url": f"{self.server.base_url}/", "background": True})["targetId"]
        typed_tab = self.browser.cdp("Target.createTarget", {"url": f"{self.server.base_url}/seed", "background": True})["targetId"]
        try:
            time.sleep(1.8)
            self.browser.eval_on_target(same_url_tab, "document.body.dataset.userOwned = 'yes'")
            same_hist_before = self.browser.eval_on_target(same_url_tab, "history.length")
            self.browser.eval_on_target(typed_tab, "document.getElementById('user-input').value = 'precious-user-draft'")
            typed_hist_before = self.browser.eval_on_target(typed_tab, "history.length")

            # Keep foreground tab active before running trace
            self.browser.cdp("Target.activateTarget", {"targetId": self.seed_target_id})
            tabs_before = self._page_target_ids()

            # 1. Trace on redirecting URL (`/redirect-to-home` -> `/`) while user tabs exist
            res = self._run_while_watching_foreground(
                lambda: trace.run([f"{self.server.base_url}/redirect-to-home", "--reload"], ctx)
            )
            self.assertEqual(res.status, OK, f"trace failed: {res.to_text()}")

            # Summary names layout shift and exact culprit element(s) including hero-wrap
            self.assertIn("layout_shift:", res.message)
            self.assertNotEqual(res.data.get("cls"), "n/a")
            self.assertGreater(float(res.data["cls"]), 0.05, f"Expected planted CLS > 0.05, got {res.data['cls']}")
            culprits = res.data.get("layout_shift_culprits") or []
            self.assertIn("DIV id='hero-wrap'", culprits)
            self.assertEqual(culprits, ["DIV id='hero-wrap'", "DIV id='above-fold'"])

            # Exactly one ~320ms top-level long task is reported and names plantedLongTask + URL
            self.assertIn("long_tasks:", res.message)
            self.assertIn("plantedLongTask", res.message)
            long_tasks = res.data.get("long_tasks") or []
            tasks_300 = [t for t in long_tasks if 250.0 <= t["duration_ms"] <= 600.0]
            self.assertEqual(len(tasks_300), 1, f"Expected exactly 1 ~320ms long task, got {long_tasks}")
            self.assertEqual(tasks_300[0].get("function"), "plantedLongTask")
            self.assertIn("plantedLongTask", tasks_300[0].get("detail", ""))
            self.assertTrue(tasks_300[0].get("url", "").startswith(self.server.base_url))

            trace_file = Path(res.data["trace"])
            self.assertTrue(trace_file.is_file())
            self.assertEqual(trace_file.stat().st_mode & 0o777, 0o600)

            # User tabs on same URL and typed draft tab are completely untouched
            self.assertEqual(self.browser.eval_on_target(same_url_tab, "document.body.dataset.userOwned"), "yes")
            self.assertEqual(self.browser.eval_on_target(same_url_tab, "history.length"), same_hist_before)
            self.assertEqual(self.browser.eval_on_target(typed_tab, "document.getElementById('user-input').value"), "precious-user-draft")
            self.assertEqual(self.browser.eval_on_target(typed_tab, "history.length"), typed_hist_before)
            self.assertEqual(self._page_target_ids(), tabs_before)

            # 2. Trace with `--ab` interaction keeps foreground tab visible and leaves no ~/.agent-browser files behind
            res_ab = self._run_while_watching_foreground(
                lambda: trace.run([f"{self.server.base_url}/", "--ab", "click #interact-btn"], ctx)
            )
            self.assertEqual(res_ab.status, OK, f"trace --ab failed: {res_ab.to_text()}")
            self.assertEqual(self._page_target_ids(), tabs_before)
            ab_dir = Path.home() / ".agent-browser"
            if ab_dir.is_dir():
                leftover = list(ab_dir.glob("bx-trace-perf-test-*"))
                self.assertEqual(leftover, [], f"Leftover agent-browser session files: {leftover}")

            # 3. Verify cd4a.config.json containment: _build_plugin_env writes private 0700 dir with exact wsEndpoint & filesystemRoot
            tmp_plugin = lh.ident_tmp_dir(ctx) / "test-cd4a-cfg"
            try:
                env_map = trace._build_plugin_env(ctx, tmp_plugin)
                self.assertEqual(env_map["CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS"], "1")
                self.assertEqual(env_map["CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS"], "1")
                cfg_file = Path(env_map["PLUGIN_DATA"]) / "cd4a.config.json"
                self.assertTrue(cfg_file.is_file())
                self.assertEqual(cfg_file.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(cfg_file.stat().st_mode & 0o777, 0o600)
                cfg_obj = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(cfg_obj["wsEndpoint"], ctx.ws_url)
                self.assertFalse(cfg_obj["usageStatistics"])
                self.assertFalse(cfg_obj["performanceCrux"])
                self.assertEqual(cfg_obj["filesystemRoot"], [str(ctx.reports_dir.resolve())])
            finally:
                import shutil
                shutil.rmtree(tmp_plugin, ignore_errors=True)

            # 4. N1: Fail-closed --ab allowlist rejects cookies clear, eval, storage, option-value tricks before anything runs
            self.browser.cdp(
                "Storage.setCookies",
                {"cookies": [{"name": "bank_sid", "value": "precious-bank-cookie", "url": "https://bank.example/"}]},
            )
            for forbidden_ab in (
                "cookies clear",
                "eval document.cookie",
                "storage local clear",
                "network requests",
                "set offline on",
                "tab list",
                "session list",
                "close",
                "batch 'click #interact-btn'",
                "--selector click cookies clear",
                "--timeout click eval 1",
                "wait --fn alert(1)",
                "click #interact-btn --new-tab",
            ):
                res_bad_ab = trace.run([f"{self.server.base_url}/", "--ab", forbidden_ab], ctx)
                self.assertEqual(res_bad_ab.status, USAGE, f"Expected USAGE for --ab {forbidden_ab!r}, got {res_bad_ab.to_text()}")
            self.assertEqual(self._page_target_ids(), tabs_before)
            cookies_now = {c["name"]: c["value"] for c in (self.browser.cdp("Storage.getCookies").get("cookies") or [])}
            self.assertEqual(cookies_now.get("bank_sid"), "precious-bank-cookie")
            self.assertEqual(cookies_now.get("bx_sentinel_cookie"), "alive-cookie-456")

            # 5. N4: Unrelated concurrent Chrome launch during trace does NOT fail the trace
            unrelated_browser: DisposableIdentityBrowser | None = None

            def launch_unrelated() -> None:
                nonlocal unrelated_browser
                time.sleep(0.4)
                unrelated_browser = DisposableIdentityBrowser()
                unrelated_browser.start()

            t_unrel = threading.Thread(target=launch_unrelated)
            t_unrel.start()
            try:
                res_conc_trace = trace.run([f"{self.server.base_url}/"], ctx)
                self.assertEqual(res_conc_trace.status, OK, f"Trace failed on unrelated browser launch: {res_conc_trace.to_text()}")
            finally:
                t_unrel.join(timeout=15.0)
                if unrelated_browser is not None:
                    unrelated_browser.stop()

            # 6. N9: Script-less long tasks are reported, and navigation timeout is configurable
            res_layout = trace.run([f"{self.server.base_url}/layout-only"], ctx)
            self.assertEqual(res_layout.status, OK, f"layout-only trace failed: {res_layout.to_text()}")
            layout_lts = res_layout.data.get("long_tasks") or []
            self.assertGreaterEqual(len(layout_lts), 1, f"Expected script-less long task on /layout-only, got {layout_lts}")
            self.assertEqual(layout_lts[0]["name"], "RunTask")

            reports_before_to = set(self.browser.reports_dir.iterdir())
            res_nav_to = trace.run([f"{self.server.base_url}/slow?delay=3500", "--timeout", "1"], ctx)
            self.assertEqual(res_nav_to.status, NOT_READY)
            self.assertEqual(set(self.browser.reports_dir.iterdir()), reports_before_to)

            self._assert_sentinels_intact()
        finally:
            self.browser.cdp("Target.closeTarget", {"targetId": same_url_tab})
            self.browser.cdp("Target.closeTarget", {"targetId": typed_tab})


if __name__ == "__main__":
    unittest.main()
