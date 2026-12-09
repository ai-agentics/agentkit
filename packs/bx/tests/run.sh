#!/usr/bin/env bash
# Run the bx unit tests. Needs uv. Run one suite at a time:
# the tests share Chrome ports 9500-9599.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
run() { uv run --quiet --no-project --python 3.12 --with websockets==15.0.1 python -W ignore::ResourceWarning -m unittest discover "$@"; }
run -s "$here/tests" -t "$here/tests"
