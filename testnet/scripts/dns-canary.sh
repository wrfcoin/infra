#!/usr/bin/env bash
# Container DNS canary (2026-12). Run on a Docker host (CT101) from cron every 15 minutes.
#
# Why: a container asks Docker's embedded DNS, which forwards outside names to the upstream servers
# Docker took from the host's /etc/resolv.conf when the container last STARTED. Containers started
# while the host pointed at a resolver that later went away keep failing outside lookups while
# compose names still work, and a process healthcheck stays green. One collector submitted nothing
# for six days that way, and the alert receiver silently dropped pages.
#
# What: for every running container, one lookup of an outside name from INSIDE the container, with
# the first lookup tool the image has (getent, python3, node, nslookup). Per container:
#   DNS_OK          the name resolved
#   DNS_FAIL        the lookup failed or TIMED OUT (a timeout is a failure, never "untestable")
#   DNS_UNTESTABLE  the image has none of the tools (e.g. distroless)
#   DNS_GONE        the container stopped or disappeared during the run (not a DNS failure)
#   DNS_NOT_APPLICABLE  every network of the container is Docker-internal (`internal: true`), so it has
#                   no outside access by design; not probed, never counted as a failure. A container
#                   with no network listed (network_mode host or container:) is probed as usual.
# A tool is skipped only when it is absent (exit 126/127). Consecutive failures per container are
# kept in DNS_CANARY_STATE_DIR and reset on the first success.
#
# With --textfile DIR it writes wrfcoin_dns_canary.prom (atomically) for node-exporter's textfile
# collector: last-run timestamp, run completeness, and per container ok/consecutive failures. The
# Prometheus rules page on 2+ consecutive failures (ContainerDnsBroken, critical for containers in
# DNS_CANARY_NEEDS_OUTSIDE) and on a missing run (DnsCanaryStale), so a dead cron or a stuck run is
# seen without the Alertmanager heartbeat. It also writes wrfcoin_dns_canary_expected.prom once, so a
# deleted or unreadable main textfile pages too (DnsCanaryMissing).
#
# Bounded: a lock prevents overlapping runs (a second one prints DNS_CANARY SKIPPED and exits 0), each
# lookup has DNS_CANARY_EXEC_TIMEOUT seconds, and the whole run stops starting new containers after
# DNS_CANARY_RUN_TIMEOUT seconds (run_complete 0).
#
# Read-only on containers: docker ps / inspect / exec of a lookup only. Never restarts anything,
# never prints env. Fix for DNS_FAIL: check the host /etc/resolv.conf, then `docker restart <name>`.
#
# Env:
#   DNS_CANARY_NAME            outside name to look up (default example.com)
#   DNS_CANARY_SKIP            extended regex of container names to skip (default: none)
#   DNS_CANARY_NEEDS_OUTSIDE   extended regex of containers that need outside names (default below)
#   DNS_CANARY_STATE_DIR       default /var/lib/wrfcoin-dns-canary
#   DNS_CANARY_EXEC_TIMEOUT    seconds per lookup attempt (default 15)
#   DNS_CANARY_RUN_TIMEOUT     seconds for the whole run (default 300)
# Exit: 0 no DNS_FAIL, 1 any DNS_FAIL, 2 usage/docker/state error.
set -uo pipefail

TEXTFILE=""
case "${1:-}" in
  --textfile) TEXTFILE=${2:-}; [ -n "$TEXTFILE" ] && [ -d "$TEXTFILE" ] || { echo "usage: $0 [--textfile DIR]" >&2; exit 2; } ;;
  "") ;;
  *) echo "usage: $0 [--textfile DIR]" >&2; exit 2 ;;
esac
NAME=${DNS_CANARY_NAME:-example.com}
SKIP=${DNS_CANARY_SKIP:-}
NEEDS=${DNS_CANARY_NEEDS_OUTSIDE:-weather-collector|alert-receiver|alertmanager|blackbox|cloudflared|heartbeat-relay|oracle-reference}
STATE=${DNS_CANARY_STATE_DIR:-/var/lib/wrfcoin-dns-canary}
TMO=${DNS_CANARY_EXEC_TIMEOUT:-15}
RUN_TMO=${DNS_CANARY_RUN_TIMEOUT:-300}
[[ "$NAME" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "DNS_CANARY_NAME must be a plain host name" >&2; exit 2; }
[[ "$TMO" =~ ^[0-9]+$ && "$RUN_TMO" =~ ^[0-9]+$ ]] || { echo "timeouts must be whole seconds" >&2; exit 2; }

mkdir -p "$STATE" 2>/dev/null && [ -w "$STATE" ] || { echo "state dir not writable: $STATE" >&2; exit 2; }
exec 9>"$STATE/lock"
flock -n 9 || { echo "DNS_CANARY SKIPPED already running"; exit 0; }

start=$(date +%s)
names=$(docker ps --format '{{.Names}}' 2>/dev/null) || { echo "docker ps failed" >&2; exit 2; }
declare -A PREV=()
if [ -f "$STATE/consecutive" ]; then
  while read -r c n; do [[ "$n" =~ ^[0-9]+$ ]] && PREV[$c]=$n; done < "$STATE/consecutive"
fi

running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }

# try <container> <cmd...>: 0 resolved, 1 failed (incl. timeout), 3 tool absent, 4 container gone
try() {
  local c=$1 rc; shift
  timeout "$TMO" docker exec "$c" "$@" >/dev/null 2>&1; rc=$?
  case $rc in
    0) return 0 ;;
    126|127) return 3 ;;
    125) running "$c" && return 1 || return 4 ;;
    *) if [ $rc -ne 124 ] && ! running "$c"; then return 4; fi; return 1 ;;
  esac
}
declare -A NET_INTERNAL=()
# internal_only <container>: 0 when the container has at least one network and all of them are internal
internal_only() {
  local nets n
  nets=$(timeout "$TMO" docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$1" 2>/dev/null) || return 1
  [ -n "${nets// /}" ] || return 1
  for n in $nets; do
    [ -n "${NET_INTERNAL[$n]+x}" ] || NET_INTERNAL[$n]=$(timeout "$TMO" docker network inspect -f '{{.Internal}}' "$n" 2>/dev/null)
    [ "${NET_INTERNAL[$n]}" = true ] || return 1
  done
  return 0
}
probe() {
  local c=$1 r
  try "$c" getent hosts "$NAME"; r=$?; [ $r = 3 ] || return $r
  try "$c" python3 -c "import socket,sys
try: socket.getaddrinfo(sys.argv[1], 443)
except OSError: sys.exit(2)" "$NAME"; r=$?; [ $r = 3 ] || return $r
  try "$c" node -e "require('dns').lookup(process.argv[1],e=>process.exit(e?2:0))" "$NAME"; r=$?; [ $r = 3 ] || return $r
  try "$c" nslookup "$NAME"; return $?
}

fails=0; complete=1
declare -A OK=() CONSEC=() UNTEST=() NA=()
while IFS= read -r c; do
  [ -n "$c" ] || continue
  if [ -n "$SKIP" ] && [[ "$c" =~ $SKIP ]]; then continue; fi
  if [ $(( $(date +%s) - start )) -ge "$RUN_TMO" ]; then complete=0; echo "DNS_NOT_CHECKED $c (run timeout)"; continue; fi
  if internal_only "$c"; then
    echo "DNS_NOT_APPLICABLE $c (internal networks only)"
    NA[$c]=1
    # A later timeout must not restore failures from a previous network.
    unset 'PREV[$c]'
    continue
  fi
  probe "$c"; rc=$?
  case $rc in
    0) echo "DNS_OK $c"; OK[$c]=1; CONSEC[$c]=0 ;;
    3) echo "DNS_UNTESTABLE $c"; UNTEST[$c]=1 ;;
    4) echo "DNS_GONE $c" ;;
    *) echo "DNS_FAIL $c"; fails=$((fails + 1)); OK[$c]=0; CONSEC[$c]=$(( ${PREV[$c]:-0} + 1 )) ;;
  esac
done <<< "$names"
# Containers not checked this run (run timeout) keep their previous count.
for c in "${!PREV[@]}"; do [ -n "${CONSEC[$c]+x}" ] || { [ $complete = 0 ] && CONSEC[$c]=${PREV[$c]}; }; done

tmp=$(mktemp "$STATE/consecutive.XXXXXX")
for c in "${!CONSEC[@]}"; do echo "$c ${CONSEC[$c]}"; done | sort > "$tmp" && mv "$tmp" "$STATE/consecutive"

end=$(date +%s)
if [ -n "$TEXTFILE" ]; then
  out=$(mktemp "$TEXTFILE/.wrfcoin_dns_canary.XXXXXX")
  {
    echo "# HELP wrfcoin_dns_canary_last_run_timestamp_seconds End of the last canary run."
    echo "# TYPE wrfcoin_dns_canary_last_run_timestamp_seconds gauge"
    echo "wrfcoin_dns_canary_last_run_timestamp_seconds $end"
    echo "# HELP wrfcoin_dns_canary_run_complete 1 if every running container was checked."
    echo "# TYPE wrfcoin_dns_canary_run_complete gauge"
    echo "wrfcoin_dns_canary_run_complete $complete"
    echo "# HELP wrfcoin_dns_canary_run_duration_seconds Duration of the last run."
    echo "# TYPE wrfcoin_dns_canary_run_duration_seconds gauge"
    echo "wrfcoin_dns_canary_run_duration_seconds $((end - start))"
    echo "# HELP wrfcoin_dns_canary_lookup_ok 1 if the container resolved the outside name in the last run."
    echo "# TYPE wrfcoin_dns_canary_lookup_ok gauge"
    for c in $(printf '%s\n' "${!OK[@]}" | sort); do
      n=false; [[ "$c" =~ $NEEDS ]] && n=true
      echo "wrfcoin_dns_canary_lookup_ok{container=\"$c\",needs_outside=\"$n\"} ${OK[$c]}"
    done
    echo "# HELP wrfcoin_dns_canary_consecutive_failures Runs in a row in which the container's lookup failed."
    echo "# TYPE wrfcoin_dns_canary_consecutive_failures gauge"
    for c in $(printf '%s\n' "${!CONSEC[@]}" | sort); do
      n=false; [[ "$c" =~ $NEEDS ]] && n=true
      echo "wrfcoin_dns_canary_consecutive_failures{container=\"$c\",needs_outside=\"$n\"} ${CONSEC[$c]}"
    done
    echo "# HELP wrfcoin_dns_canary_untestable 1 if the container has no lookup tool."
    echo "# TYPE wrfcoin_dns_canary_untestable gauge"
    for c in $(printf '%s\n' "${!UNTEST[@]}" | sort); do echo "wrfcoin_dns_canary_untestable{container=\"$c\"} 1"; done
    echo "# HELP wrfcoin_dns_canary_not_applicable 1 if every network of the container is internal (no outside access by design)."
    echo "# TYPE wrfcoin_dns_canary_not_applicable gauge"
    for c in $(printf '%s\n' "${!NA[@]}" | sort); do echo "wrfcoin_dns_canary_not_applicable{container=\"$c\"} 1"; done
  } > "$out"
  chmod 644 "$out" && mv "$out" "$TEXTFILE/wrfcoin_dns_canary.prom"
  # A separate marker that this host is expected to run the canary. DnsCanaryMissing pages when the
  # marker (or the run timestamp's recent history) is there but the run timestamp is not, e.g. the
  # main textfile was deleted or became unreadable. Remove both files to retire the canary on purpose.
  if [ ! -s "$TEXTFILE/wrfcoin_dns_canary_expected.prom" ]; then
    m=$(mktemp "$TEXTFILE/.wrfcoin_dns_canary_expected.XXXXXX")
    printf '%s\n' "# HELP wrfcoin_dns_canary_expected 1 on hosts that run the container DNS canary." \
      "# TYPE wrfcoin_dns_canary_expected gauge" "wrfcoin_dns_canary_expected 1" > "$m"
    chmod 644 "$m" && mv "$m" "$TEXTFILE/wrfcoin_dns_canary_expected.prom"
  fi
fi
echo "DNS_CANARY $( [ $fails = 0 ] && echo PASS || echo "FAIL $fails" ) name=$NAME complete=$complete"
[ $fails = 0 ]
