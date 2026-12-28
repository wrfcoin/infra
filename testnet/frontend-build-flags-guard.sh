#!/bin/sh
# Fail-closed guard for the frontend image's VITE_ENABLE_* flags (infra#974,
# frontend#348, frontend#381).
#
# The frontend's VITE_ENABLE_FULL_STUDIO, VITE_ENABLE_DEMO_SURFACES and
# VITE_ENABLE_OPERATOR_PREVIEW expose internal studio, demo and operator-preview
# routes. They may be set only for a staging build. testnet/Dockerfile.frontend
# runs this before `npm run build`:
#
#   WRFCOIN_FRONTEND_BUILD_VARIANT=public  (the default) every VITE_ENABLE_*
#       value must be empty: in the build environment AND in every .env file
#       in APP_DIR that vite could load under any --mode (.env, .env.local,
#       .env.<mode>, .env.<mode>.local); only *.example is exempt. Both the
#       KEY=value and the dotenv KEY: value forms count. The check is
#       pattern-based, so a flag added to the frontend later is covered without
#       editing this file.
#   WRFCOIN_FRONTEND_BUILD_VARIANT=staging  only empty or exactly `true` build
#       values are allowed. Non-empty frontend .env values are refused too:
#       explicit Docker build args are the only switches, as for the faucet.
#   anything else                           refused.
#
# Any non-empty value fails, not just `true`: the frontend's own parsing is not
# this gate's contract.
#
# VITE_PUBLIC_READONLY_PATHS (infra#983, frontend#360) is NOT a VITE_ENABLE_*
# surface: it is the Stage 1.5 public read-only stage (/explore, /explorer,
# /map, /search, station detail), so it is allowed in the public variant. It
# is checked in every variant:
#   - the build value must be empty (off, the default) or exactly `true`. The
#     frontend honors only the exact string `true`, so `TRUE`, `1` or `on`
#     would silently build the stage OFF; refusing makes a typo loud;
#   - no .env file may set it non-empty: the Dockerfile ARG is the one switch.
#
# VITE_FAUCET_OPEN (frontend#437 W28, owner ruling 2026-10-02 #14) is the
# onboarding faucet claim step (OnboardingPage.tsx isFaucetOpen). Same rules as
# VITE_PUBLIC_READONLY_PATHS: empty (the step says the faucet is not funded yet,
# the default) or exactly `true`, never from a .env file. Turning it on is the
# owner's call once the faucet is funded.
#
# VITE_DISABLE_WALLET_SEND (frontend#552 S9, infra#1329) is the web Send kill
# switch: the exact string `true` hides Send entirely. Web Send is ON for the
# public build (owner ruling 2026-10-15), so the PUBLIC variant refuses `true`
# rather than ship with Send silently hidden. Staging may set it. The guard
# always prints FRONTEND_DISABLE_WALLET_SEND=on (Send hidden) or =off (Send
# visible), so the build log and the deploy receipt record Send's state. Same
# value rules as the switches above: empty or exactly `true`, never from a
# .env file.
#
# VITE_ENABLE_PASSKEY_WALLET (frontend#16/#23) is the passkey wallet page. Despite
# the VITE_ENABLE_* name it is a PUBLIC switch (owner go 2026-10-30), so it is
# excluded from the VITE_ENABLE_* pattern above and follows the
# VITE_FAUCET_OPEN rules: empty (off) or exactly `true`, never from a .env file.
# The guard prints FRONTEND_PASSKEY_WALLET=on or =off.
#
# VITE_ENABLE_CHAIN_PROTECTIONS (the 12-word wallet protection screens; each
# control shows only when the node reports its feature active) and
# VITE_ENABLE_PASSKEY_BOND_PAYOUT (the link from the passkey wallet to the bond
# payout approval) are public switches on the same rules: excluded from the
# VITE_ENABLE_* pattern, empty (off) or exactly `true`, never from a .env file.
# The guard prints FRONTEND_CHAIN_PROTECTIONS=on|off and
# FRONTEND_PASSKEY_BOND_PAYOUT=on|off.
#
# VITE_ENABLE_MULTI_WALLET (the taskbar wallet button, one session per wallet,
# and removing a 12-word wallet from the browser; it only takes effect together
# with VITE_ENABLE_PASSKEY_WALLET) is a public switch on the same rules. The
# guard prints FRONTEND_MULTI_WALLET=on|off.
#
# VITE_ENABLE_PASSKEY_STATION_OWNER ("Use your passkey wallet" on
# /connect-station: a passkey wallet signs in and owns a station on the website;
# it needs the backend's PASSKEY_LOGIN_ENABLED) is a public switch on the same
# rules. The guard prints FRONTEND_PASSKEY_STATION_OWNER=on|off.
#
# VITE_ENABLE_BOND_GUIDE ("Bond your node" on /nodes: the steps to a bonded node
# and a progress check; it only reads public lists) is a public switch on the
# same rules. The guard prints FRONTEND_BOND_GUIDE=on|off.
#
# VITE_ENABLE_MY_STATIONS ("Your stations" on /wallet: the signed-in wallet's
# stations from any browser; it needs the backend's MY_STATIONS_ENABLED) is a
# public switch on the same rules. The guard prints FRONTEND_MY_STATIONS=on|off.
#
# VITE_ENABLE_ADVISORY_VOTING (advisory voting: propose and vote with a passkey
# or 12-word wallet; the controls show only once the node reports
# advisory_governance active, and need the backend's
# ADVISORY_GOVERNANCE_RELAY_ENABLED) is a public switch on the same rules. The
# guard prints FRONTEND_ADVISORY_VOTING=on|off.
#
# VITE_ENABLE_STATUS_PAGE (the network status page /status and its home-page
# link; it reads the backend's GET /api/public/network-status, which needs
# NETWORK_STATUS_READ_ENABLED) is a public switch on the same rules. The guard
# prints FRONTEND_STATUS_PAGE=on|off.
#
# VITE_ENABLE_API_TRY ("Try the API in your browser", /try-the-api: a fixed
# list of public reads, sent on a click without a login) is a public switch on
# the same rules. The guard prints FRONTEND_API_TRY=on|off.
#
# VITE_ENABLE_WORLD_FORECAST (5-day forecast outside the United States on
# /weather/forecast; it reads the backend's GET /api/weather/world/<lat,lon>,
# which needs WORLD_FORECAST_ENABLED and the world-forecast job) is a public
# switch on the same rules. The guard prints FRONTEND_WORLD_FORECAST=on|off.
#
# Exit 0 = allowed, 1 = refused.
#
# usage: frontend-build-flags-guard.sh [APP_DIR]   (default: .)
set -u

app_dir="${1:-.}"
variant="${WRFCOIN_FRONTEND_BUILD_VARIANT-public}"

# The eleven public switches (see above) are not internal surfaces.
all_flags=$(env | sed -n -E 's/^(VITE_ENABLE_[A-Za-z0-9_]*)=.*/\1/p' \
  | sed -E '/^VITE_ENABLE_(PASSKEY_WALLET|CHAIN_PROTECTIONS|PASSKEY_BOND_PAYOUT|MULTI_WALLET|PASSKEY_STATION_OWNER|BOND_GUIDE|MY_STATIONS|ADVISORY_VOTING|STATUS_PAGE|API_TRY|WORLD_FORECAST)$/d' | sort -u)
set_flags=""
for name in $all_flags; do
  # Read the actual value, including newlines; env's line rendering alone
  # misses a value whose first character is a newline. Names match above.
  eval "value=\"\${${name}-}\""
  [ -n "$value" ] && set_flags="$set_flags$name "
done
file_flags=""
for file in "$app_dir"/.env "$app_dir"/.env.*; do
  [ -f "$file" ] || continue
  name=${file##*/}
  case "$name" in *.example) continue ;; esac
  # KEY=value or KEY: value (dotenv accepts both), optionally after `export`;
  # a value of "" or '' is empty.
  found=$(sed -n -E \
    -e "/^[[:space:]]*(export[[:space:]]+)?VITE_ENABLE_(PASSKEY_WALLET|CHAIN_PROTECTIONS|PASSKEY_BOND_PAYOUT|MULTI_WALLET|PASSKEY_STATION_OWNER|BOND_GUIDE|MY_STATIONS|ADVISORY_VOTING|STATUS_PAGE|API_TRY|WORLD_FORECAST)[[:space:]]*[:=]/d" \
    -e "s/^[[:space:]]*(export[[:space:]]+)?(VITE_ENABLE_[A-Za-z0-9_]*)[[:space:]]*[:=][[:space:]]*(\"\"|'')?[[:space:]]*(#.*)?\$/EMPTY/" \
    -e "/^EMPTY\$/d" \
    -e "s/^[[:space:]]*(export[[:space:]]+)?(VITE_ENABLE_[A-Za-z0-9_]*)[[:space:]]*[:=].*/\\2/p" "$file" | sort -u | tr '\n' ' ')
  [ -n "$found" ] && file_flags="$file_flags$name: $found"
done

# exact_true_switch NAME WHAT ON-LINE OFF-LINE: an explicit build-arg switch.
# Its build value must be empty (off) or exactly `true`,
# and no .env file may set it non-empty. Prints ON-LINE or OFF-LINE; exits 1
# on a refusal.
exact_true_switch() {
  name="$1"; what="$2"; on_line="$3"; off_line="$4"
  value=""
  eval "value=\"\${${name}-}\""
  case "$value" in
    ""|true) ;;
    *)
      echo "FRONTEND_FLAGS=REFUSED $name='$value': only empty ($what off, the default) or exactly 'true' (on)." >&2
      echo "  The frontend honors only the exact string 'true'; any other value would silently build the $what off." >&2
      exit 1
      ;;
  esac
  switch_files=""
  for file in "$app_dir"/.env "$app_dir"/.env.*; do
    [ -f "$file" ] || continue
    base=${file##*/}
    case "$base" in *.example) continue ;; esac
    found=$(sed -n -E \
      -e "s/^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*[:=][[:space:]]*(\"\"|'')?[[:space:]]*(#.*)?\$/EMPTY/" \
      -e "/^EMPTY\$/d" \
      -e "s/^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*[:=].*/set/p" "$file")
    [ -n "$found" ] && switch_files="$switch_files$base "
  done
  if [ -n "$switch_files" ]; then
    echo "FRONTEND_FLAGS=REFUSED $name is set in $app_dir env files: $switch_files" >&2
    echo "  The build arg $name is the only $what switch; empty the value or delete the line." >&2
    exit 1
  fi
  if [ "$value" = true ]; then echo "$on_line"; else echo "$off_line"; fi
}

exact_true_switch VITE_PUBLIC_READONLY_PATHS "Stage 1.5" \
  "FRONTEND_PUBLIC_READONLY=on (Stage 1.5 read-only stage built in)" "FRONTEND_PUBLIC_READONLY=off"
exact_true_switch VITE_FAUCET_OPEN "faucet claim" \
  "FRONTEND_FAUCET_OPEN=on (onboarding offers the faucet claim)" "FRONTEND_FAUCET_OPEN=off"
exact_true_switch VITE_ENABLE_PASSKEY_WALLET "passkey wallet" \
  "FRONTEND_PASSKEY_WALLET=on (/wallet/passkey built in)" "FRONTEND_PASSKEY_WALLET=off"
exact_true_switch VITE_ENABLE_CHAIN_PROTECTIONS "chain protections" \
  "FRONTEND_CHAIN_PROTECTIONS=on (12-word wallet protection screens built in)" "FRONTEND_CHAIN_PROTECTIONS=off"
exact_true_switch VITE_ENABLE_PASSKEY_BOND_PAYOUT "passkey bond payout link" \
  "FRONTEND_PASSKEY_BOND_PAYOUT=on (passkey wallet links to the bond payout approval)" "FRONTEND_PASSKEY_BOND_PAYOUT=off"
exact_true_switch VITE_ENABLE_MULTI_WALLET "multi-wallet" \
  "FRONTEND_MULTI_WALLET=on (taskbar wallet button and one session per wallet built in)" "FRONTEND_MULTI_WALLET=off"
exact_true_switch VITE_ENABLE_PASSKEY_STATION_OWNER "passkey station owner" \
  "FRONTEND_PASSKEY_STATION_OWNER=on (a passkey wallet can own a station on /connect-station)" "FRONTEND_PASSKEY_STATION_OWNER=off"
exact_true_switch VITE_ENABLE_BOND_GUIDE "bond guide" \
  "FRONTEND_BOND_GUIDE=on (Bond your node card on /nodes built in)" "FRONTEND_BOND_GUIDE=off"
exact_true_switch VITE_ENABLE_MY_STATIONS "my stations" \
  "FRONTEND_MY_STATIONS=on (the wallet page lists the signed-in wallet's stations)" "FRONTEND_MY_STATIONS=off"
exact_true_switch VITE_ENABLE_ADVISORY_VOTING "advisory voting" \
  "FRONTEND_ADVISORY_VOTING=on (propose and vote built in; shown once the node reports advisory_governance active)" "FRONTEND_ADVISORY_VOTING=off"
exact_true_switch VITE_ENABLE_STATUS_PAGE "status page" \
  "FRONTEND_STATUS_PAGE=on (network status page /status built in; needs the backend's NETWORK_STATUS_READ_ENABLED)" "FRONTEND_STATUS_PAGE=off"
exact_true_switch VITE_ENABLE_API_TRY "try the API" \
  "FRONTEND_API_TRY=on (/try-the-api built in)" "FRONTEND_API_TRY=off"
exact_true_switch VITE_ENABLE_WORLD_FORECAST "world forecast" \
  "FRONTEND_WORLD_FORECAST=on (forecast outside the United States built in; needs the backend's WORLD_FORECAST_ENABLED and its data)" "FRONTEND_WORLD_FORECAST=off"

# Explicit build argument only, independent from backend and collector activation.
exact_true_switch VITE_STATION_BRAND_ECOWITT "Ecowitt onboarding" \
  "FRONTEND_STATION_BRAND_ECOWITT=on" "FRONTEND_STATION_BRAND_ECOWITT=off"

# The public variant must not hide Send. Judged before the switch prints, so a
# refused build never logs a state line.
if [ "$variant" = public ] && [ "${VITE_DISABLE_WALLET_SEND-}" = true ]; then
  echo "FRONTEND_FLAGS=REFUSED variant=public: VITE_DISABLE_WALLET_SEND=true would build the public image with web Send hidden." >&2
  echo "  Web Send is ON for the public build (owner ruling 2026-10-15). Empty the build arg, or use" >&2
  echo "  WRFCOIN_FRONTEND_BUILD_VARIANT=staging for an image that hides Send." >&2
  exit 1
fi
exact_true_switch VITE_DISABLE_WALLET_SEND "web Send kill switch" \
  "FRONTEND_DISABLE_WALLET_SEND=on (web Send HIDDEN)" "FRONTEND_DISABLE_WALLET_SEND=off (web Send visible)"

case "$variant" in
  public)
    if [ -n "$set_flags" ] || [ -n "$file_flags" ]; then
      echo "FRONTEND_FLAGS=REFUSED variant=public: VITE_ENABLE_* must be empty for a public build." >&2
      [ -n "$set_flags" ] && echo "  set in the build environment: $set_flags" >&2
      [ -n "$file_flags" ] && echo "  set in $app_dir env files: $file_flags" >&2
      echo "  Any non-empty value, including false, is refused. A .env copied from .env.example" >&2
      echo "  (frontend's sets VITE_ENABLE_CONTRACT_SURFACES=false) trips this: empty the value or" >&2
      echo "  delete the line." >&2
      echo "  These flags expose internal routes (frontend#348/#381). Build with" >&2
      echo "  WRFCOIN_FRONTEND_BUILD_VARIANT=staging for a staging image, never for release." >&2
      exit 1
    fi
    echo "FRONTEND_FLAGS=OK variant=public (no VITE_ENABLE_* set)"
    ;;
  staging)
    if [ -n "$file_flags" ]; then
      echo "FRONTEND_FLAGS=REFUSED variant=staging: VITE_ENABLE_* set in $app_dir env files: $file_flags" >&2
      echo "  Empty the frontend file values; use explicit build args instead." >&2
      exit 1
    fi
    # Validate even future environment switches by pattern. All declared
    # Docker ARGs are exported as ENV before this guard, including empties.
    for flag in $all_flags; do
      exact_true_switch "$flag" "staging surface" \
        "FRONTEND_STAGING_FLAG=$flag:on" "FRONTEND_STAGING_FLAG=$flag:off"
    done
    echo "FRONTEND_FLAGS=OK variant=staging (NOT a release image) set: ${set_flags:-none} ${file_flags}"
    ;;
  *)
    echo "FRONTEND_FLAGS=REFUSED unknown WRFCOIN_FRONTEND_BUILD_VARIANT '$variant' (public or staging)" >&2
    exit 1
    ;;
esac
