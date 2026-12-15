#!/usr/bin/env bash
# testnet/scripts/dns-canary.sh: offline, with a fake docker on PATH. No daemon, no network.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
SCRIPT=$ROOT/testnet/scripts/dns-canary.sh
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin" "$W/tf"
# Fake world, driven by $W/world (one "name behaviour" per line):
#   ok          getent resolves
#   fail        getent exits 2 (lookup failed)
#   py          no getent (127), python3 resolves
#   nodefail    no getent, no python3, node exits 2
#   hang        getent hangs (killed by the per-lookup timeout); no other tool
#   none        no lookup tool at all
#   gone        disappears during the run (exec 125, inspect says not running)
# An optional third field lists the container's networks (comma list, default "bridge"; "-" = none, like
# network_mode host). Networks named int-* are internal (`docker network inspect` says true).
cat > "$W/bin/docker" <<EOF
#!/usr/bin/env bash
world="$W/world"
if [ "\$1" = ps ]; then cut -d' ' -f1 "\$world"; exit 0; fi
if [ "\$1" = network ] && [ "\$2" = inspect ]; then case "\${@: -1}" in int-*) echo true ;; *) echo false ;; esac; exit 0; fi
if [ "\$1" = inspect ]; then
  c=\${@: -1}; b=\$(awk -v c="\$c" '\$1==c{print \$2}' "\$world")
  case "\$*" in *NetworkSettings*)
    n=\$(awk -v c="\$c" '\$1==c{print (\$3==""?"bridge":\$3)}' "\$world"); [ "\$n" = - ] && n=""
    echo "\${n//,/ } "; exit 0 ;;
  esac
  [ "\$b" = gone ] && echo false || echo true; exit 0
fi
[ "\$1" = exec ] || exit 99
c=\$2 tool=\$3; b=\$(awk -v c="\$c" '\$1==c{print \$2}' "\$world")
echo "\$c \$tool" >> "$W/execs"
case "\$b:\$tool" in
  ok:getent) exit 0 ;;  fail:getent) exit 2 ;;  py:python3) exit 0 ;;  nodefail:node) exit 2 ;;
  hang:getent) sleep 5; exit 0 ;;
  gone:*) exit 125 ;;
  *) exit 127 ;;
esac
EOF
chmod +x "$W/bin/docker"
P=0; F=0
ok() { echo "PASS $1"; P=$((P+1)); }
bad() { echo "FAIL $1: $2"; F=$((F+1)); }
run() { OUT=$(PATH="$W/bin:$PATH" DNS_CANARY_STATE_DIR="$W/state" DNS_CANARY_EXEC_TIMEOUT=1 "$@" bash "$SCRIPT" --textfile "$W/tf" 2>&1); RC=$?; }
metric() { grep -E "^$1 " "$W/tf/wrfcoin_dns_canary.prom" | awk '{print $NF}'; }

printf '%s\n' "good ok" "wrfcoin-testnet-weather-collector fail" "py-only py" "node-dead nodefail" \
  "hung-one hang" "distroless none" "leaving gone" "skipped-one fail" > "$W/world"
run env DNS_CANARY_SKIP='^skipped-'
grep -qx 'DNS_OK good' <<<"$OUT" && ok getent_ok || bad getent_ok "$OUT"
grep -qx 'DNS_FAIL wrfcoin-testnet-weather-collector' <<<"$OUT" && ok lookup_failure_is_fail || bad lookup_failure_is_fail "$OUT"
grep -qx 'DNS_OK py-only' <<<"$OUT" && ok python_fallback_only_when_getent_absent || bad python_fallback_only_when_getent_absent "$OUT"
grep -qx 'DNS_FAIL node-dead' <<<"$OUT" && ok node_fallback_failure || bad node_fallback_failure "$OUT"
grep -qx 'DNS_FAIL hung-one' <<<"$OUT" && ok timeout_is_fail_not_untestable || bad timeout_is_fail_not_untestable "$OUT"
[ "$(grep -c '^hung-one ' "$W/execs")" = 1 ] && ok timeout_does_not_fall_through || bad timeout_does_not_fall_through "$(grep hung-one "$W/execs")"
grep -qx 'DNS_UNTESTABLE distroless' <<<"$OUT" && ok no_tool_untestable || bad no_tool_untestable "$OUT"
grep -qx 'DNS_GONE leaving' <<<"$OUT" && ok vanished_container_is_gone_not_fail || bad vanished_container_is_gone_not_fail "$OUT"
grep -q skipped-one <<<"$OUT" && bad skip_regex "$OUT" || ok skip_regex
[ $RC = 1 ] && grep -q 'DNS_CANARY FAIL 3 name=example.com complete=1' <<<"$OUT" && ok exit_1_and_summary || bad exit_1_and_summary "rc=$RC $(tail -1 <<<"$OUT")"
[ "$(metric 'wrfcoin_dns_canary_consecutive_failures\{container="wrfcoin-testnet-weather-collector",needs_outside="true"\}')" = 1 ] \
  && [ "$(metric 'wrfcoin_dns_canary_consecutive_failures\{container="node-dead",needs_outside="false"\}')" = 1 ] \
  && ok first_failure_counts_one_with_needs_label || bad first_failure_counts_one_with_needs_label "$(cat "$W/tf/wrfcoin_dns_canary.prom")"
[ "$(metric wrfcoin_dns_canary_run_complete)" = 1 ] && [ -n "$(metric wrfcoin_dns_canary_last_run_timestamp_seconds)" ] && ok freshness_metrics || bad freshness_metrics ""
grep -q 'container="leaving"' "$W/tf/wrfcoin_dns_canary.prom" && bad gone_not_exported "" || ok gone_not_exported
grep -qx 'wrfcoin_dns_canary_expected 1' "$W/tf/wrfcoin_dns_canary_expected.prom" 2>/dev/null \
  && ok expected_marker_written_separately || bad expected_marker_written_separately "$(ls "$W/tf")"
if command -v promtool >/dev/null 2>&1; then
  promtool check metrics < "$W/tf/wrfcoin_dns_canary.prom" >/dev/null 2>&1 && ok textfile_is_valid_exposition || bad textfile_is_valid_exposition "$(promtool check metrics < "$W/tf/wrfcoin_dns_canary.prom" 2>&1)"
fi

# internal-only networks: not applicable (never probed, never a failure); one internal + one normal network,
# or no listed network (network_mode host/container:), is probed as usual
printf '%s\n' "kubo fail int-ipfs" "proxy fail int-a,int-b" "cadvisor fail int-a,frontend" "preview fail -" \
  "wrfcoin-testnet-oracle-reference fail" > "$W/world2"
cp "$W/world" "$W/world.main"; cp "$W/world2" "$W/world"; : > "$W/execs"
run env DNS_CANARY_STATE_DIR="$W/state2"
grep -qx 'DNS_NOT_APPLICABLE kubo (internal networks only)' <<<"$OUT" && grep -qx 'DNS_NOT_APPLICABLE proxy (internal networks only)' <<<"$OUT" \
  && ! grep -qE '^(kubo|proxy) ' "$W/execs" && ok internal_only_not_applicable_and_not_probed || bad internal_only_not_applicable_and_not_probed "$OUT"
grep -qx 'DNS_FAIL cadvisor' <<<"$OUT" && grep -qx 'DNS_FAIL preview' <<<"$OUT" && ok mixed_or_unlisted_networks_still_probed || bad mixed_or_unlisted_networks_still_probed "$OUT"
grep -q 'DNS_CANARY FAIL 3 ' <<<"$OUT" && ! grep -q 'container="kubo"' <(grep consecutive "$W/tf/wrfcoin_dns_canary.prom") \
  && grep -qx 'wrfcoin_dns_canary_not_applicable{container="kubo"} 1' "$W/tf/wrfcoin_dns_canary.prom" \
  && ok not_applicable_never_counts || bad not_applicable_never_counts "$(tail -1 <<<"$OUT") $(cat "$W/tf/wrfcoin_dns_canary.prom")"
grep -q 'wrfcoin_dns_canary_consecutive_failures{container="wrfcoin-testnet-oracle-reference",needs_outside="true"} 1' "$W/tf/wrfcoin_dns_canary.prom" \
  && ok oracle_reference_needs_outside || bad oracle_reference_needs_outside "$(grep oracle "$W/tf/wrfcoin_dns_canary.prom")"
cp "$W/world.main" "$W/world"

# second run: still failing -> 2 in a row; then recovery -> 0
run env DNS_CANARY_SKIP='^skipped-'
[ "$(metric 'wrfcoin_dns_canary_consecutive_failures\{container="wrfcoin-testnet-weather-collector",needs_outside="true"\}')" = 2 ] \
  && ok consecutive_failures_accumulate || bad consecutive_failures_accumulate "$(cat "$W/tf/wrfcoin_dns_canary.prom")"
sed -i 's/^wrfcoin-testnet-weather-collector fail/wrfcoin-testnet-weather-collector ok/' "$W/world"
run env DNS_CANARY_SKIP='^skipped-'
[ "$(metric 'wrfcoin_dns_canary_consecutive_failures\{container="wrfcoin-testnet-weather-collector",needs_outside="true"\}')" = 0 ] \
  && [ "$(metric 'wrfcoin_dns_canary_lookup_ok\{container="wrfcoin-testnet-weather-collector",needs_outside="true"\}')" = 1 ] \
  && ok recovery_resets_to_zero || bad recovery_resets_to_zero "$(cat "$W/tf/wrfcoin_dns_canary.prom")"

# overlap: a held lock makes a second run skip without touching state or metrics
before=$(stat -c %Y "$W/tf/wrfcoin_dns_canary.prom")
( exec 9>"$W/state/lock"; flock 9; sleep 3 ) & holder=$!; sleep 0.5
run env
wait $holder
[ $RC = 0 ] && grep -q 'DNS_CANARY SKIPPED already running' <<<"$OUT" && [ "$(stat -c %Y "$W/tf/wrfcoin_dns_canary.prom")" = "$before" ] \
  && ok overlapping_run_skips || bad overlapping_run_skips "rc=$RC $OUT"

# whole-run bound: two hanging containers with a 1 s run budget -> the second is not checked, run_complete 0
printf '%s\n' "h1 hang" "h2 hang" > "$W/world"
run env DNS_CANARY_RUN_TIMEOUT=1
grep -q 'DNS_NOT_CHECKED h2 (run timeout)' <<<"$OUT" && [ "$(metric wrfcoin_dns_canary_run_complete)" = 0 ] \
  && ok run_timeout_bounds_and_reports || bad run_timeout_bounds_and_reports "$OUT"

# Two prior failures on a mixed network. Switch to internal-only, then
# expire the budget after the next probe, leaving the last container unchecked.
oracle=wrfcoin-testnet-oracle-reference
printf '%s\n' "$oracle fail int-a,bridge" "later fail" > "$W/world"
run env DNS_CANARY_STATE_DIR="$W/state3"
run env DNS_CANARY_STATE_DIR="$W/state3"
grep -Fxq "$oracle 2" "$W/state3/consecutive" || bad missing_oracle_failure_setup "$OUT"
printf '%s\n' "$oracle fail int-a" "tick ok" "later fail" > "$W/world"
: > "$W/execs"
# Advance the clock only when fake Docker records a probe.
cat > "$W/bin/date" <<EOF
#!/usr/bin/env bash
if [ -s "$W/execs" ]; then echo 101; else echo 100; fi
EOF
chmod +x "$W/bin/date"
run env DNS_CANARY_STATE_DIR="$W/state3" DNS_CANARY_RUN_TIMEOUT=1
prom="$W/tf/wrfcoin_dns_canary.prom"
grep -qx 'DNS_NOT_CHECKED later (run timeout)' <<<"$OUT" \
  && [ "$(metric wrfcoin_dns_canary_run_complete)" = 0 ] \
  && grep -Fxq "wrfcoin_dns_canary_not_applicable{container=\"$oracle\"} 1" "$prom" \
  && ! grep -Fq "wrfcoin_dns_canary_consecutive_failures{container=\"$oracle\"" "$prom" \
  && ! grep -q "^$oracle " "$W/state3/consecutive" \
  && grep -Fxq 'wrfcoin_dns_canary_consecutive_failures{container="later",needs_outside="false"} 2' "$prom" \
  && grep -qx 'later 2' "$W/state3/consecutive" \
  && ok incomplete_run_preserves_only_unchecked_failures || bad incomplete_run_preserves_only_unchecked_failures "$OUT $(cat "$W/state3/consecutive")"

DNS_CANARY_NAME='bad name;x' bash "$SCRIPT" >/dev/null 2>&1; rc=$?
[ $rc = 2 ] && ok rejects_unsafe_name || bad rejects_unsafe_name "rc=$rc"
bash "$SCRIPT" --textfile "$W/does-not-exist" >/dev/null 2>&1; rc=$?
[ $rc = 2 ] && ok rejects_missing_textfile_dir || bad rejects_missing_textfile_dir "rc=$rc"

echo "dns-canary tests: $P passed, $F failed"
[ $F = 0 ]
