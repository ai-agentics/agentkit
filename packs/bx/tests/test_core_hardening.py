"""Record boundaries, handoff locking, the ab fail-closed boundary, process facts, clipping and latency knobs."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from test_core_support import BX, SCRIPTS, BxCase

from bxlib import cdp, contract, driver, ensure as ens, lease as ls, proc, read as rd, registry
from test_core_lifecycle import RecordingCalls


def in_thread(fn):
    """Run a coroutine function in its own thread and loop (the caller is already inside an event loop)."""
    t = threading.Thread(target=lambda: asyncio.run(fn()))
    t.start()
    t.join(30)


class RecordTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("rec")
        cls.bx_ok("up", "rec")
    def read(self, path, *args):
        return self.bx("read", "rec", f"{self.base}{path}", *args)

    def test_sibling_records_of_mixed_types_are_separate_records(self):
        code, out = self.read("/mixed", "--row", "Wanted")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("Wanted A", out)
        self.assertIn("without a provable record", out)  # the card beside the list item has no record of its own
        self.assertIn("--within", out)

    def test_compact_div_records_do_not_share_values(self):
        code, out = self.read("/divrecords", "--row", "Wanted", "--value-after", r"^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)
        code, out = self.read("/divrecords", "--row", "Wanted", "--value-after", r"^Kindle$")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)  # a cell is its own record: label outside it
        # conservative: a cell of a div card is the smallest repeated sibling, so the label is outside "its" record
        code, out = self.read("/divrecords", "--row", "Other", "--value-after", r"^Paperback$")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)

    def test_scope_and_breaks_follow_the_rendered_tree(self):
        code, out = self.read("/hidden", "--within", "section article", "--row", "Hidden")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)  # a scope under a hidden ancestor is not visible
        code, out = self.read("/hiddenbr", "--row", "Wanted", "--value-after", r"^Paperback$")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)  # a hidden <br> is not a line break
        code, out = self.read("/hiddenbr", "--row", "Wanted", "--value-after", r"Paperback")
        self.assertEqual(out, "OK Draft")  # the visible <br> after it is

    def test_clipping_keeps_code_points_and_original_byte_totals(self):
        code, out = self.read("/emoji", "--row", "EMOJIROW", "--max-bytes", "32")
        self.assertEqual(code, 0, out)
        out.encode("utf-8")  # valid UTF-8, no lone surrogate
        code, data = self.bxj("read", "rec", f"{self.base}/emoji", "--row", "EMOJIROW", "--max-bytes", "32")
        self.assertTrue(data["data"]["truncated"])
        self.assertLessEqual(len(data["data"]["rows"][0].encode()), 32)
        self.assertEqual(data["data"]["total_bytes"], len("EMOJIROW ".encode()) + 50 * 4)
        self.assertIn(f"…[+{data['data']['total_bytes'] - len(data['data']['rows'][0].split('…')[0].encode())}]",
                      data["data"]["rows"][0])
        code, data = self.bxj("read", "rec", f"{self.base}/bigrow", "--row", "BIGROW", "--max-bytes", "40")
        self.assertGreater(data["data"]["total_bytes"], 4900)
        self.assertIn(f"…[+{data['data']['total_bytes'] - len(data['data']['rows'][0].split('…')[0].encode())}]",
                      data["data"]["rows"][0])
        self.assertLessEqual(len(data["data"]["title"]), 200)  # page-derived metadata is bounded apart
        self.assertLess(len(json.dumps(data).encode()), 2500)

    def test_empty_but_present_options_are_still_present(self):
        code, out = self.read("/ok", "--grep", "x", "--row", "")
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)
        code, out = self.read("/ok", "--grep", "", "--value-after", "x")
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)

    def test_wrong_account_with_expect_is_decided_without_the_grace(self):
        t0 = time.monotonic()
        code, out = self.read("/editions", "--expect", "Count, Treat", "--account", "NOT-THERE")
        fast = time.monotonic() - t0
        self.assertEqual(code, contract.EXIT[contract.WRONG_ACCOUNT], out)
        code, out = self.read("/editions", "--account", "NOT-THERE", "--account-grace-ms", "50")
        self.assertEqual(code, contract.EXIT[contract.WRONG_ACCOUNT], out)
        t1 = time.monotonic()
        code, out = self.read("/editions", "--account", "NOT-THERE", "--account-grace-ms", "1500")
        slow = time.monotonic() - t1
        self.assertGreater(slow, fast + 0.8, (fast, slow))  # the grace applies only without --expect

    def test_deadlines_shrink_to_the_remaining_wait(self):
        seen = []

        class B:
            async def attach(self, t):
                return "s"

            async def detach(self, s):
                pass

            async def call(self, *a, **k):
                return {}

            async def evaluate(self, sid, expr, timeout=None, render_timeout_ms=None):
                seen.append((timeout, render_timeout_ms))
                return {"kind": "state", "href": "https://a.test/", "title": "t", "ready": "loading", "login": False}
        ident = contract.Identity("s", "ai", "s@example.test", "/x.app", "/tmp/p", 9500)
        res = asyncio.run(rd.read_work(B(), "T", ident, rd.ReadOpts(wait_ms=1200)))
        self.assertEqual(res.status, contract.NOT_READY)
        self.assertTrue(all(r is not None and r <= 1500 and t <= 3 for t, r in seen), seen)


class HandoffLockTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("hl")
        cls.bx_ok("up", "hl")
    def start_handoff(self, lease, *args, notify="true"):
        env = {**self.env, "BX_NOTIFY_CMD": notify}
        return subprocess.Popen([sys.executable, str(BX), "handoff", "hl", "--lease", lease, *args, "--json"], env=env,
                                stdout=subprocess.PIPE, text=True)

    def wait_waiting(self, p, lease):
        time.sleep(3)  # phase 1 (sample + notify) is long done; the handoff polls without the lease lock
        self.assertIsNone(p.poll())

    def test_waiting_handoff_does_not_block_open_or_release(self):
        self.bx("open", "hl", f"{self.base}/signin", "--lease", "w1")
        p = self.start_handoff("w1", "--wait", "40")
        self.wait_waiting(p, "w1")
        t0 = time.monotonic()
        code, out = self.bx("open", "hl", f"{self.base}/signin?again=1", "--lease", "w1")  # same lease, not LOCKED
        self.assertEqual(code, contract.EXIT[contract.AUTH_REQUIRED], out)
        self.assertLess(time.monotonic() - t0, 20)
        code, out = self.bx("release", "hl", "--lease", "w1", "--close")  # cancel from outside
        self.assertEqual(code, 0, out)
        res = json.loads(p.communicate(timeout=30)[0])
        self.assertEqual(res["status"], contract.LEASE_GONE, res)

    def test_replaced_lease_is_lease_gone_and_bare_handoff_sees_the_transition(self):
        self.bx("open", "hl", f"{self.base}/signin", "--lease", "w2")
        p = self.start_handoff("w2", "--wait", "40")  # bare: no --success/--account
        self.wait_waiting(p, "w2")
        info = cdp.version_info(self.ident["port"])
        (lease, _), = [x for x in ls.all_leases("hl") if x[0].name == "w2"]

        async def human():
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                sid = await b.attach(lease.target_id)
                await b.call("Page.navigate", {"url": f"{self.base}/ok"}, sid)
        asyncio.run(human())
        res = json.loads(p.communicate(timeout=30)[0])
        self.assertEqual(res["status"], "OK", res)  # observed sign-in URL -> non-sign-in URL
        self.assertIn("signed in", res["message"])

    def test_bare_handoff_without_a_sign_in_page_is_not_ready_and_silent(self):
        self.bx("open", "hl", f"{self.base}/ok", "--lease", "w3")
        log = self.root / "w3.log"
        rec = self.root / "w3.sh"
        rec.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n')
        rec.chmod(0o755)
        code, out = self.bx("handoff", "hl", "--lease", "w3", env={"BX_NOTIFY_CMD": str(rec)})
        self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
        self.assertFalse(log.exists())


class AbBoundaryTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("abb")
        cls.bx_ok("up", "abb")
        cls.bx("open", "abb", f"{cls.base}/ok")

    def test_failed_bind_and_concurrent_blank_tab_close_nothing(self):
        info = cdp.version_info(self.ident["port"])
        blank = {}

        async def make_blank():
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                blank["id"] = (await b.call("Target.createTarget", {"url": "about:blank", "background": True}))["targetId"]
        real_find = driver.find_agent_browser

        def failing_bind_env():
            in_thread(make_blank)  # a blank tab appears while the bind is in progress
            return None  # and the bind then fails (DEP_MISSING)
        with mock.patch.object(driver, "find_agent_browser", failing_bind_env), RecordingCalls() as rec:
            code, out = self.main_inproc("ab", "abb", "--", "get", "title")
        self.assertEqual(code, contract.EXIT[contract.DEP_MISSING], out)
        self.assertNotIn("Target.closeTarget", rec.methods(), "bx never closes a tab it has no receipt for")
        self.assertIn(blank["id"], {t["id"] for t in cdp.page_targets(self.ident["port"])})

    def test_successful_ab_closes_no_tab(self):
        if driver.find_agent_browser() is None:
            self.skipTest("agent-browser 0.45.0 unavailable")
        info = cdp.version_info(self.ident["port"])
        sentinel = {}

        async def make():
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                sentinel["id"] = (await b.call("Target.createTarget", {"url": "about:blank", "background": True}))["targetId"]
        real_bind = driver.bind

        def bind_with_concurrent_tab(*a, **k):
            in_thread(make)  # introduced DURING the bind
            return real_bind(*a, **k)
        with mock.patch.object(driver, "bind", bind_with_concurrent_tab), RecordingCalls() as rec:
            code, out = self.main_inproc("ab", "abb", "--", "get", "url")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Target.closeTarget", rec.methods())
        self.assertIn(sentinel["id"], {t["id"] for t in cdp.page_targets(self.ident["port"])})


class PerfEndpointTests(BxCase):
    def test_probed_and_connected_instance_must_match_and_the_connection_url_is_passed(self):
        import types
        ident = self.add_identity("pe")
        self.bx_ok("up", "pe")
        got = []
        ctx_mod = types.ModuleType("bxlib.perf.context")
        from dataclasses import dataclass, field
        from pathlib import Path

        @dataclass
        class PerfContext:
            identity: object
            ws_url: str
            port: int
            reports_dir: Path
            instance_id: str = ""
        ctx_mod.PerfContext = PerfContext
        lh = types.ModuleType("bxlib.perf.lh")
        lh.run = lambda argv, ctx: (got.append(ctx), contract.Result(contract.OK, "stub"))[1]
        mods = {"bxlib.perf.context": ctx_mod, "bxlib.perf.lh": lh}
        with mock.patch.dict(sys.modules, mods):
            code, out = self.main_inproc("lh", "pe", f"{self.base}/ok")
            self.assertEqual(code, 0, out)
            ctx = got[0]
            live = cdp.version_info(ident["port"])["webSocketDebuggerUrl"]
            self.assertEqual(ctx.ws_url, live)
            self.assertEqual(ctx.instance_id, cdp.instance_id(live))
            # the probe saw another instance than the one the connection reaches: nothing runs
            real = ens.probe(contract.Identity(**ident))
            stale = ens.Probe(ens.READY, real.pid, real.ws_url, "00000000-0000-0000-0000-000000000000")
            got.clear()
            with mock.patch.object(ens, "probe", return_value=stale):
                code, out = self.main_inproc("lh", "pe", f"{self.base}/ok")
            self.assertEqual(code, contract.EXIT[contract.WRONG_IDENTITY], out)
            self.assertEqual(got, [])


class SocketPeerTests(BxCase):
    def test_websocket_upgrade_redirect_is_never_followed(self):
        hit = []

        async def run():
            async def target(reader, writer):
                hit.append(1)
                writer.close()
            tsrv = await asyncio.start_server(target, "127.0.0.1", 0)
            tport = tsrv.sockets[0].getsockname()[1]
            uuid = "5522fc06-06f9-4f32-a9b7-01bc6432c362"

            async def redirect(reader, writer):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(f"HTTP/1.1 302 Found\r\nLocation: ws://127.0.0.1:{tport}/devtools/browser/{uuid}\r\n"
                             "Content-Length: 0\r\n\r\n".encode())
                await writer.drain()
                writer.close()
            rsrv = await asyncio.start_server(redirect, "127.0.0.1", 0)
            rport = rsrv.sockets[0].getsockname()[1]
            try:
                with self.assertRaises(cdp.CdpError):
                    async with cdp.Browser(f"ws://127.0.0.1:{rport}/devtools/browser/{uuid}", timeout=3):
                        pass
            finally:
                tsrv.close()
                rsrv.close()
        asyncio.run(run())
        self.assertEqual(hit, [], "the redirect target must never be contacted")

    def test_instance_mismatch_and_socket_peer_are_enforced(self):
        ident = self.add_identity("peer")
        code, up = self.bxj("up", "peer")
        pid = up["data"]["pid"]
        info = cdp.version_info(ident["port"])

        async def connect(expected="", **kw):
            async with cdp.VerifiedBrowser(ident["port"], pid, expected_instance=expected, **kw) as b:
                return b.instance
        self.assertEqual(asyncio.run(connect(cdp.instance_id(info["webSocketDebuggerUrl"]))),
                         cdp.instance_id(info["webSocketDebuggerUrl"]))
        with self.assertRaises(cdp.IdentityChanged):
            asyncio.run(connect("00000000-0000-0000-0000-000000000000"))
        with mock.patch.object(proc, "peer_pid", return_value=pid + 1):  # kernel says another process owns the socket
            with self.assertRaises(cdp.IdentityChanged):
                asyncio.run(connect())
        with mock.patch.object(proc, "peer_pid", return_value=None):  # unknown owner is refused, not trusted
            with self.assertRaises(cdp.CdpError):
                asyncio.run(connect())
        self.assertEqual(proc.peer_pid(1, os.getpid()), None)


class ProcFactTests(BxCase):
    def test_only_switches_before_the_terminator_count(self):
        exe = "/x/App"
        self.assertEqual(proc.data_dir_values([exe, "--user-data-dir=/a", "--", "--user-data-dir=/b"]), ["/a"])
        self.assertEqual(proc.data_dir_values([exe, "--", "--user-data-dir=/b"]), [])
        self.assertFalse(proc.is_headless([exe, "--", "--headless"]))
        self.assertTrue(proc.is_headless([exe, "--headless=new"]))

    def test_two_user_data_dirs_are_refused(self):
        mine = self.add_identity("two")
        os.makedirs(self.root / "other-dir", exist_ok=True)
        p = subprocess.Popen([proc.app_exe(contract.Identity(**mine).app), "--headless=new",
                              f"--user-data-dir={self.root / 'other-dir'}", f"--user-data-dir={mine['user_data_dir']}",
                              f"--remote-debugging-port={mine['port']}", "--no-first-run", "--use-mock-keychain"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.spawned.append(p)
        appeared = False
        for _ in range(480):  # generous bound (120 s): the browser may start slowly under load
            if p.poll() is not None:
                self.skipTest("the spawned browser exited before it listened")
            if proc.listeners(mine["port"]):
                appeared = True
                break
            time.sleep(0.25)
        own = proc.verify_owner(contract.Identity(**mine), allow_headless=True)
        self.assertFalse(own.ok, own)  # never authorized, whatever the listener state
        if not appeared:
            self.skipTest("the spawned browser never listened within 120 s; nothing was authorized")
        self.assertEqual(own.code, "wrong_identity", own)

    def test_unreadable_plausible_owner_and_foreign_host_lock_are_unknown(self):
        mine = contract.Identity(**self.add_identity("uk"))
        exe = proc.exe_real(mine)
        with mock.patch.object(proc, "all_pids", return_value=[4242]), \
                mock.patch.object(proc, "pidpath", return_value=exe), mock.patch.object(proc, "argv_exact", return_value=None):
            used, why = proc.profile_in_use(mine)
        self.assertIsNone(used, why)
        # an unrelated process with unreadable argv is not plausible
        with mock.patch.object(proc, "all_pids", return_value=[4242]), \
                mock.patch.object(proc, "pidpath", return_value="/bin/sleep"), mock.patch.object(proc, "argv_exact", return_value=None):
            self.assertEqual(proc.profile_in_use(mine), (False, ""))
        os.makedirs(mine.user_data_dir, exist_ok=True)
        os.symlink("some-other-host-123", os.path.join(mine.user_data_dir, "SingletonLock"))
        with mock.patch.object(proc, "all_pids", return_value=[]):
            used, why = proc.profile_in_use(mine)
        self.assertIsNone(used, why)
        os.unlink(os.path.join(mine.user_data_dir, "SingletonLock"))
        os.symlink(f"{socket.gethostname()}-{os.getpid()}", os.path.join(mine.user_data_dir, "SingletonLock"))
        with mock.patch.object(proc, "all_pids", return_value=[]):
            self.assertTrue(proc.profile_in_use(mine)[0])  # same host, live pid: in use
        os.unlink(os.path.join(mine.user_data_dir, "SingletonLock"))


class ScopeAndRegistryTests(BxCase):
    def test_test_scope_is_checked_before_any_state_access_even_for_release(self):
        self.add_identity("scope")
        code, out = self.bx("release", "scope", env={"BX_TEST_ROOT": os.path.expanduser("~")})
        self.assertEqual(code, contract.EXIT[contract.POLICY_DENIED], out)
        self.assertFalse((self.root / "state" / "scope").exists(), "no state may be touched before the scope check")
        # the whole /var/folders tree is not a trusted root, only the actual user temp dir
        roots = ens.trusted_temp_roots()
        self.assertNotIn(os.path.realpath("/var/folders"), roots)

    def test_app_bundle_needs_its_executable(self):
        fake = self.root / "Fake.app"
        fake.mkdir()
        reg = registry.Registry(None, [contract.Identity("fk", "ai", "fk@example.test", str(fake),
                                                         str(self.root / "p"), 9547)])
        errors, _ = registry.validate(reg)
        self.assertTrue(any("no executable" in e for e in errors), errors)
        with self.assertRaises(registry.BxError):
            registry.require_valid(reg, reg.identities[0])

    def test_status_reports_unknown_not_stale_when_the_process_probe_is_unknown(self):
        ident = self.add_identity("stu")
        self.bx("open", "stu", f"{self.base}/ok")
        unknown = ens.Probe(ens.UNKNOWN, detail="lsof failed")
        from bxlib import cli
        with mock.patch.object(cli.ens, "probe", return_value=unknown):
            code, out = self.main_inproc("status", "stu", "--json")
        data = json.loads(out)["data"]["identities"][0]
        self.assertTrue(data["leases"][0].endswith(":unknown"), data["leases"])


if __name__ == "__main__":
    unittest.main()
