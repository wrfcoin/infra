#!/usr/bin/env bash
# The drills' proof that a restart or a restore kept the chain (testnet/scripts/chain-head-compare.sh).
# Fixtures only: no drill is run, `curl` is a function here, and nothing is stopped or read from a node.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=../../testnet/scripts/chain-head-compare.sh
source "${ROOT}/testnet/scripts/chain-head-compare.sh"
fails=0; cases=0
A="$(printf 'a%.0s' {1..64})"; B="$(printf 'b%.0s' {1..64})"; C="$(printf 'c%.0s' {1..64})"; ZERO="$(printf '0%.0s' {1..64})"

expect() { # NAME EXIT START_OF_LINE then the five facts
  local name="$1" want="$2" start="$3" got rc; shift 3
  got="$(compare_chain_head "$@")"; rc=$?
  cases=$((cases + 1))
  if [ "${rc}" -ne "${want}" ] || [[ "${got}" != "${start}"* ]]; then
    echo "FAIL ${name}: exit ${rc}, '${got}'"; fails=$((fails + 1))
  else echo "ok   ${name}: ${got}"; fi
}

expect 'same tip'                     0 'same: '                        100 "$A" 100 "$A" ''
expect 'same tip, other spelling'     0 'same: '                        100 "$A" 100 "0x${A^^}" ''
expect 'genuine extension'            0 'advanced: 3 block(s) '         100 "$A" 103 "$B" "$A"
expect 'missing tip before'           1 'failed: no valid tip'          100 ''   100 "$A" "$A"
expect 'missing tip after'            1 'failed: no valid tip'          100 "$A" 100 ''   "$A"
expect 'missing tip on both sides'    1 'failed: no valid tip'          100 ''   100 ''   ''
expect 'missing tip, advanced'        1 'failed: no valid tip'          100 ''   103 "$B" "$A"
expect 'a word instead of a hash'     1 'failed: no valid tip'          100 pending 100 pending ''
expect 'an all-zero hash'             1 'failed: no valid tip'          100 "$ZERO" 100 "$ZERO" ''
expect 'same height, other tip'       1 'failed: another tip'           100 "$A" 100 "$B" ''
expect 'a different chain, higher'    1 'failed: a different chain'     100 "$A" 103 "$B" "$C"
expect 'higher, old block unreadable' 1 'failed: the hash of block 100' 100 "$A" 103 "$B" ''
expect 'height went down'             1 'failed: the height went down'  100 "$A"  99 "$B" "$A"
expect 'no height after'              1 'failed: no valid height'       100 "$A" ''  "$A" "$A"
expect 'not a number'                 1 'failed: no valid height'       100 "$A" 1e3 "$A" "$A"

check() { cases=$((cases + 1)); if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: '$2', expected '$3'"; fails=$((fails + 1)); fi; }

# The node's answer for one block, and no answer.
curl() { [ "${*: -1}" = 'http://node/chain/block/100' ] && printf '{"data":{"height":100,"hash":"%s","prev_block_hash":"%s"}}' "$A" "$B"; }
check 'reads the hash at a height' "$(block_hash_at http://node 100)" "$A"
check 'an unknown block is nothing' "$(block_hash_at http://node 101)" ''
unset -f curl

# Both drills use it, end on its failure, and refuse to stop anything without a tip to compare with.
for drill in scripts/drills/clean-shutdown-drill.sh testnet/scripts/backup-restore-verification.sh; do
  code="$(grep -vE '^[[:space:]]*#' "${ROOT}/${drill}")"
  decided="$(grep -A4 -F 'if ! verdict="$(compare_chain_head "${before_height}" "${before_tip}" "${after_height}" "${after_tip}" "${at_old_height}")"; then' <<<"${code}" | grep -c 'exit 1')"
  check "${drill}: a failed comparison ends the drill" "${decided}" 1
  check "${drill}: asks for the block at the old height" "$(grep -cF 'at_old_height="$(block_hash_at "${NODE_API}" "${before_height}")"' <<<"${code}")" 1
  # shellcheck disable=SC2016
  tip_line="$(grep -nF '[ -z "$(normal_hash "${before_tip}")" ]' <<<"${code}" | head -1 | cut -d: -f1)"
  stop_line="$(grep -nE '^ +compose (down|kill)' <<<"${code}" | head -1 | cut -d: -f1)"
  check "${drill}: needs the tip before it stops anything" "$([ -n "${tip_line}" ] && [ "${tip_line}" -lt "${stop_line}" ] && echo yes)" yes
  check "${drill}: claims no authorship" "$(grep -ciE 'resumed producing|tip divergence is expected' <<<"${code}")" 0
done

echo "cases=${cases} failed=${fails}"
[ "${fails}" -eq 0 ]
