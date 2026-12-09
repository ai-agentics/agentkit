"""The installed-app resolver is lazy and shared; pure unit tests need no Chrome."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_core_support import SCRIPTS

sys.path.insert(0, str(SCRIPTS))
from bxlib import apps  # noqa: E402


class AppResolverTest(unittest.TestCase):
    def test_env_override_must_exist(self):
        self.assertEqual(apps.find_app({"BX_TEST_APP": "/"}), "/")
        with self.assertRaises(apps.AppNotFound):
            apps.find_app({"BX_TEST_APP": "/nonexistent/X.app"})

    def test_no_browser_installed_is_a_clear_error_not_an_import_failure(self):
        with mock.patch.object(os.path, "isdir", return_value=False):
            with self.assertRaises(apps.AppNotFound):
                apps.find_app({})

    def test_support_modules_import_with_no_browser(self):
        """In a fresh interpreter (reloading here would undo other suites' fixture patches)."""
        import subprocess
        code = ("import sys; sys.path[:0] = [%r, %r]\n"
                "from bxlib import apps\n"
                "def none(environ=None): raise apps.AppNotFound('none')\n"
                "apps.find_app = none\n"
                "import test_core_support\n"
                "assert test_core_support.APP.endswith('.app')\n"
                "print('ok')" % (str(SCRIPTS), str(Path(__file__).parent)))
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "ok", r.stderr)

if __name__ == "__main__":
    unittest.main()
