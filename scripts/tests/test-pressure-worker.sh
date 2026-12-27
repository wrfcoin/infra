#!/usr/bin/env bash
# Runs the pressure-worker Node 24 socket/tier tests and Linux Python
# supervised restart tests, refusing zero executed tests or any skipped case.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORKER_DIR="$ROOT/testnet/services/pressure-worker"

if ! command -v node >/dev/null 2>&1; then
  echo "FAIL: node not installed" >&2
  exit 1
fi
node_major="$(node -p 'process.versions.node.split(".")[0]')"
if [ "${node_major:-0}" -lt 24 ]; then
  echo "FAIL: Node >= 24 required for pressure-worker tests (got $(node --version))" >&2
  exit 1
fi

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

node_log="$tmp_dir/worker.log"
node --test --test-reporter=tap "$WORKER_DIR/worker.test.cjs" 2>&1 | tee "$node_log"
node_tests="$(awk '/^# tests [0-9]+$/ { n=$3 } END { print n+0 }' "$node_log")"
node_pass="$(awk '/^# pass [0-9]+$/ { n=$3 } END { print n+0 }' "$node_log")"
node_fail="$(awk '/^# fail [0-9]+$/ { n=$3 } END { print n+0 }' "$node_log")"
node_skip="$(awk '/^# skipped [0-9]+$/ { n=$3 } END { print n+0 }' "$node_log")"
node_todo="$(awk '/^# todo [0-9]+$/ { n=$3 } END { print n+0 }' "$node_log")"
if [ "$node_tests" -le 0 ] || [ "$node_pass" -ne "$node_tests" ] || [ "$node_fail" -ne 0 ] || [ "$node_skip" -ne 0 ] || [ "$node_todo" -ne 0 ]; then
  echo "FAIL: pressure-worker Node tests must execute >0 with 0 failed/skipped/todo (tests=$node_tests pass=$node_pass fail=$node_fail skipped=$node_skip todo=$node_todo)" >&2
  exit 1
fi

py_log="$tmp_dir/supervised.log"
python3 -IB "$WORKER_DIR/test_supervised.py" 2>&1 | tee "$py_log"
py_tests="$(awk '/^Ran [0-9]+ tests? in / { n=$2 } END { print n+0 }' "$py_log")"
if [ "$py_tests" -le 0 ]; then
  echo "FAIL: pressure-worker supervised Python suite executed 0 tests" >&2
  exit 1
fi
if grep -qE '^OK \(.*skipped=' "$py_log"; then
  echo "FAIL: pressure-worker supervised Python suite skipped tests" >&2
  exit 1
fi
if ! grep -q '^OK$' "$py_log"; then
  echo "FAIL: pressure-worker supervised Python suite did not report OK" >&2
  exit 1
fi

echo "PRESSURE_WORKER_TESTS=PASS node_tests=$node_tests py_tests=$py_tests"
