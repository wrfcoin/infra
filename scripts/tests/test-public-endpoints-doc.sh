#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RENDER="${ROOT}/testnet/scripts/render-public-endpoints.sh"

"$RENDER" --check

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp "${ROOT}/testnet/edge/route-ledger.yml" "$tmp/route-ledger.yml"
printf '\n  mutation-only-service: { exposure: tailnet-direct, ports: { api: "127.0.0.1:9999" }, auth: none }\n' >>"$tmp/route-ledger.yml"
if ROUTE_LEDGER="$tmp/route-ledger.yml" "$RENDER" --check >/dev/null 2>&1; then
  echo "FAIL: ledger mutation did not make generated documentation stale" >&2
  exit 1
fi

# infra#983: the gated Stage 1.5 reads must be rendered as OFF-by-default, and
# removing the gate from the allowlist must make the document stale.
# shellcheck disable=SC2016  # the backticks are literal markdown, not expansion
gated_rows=$(grep -cF 'OFF unless the edge env has `PUBLIC_READONLY_API=on`' "${ROOT}/testnet/PUBLIC_ENDPOINTS.md" || true)
# backend#1481 adds the earnings leaderboard and opaque public profile.
# S1+S2 adds seven website-parity reads (own wallet x2, governance x3, weather x2).
# S9 adds the signed-transfer submit (POST /api/wallet/send) and the own-wallet nonce read.
# infra#46 adds the two passkey send routes (POST send-passkey and its nonce read).
# backend#30 adds the public passkey-wallet balance read.
# The forecaster pages add two reads (list + c_ profile); the mobile explorer adds its summary.
# backend#229 adds the proof card read.
# The producers and bonded nodes page adds its one read.
# Owner ruling 2026-11-01 adds the bring-your-own-key Wolfram reading check (POST).
# backend#251 adds the competition reads (one matcher); backend#389 adds six notification routes.
# core4#388/#435 adds the station calibration certificate read.
# Demo items 7, 8 and 10 add eleven: forecast check (2 reads + hand-in), friend challenges (board,
# own list, writes), free-play duels (board, one duel, own list, writes, record hand-in).
# The passkey payout-notification flow adds three POSTs (challenge, subscribe, unsubscribe).
# Account protections (frontend#55) add four wallet routes (security-key and send-allowlist, read + action).
# Website forecasts (backend#58) add four: the status read, own list, draft and signed submit.
# Epic 8 adds the station compare read (backend#60).
# Epic 6 adds two: the bond admission POST and its recent list.
# The public block page adds the block-by-height read (backend#65 projection).
# Advisory governance (core4#143, backend#70) adds two reads (list + one proposal).
# The advisory relay (owner decision 2026-11-09) adds three: the action POST, nonce and eligibility.
# Epic 8 adds two station owner reads (30-day comparison, site check).
# The skill-pay backtest adds the public station history read (backend#82).
# Epic 6 receipts add the claim mailbox read (backend#85).
# The public network status page adds its one read (owner decision 2026-11-01).
# Epic 6 option B adds the node address record POST (owner ruling 2026-11-14).
# The reading trail adds the per-station stages read (alias only, no query).
# Phone station registration adds the request POST and its status read (core4 station_registrar_key).
# Post-quantum Stage 2D adds the tagged-key status read and upgrade POST (core4 pq_hybrid_sig_v1).
# Epic 14 bucket forecasts add status, questions, leaderboard, own list and the forecast write (backend#133).
# Epic 21 adds the public station uptime read (backend#138, alias only, no query).
# Listing-site supply reads add GET /api/public/supply/(total|circulating) (no query).
# The station owner's reading-check adds one read (alias only, wallet Bearer, no query).
# The world forecast adds GET /api/weather/world/<lat,lon> (no query).
# The private page counts add one write (one word in the body, no query).
if [[ "$gated_rows" != 89 ]]; then
  echo "FAIL: expected 89 gated rows in PUBLIC_ENDPOINTS.md, found ${gated_rows}" >&2
  exit 1
fi
sed '/vars {env.PUBLIC_READONLY_API} on/d' "${ROOT}/testnet/edge/public_onboarding.caddy" >"$tmp/ungated.caddy"
if CADDY_FILE="$tmp/ungated.caddy" "$RENDER" --check >/dev/null 2>&1; then
  echo "FAIL: removing the PUBLIC_READONLY_API gate did not make generated documentation stale" >&2
  exit 1
fi

# grep, not rg: CI hosts (CT102) may lack ripgrep, and "rg: command not found"
# used to read as "no match" (infra#1005). grep exits 0 = match, 1 = no match,
# anything else = the search itself failed, which must not pass as clean.
status=0
grep -rnE --include='*.md' --exclude='PUBLIC_ENDPOINTS.md' \
  '100\.80\.70\.92' "${ROOT}/testnet" >"$tmp/forbidden-hits" 2>"$tmp/grep-err" || status=$?
case "$status" in
  0)
    cat "$tmp/forbidden-hits" >&2
    echo "FAIL: forbidden retired tailnet IP remains in tester-facing documentation" >&2
    exit 1
    ;;
  1) ;;
  *)
    cat "$tmp/grep-err" >&2
    echo "FAIL: forbidden-literal search could not run (grep exit $status)" >&2
    exit 1
    ;;
esac

echo "public endpoints doc: GREEN; ledger mutation, gate removal and forbidden literal: RED"
