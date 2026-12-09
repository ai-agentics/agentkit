import json
import os
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from test_core_support import APP, BxCase, free_port  # noqa: F401  (sets sys.path)

from bxlib import cdp, contract, ensure as ens, proc, registry


def ident(slug, **kw):
    base = dict(slug=slug, cls="ai", email=f"{slug}@example.test", app=APP, user_data_dir=f"/tmp/bx-none-{slug}",
                port=9549)
    return contract.Identity(**{**base, **kw})


class SelectorTests(unittest.TestCase):
    def test_resolution_and_ambiguity(self):
        reg = registry.Registry(None, [ident("a", aliases=["shared", "alpha"]),
                                       ident("b", aliases=["Shared"], port=9548)])
        self.assertEqual(registry.resolve(reg, "ALPHA").slug, "a")
        self.assertEqual(registry.resolve(reg, "b@example.test").slug, "b")
        with self.assertRaises(registry.BxError) as ctx:
            registry.resolve(reg, "shared")
        self.assertEqual(ctx.exception.result.status, contract.AMBIGUOUS_IDENTITY)
        with self.assertRaises(registry.BxError) as ctx:
            registry.resolve(reg, "nobody")
        self.assertEqual(ctx.exception.result.status, contract.UNKNOWN_IDENTITY)
        with self.assertRaises(registry.BxError) as ctx:
            registry.resolve(reg, None)
        self.assertEqual(ctx.exception.result.status, contract.USAGE)

    def test_validate_reports_every_duplicate_kind(self):
        reg = registry.Registry(None, [
            ident("a", aliases=["x"]),
            ident("a", email="a@example.test", aliases=["X"], user_data_dir="/tmp/bx-none-a"),
        ])
        text = "\n".join(registry.validate(reg)[0])
        for kind in ("slug", "email", "alias", "port", "data dir"):
            self.assertIn(f"duplicate {kind}", text)

    def test_require_valid_checks_enums_paths_and_collisions(self):
        reg = registry.Registry(None, [ident("a", cls="wrk"), ident("b", cdp_policy="sometimes", port=9548),
                                       ident("c", app="Chrome.app", port=9547), ident("d", port=9546, user_data_dir="rel"),
                                       ident("e", port=9549, user_data_dir="/tmp/bx-none-e"),
                                       ident("f", port=9549, user_data_dir="/tmp/bx-none-f")])
        for slug in "abcdef":
            with self.assertRaises(registry.BxError, msg=slug) as ctx:
                registry.require_valid(reg, registry.resolve(reg, slug))
            self.assertEqual(ctx.exception.result.status, contract.USAGE)
        ok = registry.Registry(None, [ident("g", port=9545)])
        registry.require_valid(ok, ok.identities[0])


class StrictEndpointTests(unittest.TestCase):
    """version_info accepts only the exact loopback websocket URL, a full UUID, and no redirects."""

    def serve(self, handler):
        srv = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def handler_for(self, body_fn, status=200, location=None):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                self.wfile.write(json.dumps(body_fn(self.server.server_address[1])).encode())

            def log_message(self, *a):
                pass
        return H

    def test_accepts_exact_and_rejects_everything_else(self):
        uuid = "5522fc06-06f9-4f32-a9b7-01bc6432c362"
        good = self.serve(self.handler_for(lambda p: {"webSocketDebuggerUrl": f"ws://127.0.0.1:{p}/devtools/browser/{uuid}"}))
        self.assertTrue(cdp.version_info(good))
        for bad in (lambda p: {"webSocketDebuggerUrl": f"ws://127.0.0.1:{p}/devtools/browser/5522fc06"},  # short id
                    lambda p: {"webSocketDebuggerUrl": f"ws://evil.test:{p}/devtools/browser/{uuid}"},  # other host
                    lambda p: {"webSocketDebuggerUrl": f"ws://127.0.0.1:{p + 1}/devtools/browser/{uuid}"},  # other port
                    lambda p: {"webSocketDebuggerUrl": ""}, lambda p: {}):
            self.assertIsNone(cdp.version_info(self.serve(self.handler_for(bad))))
        # a redirect is never followed
        target = self.serve(self.handler_for(lambda p: {"webSocketDebuggerUrl": f"ws://127.0.0.1:{p}/devtools/browser/{uuid}"}))
        redirect = self.serve(self.handler_for(lambda p: {}, status=302, location=f"http://127.0.0.1:{target}/json/version"))
        self.assertIsNone(cdp.version_info(redirect))


class DoctorTests(BxCase):
    def test_doctor_flags_duplicates_through_the_cli(self):
        a = self.add_identity("dup1", aliases=["same"])
        self.identities.append({**a, "slug": "dup2", "email": "dup2@example.test", "aliases": ["same"]})
        self.write_registry()
        try:
            code, out = self.bx("doctor")
            self.assertEqual(code, 1, out)
            self.assertIn("duplicate port", out)
            self.assertIn("duplicate alias", out)
            self.assertIn("duplicate data dir", out)
        finally:
            self.identities.pop()
            self.write_registry()

    def test_mutating_commands_refuse_an_invalid_registry(self):
        marker = self.root / "never-created"
        bad = [self.add_identity("badcls", cls="wrk"),
               self.add_identity("badpol", cdp_policy="whenever"),
               self.add_identity("badapp", app="Chrome.app"),
               self.add_identity("badrel", user_data_dir="relative-dir")]
        for i in bad:
            code, out = self.bx("up", i["slug"])
            self.assertEqual(code, contract.EXIT[contract.USAGE], out)
            self.assertIn("registry invalid", out)
            code, out = self.bx("down", i["slug"], "--force")
            self.assertEqual(code, contract.EXIT[contract.USAGE], out)
            self.assertFalse(proc.listeners(i["port"]))
        self.assertFalse(marker.exists())


class OwnershipTests(BxCase):
    def test_substring_data_dir_match_is_rejected(self):
        mine = self.add_identity("own")
        evil = dict(mine, user_data_dir=mine["user_data_dir"] + "-evil")  # contains mine as a prefix
        popen = self.spawn_browser(evil["user_data_dir"], mine["port"])
        own = proc.verify_owner(contract.Identity(**mine), allow_headless=True)
        self.assertFalse(own.ok)
        self.assertEqual(own.code, "wrong_identity")
        code, out = self.bx("up", "own")
        self.assertEqual(code, contract.EXIT[contract.WRONG_IDENTITY], out)
        self.assertIsNone(popen.poll(), "bx must not touch a browser it did not start")
        code, out = self.bx("down", "own", "--force")
        self.assertEqual(code, contract.EXIT[contract.WRONG_IDENTITY], out)
        self.assertIsNone(popen.poll())

    def test_relative_data_dir_argument_is_rejected(self):
        mine = self.add_identity("rel")
        popen = self.spawn_browser("rel-profile-dir", mine["port"], cwd=str(self.root))
        argv = proc.argv_exact(popen.pid)
        self.assertIn("--user-data-dir=rel-profile-dir", argv)
        # the same directory spelled relatively resolves in bx's cwd, not the listener's: refuse
        ident_ = contract.Identity(**dict(mine, user_data_dir=str(self.root / "rel-profile-dir")))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        own = proc.verify_owner(ident_, allow_headless=True)
        self.assertEqual((own.ok, own.code), (False, "wrong_identity"), own)

    def test_port_held_by_another_process_is_a_conflict(self):
        mine = self.add_identity("conflict")
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", mine["port"]))
        sock.listen()
        try:
            own = proc.verify_owner(contract.Identity(**mine), allow_headless=True)
            self.assertEqual((own.ok, own.code), (False, "port_conflict"))
            code, out = self.bx("up", "conflict")
            self.assertEqual(code, contract.EXIT[contract.PORT_CONFLICT], out)
        finally:
            sock.close()

    def test_non_loopback_listener_is_a_conflict(self):
        mine = self.add_identity("wide")
        sock = socket.socket()
        sock.bind(("0.0.0.0", mine["port"]))
        sock.listen()
        try:
            self.assertEqual(proc.verify_owner(contract.Identity(**mine), allow_headless=True).code, "port_conflict")
        finally:
            sock.close()

    def test_kernel_facts_are_exact_and_unreadable_means_unknown(self):
        me = os.getpid()
        self.assertTrue(proc.pidpath(me))
        self.assertEqual(proc.argv_exact(me)[1:], __import__("sys").orig_argv[1:])
        mine = self.add_identity("unk")
        sock = socket.socket()
        sock.bind(("127.0.0.1", mine["port"]))
        sock.listen()
        try:
            with mock.patch.object(proc, "pidpath", return_value=None):
                own = proc.verify_owner(contract.Identity(**mine), allow_headless=True)
            self.assertEqual(own.code, "unknown")  # never authorized from ps text
            with mock.patch.object(proc, "listeners", side_effect=proc.ProcUnknown("boom")):
                self.assertEqual(proc.verify_owner(contract.Identity(**mine)).code, "unknown")
        finally:
            sock.close()

    def test_profile_in_use_through_a_symlink_blocks_launch(self):
        real = self.root / "real-prof"
        link = self.root / "link-prof"
        real.mkdir()
        link.symlink_to(real)
        other_port = free_port(self.taken)
        popen = self.spawn_browser(str(link), other_port)
        mine = self.add_identity("symuse", user_data_dir=str(real))
        used, why = proc.profile_in_use(contract.Identity(**mine))
        self.assertTrue(used, why)
        code, out = self.bx("up", "symuse")
        self.assertEqual(code, contract.EXIT[contract.RUNNING_NO_CDP], out)
        self.assertFalse(proc.listeners(mine["port"]), "a second browser must not be launched")
        self.assertIsNone(popen.poll())

    def test_unknown_process_facts_block_mutation(self):
        mine = self.add_identity("blind")
        i = contract.Identity(**mine)
        with mock.patch.object(proc, "all_pids", return_value=None), \
                mock.patch.object(ens, "_launch", side_effect=AssertionError("must not launch")), \
                mock.patch.object(ens, "_patch_restore", side_effect=AssertionError("must not patch")):
            self.assertEqual(ens.probe(i).state, "unknown")
            with self.assertRaises(registry.BxError) as ctx:
                ens.ensure_process_locked(i)
        self.assertEqual(ctx.exception.result.status, contract.NOT_READY)

    def test_work_identity_needs_confirm(self):
        self.add_identity("job", cls="work")
        code, out = self.bx("up", "job")
        self.assertEqual(code, contract.EXIT[contract.POLICY_DENIED], out)
        self.assertIn("--confirm", out)


class TestModeTests(BxCase):
    def mode(self, identity, **env):
        patch = {"BX_TEST_HEADLESS": "1", "BX_TEST_ROOT": str(self.root), **env}
        with mock.patch.dict(os.environ, patch):
            return ens.test_mode(contract.Identity(**identity))

    def denied(self, identity, **env):
        with self.assertRaises(registry.BxError) as ctx:
            self.mode(identity, **env)
        self.assertEqual(ctx.exception.result.status, contract.POLICY_DENIED)

    def test_matrix(self):
        good = self.add_identity("tm")
        self.assertTrue(self.mode(good))
        with mock.patch.dict(os.environ, {"BX_TEST_HEADLESS": "0"}):
            self.assertFalse(ens.test_mode(contract.Identity(**good)))
        with mock.patch.dict(os.environ, {"BX_TEST_HEADLESS": "1"}):
            os.environ.pop("BX_TEST_ROOT", None)
            with self.assertRaises(registry.BxError):
                ens.test_mode(contract.Identity(**good))
        self.denied(dict(good, user_data_dir=str(self.root)))  # the root itself
        self.denied(dict(good, user_data_dir=os.path.expanduser("~/bx-not-temp")))  # ordinary profile
        self.denied(good, BX_TEST_ROOT=os.path.expanduser("~"))  # root not under the OS temp dir
        wide = self.root / "wide"
        wide.mkdir(mode=0o755)
        os.chmod(wide, 0o755)
        self.denied(dict(good, user_data_dir=str(wide / "p")), BX_TEST_ROOT=str(wide))  # not private
        self.denied(good, BX_CONFIG=os.path.expanduser("~/.config/bx/identities.json"))  # registry outside root
        self.denied(good, BX_STATE=os.path.expanduser("~/.local/state/bx"))  # state outside root


if __name__ == "__main__":
    unittest.main()
