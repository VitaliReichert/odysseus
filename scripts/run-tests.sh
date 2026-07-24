#!/bin/bash
# Run the test suite in chunks, each chunk in its own pytest process.
#
# Why not plain `pytest tests/`: the suite has 700+ test files, and one
# long-lived process accumulates ~3 GB RSS by the end (imported modules and
# module-level caches never unload), which gets the run OOM-killed at ~90%
# on an 8 GB machine — usually taking the invoking shell down with it.
# Individual chunks peak below ~300 MB. Separate processes also avoid
# cross-file state pollution, which in mega-runs produced false failures
# (e.g. in test_ticket_*) that never reproduce in smaller runs.
#
# Usage: scripts/run-tests.sh [extra pytest args]
#   CHUNK=50 scripts/run-tests.sh        # smaller chunks
#   PYTEST=pytest scripts/run-tests.sh   # non-venv pytest
set -u
cd "$(dirname "$0")/.." || exit 1
PYTEST="${PYTEST:-.venv/bin/pytest}"
CHUNK="${CHUNK:-90}"

files=(tests/test_*.py)
n=${#files[@]}
rc=0
for ((i = 0; i < n; i += CHUNK)); do
    "$PYTEST" "${files[@]:i:CHUNK}" -q --tb=short -p no:cacheprovider "$@" || rc=1
done

if ((rc)); then
    echo "run-tests.sh: at least one chunk had failures" >&2
fi
exit $rc
