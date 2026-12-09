"""bx add / bx rm: registry edits are validated, atomic and never touch a running browser."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from test_core_support import BX, SCRIPTS

import sys
sys.path.insert(0, str(SCRIPTS))
from bxlib import cli, contract, ensure as ens, onboard, proc, registry  # noqa: E402
from bxlib.lock import identity_lock  # noqa: E402


class OnboardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.cfg = t / "cfg" / "identities.json"
        self.env = {**os.environ, "BX_CONFIG": str(self.cfg), "BX_STATE": str(t / "state"),
                    "BX_PROFILES": str(t / "profiles")}
        self.profiles = t / "profiles"
        self.app = t / "Fake.app"
        exe = self.app / "Contents" / "MacOS" / "Fake"
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def bx(self, *args):
        r = subprocess.run(["uv", "run", "--quiet", "--no-project", "--python", "3.12", "--with", "websockets>=15,<16",
                            "python", str(BX.parent / "bx"), *args], capture_output=True, text=True, env=self.env,
                           timeout=120)
        return r.returncode, (r.stdout + r.stderr).strip()

    def reg(self):
        return json.loads(self.cfg.read_text())

    def add(self, slug, email, *more):
        return self.bx("add", slug, "--email", email, "--app", str(self.app), *more)

    def test_add_creates_registry_profile_and_defaults(self):
        code, out = self.add("personal", "you@example.com", "--default", "--alias", "me")
        self.assertEqual(code, 0, out)
        reg = self.reg()
        item = reg["identities"][0]
        self.assertEqual(reg["default"], "personal")
        self.assertEqual(item["aliases"], ["me"])
        self.assertEqual(item["user_data_dir"], str(self.profiles / "personal"))
        self.assertTrue(9222 <= item["port"] <= 9299)
        self.assertEqual(stat.S_IMODE(os.stat(self.profiles / "personal").st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg).st_mode), 0o600)
        self.assertEqual(item["cdp_policy"], "on-demand")  # personal and work: no always-open debug port
        self.assertTrue((self.profiles / "personal" / ".bx-identity.json").is_file())

    def test_cdp_policy_by_class(self):
        self.assertEqual(self.add("a", "a@example.com", "--cls", "ai")[0], 0)
        self.assertEqual(self.add("b", "b@example.com", "--cls", "personal")[0], 0)
        self.assertEqual([i["cdp_policy"] for i in self.reg()["identities"]], ["always", "on-demand"])

    def test_second_identity_gets_another_port_and_clashes_refused(self):
        self.assertEqual(self.add("personal", "you@example.com", "--port", "9560")[0], 0)
        code, out = self.add("work", "work@example.com", "--cls", "work")
        self.assertEqual(code, 0, out)
        ids = self.reg()["identities"]
        self.assertNotEqual(ids[0]["port"], ids[1]["port"])
        before = self.cfg.read_text()
        for args in (("personal", "x@example.com"), ("other", "you@example.com"),
                     ("other", "o@example.com", "--port", "9560"),
                     ("other", "o@example.com", "--alias", "personal"),
                     ("other", "o@example.com", "--profile-dir", str(self.profiles / "personal")),
                     ("other", "personal"), ("Bad Slug", "o@example.com"), ("other", "not-an-email"),
                     ("other", "o@example.com", "--alias", "you@example.com"),
                     ("other", "o@example.com", "--alias", " "), ("other", " o@example.com"),
                     ("other", "o@example.com", "--port", "80")):
            code, out = self.add(*args)
            self.assertEqual(code, 2, (args, out))
        self.assertEqual(self.cfg.read_text(), before)

    def test_refuses_chrome_default_data_dir_and_bad_app(self):
        home = os.path.expanduser("~")
        code, out = self.add("p", "p@example.com", "--profile-dir",
                             f"{home}/Library/Application Support/Google/Chrome")
        self.assertEqual(code, 2, out)
        self.assertIn("default user data dir", out)
        self.assertFalse(self.cfg.exists())
        for inside in (f"{home}/Library/Application Support/Google/Chrome/Profile 9",
                       f"{home}/Library/Application Support/Google"):  # inside, and an ancestor of, a default root
            code, out = self.add("p", "p@example.com", "--profile-dir", inside)
            self.assertEqual(code, 2, (inside, out))
        link = Path(self.tmp.name) / "link"
        link.symlink_to(f"{home}/Library/Application Support/Google/Chrome")
        self.assertEqual(self.add("p", "p@example.com", "--profile-dir", str(link))[0], 2)  # symlink to the default
        self.assertFalse(self.cfg.exists())
        code, out = self.bx("add", "p", "--email", "p@example.com", "--app", "/nonexistent/X.app")
        self.assertEqual(code, 2, out)

    def test_rm_removes_entry_and_keeps_profile(self):
        self.add("personal", "you@example.com", "--default")
        code, out = self.bx("rm", "personal")
        self.assertEqual(code, 0, out)
        reg = self.reg()
        self.assertEqual((reg["identities"], reg["default"]), ([], None))
        self.assertTrue((self.profiles / "personal").is_dir())
        self.assertEqual(self.bx("rm", "personal")[0], 2)

    def test_rm_refuses_while_port_is_busy_unless_forced(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        try:
            port = s.getsockname()[1]
            self.assertEqual(self.add("busy", "b@example.com", "--port", "9561")[0], 0)
            raw = self.reg()
            raw["identities"][0]["port"] = port
            self.cfg.write_text(json.dumps(raw))
            code, out = self.bx("rm", "busy")
            self.assertEqual(code, 6, out)
            self.assertEqual(len(self.reg()["identities"]), 1)
            code, out = self.bx("rm", "busy", "--force")
            self.assertEqual(code, 0, out)
            self.assertEqual(self.reg()["identities"], [])
            s.getsockname()  # the listener is untouched
        finally:
            s.close()

    def test_containment_uses_filesystem_identity_not_spelling(self):
        home = Path(tempfile.mkdtemp()).resolve()
        try:
            root = home / "Library" / "Application Support" / "Google" / "Chrome"
            root.mkdir(parents=True)
            if not (home / "LIBRARY").exists():
                self.skipTest("case-sensitive volume: case variants are different directories")
            with mock.patch.dict(os.environ, {"HOME": str(home)}):  # path arithmetic only; no browser is started
                for bad in (str(home / "library" / "application support" / "google" / "chrome"),
                            str(home / "LIBRARY" / "Application Support" / "GOOGLE" / "chrome" / "New Profile"),
                            str(home / "library" / "application support" / "GOOGLE"),  # ancestor of the root
                            str(home / "Library" / "Application Support" / "Google" / "Chrome" / "a" / "b")):
                    with self.assertRaises(registry.BxError, msg=bad):
                        onboard.check_data_dir(bad)
                ok = str(home / "Library" / "Application Support" / "bx" / "profiles" / "p")
                self.assertEqual(onboard.check_data_dir(ok), os.path.realpath(ok))
        finally:
            import shutil
            shutil.rmtree(home, ignore_errors=True)

    def test_existing_profile_is_never_silently_adopted_or_chmodded(self):
        theirs = Path(self.tmp.name) / "theirs"
        (theirs / "Default").mkdir(parents=True)
        (theirs / "Default" / "Cookies").write_text("synthetic")
        os.chmod(theirs, 0o755)
        code, out = self.add("p", "p@example.com", "--profile-dir", str(theirs))
        self.assertEqual(code, 2, out)
        self.assertFalse(self.cfg.exists())
        self.assertEqual(stat.S_IMODE(os.stat(theirs).st_mode), 0o755)
        code, out = self.add("p", "p@example.com", "--profile-dir", str(theirs), "--adopt")
        self.assertEqual(code, 0, out)
        self.assertEqual(stat.S_IMODE(os.stat(theirs).st_mode), 0o755)  # still untouched

    def test_removed_slug_cannot_inherit_the_old_profile_for_another_email(self):
        self.assertEqual(self.add("personal", "you@example.com")[0], 0)
        (self.profiles / "personal" / "Cookies").write_text("synthetic")
        self.assertEqual(self.bx("rm", "personal")[0], 0)
        code, out = self.add("personal", "other@example.com")
        self.assertEqual(code, 2, out)
        self.assertEqual(self.add("personal", "you@example.com")[0], 0)  # the same identity may come back

    def test_adopt_rebinds_the_marker_so_later_decisions_match(self):
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(self.profiles / "shared"))[0], 0)
        self.assertEqual(self.bx("rm", "one")[0], 0)
        shared = str(self.profiles / "shared")
        self.assertEqual(self.add("two", "second@example.com", "--profile-dir", shared)[0], 2)  # not silently reused
        self.assertEqual(self.add("two", "second@example.com", "--profile-dir", shared, "--adopt")[0], 0)
        marker = json.loads((self.profiles / "shared" / ".bx-identity.json").read_text())
        self.assertEqual(marker, {"slug": "two", "email": "second@example.com"})
        self.assertEqual(self.bx("rm", "two")[0], 0)
        self.assertEqual(self.add("two", "second@example.com", "--profile-dir", shared)[0], 0)  # matches, no --adopt
        self.assertEqual(self.bx("rm", "two")[0], 0)
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", shared)[0], 2)  # the old binding is gone

    def test_failed_registry_write_restores_the_old_marker(self):
        shared = self.profiles / "shared"
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 0)
        self.assertEqual(self.bx("rm", "one")[0], 0)
        ns = type("NS", (), dict(slug="two", email="second@example.com", app=str(self.app), port=None,
                                 profile_dir=str(shared), cls="personal", alias=None, default=False, adopt=True))()
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}), \
                mock.patch.object(onboard, "write_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                onboard.add(ns)
        self.assertEqual(json.loads((shared / ".bx-identity.json").read_text())["email"], "first@example.com")

    def adopt_ns(self, shared):
        return type("NS", (), dict(slug="two", email="second@example.com", app=str(self.app), port=None,
                                   profile_dir=str(shared), cls="personal", alias=None, default=False, adopt=True))()

    def test_rollback_restores_by_rename_keeping_mode_under_a_permissive_umask(self):
        shared = self.profiles / "shared"
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 0)
        self.assertEqual(self.bx("rm", "one")[0], 0)
        marker = shared / ".bx-identity.json"
        self.assertEqual(stat.S_IMODE(os.stat(marker).st_mode), 0o600)
        old = os.umask(0o022)
        try:
            with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}), \
                    mock.patch.object(onboard, "write_atomic", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    onboard.add(self.adopt_ns(shared))
        finally:
            os.umask(old)
        self.assertEqual(json.loads(marker.read_text())["email"], "first@example.com")
        self.assertEqual(stat.S_IMODE(os.stat(marker).st_mode), 0o600)
        self.assertEqual([p.name for p in shared.iterdir() if p.name.startswith(".bx-identity.")], [".bx-identity.json"])

    def test_rollback_failure_is_surfaced_not_swallowed(self):
        shared = self.profiles / "shared"
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 0)
        self.assertEqual(self.bx("rm", "one")[0], 0)
        real_replace, calls = os.replace, []

        def flaky(src, dst, *a, **k):
            if str(dst).endswith(".bx-identity.json"):
                calls.append(dst)
                if len(calls) >= 2:  # the first marker replace writes the new binding; the second is the restore
                    raise OSError("simulated rename failure")
            return real_replace(src, dst, *a, **k)
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}), \
                mock.patch.object(onboard, "write_atomic", side_effect=OSError("disk full")), \
                mock.patch.object(onboard.os, "replace", flaky):
            with self.assertRaises(registry.BxError) as cm:
                onboard.add(self.adopt_ns(shared))
        self.assertEqual(cm.exception.result.status, contract.ERROR)
        self.assertIn("could not restore", cm.exception.result.message)
        self.assertIn("by hand", cm.exception.result.hint)
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 2)  # new binding is not trusted

    def fail_adoption_and_rollback(self, shared, ns):
        """An adoption whose registry write fails AND whose marker restore fails."""
        real_replace, calls = os.replace, []

        def flaky(src, dst, *a, **k):
            if str(dst).endswith(".bx-identity.json"):
                calls.append(dst)
                if len(calls) >= 2:  # the first marker replace writes the new binding; the second is the restore
                    raise OSError("simulated rename failure")
            return real_replace(src, dst, *a, **k)
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}), \
                mock.patch.object(onboard, "write_atomic", side_effect=OSError("disk full")), \
                mock.patch.object(onboard.os, "replace", flaky):
            with self.assertRaises(registry.BxError):
                onboard.add(ns)

    def test_unreconciled_adoption_blocks_reuse_by_both_old_and_new_identity(self):
        shared = self.profiles / "shared"
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 0)
        self.assertEqual(self.bx("rm", "one")[0], 0)
        self.fail_adoption_and_rollback(shared, self.adopt_ns(shared))
        self.assertTrue((shared / onboard.INCOMPLETE).is_file(), "an incomplete-adoption indicator must persist")
        for slug, email in (("one", "first@example.com"), ("two", "second@example.com")):
            for extra in ((), ("--adopt",)):
                code, out = self.add(slug, email, "--profile-dir", str(shared), *extra)
                self.assertEqual(code, 2, (slug, extra, out))
                self.assertIn("incomplete", out)
        self.assertFalse(self.cfg.exists() and self.reg()["identities"], "nothing was registered")
        (shared / onboard.INCOMPLETE).unlink()  # the manual repair step the message asks for
        (shared / ".bx-identity.json").write_text(json.dumps({"slug": "one", "email": "first@example.com"}))
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 0)

    def test_unreconciled_adoption_without_a_previous_marker_blocks_both_names(self):
        theirs = Path(self.tmp.name) / "theirs"
        (theirs / "Default").mkdir(parents=True)
        (theirs / "Default" / "Cookies").write_text("synthetic")  # a profile bx never bound: no marker to back up
        self.assertFalse((theirs / ".bx-identity.json").exists())
        ns = self.adopt_ns(theirs)
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}), \
                mock.patch.object(onboard, "write_atomic", side_effect=OSError("disk full")), \
                mock.patch.object(onboard, "restore_marker", side_effect=registry.fail(contract.ERROR, "cannot restore")):
            with self.assertRaises(registry.BxError):
                onboard.add(ns)
        self.assertTrue((theirs / onboard.INCOMPLETE).is_file())
        for slug, email in (("two", "second@example.com"), ("other", "other@example.com")):
            for extra in ((), ("--adopt",)):
                code, out = self.add(slug, email, "--profile-dir", str(theirs), *extra)
                self.assertEqual(code, 2, (slug, extra, out))

    def test_successful_adoption_and_clean_rollback_leave_no_indicator(self):
        shared = self.profiles / "shared"
        self.assertEqual(self.add("one", "first@example.com", "--profile-dir", str(shared))[0], 0)
        self.assertEqual(self.bx("rm", "one")[0], 0)
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}), \
                mock.patch.object(onboard, "write_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                onboard.add(self.adopt_ns(shared))
        self.assertFalse((shared / onboard.INCOMPLETE).exists())
        self.assertEqual(self.add("two", "second@example.com", "--profile-dir", str(shared), "--adopt")[0], 0)
        self.assertFalse((shared / onboard.INCOMPLETE).exists())

    def test_rejected_add_leaves_registry_bytes_unchanged(self):
        self.assertEqual(self.add("personal", "you@example.com")[0], 0)
        before = self.cfg.read_bytes()
        self.assertEqual(self.add("x", "you@example.com")[0], 2)
        self.assertEqual(self.cfg.read_bytes(), before)
        self.assertFalse((self.profiles / "x").exists())

    def inproc(self, *args):
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}):
            return cli.main(list(args))

    def test_explicit_port_fails_closed_when_occupancy_is_unknown(self):
        with mock.patch.object(proc, "listeners", side_effect=proc.ProcUnknown("lsof failed")):
            code = self.inproc("add", "p", "--email", "p@example.com", "--app", str(self.app), "--port", "9570")
        self.assertEqual(code, 2)
        self.assertFalse(self.cfg.exists())

    def test_test_mode_guard_applies_before_any_write(self):
        env = {**{k: v for k, v in self.env.items() if k.startswith("BX_")}, "BX_TEST_HEADLESS": "1"}  # no BX_TEST_ROOT
        with mock.patch.dict(os.environ, env):
            code = cli.main(["add", "p", "--email", "p@example.com", "--app", str(self.app)])
        self.assertEqual(code, 6)
        self.assertFalse(self.cfg.parent.exists())  # not even the registry dir or its lock
        self.assertFalse(self.profiles.exists())

    def test_rm_and_up_are_serialized_and_removed_identity_never_launches(self):
        """An `up` holding the identity lock finishes its launch before `rm` looks; after `rm`, `up` cannot launch."""
        import threading
        self.assertEqual(self.add("racer", "r@example.com", "--port", "9571")[0], 0)
        env = {k: v for k, v in self.env.items() if k.startswith("BX_")}
        order, launched = [], threading.Event()
        gate = threading.Event()
        state = {"up": False}

        def fake_probe(identity):
            return ens.Probe(ens.READY, 4242, "ws://x", "inst") if state["up"] else ens.Probe(ens.ABSENT)

        def fake_launch(identity, headless):
            order.append("launch-start")
            launched.set()
            gate.wait(5)
            state["up"] = True
            order.append("launch-end")

        def up():
            ident = onboard.to_identity(onboard.read_raw(contract.config_path())["identities"][0])
            with identity_lock(ident.slug):
                ens.ensure_process_locked(ident)

        with mock.patch.dict(os.environ, env), mock.patch.object(ens, "probe", fake_probe), \
                mock.patch.object(ens, "_launch", fake_launch), mock.patch.object(ens, "_wait_launch",
                                                                                 lambda i, d: fake_probe(i)), \
                mock.patch.object(ens, "_patch_restore", lambda i: None):
            t = threading.Thread(target=up)
            t.start()
            self.assertTrue(launched.wait(5))
            ns = type("NS", (), {"slug": "racer", "force": False})()
            result = {}

            def remove():
                try:
                    result["r"] = onboard.rm(ns)
                except registry.BxError as exc:
                    result["r"] = exc.result
                order.append("rm-done")
            r = threading.Thread(target=remove)
            r.start()
            r.join(0.5)
            self.assertTrue(r.is_alive(), "rm must wait for the identity lock held by the launching up")
            gate.set()
            t.join(5)
            r.join(5)
            self.assertEqual(order, ["launch-start", "launch-end", "rm-done"])
            self.assertEqual(result["r"].status, contract.POLICY_DENIED)  # browser runs: entry kept
            self.assertEqual(len(self.reg()["identities"]), 1)
            # now the other order: remove first (browser down), then a late `up` must not launch
            state["up"] = False
            ident = onboard.to_identity(self.reg()["identities"][0])
            self.assertEqual(onboard.rm(ns).status, contract.OK)
            order.clear()
            with self.assertRaises(registry.BxError) as cm:
                with identity_lock(ident.slug):
                    ens.ensure_process_locked(ident)
            self.assertEqual(cm.exception.result.status, contract.UNKNOWN_IDENTITY)
            self.assertEqual(order, [])  # _launch was never called

    def test_up_with_a_stale_generation_is_refused_before_any_policy_check_or_launch(self):
        """rm + re-add with the same endpoints but another class/email must not launch under the old authorization."""
        self.assertEqual(self.add("gen", "old@example.com", "--port", "9572", "--cls", "personal")[0], 0)
        env = {k: v for k, v in self.env.items() if k.startswith("BX_")}
        with mock.patch.dict(os.environ, env):
            old = onboard.to_identity(onboard.read_raw(contract.config_path())["identities"][0])
            shared = old.user_data_dir
            self.assertEqual(self.bx("rm", "gen")[0], 0)
            self.assertEqual(self.add("gen", "new@example.com", "--port", "9572", "--cls", "work",
                                      "--profile-dir", shared, "--adopt")[0], 0)
            launched = []
            with mock.patch.object(ens, "_launch", lambda *a: launched.append(a)), \
                    mock.patch.object(ens, "probe", lambda i: ens.Probe(ens.ABSENT)):
                with identity_lock("gen"):
                    with self.assertRaises(registry.BxError) as cm:
                        ens.ensure_process_locked(old)  # the old object is personal; the registry now says work
            self.assertEqual(cm.exception.result.status, contract.UNKNOWN_IDENTITY)
            self.assertEqual(launched, [])

    def test_invalid_registry_slug_never_becomes_a_lock_path(self):
        self.assertEqual(self.add("ok", "ok@example.com")[0], 0)
        raw = self.reg()
        raw["identities"][0]["slug"] = "../escape"
        self.cfg.write_text(json.dumps(raw))
        with mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("BX_")}):
            with self.assertRaises(registry.BxError):
                with identity_lock("../escape"):
                    pass
            code, out = self.bx("rm", "../escape")
        self.assertEqual(code, 2, out)
        self.assertFalse((Path(self.tmp.name) / "escape").exists())
        self.assertFalse((Path(self.tmp.name) / "state" / ".." / "escape").exists())


if __name__ == "__main__":
    unittest.main()
