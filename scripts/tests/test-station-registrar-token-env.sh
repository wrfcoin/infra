#!/usr/bin/env bash
# The station registrar gets the scoped WRFCOIN_REGISTRAR_TOKEN, not a copy of
# the operator token: compose hands the one env-file value to wrfcoin-node and to
# the registrar, falls back to the old STATION_REGISTRAR_NODE_TOKEN line only
# while the new one is unset, and check-env-completeness.sh refuses a reused or
# short registrar token and warns about a leftover operator-token copy.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE="$ROOT/testnet/docker-compose.testnet.yml"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

REGISTRAR=render-only-registrar-0123456789abcdef0123456789abcdef
compose_env=(
  env -i "PATH=$PATH" HOME="${HOME:-/tmp}"
  POSTGRES_PASSWORD=ci REDIS_PASSWORD=ci JWT_SECRET=ci
  OAUTH_STATE_SECRET=ci RPC_API_KEY=ci ADMIN_TOKEN=ci
  N8N_WEBHOOK_SECRET=ci GRAFANA_ADMIN_PASSWORD=ci
  WRFCOIN_OPERATOR_TOKEN=operator-ci WRFCOIN_CONTRIBUTOR_TOKEN=contributor-ci
  WRFCOIN_HSM_PIN=ci WRFCOIN_HSM_SO_PIN=ci
  WRFCOIN_P2P_EXTERNAL_ADDR=/ip4/198.51.100.7/tcp/9000
  WRFCOIN_SEED_P2P_EXTERNAL_ADDR=/ip4/203.0.113.9/tcp/9000
)
render() {
  # compose_env is the `env -i VAR=value ...` prefix array defined above (assignments only).
  # dynamic-payload-reviewed: registrar-token-render-env-prefix
  "${compose_env[@]}" "$@" bash "$ROOT/testnet/tests/render-testnet-compose.sh" -f "$COMPOSE" \
    --profile station-registrar config --format json
}

echo unset_means_off
render > "$TMP/unset.json"
jq -e '
  .services["wrfcoin-node"].environment.WRFCOIN_REGISTRAR_TOKEN == "" and
  .services["wrfcoin-station-registrar"].environment.STATION_REGISTRAR_NODE_TOKEN == ""
' "$TMP/unset.json" >/dev/null

echo scoped_token_reaches_node_and_registrar_only
render WRFCOIN_REGISTRAR_TOKEN="$REGISTRAR" STATION_REGISTRAR_NODE_TOKEN=operator-ci > "$TMP/scoped.json"
jq -e --arg t "$REGISTRAR" '
  .services["wrfcoin-node"].environment.WRFCOIN_REGISTRAR_TOKEN == $t and
  .services["wrfcoin-station-registrar"].environment.STATION_REGISTRAR_NODE_TOKEN == $t and
  ([.services | to_entries[] | select(.key != "wrfcoin-node" and .key != "wrfcoin-station-registrar")
    | .value.environment // {} | to_entries[] | select(.value == $t)] | length) == 0
' "$TMP/scoped.json" >/dev/null

echo explicitly_empty_token_never_falls_back_to_the_operator_copy
render WRFCOIN_REGISTRAR_TOKEN= STATION_REGISTRAR_NODE_TOKEN=operator-ci > "$TMP/empty.json"
jq -e '
  .services["wrfcoin-station-registrar"].environment.STATION_REGISTRAR_NODE_TOKEN == "" and
  .services["wrfcoin-node"].environment.WRFCOIN_REGISTRAR_TOKEN == ""
' "$TMP/empty.json" >/dev/null

echo old_copy_used_only_while_unset
render STATION_REGISTRAR_NODE_TOKEN=operator-ci > "$TMP/legacy.json"
jq -e '
  .services["wrfcoin-station-registrar"].environment.STATION_REGISTRAR_NODE_TOKEN == "operator-ci" and
  .services["wrfcoin-node"].environment.WRFCOIN_REGISTRAR_TOKEN == ""
' "$TMP/legacy.json" >/dev/null

check() {
  cp "$ROOT/testnet/.env.testnet.example" "$TMP/$1.env"
  sed -i 's/^WRFCOIN_OPERATOR_TOKEN=.*/WRFCOIN_OPERATOR_TOKEN=operator-token-0123456789abcdef0123456789/' "$TMP/$1.env"
  shift_name=$1; shift
  for line in "$@"; do echo "$line" >> "$TMP/$shift_name.env"; done
  set +e
  bash "$ROOT/testnet/check-env-completeness.sh" -f "$COMPOSE" --env "$TMP/$shift_name.env" >"$TMP/$shift_name.out" 2>&1
  echo $? > "$TMP/$shift_name.rc"
  set -e
}

echo registrar_token_must_not_reuse_operator
check reuse WRFCOIN_REGISTRAR_TOKEN=operator-token-0123456789abcdef0123456789
grep -Fq 'WRFCOIN_REGISTRAR_TOKEN must differ from WRFCOIN_OPERATOR_TOKEN' "$TMP/reuse.out"
[[ "$(cat "$TMP/reuse.rc")" -ne 0 ]]

echo reuse_is_caught_through_dotenv_quoting_export_and_comments
OP=operator-token-0123456789abcdef0123456789
i=0
# shellcheck disable=SC2016 # the literal ${...} is the env-file interpolation under test
for line in "WRFCOIN_REGISTRAR_TOKEN=\"$OP\"" "WRFCOIN_REGISTRAR_TOKEN='$OP'" "export WRFCOIN_REGISTRAR_TOKEN=$OP" \
            "WRFCOIN_REGISTRAR_TOKEN=$OP # same as the operator" \
            "WRFCOIN_REGISTRAR_TOKEN=\"$OP\" # quoted, then a comment" \
            "WRFCOIN_REGISTRAR_TOKEN=\"  $OP  \"" \
            'WRFCOIN_REGISTRAR_TOKEN=${WRFCOIN_OPERATOR_TOKEN}' \
            'WRFCOIN_REGISTRAR_TOKEN="${WRFCOIN_OPERATOR_TOKEN}" # interpolated'; do
  i=$((i + 1))
  check "quoted$i" "$line"
  grep -Fq 'WRFCOIN_REGISTRAR_TOKEN must differ from WRFCOIN_OPERATOR_TOKEN' "$TMP/quoted$i.out" || { echo "missed reuse: $line" >&2; exit 1; }
  [[ "$(cat "$TMP/quoted$i.rc")" -ne 0 ]]
done

echo quoted_empty_registrar_token_fails
check quotedempty 'WRFCOIN_REGISTRAR_TOKEN="" # nothing yet'
grep -Fq 'WRFCOIN_REGISTRAR_TOKEN: set but empty' "$TMP/quotedempty.out"
[[ "$(cat "$TMP/quotedempty.rc")" -ne 0 ]]

echo exported_process_env_wins_over_the_env_file
WRFCOIN_REGISTRAR_TOKEN=operator-token-0123456789abcdef0123456789 check exported "WRFCOIN_REGISTRAR_TOKEN=$REGISTRAR"
grep -Fq 'WRFCOIN_REGISTRAR_TOKEN must differ from WRFCOIN_OPERATOR_TOKEN' "$TMP/exported.out"
WRFCOIN_REGISTRAR_TOKEN='' check exportedempty "WRFCOIN_REGISTRAR_TOKEN=$REGISTRAR"
grep -Fq 'WRFCOIN_REGISTRAR_TOKEN: set but empty' "$TMP/exportedempty.out"

echo quoted_distinct_token_passes_the_registrar_checks
check quoteddistinct "WRFCOIN_REGISTRAR_TOKEN=\"$REGISTRAR\""
if grep -Fq 'WRFCOIN_REGISTRAR_TOKEN' "$TMP/quoteddistinct.out"; then exit 1; fi

echo a_failed_render_never_echoes_a_value
# A malformed quoted value makes compose refuse to render; its error text can
# quote the value. The check must report a fixed message and never the value.
MARKER=SYNTHETIC-MARKER-7f3a9c-not-a-real-token
# Its own temp area, and a `docker` shim that snapshots that area right after
# every real docker call, so a file that exists only while the check runs (and
# is removed at the end) is searched too.
mkdir -p "$TMP/check-tmp" "$TMP/snap" "$TMP/shim"
real_docker="$(command -v docker)"
cat > "$TMP/shim/docker" <<SHIM
#!/usr/bin/env bash
"$real_docker" "\$@"; rc=\$?
cp -r "$TMP/check-tmp/." "$TMP/snap/" 2>/dev/null || true
exit \$rc
SHIM
chmod +x "$TMP/shim/docker"
PATH="$TMP/shim:$PATH" TMPDIR="$TMP/check-tmp" check malformed "WRFCOIN_REGISTRAR_TOKEN=\"$MARKER"
for d in "$TMP/check-tmp" "$TMP/snap"; do
  if grep -rlF "$MARKER" "$d" >/dev/null 2>&1; then echo "a value was written to a temp file" >&2; exit 1; fi
done
grep -Fq 'UNVERIFIED WRFCOIN_REGISTRAR_TOKEN: effective compose render failed' "$TMP/malformed.out" \
  || { echo "malformed value did not fail the render as expected" >&2; exit 1; }
if grep -Fq "$MARKER" "$TMP/malformed.out"; then echo "a value reached the output" >&2; exit 1; fi
[[ "$(cat "$TMP/malformed.rc")" -ne 0 ]]

echo short_registrar_token_fails
check short WRFCOIN_REGISTRAR_TOKEN=short
grep -Fq 'WRFCOIN_REGISTRAR_TOKEN: shorter than 32 characters' "$TMP/short.out"
[[ "$(cat "$TMP/short.rc")" -ne 0 ]]

echo empty_registrar_token_line_fails
check emptyline WRFCOIN_REGISTRAR_TOKEN=
grep -Fq 'WRFCOIN_REGISTRAR_TOKEN: set but empty' "$TMP/emptyline.out"
[[ "$(cat "$TMP/emptyline.rc")" -ne 0 ]]

echo example_env_has_no_registrar_problem
check example
if grep -Fq 'WRFCOIN_REGISTRAR_TOKEN' "$TMP/example.out"; then exit 1; fi

echo registrar_on_the_operator_copy_warns
check fallback STATION_REGISTRAR_NODE_TOKEN=operator-token-0123456789abcdef0123456789
grep -Fq 'the registrar runs on a copy of WRFCOIN_OPERATOR_TOKEN' "$TMP/fallback.out"

echo leftover_operator_copy_warns
check leftover "WRFCOIN_REGISTRAR_TOKEN=$REGISTRAR" STATION_REGISTRAR_NODE_TOKEN=operator-token-0123456789abcdef0123456789
grep -Fq 'STATION_REGISTRAR_NODE_TOKEN: still in the env file but unused' "$TMP/leftover.out"
if grep -Fq 'WRFCOIN_REGISTRAR_TOKEN must differ' "$TMP/leftover.out"; then exit 1; fi
if grep -Fq 'WRFCOIN_REGISTRAR_TOKEN: shorter' "$TMP/leftover.out"; then exit 1; fi

echo REGISTRAR_TOKEN_ENV_TESTS=PASS
