#!/usr/bin/env bash
# Container DNS canary (2026-12). Run on a Docker host (CT101) from cron, e.g. every 15 minutes.
#
# Why: a container asks Docker's embedded DNS, which forwards outside names to the upstream servers
# Docker took from the host's /etc/resolv.conf when the container last STARTED. Containers started
# while the host pointed at a resolver that later went away keep failing outside lookups while
# compose names still work, and a process healthcheck stays green. One collector submitted nothing
# for six days that way.
#
# What: for every running container, one lookup of an outside name from INSIDE the container, with
# the first tool the image has (getent, python3, node, nslookup). Prints one line per container:
#   DNS_OK <name> | DNS_FAIL <name> | DNS_UNTESTABLE <name> (no lookup tool, e.g. distroless)
# With --post, each DNS_FAIL is sent to Alertmanager as ContainerDnsBroken{container=<name>}:
# severity critical for containers that need outside names (DNS_CANARY_NEEDS_OUTSIDE), warning for
# the rest. endsAt is 30 minutes ahead, so the alert clears by itself once the lookups succeed or
# the canary stops running (that silence is covered by the dead-man heartbeat, not here).
#
# Read-only: docker ps / docker exec of a lookup only. Never restarts anything, never prints env.
# Fix for a DNS_FAIL: `docker restart <name>` (a start takes the host's CURRENT resolv.conf) after
# checking the host's own /etc/resolv.conf is good. See the runbook.
#
# Env:
#   DNS_CANARY_NAME            outside name to look up (default example.com)
#   DNS_CANARY_SKIP            extended regex of container names to skip (default: none)
#   DNS_CANARY_NEEDS_OUTSIDE   extended regex of containers whose failure pages (critical)
#   ALERTMANAGER_URL           default http://127.0.0.1:9093
#   DNS_CANARY_EXEC_TIMEOUT    seconds per container (default 15)
# Exit: 0 all testable containers OK, 1 any DNS_FAIL, 2 usage/docker error.
set -uo pipefail

POST=0
case "${1:-}" in --post) POST=1 ;; "") ;; *) echo "usage: $0 [--post]" >&2; exit 2 ;; esac
NAME=${DNS_CANARY_NAME:-example.com}
SKIP=${DNS_CANARY_SKIP:-}
NEEDS=${DNS_CANARY_NEEDS_OUTSIDE:-weather-collector|alert-receiver|alertmanager|blackbox|cloudflared}
AM=${ALERTMANAGER_URL:-http://127.0.0.1:9093}
TMO=${DNS_CANARY_EXEC_TIMEOUT:-15}
[[ "$NAME" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "DNS_CANARY_NAME must be a plain host name" >&2; exit 2; }

names=$(docker ps --format '{{.Names}}' 2>/dev/null) || { echo "docker ps failed" >&2; exit 2; }

# probe <container>: 0 = resolved, 1 = lookup failed, 3 = no tool in the image
probe() {
  local c=$1 rc
  # getent: 0 found, 2 not found; a missing binary makes docker exec return 126/127
  timeout "$TMO" docker exec "$c" getent hosts "$NAME" >/dev/null 2>&1; rc=$?
  case $rc in 0) return 0 ;; 2) return 1 ;; esac
  timeout "$TMO" docker exec "$c" python3 -c "import socket,sys
try: socket.getaddrinfo(sys.argv[1], 443)
except OSError: sys.exit(2)" "$NAME" >/dev/null 2>&1; rc=$?
  case $rc in 0) return 0 ;; 2) return 1 ;; esac
  timeout "$TMO" docker exec "$c" node -e "require('dns').lookup(process.argv[1],e=>process.exit(e?2:0))" "$NAME" >/dev/null 2>&1; rc=$?
  case $rc in 0) return 0 ;; 2) return 1 ;; esac
  timeout "$TMO" docker exec "$c" nslookup "$NAME" >/dev/null 2>&1; rc=$?
  case $rc in 0) return 0 ;; 126|127|125) return 3 ;; 124) return 1 ;; *) return 1 ;; esac
}

post() {  # post <container> <severity>
  local now ends body
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ); ends=$(date -u -d '+30 min' +%Y-%m-%dT%H:%M:%SZ)
  body=$(printf '[{"labels":{"alertname":"ContainerDnsBroken","container":"%s","severity":"%s","service":"container-dns"},"annotations":{"summary":"Container %s cannot resolve outside names","description":"Its Docker DNS upstream is dead (often a resolver captured at its last start). Check the host /etc/resolv.conf, then docker restart %s. Runbook: stale DNS."},"startsAt":"%s","endsAt":"%s"}]' \
    "$1" "$2" "$1" "$1" "$now" "$ends")
  curl -fsS -m 10 -X POST -H 'Content-Type: application/json' --data-binary "$body" "$AM/api/v2/alerts" >/dev/null 2>&1 \
    || echo "POST_FAILED $1" >&2
}

fails=0
while IFS= read -r c; do
  [ -n "$c" ] || continue
  if [ -n "$SKIP" ] && [[ "$c" =~ $SKIP ]]; then continue; fi
  probe "$c"; rc=$?
  case $rc in
    0) echo "DNS_OK $c" ;;
    3) echo "DNS_UNTESTABLE $c" ;;
    *) echo "DNS_FAIL $c"; fails=$((fails + 1))
       if [ $POST = 1 ]; then
         sev=warning; [[ "$c" =~ $NEEDS ]] && sev=critical
         post "$c" "$sev"
       fi ;;
  esac
done <<< "$names"
echo "DNS_CANARY $( [ $fails = 0 ] && echo PASS || echo "FAIL $fails" ) name=$NAME"
[ $fails = 0 ]
