"""Context passed from core to perf runners."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..contract import Identity


@dataclass
class PerfContext:
    identity: Identity
    ws_url: str
    port: int
    reports_dir: Path
    instance_id: str = ""
