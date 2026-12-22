#!/usr/bin/env bash
# Pass: the joined node is sync-only, its block 1 is the pinned genesis, and it reaches block 500 with the hash the
# public API reports. Usage, in this order:
#   outside-join-check.sh public <file>              before the build: save the public hash of block 500.
#                                                    With EXPECTED_HASH set, save that instead and ask nobody.
#   outside-join-check.sh join-failed <log>          when join.sh stopped: say whether that is a result
#   outside-join-check.sh <infra dir> <core4 dir> <file>
set -uo pipefail
NODE=${NODE:-http://127.0.0.1:8556}
PUBLIC=${PUBLIC:-https://wrfcoin.com/api}
TARGET=500; EVERY=${EVERY:-30}; PEER_WAIT=${PEER_WAIT:-300}; STALL=${STALL:-900}
say() { echo "$1"; [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "$1" >> "$GITHUB_STEP_SUMMARY"; }
fail() { say "FAIL: $1"; exit 1; }
none() { say "NO RESULT: $1"; exit 1; }

get() { curl -fsS -m 20 "$1" 2>/dev/null; }
value() { python3 -I -c '
import json,sys
d=json.load(sys.stdin); d=d.get("data",d); d=d.get("block",d)
print(str(d[sys.argv[1]]).removeprefix("0x"))' "$1" 2>/dev/null; }

is_hash() { [[ $1 =~ ^[0-9a-f]{64}$ ]]; }

# One request. Says why it failed (HTTP code, curl's own message), never what the server sent.
public_hash() {
  local body errors code rc reason
  body=$(mktemp); errors=$(mktemp)
  code=$(curl -sS -m 20 -o "$body" -w '%{http_code}' "$PUBLIC/blockchain/blocks/$TARGET" 2>"$errors"); rc=$?
  reason="HTTP ${code//[^0-9]/}"
  [ $rc = 0 ] || reason="$reason; $(tr -d '\000-\011\013-\037' < "$errors" | tr '\n' ' ' | cut -c1-200)"
  theirs=
  if [ $rc = 0 ] && [ "$code" = 200 ]; then theirs=$(value hash < "$body"); reason="$reason; the reply has no block hash"; fi
  rm -f "$body" "$errors"
  is_hash "$theirs" || none "could not read block $TARGET from the public API ($reason)"
}

case $1 in
  public)
    if [ -n "${EXPECTED_HASH:-}" ]; then
      theirs=${EXPECTED_HASH,,}
      is_hash "$theirs" || none "expected_hash is not 64 hex characters"
      printf '%s\nhand\n' "$theirs" > "$2"; say "block $TARGET hash given by hand: $theirs"
    else
      public_hash
      printf '%s\napi\n' "$theirs" > "$2"; say "public block $TARGET is $theirs"
    fi
    exit 0 ;;
  join-failed)
    # join.sh itself waits up to 15 minutes for block 1: a full or unreachable seed ends there.
    ! grep -qF "still has no genesis block" "$2" || none "no block 1 from the seed (it may be full or unreachable)"
    fail "the public join script stopped" ;;
esac
INFRA=$1; CORE4=$2
theirs=$(sed -n 1p "$3" 2>/dev/null)
is_hash "$theirs" || none "no public hash was saved"
source_of=$(sed -n 2p "$3"); against="the public API"
[ "$source_of" != hand ] || against="the hash given by hand"
grep -qE '^WRFCOIN_SYNC_ONLY="?1"?$' "$INFRA/testnet/.env" || fail "the join did not set sync-only"
say "core4 built: $(git -C "$CORE4" rev-parse HEAD)"
# shellcheck source=/dev/null
. "$INFRA/testnet/cut-pins.env"
genesis=${WRFCOIN_CUT_GENESIS_HASH#0x}

started=$(date +%s); last=; moved=$started
while :; do
  now=$(date +%s); info=$(get "$NODE/network/info")
  height=$(value chain_height <<<"$info"); peers=$(value peer_count <<<"$info")
  if [ -n "$height" ] && [ "$height" != "$last" ]; then last=$height; moved=$now; fi
  if [ "${peers:-0}" = 0 ] && [ "${height:-0}" -le 1 ] && [ $((now - started)) -ge "$PEER_WAIT" ]; then
    none "no peer after $((PEER_WAIT / 60)) minutes (the seed may be full or unreachable)"
  fi
  [ "${height:-0}" -lt "$TARGET" ] || break
  [ $((now - moved)) -lt "$STALL" ] || fail "no progress for $((STALL / 60)) minutes at block ${last:-none}"
  echo "block ${height:-?} peers ${peers:-?}"; sleep "$EVERY"
done
say "reached block $height"

first=$(get "$NODE/chain/block/1" | value hash)
[ "$first" = "$genesis" ] || fail "block 1 is ${first:-unreadable}, the pinned genesis is $genesis"
say "block 1 is the pinned genesis"

ours=$(get "$NODE/chain/block/$TARGET" | value hash)
[ -n "$ours" ] || fail "could not read block $TARGET from the joined node"
[ "$ours" = "$theirs" ] || fail "block $TARGET differs: joined $ours, $against $theirs"
say "PASS: block $TARGET $ours matches $against"
