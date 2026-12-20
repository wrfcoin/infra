#!/usr/bin/env bash
# wrfcoin-iot runs on a read-only root, and its server writes winston File logs at logs/ relative to the image's
# working dir /app/backend (server/iot_sensor_networks_server.js: logs/iot-error.log, logs/iot-combined.log).
# The rendered service must keep the root read-only and give that exact dir a tmpfs, or the server exits at start.
set -euo pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
cat > "$scratch/render.env" <<'ENV'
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
ENV
bash "$repo/testnet/tests/render-testnet-compose.sh" --env-file "$scratch/render.env" \
    -f "$repo/testnet/docker-compose.testnet.yml" config --format json > "$scratch/render.json"
node - "$scratch/render.json" <<'JS'
const fs = require('node:fs');
const assert = require('node:assert/strict');
const s = JSON.parse(fs.readFileSync(process.argv[2])).services['wrfcoin-iot'];
assert.ok(s, 'wrfcoin-iot is rendered');
assert.equal(s.read_only, true, 'root stays read-only');
assert.deepEqual(s.command, ['node', 'dist/iot_sensor.cjs']);
assert.equal(s.working_dir, undefined, 'working dir comes from the image (/app/backend)');
const tmpfs = (s.tmpfs || []).map((t) => String(t).split(':')[0]);
assert.ok(tmpfs.includes('/app/backend/logs'), `winston's logs/ dir under /app/backend needs a tmpfs; got ${JSON.stringify(tmpfs)}`);
assert.ok(tmpfs.includes('/tmp') && tmpfs.includes('/app/logs'), 'existing tmpfs mounts kept');
console.log('iot compose logs tmpfs: ok');
JS
