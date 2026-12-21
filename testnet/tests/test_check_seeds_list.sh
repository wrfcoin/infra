#!/usr/bin/env bash
# The bootstrap pin as an ordered comma-separated list. Synthetic names only;
# nothing is resolved or contacted.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECKER="${CHECKER:-${SCRIPT_DIR}/../check-seeds.sh}"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT
fails=0

A=/dns4/seed-a.example.com/tcp/9000/p2p/12D3KooWSyntheticA
B=/dns4/seed-b.example.net/tcp/9000/p2p/12D3KooWSyntheticB
T=/ip4/100.64.0.2/tcp/9000/p2p/12D3KooWSyntheticTailnet

# run <pin> <seed line>...  -> output in ${TMP}/out, returns the checker's status
run() {
  local pin="$1"; shift
  printf 'WRFCOIN_CUT_BOOTSTRAP="%s"\n' "${pin}" > "${TMP}/pins.env"
  : > "${TMP}/seeds.txt"
  if [ "$#" -gt 0 ]; then printf '%s\n' "$@" > "${TMP}/seeds.txt"; fi
  SEEDS_FILE="${TMP}/seeds.txt" CUT_PINS_FILE="${TMP}/pins.env" bash "${CHECKER}" --print > "${TMP}/out" 2>&1
}
ok() { # name, expected list, pin, seeds...
  local name="$1" want="$2"; shift 2
  if run "$@" && [ "$(cat "${TMP}/out")" = "BOOTSTRAP_PEERS=${want}" ]; then echo "PASS: ${name}"
  else echo "FAIL: ${name}: $(head -1 "${TMP}/out")"; fails=$((fails + 1)); fi
}
refused() { # name, expected reason, pin, seeds...
  local name="$1" why="$2"; shift 2
  if run "$@"; then echo "FAIL: ${name}: accepted"; fails=$((fails + 1))
  elif grep -qF -- "${why}" "${TMP}/out"; then echo "PASS: ${name}"
  else echo "FAIL: ${name}: wrong reason: $(head -1 "${TMP}/out")"; fails=$((fails + 1)); fi
}

ok two_public_seeds "$A,$B" "$A,$B" "$A" "$B"
ok mixed_public_and_tailnet "$A,$T" "$A,$T" "$A" "$T"
ok one_seed_rollback "$A" "$A" "$A"
refused reordered "does not match" "$B,$A" "$A" "$B"
refused seed_missing_from_pin "does not match" "$A" "$A" "$B"
refused pin_entry_missing_from_seeds "does not match" "$A,$B" "$A"
refused no_seed_lines "no seed entries" "$A"
refused duplicate_seed "duplicate bootstrap" "$A,$A" "$A" "$A"
refused two_addresses_on_one_line "more than one address" "$A,$B" "$A,$B"
refused trailing_comma_in_pin "does not match" "$A,$B," "$A" "$B"
refused empty_entry_in_pin "does not match" "$A,,$B" "$A" "$B"
refused space_in_pin "does not match" "$A, $B" "$A" "$B"
refused seed_without_peer_id "missing a /p2p/" "$A" /dns4/seed-a.example.com/tcp/9000

[ "${fails}" -eq 0 ] || { echo "${fails} failure(s)"; exit 1; }
