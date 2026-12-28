#!/usr/bin/env bash
# Settings the public testnet runs with are declared in compose, not only in release-kit overlays.
# - every backend feature switch renders "false" by default and forwards a host value
# - lists, identifiers and secrets render empty by default (empty = unset for their readers)
# - the node forwards WRFCOIN_API_ALLOWED_HOSTS, empty by default
# - the opt-in station overlay mounts each collector key read-only and refuses to render without it
# - every name is documented in .env.testnet.example
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export POSTGRES_PASSWORD=x REDIS_PASSWORD=x WRFCOIN_OPERATOR_TOKEN=x WRFCOIN_CONTRIBUTOR_TOKEN=x \
  JWT_SECRET=x OAUTH_STATE_SECRET=x RPC_API_KEY=x ADMIN_TOKEN=x GRAFANA_ADMIN_PASSWORD=x N8N_WEBHOOK_SECRET=x
J="$(mktemp)"; trap 'rm -f "$J"' EXIT
fail() { echo "LIVE_SETTINGS=FAIL $*" >&2; exit 1; }
render() { bash "$ROOT/testnet/tests/render-testnet-compose.sh" -f "$ROOT/testnet/docker-compose.testnet.yml" "$@" config --format json >"$J" 2>/dev/null; }

SWITCHES="ADVISORY_GOVERNANCE_RELAY_ENABLED AREA_WARNINGS_ENABLED AREA_WARNINGS_WEB_PUSH_ENABLED AREA_WARNINGS_NTFY_ENABLED CALIBRATION_CERTIFICATES_ENABLED CHAIN_REWARD_EARNINGS_ENABLED
CHAIN_REWARD_INDEX_ENABLED FORECAST_COMPETITIONS_ENABLED FORECAST_DUELS_ENABLED FORECAST_VERIFICATION_ENABLED
FRIEND_CHALLENGES_ENABLED MY_STATIONS_ENABLED NETWORK_NODES_READ_ENABLED NETWORK_STATUS_READ_ENABLED
PAGE_COUNTS_ENABLED PASSKEY_LOGIN_ENABLED PAYOUT_NOTIFY_ENABLED PROOF_CARDS_ENABLED PUBLIC_BALANCE_READ_ENABLED
PUBLIC_STATION_HISTORY_READ_ENABLED STATION_ARCHIVE_CONSENT_ENABLED STATION_COMPARE_HISTORY_ENABLED STATION_READING_CHECK_ENABLED STATION_SITE_CHECK_ENABLED STATION_UPTIME_ENABLED
WALLET_CHAIN_PROTECTIONS_ENABLED WORLD_FORECAST_ENABLED WEBSITE_FORECAST_ENABLED WEBSITE_FORECAST_SCORE_ENABLED
WEBSITE_STATION_CHAIN_REGISTRATION_ENABLED WRFCOIN_ENABLE_PASSKEY_SEND"
EMPTY="AREA_WARNINGS_NTFY_SERVER CAPABILITIES_ENABLED_FEATURES CALIBRATION_TRUST_ROOTS_JSON CHAIN_REWARD_INDEX_CHAIN_ID
CHAIN_REWARD_INDEX_GENESIS_HASH NETWORK_NODES_BOND_IDS WEBSITE_FORECAST_STATIONS RUN_MIGRATIONS_ON_STARTUP
FAUCET_SERVICE_TOKEN WEB_PUSH_VAPID_PUBLIC_KEY WEB_PUSH_VAPID_PRIVATE_KEY WEB_PUSH_VAPID_SUBJECT"
STATION="PWS_STATION_ID PWS_STATION_NAME PWS_LOCATION PWS_LAT PWS_LON AMBIENT_DEVICE_MAC NWS_STATION_ID"
# shellcheck disable=SC2086
unset $SWITCHES $EMPTY $STATION WRFCOIN_API_ALLOWED_HOSTS WRFCOIN_COLLECTOR_KEY_FILE WRFCOIN_MULTI_COLLECTOR_KEY_FILE

check() { # check <service> <expected> <names...>  (expected "<absent>" never passes)
  python3 - "$J" "$@" <<'PY' || exit 1
import json, sys
path, svc, want, *names = sys.argv[1:]
env = json.load(open(path))["services"][svc]["environment"]
bad = [f"{n}={env.get(n, '<absent>')!r}" for n in names if env.get(n, '<absent>') != want]
if bad:
    print(f"LIVE_SETTINGS=FAIL {svc}: expected {want!r}: " + ", ".join(bad), file=sys.stderr); sys.exit(1)
PY
}

render || fail "default compose render failed"
# shellcheck disable=SC2086
check wrfcoin-backend false $SWITCHES || exit 1
# shellcheck disable=SC2086
check wrfcoin-backend "" $EMPTY || exit 1
check wrfcoin-node "" WRFCOIN_API_ALLOWED_HOSTS || exit 1
echo "ok defaults: switches off, lists/secrets/allowed hosts empty"

PAYOUT_NOTIFY_ENABLED=true PASSKEY_LOGIN_ENABLED=true WRFCOIN_API_ALLOWED_HOSTS=example.org render || fail "render with host values failed"
check wrfcoin-backend true PAYOUT_NOTIFY_ENABLED PASSKEY_LOGIN_ENABLED || exit 1
check wrfcoin-node example.org WRFCOIN_API_ALLOWED_HOSTS || exit 1
echo "ok host values forwarded"

AREA_WARNINGS_ENABLED=true render || fail "read-only warnings render failed"
check wrfcoin-backend true AREA_WARNINGS_ENABLED
check wrfcoin-backend false AREA_WARNINGS_WEB_PUSH_ENABLED AREA_WARNINGS_NTFY_ENABLED
AREA_WARNINGS_WEB_PUSH_ENABLED=true render || fail "push setting render failed"
check wrfcoin-backend true AREA_WARNINGS_WEB_PUSH_ENABLED
check wrfcoin-backend false AREA_WARNINGS_ENABLED AREA_WARNINGS_NTFY_ENABLED
echo "ok warning reads and delivery use separate settings"

OVERLAY=(-f "$ROOT/testnet/docker-compose.weather-collector-station.yml" --profile collector)
render "${OVERLAY[@]}" && fail "station overlay rendered without the collector key files"
echo "ok station overlay refuses to render without key files"
WRFCOIN_COLLECTOR_KEY_FILE=/keys/single.json WRFCOIN_MULTI_COLLECTOR_KEY_FILE=/keys/multi.json PWS_STATION_ID=PWS-EXAMPLE \
  render "${OVERLAY[@]}" || fail "station overlay render failed"
python3 - "$J" <<'PY' || exit 1
import json, sys
s = json.load(open(sys.argv[1]))["services"]
for svc, src in (("weather-collector", "/keys/single.json"), ("weather-collector-multi", "/keys/multi.json")):
    m = [v for v in s[svc]["volumes"] if v.get("target") == "/run/house-relay/house-relay.json"]
    assert len(m) == 1 and m[0]["source"] == src and m[0].get("read_only") is True, f"{svc} key mount: {m}"
    assert s[svc]["environment"]["COLLECTOR_SIGNING_KEY_FILE"] == "/run/house-relay/house-relay.json", svc
assert s["weather-collector"]["environment"]["PWS_STATION_ID"] == "PWS-EXAMPLE"
assert s["weather-collector"]["environment"]["PWS_LAT"] == ""
PY
echo "ok station overlay: read-only key mounts, station values forwarded, empty when unset"

# shellcheck disable=SC2086
for n in $SWITCHES $EMPTY $STATION WRFCOIN_API_ALLOWED_HOSTS WRFCOIN_COLLECTOR_KEY_FILE WRFCOIN_MULTI_COLLECTOR_KEY_FILE; do
  grep -Eq "^# ?${n}=" "$ROOT/testnet/.env.testnet.example" || fail "$n not documented in .env.testnet.example"
done
echo "ok documented"
echo "LIVE_SETTINGS=PASS"
