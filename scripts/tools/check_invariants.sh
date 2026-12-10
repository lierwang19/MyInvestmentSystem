#!/usr/bin/env bash
# Single executable entrypoint for repository invariants (replaces prose checklists).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

echo "[1/3] Backend invariant & readonly tests"
.test-env/venv/bin/python -m pytest \
  scripts/tests/test_repo_invariants.py \
  scripts/tests/test_market_db_readonly.py

echo "[2/3] Submodule guard (pytdx3 must stay clean)"
if [ -n "$(git status --porcelain pytdx3)" ]; then
  echo "ERROR: pytdx3 submodule has uncommitted changes" >&2
  exit 1
fi

echo "[3/3] Frontend typecheck (vue-tsc -b)"
if [ -x web/frontend/node_modules/.bin/vue-tsc ]; then
  (cd web/frontend && ./node_modules/.bin/vue-tsc -b)
elif docker image inspect mis-fe-test:tmp >/dev/null 2>&1; then
  docker run --rm -v "$ROOT/web/frontend:/app" -v /app/node_modules -w /app \
    mis-fe-test:tmp ./node_modules/.bin/vue-tsc -b
else
  echo "SKIP: neither local node_modules nor mis-fe-test:tmp available"
fi

echo "ALL INVARIANTS PASSED"
