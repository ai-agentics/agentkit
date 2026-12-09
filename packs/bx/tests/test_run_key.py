"""Independent sessions never share a lease by default; BX_RUN overrides; no safe key means a clear error."""
import os
import pty
import select
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_core_support import SCRIPTS

sys.path.insert(0, str(SCRIPTS))
from bxlib import contract, lease as ls  # noqa: E402


def clean_env():
    drop = set(contract.SESSION_ENV) | {"BX_RUN"}
    return {k: v for k, v in os.environ.items() if k not in drop}


def chain(agent_pid):
    # python (us) <- uv <- bash shim <- bash tool <- agent <- login
    return [(11, "uv", "Mon Jan  1 00:00:01 2030"), (12, "bash", "Mon Jan  1 00:00:00 2030"),
            (13, "zsh", "Mon Jan  1 00:00:00 2030"), (agent_pid, "claude", f"Mon Jan  1 00:00:{agent_pid % 60:02d} 2030"),
            (2, "login", "Mon Jan  1 00:00:00 2030")]


class SessionKeyUnitTest(unittest.TestCase):
    def test_no_terminal_uses_nearest_non_shell_ancestor(self):
        key = lambda pid: contract.session_key(chain(pid), environ={}, tty=None)  # noqa: E731
        self.assertNotEqual(key(100), key(200))
        self.assertEqual(key(100), key(100))
        self.assertTrue(key(100).startswith("p100-"))

    def test_explicit_harness_id_wins(self):
        a = contract.session_key(chain(100), environ={"COPILOT_AGENT_SESSION_ID": "abc"}, tty="/dev/ttys001")
        b = contract.session_key(chain(100), environ={"COPILOT_AGENT_SESSION_ID": "def"}, tty="/dev/ttys001")
        self.assertNotEqual(a, b)
        self.assertIn("abc", a)

    def test_nested_sessions_with_an_inherited_outer_id_do_not_collide(self):
        outer = {"COPILOT_AGENT_SESSION_ID": "outer"}
        one = contract.session_key(chain(1), environ={**outer, "PI_SESSION_ID": "child-1"}, tty=None)
        two = contract.session_key(chain(1), environ={**outer, "PI_SESSION_ID": "child-2"}, tty=None)
        parent = contract.session_key(chain(1), environ=outer, tty=None)
        self.assertEqual(len({one, two, parent}), 3, (one, two, parent))
        # the same ids always give the same key, whatever the dict order
        a = contract.session_key(chain(1), environ={"PI_SESSION_ID": "p", "AGENT_SESSION_ID": "g"}, tty=None)
        b = contract.session_key(chain(1), environ={"AGENT_SESSION_ID": "g", "PI_SESSION_ID": "p"}, tty=None)
        self.assertEqual(a, b)
        # no ambiguity between "which name has which value"
        x = contract.session_key(chain(1), environ={"PI_SESSION_ID": "a", "AGENT_SESSION_ID": "b"}, tty=None)
        y = contract.session_key(chain(1), environ={"PI_SESSION_ID": "b", "AGENT_SESSION_ID": "a"}, tty=None)
        self.assertNotEqual(x, y)

    def test_pi_and_generic_ids_and_unverified_names_are_ignored(self):
        self.assertIn("pi1", contract.session_key(chain(1), environ={"PI_SESSION_ID": "pi1"}, tty=None))
        self.assertIn("g1", contract.session_key(chain(1), environ={"AGENT_SESSION_ID": "g1"}, tty=None))
        self.assertEqual(contract.SESSION_ENV, ("COPILOT_AGENT_SESSION_ID", "PI_SESSION_ID", "AGENT_SESSION_ID"))
        for guess in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "COPILOT_SESSION_ID", "CODEX_SESSION_ID"):
            self.assertTrue(contract.session_key(chain(1), environ={guess: "x"}, tty=None).startswith("p1-"))

    def test_no_session_is_a_clear_error(self):
        shells_only = [(12, "bash", "Mon Jan  1 00:00:00 2030"), (13, "zsh", "Mon Jan  1 00:00:00 2030")]
        with self.assertRaises(contract.NoSession):
            contract.session_key(shells_only, environ={}, tty=None)
        with self.assertRaises(contract.NoSession):
            contract.session_key([], environ={}, tty=None)

    def test_bx_run_overrides_and_hc_terminal_id_is_ignored(self):
        with mock.patch.dict(os.environ, {"BX_RUN": "shared"}):
            self.assertEqual(contract.run_key(), "shared")
            self.assertEqual(ls.raw_run(), "shared")
        env = {**clean_env(), "HC_TERMINAL_ID": "t1"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(contract, "_controlling_tty", lambda: None), \
                mock.patch.object(contract, "ancestors", lambda pid=None: chain(100)):
            self.assertNotIn("t1", contract.run_key())

    def test_cli_reports_no_session_as_usage_with_a_hint(self):
        from bxlib import cli
        env = clean_env()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(contract, "_controlling_tty", lambda: None), \
                mock.patch.object(contract, "ancestors", lambda pid=None: []):
            def boom(*a, **k):
                contract.run_key()
            with mock.patch.object(cli, "cmd_doctor", boom), \
                    mock.patch.object(cli.registry, "load", lambda path=None: cli.registry.Registry(None, [])):
                import io
                import contextlib
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = cli.main(["doctor"])
        self.assertEqual(code, contract.EXIT[contract.USAGE])
        self.assertIn("BX_RUN", buf.getvalue())


KEY_SCRIPT = ("import sys; sys.path.insert(0, %r); from bxlib import contract; "
              "print('KEY=' + contract.session_key())" % str(SCRIPTS))


class Terminal:
    """A real pty session: the child is a session leader with the pty as its controlling terminal."""

    def __init__(self):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execve("/bin/sh", ["sh", "-c", f"{sys.executable} -c \"{KEY_SCRIPT}\"; read line; "
                                              f"{sys.executable} -c \"{KEY_SCRIPT}\""], clean_env())
        self.buf = b""

    def keys(self, n, timeout=60):
        deadline = time.monotonic() + timeout
        while self.buf.count(b"KEY=") < n and time.monotonic() < deadline:
            if select.select([self.fd], [], [], 0.5)[0]:
                try:
                    self.buf += os.read(self.fd, 4096)
                except OSError:
                    break
        return [ln.split("KEY=", 1)[1].strip() for ln in self.buf.decode(errors="replace").splitlines() if "KEY=" in ln]

    def go(self):
        os.write(self.fd, b"\n")

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.kill(self.pid, 9)  # our own child, spawned by this test
            os.waitpid(self.pid, 0)
        except OSError:
            pass


class RealTerminalsTest(unittest.TestCase):
    def test_two_live_sibling_terminals_get_different_keys_and_each_is_stable(self):
        a, b = Terminal(), Terminal()  # both alive at once
        try:
            ka, kb = a.keys(1), b.keys(1)
            a.go()
            b.go()
            ka, kb = a.keys(2), b.keys(2)
        finally:
            a.close()
            b.close()
        self.assertEqual(len(ka), 2, ka)
        self.assertEqual(len(kb), 2, kb)
        self.assertEqual(ka[0], ka[1], "a terminal's key must be stable across commands")
        self.assertEqual(kb[0], kb[1])
        self.assertNotEqual(ka[0], kb[0], "sibling terminals must not share a lease owner")
        self.assertTrue(ka[0].startswith("tty"), ka)

    def test_lease_owners_of_two_terminals_differ(self):
        a, b = Terminal(), Terminal()
        try:
            ka, kb = a.keys(1)[0], b.keys(1)[0]
        finally:
            a.close()
            b.close()
        with mock.patch.dict(os.environ, {"BX_RUN": ka}):
            one = ls.owner_key(ls.owner_of("personal", "main"))
        with mock.patch.dict(os.environ, {"BX_RUN": kb}):
            two = ls.owner_key(ls.owner_of("personal", "main"))
        self.assertNotEqual(one, two)


if __name__ == "__main__":
    unittest.main()
