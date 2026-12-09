"""The perf fixture talks to its browser only over a verified connection, and refuses once ownership is lost."""
import sys
import unittest
from unittest import mock

from test_core_support import SCRIPTS

sys.path.insert(0, str(SCRIPTS))
from fixtures.perf_fixture import DisposableIdentityBrowser  # noqa: E402


def bare():
    b = DisposableIdentityBrowser.__new__(DisposableIdentityBrowser)  # no browser is started
    b.port, b.proc, b.instance = 9560, mock.Mock(pid=4242), "inst-1"
    b.ws_url = "ws://127.0.0.1:9560/devtools/browser/inst-1"
    return b


class FixtureVerifiedConnection(unittest.TestCase):
    def test_connection_is_bound_to_pid_and_instance(self):
        b = bare()
        with mock.patch.object(b, "_owns_endpoint", return_value=True):
            v = b._verified()
        self.assertEqual((v.port, v.pid, v.expected_instance), (9560, 4242, "inst-1"))

    def test_lost_ownership_means_no_connection_at_all(self):
        b = bare()
        with mock.patch.object(b, "_owns_endpoint", return_value=False), \
                mock.patch("bxlib.cdp.VerifiedBrowser") as vb:
            for call in (lambda: b.cdp("Target.getTargets"), lambda: b.eval_on_target("T", "1")):
                with self.assertRaises(RuntimeError):
                    call()
            self.assertFalse(vb.called)


if __name__ == "__main__":
    unittest.main()
