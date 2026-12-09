"""One resolver for the installed Chromium-family app. Lazy: nothing looks at /Applications until it is called."""
from __future__ import annotations

import os

CANDIDATES = {"canary": "/Applications/Google Chrome Canary.app", "chrome": "/Applications/Google Chrome.app",
              "chromium": "/Applications/Chromium.app"}
ORDER = ("canary", "chrome", "chromium")


class AppNotFound(Exception):
    pass


def find_app(environ=None) -> str:
    """BX_TEST_APP when set (it must exist), else the first installed of Canary, Chrome, Chromium."""
    env = os.environ if environ is None else environ
    forced = env.get("BX_TEST_APP")
    if forced:
        if not os.path.isdir(forced):
            raise AppNotFound(f"BX_TEST_APP {forced} does not exist")
        return forced
    for name in ORDER:
        if os.path.isdir(CANDIDATES[name]):
            return CANDIDATES[name]
    raise AppNotFound("no Chrome, Canary or Chromium app found in /Applications (set BX_TEST_APP)")
