"""Per-identity exclusive lock (fcntl.flock on <state>/<slug>/lock)."""
from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from typing import Iterator

from .contract import LOCKED, USAGE
from .registry import SLUG_RE, fail, ident_dir


@contextmanager
def identity_lock(slug: str, timeout: float = 90.0) -> Iterator[None]:
    if not SLUG_RE.match(str(slug)):  # never build a path from an unchecked slug
        raise fail(USAGE, f"invalid slug {slug!r}", "use lowercase letters, digits, - and _")
    fd = os.open(ident_dir(slug) / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise fail(LOCKED, f"{slug} is locked by another bx command", "retry in a moment")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
