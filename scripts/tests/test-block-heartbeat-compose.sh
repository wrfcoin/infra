#!/usr/bin/env bash
set -euo pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
cat > "$scratch/render.env" <<'EOF'
WRFCOIN_OPERATOR_TOKEN=render-only-operator
WRFCOIN_CONTRIBUTOR_TOKEN=render-only-contributor
WRFCOIN_READER_TOKEN=render-only-reader
JWT_SECRET=render-only-jwt-not-a-deployment-secret
POSTGRES_PASSWORD=render-only-postgres
REDIS_PASSWORD=render-only-redis
ADMIN_TOKEN=render-only-admin
GRAFANA_ADMIN_PASSWORD=render-only-grafana
N8N_WEBHOOK_SECRET=render-only-webhook
OAUTH_STATE_SECRET=render-only-oauth
RPC_API_KEY=render-only-rpc
WRFCOIN_P2P_EXTERNAL_ADDR=/ip4/198.51.100.7/tcp/9000
WRFCOIN_SEED_P2P_EXTERNAL_ADDR=/ip4/203.0.113.9/tcp/9000
EOF
render() {
    local heartbeat_args=(--profile block-heartbeat-n5)
    if [[ "${1:-}" == ws ]]; then heartbeat_args=(--profile block-heartbeat-ws); fi
    if [[ "${1:-}" == mango ]]; then heartbeat_args=(--profile block-heartbeat-mango); fi
    local overlay_args=(-f "$repo/testnet/docker-compose.block-heartbeat.yml")
    if [[ "${1:-}" == baseline ]]; then heartbeat_args=(--profile block-heartbeat-n5); overlay_args=(-f "$BASELINE_OVERLAY"); fi
    if [[ "${1:-}" == n5rot ]]; then overlay_args+=(-f "$repo/testnet/docker-compose.block-heartbeat-rotation.n5.yml"); fi
    if [[ "${1:-}" == off ]]; then heartbeat_args=(); fi
    if [[ "${1:-}" == base ]]; then heartbeat_args=(); overlay_args=(); fi
    bash "$repo/testnet/tests/render-testnet-compose.sh" --env-file "$scratch/render.env" "${heartbeat_args[@]}" --profile collector \
        -f "$repo/testnet/docker-compose.testnet.yml" \
        -f "$repo/testnet/docker-compose.override.yml" \
        -f "$repo/testnet/docker-compose.cut-miner.yml" \
        "${overlay_args[@]}" config --format json
}
# The heartbeat code is mounted from the compose project dir (testnet/), so the rendered source is the
# checkout's own absolute path: print it as <compose-project-dir>/... so the golden fixture is machine-independent.
# shellcheck disable=SC2016  # the ${...} below are JavaScript template literals, not shell expansions
extract_n5() {
    node -e 'const [repo, file] = process.argv.slice(1); const s = JSON.parse(require("fs").readFileSync(file)).services["block-heartbeat"];
for (const v of s.volumes || []) if (v.source && v.source.startsWith(`${repo}/testnet/`)) v.source = `<compose-project-dir>/${v.source.slice(repo.length + "/testnet/".length)}`;
console.log(JSON.stringify(s, null, 2))' "$1" "$2"
}
render > "$scratch/default.json"
render off > "$scratch/off.json"
render base > "$scratch/base.json"
render n5rot > "$scratch/n5rot.json"
# Golden guard: the default N5 block-heartbeat render must equal the committed fixture (generated from
# the pre-#1327 overlay). A diff, or a missing fixture, FAILS. Regenerate: see the fixture header.
fixture="$repo/scripts/tests/fixtures/block-heartbeat-n5-default.render.yml"
if [[ -n "${BASELINE_OVERLAY:-}" ]]; then
    render baseline > "$scratch/baseline.json"; src="$scratch/baseline.json"
    extract_n5 "$repo" "$src"
    exit 0
fi
[[ -f "$fixture" ]] || { echo "missing golden fixture $fixture" >&2; exit 1; }
extract_n5 "$repo" "$scratch/default.json" > "$scratch/n5-default.render"
grep -v '^#' "$fixture" > "$scratch/fixture.body"
diff "$scratch/fixture.body" "$scratch/n5-default.render" || { echo "N5 default block-heartbeat render differs from golden fixture" >&2; exit 1; }
echo "N5 default render matches golden fixture"
render ws > "$scratch/ws.json"
render mango > "$scratch/mango.json"
for host in n5 ws mango; do
    WRFCOIN_ROOT=/elsewhere/root WRFCOIN_DEPLOY_ROOT=/elsewhere/deploy render "$host" > "$scratch/roots-$host.json"
done
COLLECTOR_CORE4_PATH=/reviewed/core4 WEATHER_COLLECTOR_MINE=false render > "$scratch/first.json"
COLLECTOR_CORE4_PATH=/reviewed/core4 COLLECTOR_MINE=false render > "$scratch/both.json"
node - "$scratch" "$repo" <<'JS'
const fs = require('node:fs');
const assert = require('node:assert/strict');
const read = (name) => JSON.parse(fs.readFileSync(`${process.argv[2]}/${name}.json`));
const base = read('default').services;
const first = read('first').services;
const both = read('both').services;
const original = read('base').services;
assert.equal(read('off').services['block-heartbeat'], undefined);
assert.deepEqual(base['block-heartbeat'].profiles, ['block-heartbeat-n5']);
assert.equal(base['block-heartbeat'].environment.BLOCK_HEARTBEAT_INTERVAL_SECONDS, '77');
assert.equal(base['block-heartbeat'].environment.WRFCOIN_MINER_ADDRESS, base['weather-collector'].environment.WRFCOIN_MINER_ADDRESS);
assert.equal(base['block-heartbeat'].environment.WRFCOIN_OPERATOR_TOKEN, base['weather-collector'].environment.WRFCOIN_OPERATOR_TOKEN);
assert.equal(base['weather-collector'].environment.COLLECTOR_MINE, 'true');
assert.equal(base['weather-collector-multi'].environment.COLLECTOR_MINE, 'true');
assert.equal(first['weather-collector'].environment.COLLECTOR_MINE, 'false');
assert.equal(first['weather-collector-multi'].environment.COLLECTOR_MINE, 'true');
for (const name of ['weather-collector', 'weather-collector-multi']) {
    assert.deepEqual(base[name].volumes, original[name].volumes);
    assert.deepEqual(base[name].command, original[name].command);
    assert.equal(both[name].environment.COLLECTOR_MINE, 'false');
    const mounted = both[name].volumes.filter((v) => ['/app/tests/security', '/app/tests/utils'].includes(v.target));
    assert.equal(mounted.length, 2);
    assert.ok(mounted.every((v) => v.source.startsWith('/reviewed/core4/') && v.read_only));
}
assert.deepEqual(first['wrfcoin-node'], base['wrfcoin-node']);
assert.ok(base['block-heartbeat'].healthcheck.test.includes('--healthcheck'));
// Docker rejects tmpfs options split into separate entries ('nosuid' is not an absolute mount path):
// the flow-sequence entry must stay ONE string, so every rendered tmpfs entry is an absolute path.
assert.deepEqual(base['block-heartbeat'].tmpfs, ['/tmp:noexec,nosuid,size=1m']);
for (const entry of base['block-heartbeat'].tmpfs) assert.ok(entry.startsWith('/'), `tmpfs entry ${entry} is not absolute`);
// Rotation profiles (#1327): off by default, each pinned to its own address with matching SELF.
assert.equal(base['block-heartbeat-ws'], undefined);
assert.equal(base['block-heartbeat-mango'], undefined);
const n5env = base['block-heartbeat'].environment;
assert.ok(!Object.keys(n5env).some((k) => ['BLOCK_HEARTBEAT_ROTATION', 'BLOCK_HEARTBEAT_SELF', 'BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS'].includes(k)));
const rotEnv = read('n5rot').services['block-heartbeat'].environment;
const added = Object.keys(rotEnv).filter((k) => !(k in n5env)).sort();
assert.deepEqual(added, ['BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS', 'BLOCK_HEARTBEAT_MAX_SELF_STREAK', 'BLOCK_HEARTBEAT_MAX_SKEW_SECONDS', 'BLOCK_HEARTBEAT_ROTATION', 'BLOCK_HEARTBEAT_SELF']);
// The streak and skew defaults are the heartbeat's own unset values, so the overlay changes nothing unless .env sets them.
assert.equal(rotEnv.BLOCK_HEARTBEAT_MAX_SELF_STREAK, '0');
assert.equal(rotEnv.BLOCK_HEARTBEAT_MAX_SKEW_SECONDS, '5');
assert.equal(rotEnv.BLOCK_HEARTBEAT_SELF, 'n5-node-a');
// The documented N5 enable path (base + rotation overlay) must start: the overlay carries chain 888's n5 payout,
// and the heartbeat's own config() (the startup check) accepts the rendered environment.
const hb = require(`${process.argv[3]}/testnet/services/block-heartbeat/heartbeat.cjs`);
assert.equal(rotEnv.WRFCOIN_MINER_ADDRESS, hb.PINNED_ADDRESSES['n5-node-a']);
for (const k of Object.keys(n5env)) if (k !== 'WRFCOIN_MINER_ADDRESS') assert.equal(rotEnv[k], n5env[k]);
assert.equal(hb.config(rotEnv).miner, hb.PINNED_ADDRESSES['n5-node-a']);
assert.equal(hb.config(rotEnv).rotation.self, 'n5-node-a');
{ const unset = { ...rotEnv }; delete unset.BLOCK_HEARTBEAT_MAX_SELF_STREAK; delete unset.BLOCK_HEARTBEAT_MAX_SKEW_SECONDS;
  assert.deepEqual(hb.config(rotEnv), hb.config(unset)); }
const ws = read('ws').services['block-heartbeat-ws'];
const mango = read('mango').services['block-heartbeat-mango'];
assert.deepEqual(ws.profiles, ['block-heartbeat-ws']);
assert.deepEqual(mango.profiles, ['block-heartbeat-mango']);
assert.equal(ws.environment.BLOCK_HEARTBEAT_SELF, 'producer-standby');
assert.equal(ws.environment.WRFCOIN_MINER_ADDRESS, '0x39ee2e595a55c71256282fe5c42a398594985b1a');
assert.equal(mango.environment.BLOCK_HEARTBEAT_SELF, 'mango-mini');
assert.equal(mango.environment.WRFCOIN_MINER_ADDRESS, '0xc536d2026661522cb8631b3c723d4af43784a990');
for (const svc of [ws, mango]) {
    assert.equal(svc.environment.BLOCK_HEARTBEAT_ROTATION, 'mango-mini,n5-node-a,producer-standby');
    assert.equal(svc.environment.BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS, '60');
    assert.equal(svc.environment.BLOCK_HEARTBEAT_MAX_SELF_STREAK, '1');
    assert.deepEqual(svc.tmpfs, ['/tmp:noexec,nosuid,size=1m']);
    assert.equal(svc.read_only, true);
    assert.equal(hb.config(svc.environment).miner, svc.environment.WRFCOIN_MINER_ADDRESS); // starts as rendered
}
// The heartbeat code must come from the compose project that was rendered (testnet/services/block-heartbeat),
// never from ${WRFCOIN_ROOT}/infra: a deploy rendered from any other checkout would otherwise run different code.
const projectHeartbeat = `${process.argv[3]}/testnet/services/block-heartbeat`;
for (const [file, name] of [['default', 'block-heartbeat'], ['ws', 'block-heartbeat-ws'], ['mango', 'block-heartbeat-mango'],
    ['roots-n5', 'block-heartbeat'], ['roots-ws', 'block-heartbeat-ws'], ['roots-mango', 'block-heartbeat-mango']]) {
    const app = read(file).services[name].volumes.filter((v) => v.target === '/app');
    assert.equal(app.length, 1, `${file}/${name}: exactly one /app mount`);
    assert.equal(app[0].type, 'bind');
    assert.equal(app[0].read_only, true);
    assert.equal(app[0].source, projectHeartbeat, `${file}/${name}: /app must be mounted from the rendered compose project`);
}
console.log('Compose: five render controls + tmpfs shape + project-relative heartbeat mount passed');
JS
# The heartbeat's own unit tests (turn rule, fallback ranks, payout pinning, self-streak guard, health).
node --test "$repo/testnet/services/block-heartbeat/heartbeat.test.cjs"
