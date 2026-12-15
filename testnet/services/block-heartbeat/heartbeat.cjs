'use strict';

const http = require('node:http');
const fs = require('node:fs');
const { performance } = require('node:perf_hooks');

const HEALTH_FILE = '/tmp/block-heartbeat-health.json';

// Rotation roster: fixed order, mirrors core4 genesis_producer_pins.rs PAYOUT_ADDRESSES
// (verified against origin/main). A host may only ever mine to its OWN pinned address;
// anything else is WrongPayoutAddress and the block is refused by every node.
const ROSTER = ['n5-node-a', 'producer-standby', 'mango-mini'];
const PINNED_ADDRESSES = {
    'n5-node-a': '0x680d51f7543ca70029866956376306d47ce60ed0',
    'producer-standby': '0x39ee2e595a55c71256282fe5c42a398594985b1a',
    'mango-mini': '0xc536d2026661522cb8631b3c723d4af43784a990',
};
// Producer public keys from the same pinned roster (consensus-visible; GET /chain/block/{h} returns
// them as `producer_pubkey`). Used only to recognise this host's own blocks for the self-streak guard.
const PINNED_PUBKEYS = {
    'n5-node-a': '1e5180e7add06bbe07cf2698ec9d4882ae1cfb54b13de67bae92a4e625ceec1a',
    'producer-standby': 'cd77a1f439ec6896727f585e81228795c8008c8f8db7763bb9c42afa8d119aaa',
    'mango-mini': '1f7a4ec7699e361390cb89297a2b4441e676b17c95b122063eda25b1f64e0f1e',
};
// After this many consecutive refused/failed mines the health file is no longer refreshed, so the
// container turns unhealthy (for example, a detached hardware key on an otherwise reachable node).
const MAX_FAILED_MINES_HEALTHY = 3;
const POLL_MS = 5000;
const RETRY_MS = 15000;

function config(env = process.env) {
    const value = env.BLOCK_HEARTBEAT_INTERVAL_SECONDS ?? '77';
    if (!/^\d+$/.test(value) || Number(value) < 30 || Number(value) > 600) {
        throw new Error('invalid interval');
    }
    if ((!/^[1-9][0-9]*$/.test(env.WRFCOIN_CHAIN_ID || '') || env.WRFCOIN_CHAIN_ID === '1') || env.WRFCOIN_NETWORK_ID !== 'testnet') {
        throw new Error('invalid network');
    }
    if (!/^0x[0-9a-fA-F]{40}$/.test(env.WRFCOIN_MINER_ADDRESS || '')
        || !env.WRFCOIN_OPERATOR_TOKEN) throw new Error('invalid authorization');
    const port = Number(env.WRFCOIN_API_PORT || '8556');
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('invalid port');
    const settings = {
        intervalMs: Number(value) * 1000,
        host: env.WRFCOIN_API_HOST || 'wrfcoin-node', port,
        miner: env.WRFCOIN_MINER_ADDRESS, token: env.WRFCOIN_OPERATOR_TOKEN,
    };
    const rotationVars = ['BLOCK_HEARTBEAT_ROTATION', 'BLOCK_HEARTBEAT_SELF',
        'BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS', 'BLOCK_HEARTBEAT_MAX_SKEW_SECONDS',
        'BLOCK_HEARTBEAT_MAX_SELF_STREAK'];
    const requested = rotationVars.some((name) => env[name] !== undefined && env[name] !== '');
    if (!requested) return settings; // legacy mode: byte-for-byte unchanged
    if (env.BLOCK_HEARTBEAT_ROTATION !== ROSTER.join(',')) throw new Error('invalid rotation roster');
    const self = env.BLOCK_HEARTBEAT_SELF;
    if (!ROSTER.includes(self)) throw new Error('invalid rotation self');
    if (env.WRFCOIN_MINER_ADDRESS.toLowerCase() !== PINNED_ADDRESSES[self]) {
        throw new Error('payout address does not match pinned address');
    }
    const step = env.BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS ?? '60';
    if (!/^\d+$/.test(step) || Number(step) < 1 || Number(step) > 600) throw new Error('invalid fallback step');
    const skew = env.BLOCK_HEARTBEAT_MAX_SKEW_SECONDS ?? '5';
    if (!/^\d+$/.test(skew) || Number(skew) > 60) throw new Error('invalid max skew');
    // 0 = off (default). N = never mine on top of N consecutive blocks this host produced itself,
    // so an isolated host can extend its own fork by at most N blocks.
    const streak = env.BLOCK_HEARTBEAT_MAX_SELF_STREAK ?? '0';
    if (!/^\d+$/.test(streak) || Number(streak) > 10) throw new Error('invalid max self streak');
    return {
        ...settings, miner: PINNED_ADDRESSES[self],
        rotation: { roster: ROSTER, self, stepMs: Number(step) * 1000, maxSkewMs: Number(skew) * 1000,
            maxSelfStreak: Number(streak), pubkey: PINNED_PUBKEYS[self] },
    };
}

// Pure turn rule. next = tip+1 is owned by roster[next % 3]; the owner mines once the tip is
// `interval` old; others only after interval + rank*step (rank = distance after the owner).
function decide({ tip, tipMs, nowMs, intervalMs, rotation }) {
    if (tipMs - nowMs > rotation.maxSkewMs) return { action: 'clock_skew' };
    const { roster, self, stepMs } = rotation;
    const owner = (tip + 1) % roster.length;
    const rank = (roster.indexOf(self) - owner + roster.length) % roster.length;
    const age = nowMs - tipMs;
    return { action: age >= intervalMs + rank * stepMs ? 'mine' : 'wait', rank };
}

// Response caps. The tip read is a bounded summary (no transactions), so a large tip block can never make
// every producer discard it; the header read (producer key) is only made when the self-streak guard needs it.
const TIP_CAP = 65536;
const HEADER_CAP = 1048576;

function getJson(settings, path, cap = TIP_CAP) {
    return new Promise((resolve) => {
        let finished = false;
        const done = (value) => { if (!finished) { finished = true; resolve(value); } };
        const request = http.request({ hostname: settings.host, port: settings.port, path, method: 'GET' },
            (response) => {
                let data = '';
                let over = false;
                response.on('data', (chunk) => {
                    if (over) return;
                    data += chunk;
                    if (data.length > cap) { over = true; data = ''; request.destroy(); } // cap, never log
                });
                response.on('error', () => done(null));
                response.on('end', () => {
                    if (over || response.statusCode !== 200) return done(null);
                    try { done(JSON.parse(data)); } catch { done(null); }
                });
            });
        const timer = setTimeout(() => request.destroy(), 10000);
        request.on('close', () => { clearTimeout(timer); done(null); });
        request.on('error', () => done(null));
        request.end();
    });
}

// producer_pubkey is serialized as a 32-byte array (serde default for [u8; 32]); accept a hex string too.
// Anything else (missing, all-zero unsigned block, malformed) is null: "not known to be this host".
function producerHex(value) {
    let hex = null;
    if (Array.isArray(value) && value.length === 32
        && value.every((b) => Number.isInteger(b) && b >= 0 && b <= 255)) {
        hex = value.map((b) => b.toString(16).padStart(2, '0')).join('');
    } else if (typeof value === 'string' && /^[0-9a-fA-F]{64}$/.test(value)) {
        hex = value.toLowerCase();
    }
    return hex && !/^0+$/.test(hex) ? hex : null;
}

function hashHex(value) {
    return typeof value === 'string' && /^[0-9a-fA-F]{64}$/.test(value) ? value.toLowerCase() : null;
}

// GET /chain/blocks?limit=N -> { data: { chain_height, blocks: [{ height, hash, prev_block_hash, timestamp, ... }] } },
// oldest first. A summary per block (no transactions, no metadata), so the response stays small.
async function readSummaries(settings, limit) {
    const body = await getJson(settings, `/chain/blocks?limit=${limit}`, TIP_CAP);
    const data = body && body.data;
    if (!data || !Array.isArray(data.blocks) || !Number.isSafeInteger(data.chain_height)) return null;
    const blocks = [];
    for (const b of data.blocks) {
        const hash = hashHex(b && b.hash);
        const prev = hashHex(b && b.prev_block_hash);
        const tipMs = Date.parse(b && b.timestamp);
        if (!hash || !prev || !Number.isFinite(tipMs) || !Number.isSafeInteger(b.height) || b.height < 0) return null;
        blocks.push({ height: b.height, hash, prev, tipMs });
    }
    return { chainHeight: data.chain_height, blocks };
}

// The tip the rotation decision is made on: height, hash (sent back as expected_parent) and timestamp.
async function readTip(settings) {
    const summary = await readSummaries(settings, 1);
    const tip = summary && summary.blocks[summary.blocks.length - 1];
    if (!tip || tip.height !== summary.chainHeight) return null;
    return { tip: tip.height, tipMs: tip.tipMs, hash: tip.hash };
}

// GET /chain/header/{h} -> { data: { header: { height, producer_pubkey, ... } } }: the producer key of one block.
async function readProducer(settings, height) {
    const body = await getJson(settings, `/chain/header/${height}`, HEADER_CAP);
    const header = body && body.data && body.data.header;
    if (!header || header.height !== height) return null;
    return producerHex(header.producer_pubkey);
}

// True when the newest `count` blocks (tip, tip-1, ...) were all produced by `pubkey`. A block whose producer
// cannot be read counts as "not mine", so a read failure never blocks production (the guard fails open).
async function selfStreak(state, count, pubkey, producerAt) {
    if (count < 1) return false;
    for (let i = 0; i < count; i++) {
        const height = state.tip - i;
        if (height < 0) return false;
        let producer = null;
        try { producer = await producerAt(height); } catch { producer = null; }
        if (producer !== pubkey) return false;
    }
    return true;
}

// `parent` (rotation only): { hash, height } of the tip the decision was made on. A node with compare-and-mine
// builds only on exactly that block (else 409); an older node ignores the two fields.
function mine(settings, parent) {
    return new Promise((resolve) => {
        const body = JSON.stringify(parent
            ? { miner_address: settings.miner, expected_parent: parent.hash, expected_parent_height: parent.height }
            : { miner_address: settings.miner });
        let finished = false;
        const done = (result) => {
            if (!finished) { finished = true; resolve(result); }
        };
        const request = http.request({
            hostname: settings.host, port: settings.port, path: '/blocks/mine', method: 'POST',
            headers: {
                Authorization: `Bearer ${settings.token}`,
                'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body),
            },
        }, (response) => {
            let data = '';
            response.on('data', (chunk) => {
                data += chunk;
                if (data.length > 65536) request.destroy();
            });
            response.on('error', () => done({ status: 'network_error' }));
            response.on('end', () => {
                let height;
                try { height = JSON.parse(data).height; } catch { /* never log response bodies */ }
                done({ status: response.statusCode,
                    ...(Number.isSafeInteger(height) && height >= 0 ? { height } : {}) });
            });
        });
        // Absolute timeout bounds the entire request, including a trickling body.
        const timer = setTimeout(() => request.destroy(), 10000);
        request.on('close', () => clearTimeout(timer));
        request.on('error', () => done({ status: 'network_error' }));
        request.end(body);
    });
}

async function runRotation(settings, dependencies = {}) {
    const sleep = dependencies.sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    const wall = dependencies.wallNow || (() => Date.now());
    const read = dependencies.read || (() => readTip(settings));
    const producerAt = dependencies.producerAt || ((height) => readProducer(settings, height));
    const summaries = dependencies.summaries || ((limit) => readSummaries(settings, limit));
    const request = dependencies.mine || ((parent) => mine(settings, parent));
    const touch = dependencies.touch || (() => {
        fs.writeFileSync(HEALTH_FILE, JSON.stringify({ at: Date.now(), intervalMs: settings.intervalMs }));
    });
    const record = dependencies.record || ((result) => console.log(JSON.stringify(result)));
    const stopped = dependencies.stopped || (() => false);
    let lastSkew = false;
    let lastStreak = false;
    let failedMines = 0;
    let parentMismatches = 0;
    while (!stopped()) {
        let pause = POLL_MS;
        let state = null;
        try { state = await read(); } catch { state = null; }
        if (state) {
            const verdict = decide({ ...state, nowMs: wall(), intervalMs: settings.intervalMs,
                rotation: settings.rotation });
            if (verdict.action === 'clock_skew') {
                if (!lastSkew) record({ status: 'clock_skew' });
                lastSkew = true;
            } else {
                lastSkew = false;
                if (failedMines < MAX_FAILED_MINES_HEALTHY && typeof touch === 'function') {
                    try { touch(); } catch { /* health is best effort */ }
                }
                const { maxSelfStreak, pubkey } = settings.rotation;
                let streak = false;
                if (verdict.action === 'mine' && maxSelfStreak > 0) {
                    streak = await selfStreak(state, maxSelfStreak, pubkey, producerAt);
                }
                if (streak) {
                    if (!lastStreak) record({ status: 'self_streak' });
                    lastStreak = true;
                } else if (verdict.action === 'mine') {
                    lastStreak = false;
                    let result;
                    try { result = await request({ hash: state.hash, height: state.tip }); } catch { result = { status: 'network_error' }; }
                    record({ status: result.status,
                        ...(Number.isSafeInteger(result.height) && result.height >= 0 ? { height: result.height } : {}) });
                    if (result.status === 201) {
                        failedMines = 0;
                        // A node without compare-and-mine ignores expected_parent: check what it actually built on.
                        if (result.height === state.tip + 1) {
                            let view = null;
                            try { view = await summaries(4); } catch { view = null; }
                            const mined = view && view.blocks.find((b) => b.height === result.height);
                            if (mined && mined.prev !== state.hash) {
                                parentMismatches += 1;
                                record({ status: 'parent_mismatch', height: result.height, count: parentMismatches });
                            }
                        }
                    } else if (result.status === 409) {
                        // The tip moved (compare-and-mine refused, or a stale-tip race): decide again on the next poll.
                    } else {
                        pause = RETRY_MS;
                        failedMines = Math.min(failedMines + 1, MAX_FAILED_MINES_HEALTHY);
                    }
                } else {
                    lastStreak = false;
                }
            }
        }
        if (stopped()) break;
        await sleep(pause);
    }
}

async function run(settings, dependencies = {}) {
    if (settings.rotation) return runRotation(settings, dependencies);
    const now = dependencies.now || (() => performance.now());
    const sleep = dependencies.sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    const request = dependencies.mine || (() => mine(settings));
    const record = dependencies.record || ((result) => {
        console.log(JSON.stringify(result));
        if (result.status === 201 && Number.isSafeInteger(result.height)) {
            fs.writeFileSync(HEALTH_FILE, JSON.stringify({ at: Date.now(), intervalMs: settings.intervalMs }));
        }
    });
    const stopped = dependencies.stopped || (() => false);
    const epoch = now();
    let deadline = epoch;
    let failures = 0;
    while (!stopped()) {
        await sleep(Math.max(0, deadline - now()));
        if (stopped()) break;
        let result;
        try { result = await request(); } catch { result = { status: 'network_error' }; }
        // Serialize every call; no credentials, response bodies, or error messages reach logs.
        record({ status: result.status,
            ...(Number.isSafeInteger(result.height) && result.height >= 0 ? { height: result.height } : {}) });
        failures = result.status === 201 ? 0 : Math.min(failures + 1, 10);
        const backoff = failures ? Math.min(600000, settings.intervalMs * 2 ** failures) : 0;
        const earliest = now() + backoff;
        // Retain the original monotonic grid, skipping missed slots without catch-up bursts.
        deadline = epoch + (Math.floor((earliest - epoch) / settings.intervalMs) + 1) * settings.intervalMs;
    }
}

function healthy(now = Date.now(), filename = HEALTH_FILE) {
    try {
        const state = JSON.parse(fs.readFileSync(filename, 'utf8'));
        return Number.isFinite(state.at) && Number.isFinite(state.intervalMs)
            && state.intervalMs >= 30000 && state.intervalMs <= 600000
            && now >= state.at && now - state.at <= 3 * state.intervalMs + 10000;
    } catch { return false; }
}

if (require.main === module) {
    if (process.argv[2] === '--healthcheck') process.exit(healthy() ? 0 : 1);
    let settings;
    try { settings = config(); } catch {
        console.log(JSON.stringify({ status: 'invalid_configuration' }));
        process.exit(1);
    }
    run(settings).catch(() => { console.log(JSON.stringify({ status: 'fatal' })); process.exit(1); });
}

module.exports = { config, mine, run, runRotation, decide, readTip, readSummaries, readProducer, producerHex, selfStreak, healthy,
    ROSTER, PINNED_ADDRESSES, PINNED_PUBKEYS, MAX_FAILED_MINES_HEALTHY };
