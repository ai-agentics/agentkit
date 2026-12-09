"""bx ab proves CURRENT ownership on every call: no receipt or cache may stand in for the kernel listener and socket peer
checks (a live old PID proves neither who holds the port nor who is on the other end of the connection now)."""
import unittest
from unittest import mock

from test_compact_e2e import _support  # noqa: F401  (registers the compact fixture pages)
from test_core_support import BxCase

from bxlib import driver, proc


@unittest.skipIf(driver.find_agent_browser() is None, "agent-browser 0.45.0 unavailable")
class EveryCallVerifies(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("vf")
        cls.bx_ok("up", "vf")

    def counted(self, *args):
        real_l, real_p = proc.listeners, proc.peer_pid
        seen = {"listeners": 0, "peer": 0}

        def listeners(port):
            seen["listeners"] += 1
            return real_l(port)

        def peer(port, pid):
            seen["peer"] += 1
            return real_p(port, pid)
        with mock.patch.object(proc, "listeners", listeners), mock.patch.object(proc, "peer_pid", peer):
            code, out = self.main_inproc("ab", "vf", "--lease", "vl", "--", *args)
        return code, out, seen

    def test_listener_and_peer_are_checked_on_every_call(self):
        self.bx("open", "vf", f"{self.base}/compact_toggle", "--lease", "vl")
        for _ in range(3):  # repeated calls in a row: no warm-path shortcut
            code, out, seen = self.counted("get", "title")
            self.assertEqual((code, out), (0, "Toggle"))
            self.assertGreaterEqual(seen["listeners"], 1, seen)
            self.assertGreaterEqual(seen["peer"], 1, seen)

    def test_a_wrong_peer_stops_the_call(self):
        self.bx("open", "vf", f"{self.base}/compact_toggle", "--lease", "vl")
        self.counted("get", "title")
        with mock.patch.object(proc, "peer_pid", lambda port, pid: pid + 1):
            code, out = self.main_inproc("ab", "vf", "--lease", "vl", "--", "get", "title")
        self.assertNotEqual(code, 0, out)
        self.assertNotIn("Toggle", out)


if __name__ == "__main__":
    unittest.main()
