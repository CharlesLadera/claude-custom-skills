#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

# On Windows, python3 is often a Microsoft Store stub that exits non-zero.
PY=""
for candidate in python3 python; do
    if "$candidate" -c 'import sys' >/dev/null 2>&1; then PY="$candidate"; break; fi
done
[ -n "$PY" ] || { echo "no working python3/python on PATH" >&2; exit 1; }

# The skill is macOS-only (ps/lsof flags, brew services, Docker Desktop, fcntl), so the
# classification tests run on macOS only. The safety suite is pure AST and runs everywhere:
# a change made on another machine still can't slip a kill or a write past it.
if [ "$(uname -s)" != "Darwin" ]; then
    echo "=== idle-sweep safety suite only (not macOS) with $PY ==="
    "$PY" -m unittest tests.test_safety -v
    exit $?
fi

echo "=== idle-sweep tests (tests/test_*.py) with $PY ==="
"$PY" -m unittest discover -s tests -v
