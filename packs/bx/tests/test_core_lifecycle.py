import asyncio
import json
import os
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

from test_core_support import APP, BX, SCRIPTS, BxCase, free_port

from bxlib import cdp, contract, ensure as ens, lease as ls, proc, registry
from bxlib.contract import Identity


def pages(port):
    return {t["id"] for t in cdp.page_targets(port)}


class RecordingCalls:
    """Test double: records every outbound CDP method with its params, then forwards to the real call."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.real = cdp.Browser.call

    def __enter__(self):
        rec = self

        async def call(browser, method, params=None, session=None, timeout=None):
            rec.calls.append((method, params or {}))
            return await rec.real(browser, method, params, session, timeout)
        self.patch = mock.patch.object(cdp.Browser, "call", call)
        self.patch.start()
        return self

    def __exit__(self, *a):
        self.patch.stop()

    def methods(self):
        return [m for m, _ in self.calls]


class LifecycleTests(BxCase):
    def test_up_is_idempotent_and_concurrent_ups_make_one_browser(self):
        ident = self.add_identity("conc")
        with mock.patch.object(ens.subprocess, "Popen", wraps=ens.subprocess.Popen) as popen:
            code, first = self.bxj("up", "conc")  # child process: recording is done in-process below
        self.assertEqual(code, 0, first)
        self.bx("down", "conc", "--force")
        popens = [subprocess.Popen([sys.executable, str(BX), "up", "conc", "--json"], env=self.env,
                                   stdout=subprocess.PIPE, text=True) for _ in range(2)]
        outs = [json.loads(p.communicate(timeout=120)[0]) for p in popens]
        self.assertEqual([o["status"] for o in outs], ["OK", "OK"])
        self.assertEqual(sorted(o["data"]["state"] for o in outs), ["launched", "ready"])
        self.assertEqual(len({p for p, _ in proc.listeners(ident["port"])}), 1)
        self.assertEqual(outs[0]["data"]["pid"], outs[1]["data"]["pid"])
        code, again = self.bxj("up", "conc")
        self.assertEqual((code, again["data"]["state"]), (0, "ready"))
        code, st = self.bxj("status", "conc")
        info = st["data"]["identities"][0]
        self.assertTrue(info["exe_match"] and info["data_dir_match"])
        code, out = self.bx("ids")
        self.assertIn("conc ai conc@example.test", out)
        self.assertTrue(out.endswith("ready"))

    def test_launch_flags_are_safe_and_page_creation_is_background(self):
        ident = self.add_identity("flags")
        seen = []
        real = subprocess.Popen

        def spy(argv, *a, **k):
            seen.append(list(argv))
            return real(argv, *a, **k)
        real_pages = cdp.Browser.pages
        calls = {"n": 0}

        async def zero_pages_once(self):  # force the "no page target" branch of ensure
            calls["n"] += 1
            return [] if calls["n"] == 1 else await real_pages(self)
        with mock.patch.object(ens.subprocess, "Popen", spy), mock.patch.object(cdp.Browser, "pages", zero_pages_once), \
                RecordingCalls() as rec:
            code, out = self.main_inproc("up", "flags")
        self.assertEqual(code, 0, out)
        browser = [a for a in seen if a and a[0] == proc.app_exe(ident["app"])]
        self.assertEqual(len(browser), 1, f"exactly one browser invocation among {len(seen)} spawns")
        flat = " ".join(browser[0])
        self.assertIn("--remote-debugging-port=", flat)
        # verified disposable test launch: mock keychain required; the other automation flags stay forbidden
        self.assertIn("--use-mock-keychain", flat)
        for forbidden in ("--password-store=basic", "--enable-automation"):
            self.assertNotIn(forbidden, flat)
        for m in ("Runtime.enable", "Network.enable", "Page.enable", "Target.activateTarget"):
            self.assertNotIn(m, rec.methods())
        creates = [p for m, p in rec.calls if m == "Target.createTarget"]
        self.assertEqual(len(creates), 1, creates)
        self.assertEqual((creates[0].get("background"), creates[0].get("newWindow")), (True, True))
        self.assertIn("SystemInfo.getProcessInfo", rec.methods())  # identity proven on the action connection

    def test_real_identity_launch_never_uses_mock_keychain(self):
        """The non-test branch (a real signed-in identity) must keep the real keychain and stay a background `open`."""
        ident = Identity(slug="real", cls="personal", email="real@example.test", app=APP,
                         user_data_dir=str(type(self).root / "prof-real"), port=free_port(type(self).taken))
        runs = []
        with mock.patch.object(ens.subprocess, "run", lambda argv, *a, **k: runs.append(list(argv))), \
                mock.patch.object(ens.subprocess, "Popen", side_effect=AssertionError("no direct spawn for real")):
            ens._launch(ident, headless=False)
        self.assertEqual(len(runs), 1)
        flat = " ".join(runs[0])
        self.assertTrue(flat.startswith("open -n -g -a"), flat)
        for forbidden in ("--use-mock-keychain", "--password-store=basic", "--enable-automation", "--headless"):
            self.assertNotIn(forbidden, flat)

    def test_lease_is_created_once_reused_and_background(self):
        ident = self.add_identity("lease")
        self.bx_ok("up", "lease")
        before = pages(ident["port"])
        with RecordingCalls() as rec:
            code, out = self.main_inproc("open", "lease", f"{self.base}/ok", "--json")
        a = json.loads(out)
        self.assertEqual(code, 0, a)
        self.assertEqual(a["data"]["how"], "created")
        creates = [p for m, p in rec.calls if m == "Target.createTarget"]
        self.assertEqual([p.get("background") for p in creates], [True])
        for m in ("Runtime.enable", "Network.enable", "Page.enable", "Target.activateTarget"):
            self.assertNotIn(m, rec.methods())
        target = a["data"]["target"]
        self.assertNotIn(target, before)
        code, b = self.bxj("open", "lease", f"{self.base}/rows")
        self.assertEqual((b["data"]["how"], b["data"]["target"]), ("reused", target))
        self.assertEqual(pages(ident["port"]), before | {target})
        code, c = self.bxj("open", "lease", f"{self.base}/ok", "--lease", "side")
        self.assertNotEqual(c["data"]["target"], target)
        code, out = self.bx("release", "lease", "--lease", "side", "--close")
        self.assertIn("tab closed", out)
        self.assertNotIn(c["data"]["target"], pages(ident["port"]))

    def test_lease_is_invalidated_after_browser_restart(self):
        ident = self.add_identity("restart")
        code, a = self.bxj("open", "restart", f"{self.base}/ok")
        self.assertEqual(code, 0, a)
        first = cdp.version_info(ident["port"])["webSocketDebuggerUrl"]
        self.bx_ok("down", "restart", "--force")
        self.bx_ok("up", "restart")
        second = cdp.version_info(ident["port"])["webSocketDebuggerUrl"]
        self.assertNotEqual(cdp.instance_id(first), cdp.instance_id(second))
        code, out = self.bx("handoff", "restart", "--success", "x", "--wait", "1")
        self.assertEqual(code, contract.EXIT[contract.LEASE_GONE], out)
        # a continuation read (no URL) must not silently swap tabs
        n_pages = len(pages(ident["port"]))
        code, out = self.bx("read", "restart", "--row", "x")
        self.assertEqual(code, contract.EXIT[contract.LEASE_GONE], out)
        self.assertEqual(len(pages(ident["port"])), n_pages, "a continuation read must not create a tab")
        # an explicit navigation renews, visibly
        code, b = self.bxj("read", "restart", f"{self.base}/ok")
        self.assertEqual(b["data"]["lease_how"], "renewed")
        self.assertIn("lease tab renewed", b["message"])

    def test_down_respects_policy_and_waits_for_the_process(self):
        ident = self.add_identity("pol")
        code, up = self.bxj("up", "pol")
        pid = up["data"]["pid"]
        code, out = self.bx("down", "pol")
        self.assertEqual(code, contract.EXIT[contract.POLICY_DENIED], out)
        self.bx_ok("down", "pol", "--force")
        self.assertFalse(proc.alive(pid), "down returns only after the verified process exited")
        self.assertIn("already down", self.bx("down", "pol", "--force")[1])

    def test_down_aborts_when_the_browser_behind_the_port_changed(self):
        ident = self.add_identity("swap")
        code, up = self.bxj("up", "swap")
        real_pid = up["data"]["pid"]
        probe = ens.probe(contract.Identity(**ident))
        wrong = ens.Probe(ens.READY, real_pid + 1, probe.ws_url, probe.instance_id)  # "verified" another pid
        with mock.patch.object(ens, "probe", return_value=wrong):
            code, out = self.main_inproc("down", "swap", "--force")
        self.assertEqual(code, contract.EXIT[contract.WRONG_IDENTITY], out)
        self.assertTrue(proc.alive(real_pid), "Browser.close must not reach a browser that was not verified")
        self.assertTrue(cdp.version_info(ident["port"]))

    def test_unknown_enumeration_never_creates_deletes_or_invalidates(self):
        ident = self.add_identity("unk")
        code, a = self.bxj("open", "unk", f"{self.base}/ok")
        self.assertEqual(code, 0, a)
        before = pages(ident["port"])
        lease_files = sorted((self.root / "state" / "unk" / "leases").glob("*.json"))
        boom = mock.AsyncMock(side_effect=cdp.CdpError("getTargets timed out"))
        with mock.patch.object(cdp.Browser, "pages", boom), RecordingCalls() as rec:
            code, out = self.main_inproc("open", "unk", f"{self.base}/rows")
            self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
            code, out = self.main_inproc("up", "unk")
            self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
        self.assertNotIn("Target.createTarget", rec.methods())
        self.assertNotIn("Target.closeTarget", rec.methods())
        self.assertEqual(pages(ident["port"]), before)
        self.assertEqual(sorted((self.root / "state" / "unk" / "leases").glob("*.json")), lease_files)

    def test_status_marks_a_closed_tab_stale(self):
        ident = self.add_identity("stat")
        code, a = self.bxj("open", "stat", f"{self.base}/ok")
        code, st = self.bxj("status", "stat")
        self.assertTrue(st["data"]["identities"][0]["leases"][0].endswith(":live"))
        info = cdp.version_info(ident["port"])
        cdp.browser_call = getattr(cdp, "browser_call", None)

        async def close():
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                await b.call("Target.closeTarget", {"targetId": a["data"]["target"]})
                for _ in range(100):  # closeTarget can return before Chrome destroys the target: wait (<= 5 s)
                    if a["data"]["target"] not in {t["targetId"] for t in await b.pages()}:
                        return
                    await asyncio.sleep(0.05)
                raise AssertionError("the target was not destroyed within 5 s")
        asyncio.run(close())
        code, st = self.bxj("status", "stat")
        self.assertTrue(st["data"]["identities"][0]["leases"][0].endswith(":stale"), st)

    def test_two_releases_never_close_the_last_page(self):
        ident = self.add_identity("last")
        for name in ("a", "b"):
            self.bx_ok("open", "last", f"{self.base}/ok", "--lease", name)
        info = cdp.version_info(ident["port"])
        leases = {l.name: l.target_id for l, _ in ls_all("last")}

        async def trim():  # leave exactly the two leased pages
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                for t in await b.pages():
                    if t["targetId"] not in leases.values():
                        await b.call("Target.closeTarget", {"targetId": t["targetId"]})
        asyncio.run(trim())
        self.assertEqual(pages(ident["port"]), set(leases.values()))
        procs = [subprocess.Popen([sys.executable, str(BX), "release", "last", "--lease", n, "--close"], env=self.env,
                                  stdout=subprocess.PIPE, text=True) for n in ("a", "b")]
        outs = [p.communicate(timeout=60)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0], outs)
        self.assertEqual(len(pages(ident["port"])), 1, outs)
        self.assertTrue(any("kept: last page" in o for o in outs), outs)

    def test_concurrent_opens_on_one_lease_are_serialized(self):
        self.add_identity("ser")
        self.bx("open", "ser", f"{self.base}/ok")
        procs = [subprocess.Popen([sys.executable, str(BX), "open", "ser", f"{self.base}{path}", "--json"],
                                  env=self.env, stdout=subprocess.PIPE, text=True) for path in ("/rows", "/editions")]
        outs = [json.loads(p.communicate(timeout=60)[0]) for p in procs]
        for o, path in zip(outs, ("/rows", "/editions")):
            self.assertEqual(o["status"], "OK", o)
            self.assertTrue(o["data"]["url"].endswith(path), o)  # each answers for its own navigation

    def test_stale_update_never_overwrites_a_newer_lease(self):
        self.add_identity("gen")
        code, a = self.bxj("open", "gen", f"{self.base}/ok")
        (lease, gen), = ls_all("gen")
        held = ls.Held(lease, gen, "reused", None)
        with ls.lease_lock("gen", "main"):
            self.assertTrue(ls.drop("gen", "main"))
            newer = contract.Lease("gen", ls.raw_run(), "main", "T" * 32, lease.instance_id, time.time())
            ls.create(newer)
            self.assertFalse(ls.update_url(held, "http://x/"))
            self.assertEqual(ls.load("gen", "main")[0].target_id, "T" * 32)
        # no two writers share a temp file
        self.assertEqual([p.name for p in (self.root / "state" / "gen" / "leases").iterdir() if p.suffix == ".tmp"], [])

    def test_lease_keys_do_not_collide_and_files_are_validated(self):
        keys = {ls.owner_key(ls.owner_of("s", n, r)) for r, n in (("r", "x--y"), ("r--x", "y"), ("r", "x"), ("r.x", "y"),
                                                                    ("r-x", "y"))}
        self.assertEqual(len(keys), 5)
        from bxlib import driver
        a = contract.Lease("s", "r", "part.1", "T1", "inst", 0)
        b = contract.Lease("s", "r", "part-1", "T1", "inst", 0)
        i = contract.Identity("s", "ai", "s@example.test", "/x.app", "/tmp/p", 9500)
        self.assertNotEqual(driver.session_name(i, a), driver.session_name(i, b))
        self.add_identity("keys")
        path = ls._path("keys", "main")
        path.write_text(json.dumps({"owner": ["keys", "other-run", "main"], "gen": 1,
                                    "lease": {"slug": "keys", "run": "other-run", "name": "main", "target_id": "T",
                                              "instance_id": "i", "created_at": 0, "url": ""}}))
        with self.assertRaises(registry.BxError):
            ls.load("keys", "main")  # a file under another owner's name is rejected, never adopted

    def test_launch_inflight_is_never_dispatched_twice(self):
        ident = contract.Identity(**self.add_identity("infl"))
        rec = registry.ident_dir("infl") / "launch.json"
        rec.write_text(json.dumps({"at": time.time(), "port": ident.port}))  # a holder died after dispatching
        with mock.patch.object(ens, "LAUNCH_WAIT", 6.0), mock.patch.object(
                ens, "_launch", side_effect=AssertionError("second dispatch")):
            with self.assertRaises(registry.BxError) as ctx:
                ens.ensure_process_locked(ident)
        self.assertEqual(ctx.exception.result.status, contract.ERROR)
        self.assertIn("produced no process", ctx.exception.result.message)
        # the window passed with no process: proved, so the next ensure may dispatch (and clears the old receipt)
        launches = []
        with mock.patch.object(ens, "_launch", side_effect=lambda *a: launches.append(a)), \
                mock.patch.object(ens, "LAUNCH_WAIT", 0.5):
            with self.assertRaises(registry.BxError):
                ens.ensure_process_locked(ident)
        self.assertEqual(len(launches), 1)

    def test_launch_receipt_lifecycle(self):
        ident = contract.Identity(**self.add_identity("rcpt"))
        rec = registry.ident_dir("rcpt") / "launch.json"
        # uncertain timeout (running without CDP): the receipt is KEPT so nobody launches blindly
        rec.write_text(json.dumps({"at": time.time(), "port": ident.port}))
        stuck = ens.Probe(ens.RUNNING_NO_CDP_S, 1, detail="stuck")
        with mock.patch.object(ens, "probe", return_value=stuck), mock.patch.object(ens, "LAUNCH_WAIT", 0.6):
            with self.assertRaises(registry.BxError):
                ens.ensure_process_locked(ident)
        self.assertTrue(rec.exists())
        rec.unlink()
        # a ready browser ends any receipt, including one left by a dead holder
        self.bx_ok("up", "rcpt")
        rec.write_text(json.dumps({"at": time.time(), "port": ident.port}))
        code, out = self.bxj("up", "rcpt")
        self.assertEqual((code, out["data"]["state"]), (0, "ready"))
        self.assertFalse(rec.exists())

    def test_release_close_that_is_not_confirmed_is_never_reported_closed(self):
        ident = self.add_identity("pend")
        for name in ("a", "b"):
            self.bx_ok("open", "pend", f"{self.base}/ok", "--lease", name)
        leases = {l.name: l.target_id for l, _ in ls_all("pend")}
        info = cdp.version_info(ident["port"])

        async def trim():  # leave exactly the two leased pages
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                for t in await b.pages():
                    if t["targetId"] not in leases.values():
                        await b.call("Target.closeTarget", {"targetId": t["targetId"]})
        asyncio.run(trim())
        real_pages = cdp.Browser.pages

        async def sticky(self):  # the closed target stays listed (pending destruction)
            return await real_pages(self)
        real_call = cdp.Browser.call
        closed = []

        async def swallow(self, method, params=None, session=None, timeout=None):
            if method == "Target.closeTarget":
                closed.append(params["targetId"])
                return {"success": True}  # acknowledged, but the page stays alive
            return await real_call(self, method, params, session, timeout)
        with mock.patch.object(cdp.Browser, "call", swallow):
            code, out = self.main_inproc("release", "pend", "--lease", "a", "--close")
            self.assertEqual(code, 0, out)
            self.assertIn("not confirmed", out)
            self.assertNotIn("tab closed", out)
            code, out = self.main_inproc("release", "pend", "--lease", "b", "--close")
        self.assertIn("kept: last page", out, "the pending page is excluded from the count")
        self.assertEqual(closed, [leases["a"]])


def ls_all(slug):
    return ls.all_leases(slug)


class PerfWiringTests(BxCase):
    def stub_perf(self, calls):
        ctx_mod = types.ModuleType("bxlib.perf.context")

        class PerfContext:
            def __init__(self, identity, ws_url, port, reports_dir):
                self.identity, self.ws_url, self.port, self.reports_dir = identity, ws_url, port, reports_dir
        ctx_mod.PerfContext = PerfContext
        lh = types.ModuleType("bxlib.perf.lh")
        lh.run = lambda argv, ctx: (calls.append((argv, ctx)), contract.Result(contract.OK, "stub"))[1]
        return {"bxlib.perf.context": ctx_mod, "bxlib.perf.lh": lh}

    def test_missing_module_is_dep_missing(self):
        self.add_identity("perfm")
        with mock.patch.dict(sys.modules, {"bxlib.perf.lh": None}):  # the import fails
            code, out = self.main_inproc("lh", "perfm", f"{self.base}/ok")
        self.assertEqual(code, contract.EXIT[contract.DEP_MISSING], out)
        self.assertIn("perf module failed to load", out)

    def test_dispatch_is_attach_only(self):
        ident = self.add_identity("perfa")
        calls = []
        with mock.patch.dict(sys.modules, self.stub_perf(calls)), \
                mock.patch.object(ens, "_launch", side_effect=AssertionError("launched")), \
                mock.patch.object(ens, "_patch_restore", side_effect=AssertionError("patched")), \
                RecordingCalls() as rec:
            code, out = self.main_inproc("lh", "perfa", f"{self.base}/ok", "--mode", "retained")
            self.assertNotEqual(code, 0, out)
            self.assertEqual(calls, [], "the backend must not run without a ready browser")
            self.assertFalse(proc.listeners(ident["port"]))
            self.assertNotIn("Target.createTarget", rec.methods())
        self.bx_ok("up", "perfa")
        with mock.patch.dict(sys.modules, self.stub_perf(calls)):
            code, out = self.main_inproc("lh", "perfa", f"{self.base}/ok", "--mode", "retained")
        self.assertEqual((code, out), (0, "OK stub"))
        argv, ctx = calls[0]
        self.assertEqual(argv, [f"{self.base}/ok", "--mode", "retained"])
        self.assertEqual(ctx.port, ident["port"])
        self.assertTrue(ctx.ws_url.startswith(f"ws://127.0.0.1:{ident['port']}/devtools/browser/"))


if __name__ == "__main__":
    unittest.main()
