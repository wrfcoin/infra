#!/usr/bin/env bash
# testnet/scripts/dns-canary.sh: offline, with fake docker/curl on PATH. No daemon, no network.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
SCRIPT=$ROOT/testnet/scripts/dns-canary.sh
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"
# Fake containers:
#   good-alpine   getent resolves
#   dead-collector (name matches weather-collector): getent exits 2 (lookup failed)
#   py-only       no getent (127), python3 resolves
#   node-dead     no getent, no python3, node exits 2
#   distroless    no tool at all
#   skipped-one   would fail, but DNS_CANARY_SKIP covers it
cat > "$W/bin/docker" <<'EOF'
#!/usr/bin/env bash
if [ "$1" = ps ]; then printf '%s\n' good-alpine wrfcoin-testnet-weather-collector py-only node-dead distroless skipped-one; exit 0; fi
[ "$1" = exec ] || exit 99
c=$2 tool=$3
case "$c:$tool" in
  good-alpine:getent) exit 0 ;;
  wrfcoin-testnet-weather-collector:getent) exit 2 ;;
  py-only:python3) exit 0 ;;
  node-dead:node) exit 2 ;;
  skipped-one:*) exit 2 ;;
  *) exit 127 ;;
esac
EOF
cat > "$W/bin/curl" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do last=\$a; done
prev=""; for a in "\$@"; do [ "\$prev" = --data-binary ] && printf '%s\n' "\$a" >> "$W/posts"; prev=\$a; done
echo "\$last" >> "$W/urls"
EOF
chmod +x "$W/bin/"*
P=0; F=0
ok() { echo "PASS $1"; P=$((P+1)); }
bad() { echo "FAIL $1: $2"; F=$((F+1)); }

out=$(PATH="$W/bin:$PATH" DNS_CANARY_SKIP='^skipped-' bash "$SCRIPT" 2>&1); rc=$?
grep -qx 'DNS_OK good-alpine' <<<"$out" && ok getent_ok || bad getent_ok "$out"
grep -qx 'DNS_FAIL wrfcoin-testnet-weather-collector' <<<"$out" && ok getent_lookup_failure_is_fail || bad getent_lookup_failure_is_fail "$out"
grep -qx 'DNS_OK py-only' <<<"$out" && ok python_fallback || bad python_fallback "$out"
grep -qx 'DNS_FAIL node-dead' <<<"$out" && ok node_fallback_failure || bad node_fallback_failure "$out"
grep -qx 'DNS_UNTESTABLE distroless' <<<"$out" && ok no_tool_untestable || bad no_tool_untestable "$out"
grep -q skipped-one <<<"$out" && bad skip_regex "$out" || ok skip_regex
[ $rc = 1 ] && grep -q 'DNS_CANARY FAIL 2' <<<"$out" && ok exit_1_on_failures || bad exit_1_on_failures "rc=$rc"
[ ! -e "$W/posts" ] && ok no_post_without_flag || bad no_post_without_flag "posted"

out=$(PATH="$W/bin:$PATH" DNS_CANARY_SKIP='^skipped-' ALERTMANAGER_URL=http://am.invalid:9093 bash "$SCRIPT" --post 2>&1)
n=$(wc -l < "$W/posts" 2>/dev/null || echo 0)
[ "$n" = 2 ] && ok one_post_per_failure || bad one_post_per_failure "posts=$n"
python3 - "$W/posts" <<'PY' && ok posts_are_valid_alerts || bad posts_are_valid_alerts "see above"
import json, sys
rows = [json.loads(l) for l in open(sys.argv[1])]
sev = {r[0]["labels"]["container"]: r[0]["labels"]["severity"] for r in rows}
assert sev == {"wrfcoin-testnet-weather-collector": "critical", "node-dead": "warning"}, sev
assert all(r[0]["labels"]["alertname"] == "ContainerDnsBroken" and r[0]["endsAt"] > r[0]["startsAt"] for r in rows)
PY
grep -qx 'http://am.invalid:9093/api/v2/alerts' "$W/urls" && ok posts_to_alertmanager_api || bad posts_to_alertmanager_api "$(cat "$W/urls")"

printf '#!/bin/sh\necho good-alpine\n[ "$1" = ps ] && exit 0\nexit 0\n' > "$W/bin/docker"
out=$(PATH="$W/bin:$PATH" bash "$SCRIPT" 2>&1); rc=$?
[ $rc = 0 ] && grep -q 'DNS_CANARY PASS' <<<"$out" && ok all_ok_exit_0 || bad all_ok_exit_0 "rc=$rc $out"
out=$(DNS_CANARY_NAME='bad name;x' bash "$SCRIPT" 2>&1); rc=$?
[ $rc = 2 ] && ok rejects_unsafe_name || bad rejects_unsafe_name "rc=$rc"

echo "dns-canary tests: $P passed, $F failed"
[ $F = 0 ]
