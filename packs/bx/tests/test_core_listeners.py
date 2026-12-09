"""Transient shared listeners must settle before ownership can be authorized."""
import sys
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/bx/scripts"))
from bxlib import contract, proc


class ListenerOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.identity = contract.Identity("fixture", "ai", "you@example.com",
                                          "/Applications/Fixture.app", "/tmp/bx-fixture", 9512)
        self.browser = [(101, "127.0.0.1")]
        self.shared = self.browser + [(202, "127.0.0.1")]
        self.stack = self.enterContext(mock.patch.object(proc, "listeners"))
        self.sleep = self.enterContext(mock.patch.object(proc.time, "sleep"))
        self.path = self.enterContext(mock.patch.object(proc, "pidpath", return_value="/fixture/chrome"))
        self.argv = self.enterContext(mock.patch.object(
            proc, "argv_exact", return_value=["/fixture/chrome", "--user-data-dir=/tmp/bx-fixture"]))
        self.enterContext(mock.patch.object(proc, "image_kind", return_value="native"))

    def test_transient_helper_requires_a_fresh_single_owner_snapshot(self):
        self.stack.side_effect = [self.shared, self.shared, self.browser]
        result = proc.verify_owner(self.identity)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.pid, 101)
        self.assertEqual(self.stack.call_count, 3)
        self.path.assert_called_once_with(101)
        self.assertEqual(self.sleep.call_count, 2)

    def test_persistent_shared_listener_still_fails_closed(self):
        self.stack.return_value = self.shared
        result = proc.verify_owner(self.identity)
        self.assertEqual(result.code, "port_conflict")
        self.assertIn("several processes", result.reason)
        self.assertEqual(self.stack.call_count, 5)
        self.argv.assert_not_called()
        self.assertEqual(self.sleep.call_count, 4)

    def test_non_loopback_listener_is_never_retried_or_authorized(self):
        self.stack.return_value = self.browser + [(202, "*")]
        result = proc.verify_owner(self.identity)
        self.assertEqual(result.code, "port_conflict")
        self.stack.assert_called_once()
        self.sleep.assert_not_called()
        self.argv.assert_not_called()

    def test_changed_single_owner_is_fully_verified(self):
        self.stack.side_effect = [self.shared, [(202, "127.0.0.1")]]
        self.argv.return_value = ["/fixture/chrome", "--user-data-dir=/tmp/another-profile"]
        result = proc.verify_owner(self.identity)
        self.assertEqual(result.code, "wrong_identity")
        self.path.assert_called_once_with(202)
        self.argv.assert_called_once_with(202)

    def test_unreadable_resample_does_not_authorize_an_earlier_snapshot(self):
        self.stack.side_effect = [self.shared, proc.ProcUnknown("lsof failed")]
        result = proc.verify_owner(self.identity)
        self.assertEqual(result.code, "unknown")
        self.argv.assert_not_called()

    def test_vanished_listener_reports_absent(self):
        self.stack.side_effect = [self.shared, []]
        result = proc.verify_owner(self.identity)
        self.assertEqual(result.code, "absent")
        self.argv.assert_not_called()

    def test_single_owner_fast_path_needs_no_retry(self):
        self.stack.return_value = self.browser
        self.assertTrue(proc.verify_owner(self.identity).ok)
        self.stack.assert_called_once()
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
