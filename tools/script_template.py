#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""NAME: one line on what it does.

    NAME.py INPUT [--json]

Exit codes: 0 ok, 1 problems found, 2 bad args, 3 prereq missing, 6 transport, 7 not found.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Result:
    input: str
    items: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)


def run(path: Path) -> Result:
    if not path.exists():
        print(f"error: not found: {path}", file=sys.stderr)
        sys.exit(7)
    res = Result(str(path))
    res.issues.append("Implement the task in run() before use.")
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", type=Path)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args()
    res = run(a.input)
    if a.json:
        print(json.dumps(asdict(res), indent=1))
    else:
        print("\n".join(res.items))
        print("issues: " + ("none" if not res.issues else "\n  - " + "\n  - ".join(res.issues)))
    return 1 if res.issues else 0


if __name__ == "__main__":
    sys.exit(main())
