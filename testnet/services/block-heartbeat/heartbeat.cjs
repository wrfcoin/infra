'use strict';

const http = require('node:http');
const fs = require('node:fs');
const crypto = require('node:crypto');
const { performance } = require('node:perf_hooks');

const HEALTH_FILE = '/tmp/block-heartbeat-health.json';

// Rotation roster, sorted by producer_id: the order consensus turn order (core4 producer_turn_order_v1) uses, because
// the state root commits members in id order only. Height h belongs to ROSTER[h % 3]. A host may only ever mine to
// its OWN pinned address; anything else is WrongPayoutAddress and the block is refused by every node.
const ROSTER = ['mango-mini', 'n5-node-a', 'producer-standby'];
const isSorted = (ids) => ids.every((id, i) => i === 0 || ids[i - 1] < id);
if (!isSorted(ROSTER)) throw new Error('ROSTER must be sorted by producer_id');
// Chain 888's genesis producer set (testnet/cut-pins.env WRFCOIN_GENESIS_PRODUCER_SET; nodes take the set from that
// value, and consensus checks each coinbase against it). It differs from core4's compiled-in
// genesis_producer_pins.rs for n5-node-a: 888 pays n5 at 0x19147ee4..., not 0x680d51f7... A heartbeat test parses
// cut-pins.env and requires these tables to equal it.
const PINNED_ADDRESSES = {
    'n5-node-a': '0x19147ee4e2057669db0d9ff98559266ebbff8cf9',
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
// Mainnet (WRFCOIN_NETWORK_ID=mainnet): the roster is NOT compiled in. It is the chain's genesis producer-set file
// (core4 WRFCOIN_GENESIS_PRODUCER_SET, version 1: producer_id / payout_address / public_key), the same bytes every
// node of that chain reads, pinned here by sha256. The chain id is the exact string "111" (core4
// crypto::mainnet::CHAIN_ID; compared as a string, never parsed as a number).
const MAINNET_CHAIN_ID = '111';
function loadRosterFile(env, readFile) {
    const file = env.BLOCK_HEARTBEAT_ROSTER_FILE;
    const want = env.BLOCK_HEARTBEAT_ROSTER_SHA256 || '';
    if (!file || !/^[0-9a-f]{64}$/.test(want)) throw new Error('invalid roster pin');
    const raw = readFile(file);
    if (crypto.createHash('sha256').update(raw).digest('hex') !== want) throw new Error('roster file sha256 mismatch');
    let doc;
    try { doc = JSON.parse(raw.toString('utf8')); } catch { throw new Error('invalid roster file'); }
    if (!doc || doc.version !== 1 || !Array.isArray(doc.members) || doc.members.length < 1 || doc.members.length > 64) {
        throw new Error('invalid roster file');
    }
    const addresses = Object.create(null);
    const pubkeys = Object.create(null);
    for (const m of doc.members) {
        if (!m || typeof m.producer_id !== 'string' || !/^[a-z0-9][a-z0-9-]{0,62}$/.test(m.producer_id)
            || typeof m.payout_address !== 'string' || !/^0x[0-9a-f]{40}$/.test(m.payout_address)
            || typeof m.public_key !== 'string' || !/^[0-9a-f]{64}$/.test(m.public_key)
            || m.producer_id in addresses
            || Object.values(pubkeys).includes(m.public_key)) throw new Error('invalid roster member');
        addresses[m.producer_id] = m.payout_address;
        pubkeys[m.producer_id] = m.public_key;
    }
    return { roster: Object.keys(addresses).sort(), addresses, pubkeys };
}

const MAX_FAILED_MINES_HEALTHY = 3;
const POLL_MS = 5000;
const RETRY_MS = 15000;

function config(env = process.env, readFile = fs.readFileSync) {
    const value = env.BLOCK_HEARTBEAT_INTERVAL_SECONDS ?? '77';
    if (!/^\d+$/.test(value) || Number(value) < 30 || Number(value) > 600) {
        throw new Error('invalid interval');
    }
    let pins;
    if (env.WRFCOIN_NETWORK_ID === 'testnet') {
        // Chain id is an opaque label, never parsed as a number ("001" and "1" are different chains). It must be a
        // short, plain token; "1" stays refused as before.
        const chain = env.WRFCOIN_CHAIN_ID || '';
        if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(chain) || chain === '1') {
            throw new Error('invalid network');
        }
        pins = { roster: ROSTER, addresses: PINNED_ADDRESSES, pubkeys: PINNED_PUBKEYS };
    } else if (env.WRFCOIN_NETWORK_ID === 'mainnet') {
        if (env.WRFCOIN_CHAIN_ID !== MAINNET_CHAIN_ID) throw new Error('invalid network');
    } else {
        throw new Error('invalid network');
    }
    if (!/^0x[0-9a-fA-F]{40}$/.test(env.WRFCOIN_MINER_ADDRESS || '')
        || !env.WRFCOIN_OPERATOR_TOKEN) throw new Error('invalid authorization');
    const port = Number(env.WRFCOIN_API_PORT || '8556');
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('invalid port');
    if (!pins) pins = loadRosterFile(env, readFile);
    // The node this heartbeat mines on must report exactly this chain (checked before every mine): optional
    // WRFCOIN_GENESIS_HASH pins its block one too; on mainnet it is required once the chain is past height 0.
    const genesis = (env.WRFCOIN_GENESIS_HASH || '').replace(/^0x/, '');
    if (genesis && !/^[0-9a-f]{64}$/.test(genesis)) throw new Error('invalid genesis pin');
    const settings = {
        intervalMs: Number(value) * 1000,
        host: env.WRFCOIN_API_HOST || 'wrfcoin-node', port,
        miner: env.WRFCOIN_MINER_ADDRESS, token: env.WRFCOIN_OPERATOR_TOKEN,
        identity: { chainId: env.WRFCOIN_CHAIN_ID, networkId: env.WRFCOIN_NETWORK_ID, genesis: genesis || null },
    };
    const rotationVars = ['BLOCK_HEARTBEAT_ROTATION', 'BLOCK_HEARTBEAT_SELF',
        'BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS', 'BLOCK_HEARTBEAT_MAX_SKEW_SECONDS',
        'BLOCK_HEARTBEAT_MAX_SELF_STREAK'];
    const requested = rotationVars.some((name) => env[name] !== undefined && env[name] !== '');
    const guardVars = ['BLOCK_HEARTBEAT_MIN_PEERS', 'BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS'];
    if (!requested && guardVars.some((name) => env[name] !== undefined && env[name] !== '')) {
        // The peer guard only exists in rotation mode; refuse rather than silently run without it.
        throw new Error('peer guard needs rotation mode');
    }
    if (!requested) {
        // legacy mode (one miner): testnet unchanged; mainnet may only pay a seated producer's own address
        if (env.WRFCOIN_NETWORK_ID === 'mainnet'
            && !Object.values(pins.addresses).includes(env.WRFCOIN_MINER_ADDRESS.toLowerCase())) {
            throw new Error('payout address is not a seated producer');
        }
        return settings;
    }
    const roster = (env.BLOCK_HEARTBEAT_ROTATION || '').split(',');
    if (!isSorted(roster)) throw new Error('rotation roster must be sorted by producer_id (consensus turn order)');
    if (env.BLOCK_HEARTBEAT_ROTATION !== pins.roster.join(',')) throw new Error('invalid rotation roster');
    const self = env.BLOCK_HEARTBEAT_SELF;
    if (!pins.roster.includes(self)) throw new Error('invalid rotation self');
    if (env.WRFCOIN_MINER_ADDRESS.toLowerCase() !== pins.addresses[self]) {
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
    // Peer guard. 0 = off (default; a host that must keep the chain going alone, e.g. N5 on 888, leaves it off).
    // N = never mine while the local node reports fewer than N connected peers (it cannot know the real tip), and
    // after a dip below N (or a heartbeat start) hold for `settle` seconds when the tip is older than 2 intervals,
    // so the node can sync what it missed before this host builds on a stale tip.
    const minPeers = env.BLOCK_HEARTBEAT_MIN_PEERS ?? '0';
    if (!/^\d+$/.test(minPeers) || Number(minPeers) > 16) throw new Error('invalid min peers');
    const settle = env.BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS ?? '30';
    if (!/^\d+$/.test(settle) || Number(settle) > 600) throw new Error('invalid peer settle');
    return {
        ...settings, miner: pins.addresses[self],
        rotation: { roster: pins.roster, self, stepMs: Number(step) * 1000, maxSkewMs: Number(skew) * 1000,
            maxSelfStreak: Number(streak), pubkey: pins.pubkeys[self],
            peerGuard: Number(minPeers) > 0 ? { minPeers: Number(minPeers), settleMs: Number(settle) * 1000 } : null },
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

// Pure peer-guard rule: null (go ahead) or the hold status. `peers` is the local node's connected-peer count (null when
// unreadable), `lowAtMs` the last time it was below the minimum (or the heartbeat start).
function peerHold(guard, { peers, lowAtMs, nowMs, tipMs, intervalMs }) {
    if (!guard) return null;
    if (!Number.isSafeInteger(peers)) return 'peers_unknown';
    if (peers < guard.minPeers) return 'isolated';
    if (nowMs - lowAtMs < guard.settleMs && nowMs - tipMs > 2 * intervalMs) return 'peer_settle';
    return null;
}

// Pure: is the local node still fetching blocks? `target` is the height it is syncing to (null when unreadable or
// already there). Only asked about a tip older than 2 intervals, so a chain that runs normally is never held. A node
// whose tip has not moved for SYNC_HOLD_MS is let go: a peer that names a height nobody has must not stop this host.
const SYNC_HOLD_MS = 30 * 60 * 1000;
function syncHold({ target, tip, tipMs, tipSeenAtMs, nowMs, intervalMs }) {
    if (!Number.isSafeInteger(target) || target < tip + 2) return null;
    if (nowMs - tipMs <= 2 * intervalMs || nowMs - tipSeenAtMs >= SYNC_HOLD_MS) return null;
    return 'catching_up';
}

const peersOf = (info) => (info && Number.isSafeInteger(info.peers) && info.peers >= 0 ? info.peers : null);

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
    // Height zero: core4 answers { blocks: [], chain_height: 0, returned: 0 }. Nothing to build on yet; block one is
    // the operator's cut, never a heartbeat's (README "Block one").
    if (summary && summary.chainHeight === 0 && summary.blocks.length === 0) return { tip: 0, empty: true };
    const tip = summary && summary.blocks[summary.blocks.length - 1];
    if (!tip || tip.height !== summary.chainHeight) return null;
    return { tip: tip.height, tipMs: tip.tipMs, hash: tip.hash };
}

// A block hash as the API writes it: 64 hex, or (inside the light header) serde's { hash_type, bytes: [32] }.
function anyHashHex(value) {
    if (value && typeof value === 'object' && !Array.isArray(value)) return producerHexAny(value.bytes);
    return hashHex(value);
}
// 32 bytes as hex (array or hex string), zeros kept: used for hashes.
function producerHexAny(value) {
    if (Array.isArray(value) && value.length === 32 && value.every((b) => Number.isInteger(b) && b >= 0 && b <= 255)) {
        return value.map((b) => b.toString(16).padStart(2, '0')).join('');
    }
    return hashHex(value);
}
// Producer identity of a block: its 64-hex key, '' for an unsigned (all-zero) block, which is confirmed NOT any
// seated producer, or null when malformed (unknown).
function producerId(value) {
    const hex = producerHexAny(value);
    if (!hex) return null;
    return /^0+$/.test(hex) ? '' : hex;
}

// Hash-bound producer entries: { height, hash, prev, producer } per block. Nodes with GET /chain/producers return
// fixed-size entries for the newest N blocks in one bounded read; older nodes have only the light header, whose
// size grows with the block (transaction hashes, metadata), so it is read under its own cap and an over-cap or
// unreadable header is UNKNOWN, never "someone else".
async function readProducerEntries(settings, limit) {
    const body = await getJson(settings, `/chain/producers?limit=${limit}`, TIP_CAP);
    const data = body && body.data;
    if (!data || !Array.isArray(data.blocks)) return null;
    return data.blocks.map((b) => ({ height: b && b.height, hash: hashHex(b && b.hash),
        prev: hashHex(b && b.prev_block_hash), producer: producerId(b && b.producer_pubkey) }));
}
async function readHeaderEntry(settings, height) {
    const body = await getJson(settings, `/chain/header/${height}`, HEADER_CAP);
    const header = body && body.data && body.data.header;
    if (!header || header.height !== height) return null;
    return { height, hash: anyHashHex(header.declared_hash), prev: anyHashHex(header.prev_block_hash),
        producer: producerId(header.producer_pubkey) };
}

// Did this host produce each of the newest `count` blocks, walking back from the exact tip the decision was made
// on (state.hash) by parent hash? 'streak' = all `count` are confirmed ours; 'clear' = one is confirmed someone
// else's (or the chain is shorter); 'unknown' = some identity could not be confirmed. 'unknown' must not let a host
// extend its own run, so the caller treats it like 'streak' (does not mine) but logs it separately.
async function selfStreak(state, count, pubkey, reads) {
    if (count < 1) return 'clear';
    let listed = null;
    try { listed = await reads.entries(count); } catch { listed = null; }
    let expected = state.hash;
    for (let i = 0; i < count; i++) {
        const height = state.tip - i;
        if (height < 0) return 'clear';
        let entry = listed && listed.find((e) => e.height === height && e.hash === expected);
        if (!entry) {
            try { entry = await reads.header(height); } catch { entry = null; }
            if (entry && entry.hash !== expected) entry = null;
        }
        if (!entry || entry.producer === null || !entry.prev) return 'unknown';
        if (entry.producer !== pubkey) return 'clear';
        expected = entry.prev;
    }
    return 'streak';
}

// GET /network/info (no token needed). null ONLY when nothing could be read (transport, HTTP status or JSON failure).
// A parsed body keeps whatever identity it reports; a missing or malformed height is height: null, never "unreadable",
// so a reported chain_id / network_id is always checked.
async function readIdentity(settings) {
    const body = await getJson(settings, '/network/info', TIP_CAP);
    const d = body && typeof body === 'object' ? (body.data && typeof body.data === 'object' ? body.data : body) : null;
    if (!d) return null;
    const g = typeof d.genesis_hash === 'string' ? d.genesis_hash.replace(/^0x/, '').toLowerCase() : null;
    return { chainId: d.chain_id, networkId: d.network_id, genesis: g && /^[0-9a-f]{64}$/.test(g) ? g : null,
        height: Number.isSafeInteger(d.chain_height) && d.chain_height >= 0 ? d.chain_height : null,
        peers: Number.isSafeInteger(d.peer_count) && d.peer_count >= 0 ? d.peer_count : null };
}

// GET /node/sync/status (no token needed): the height the node is syncing to, or null.
async function readSyncTarget(settings) {
    const body = await getJson(settings, '/node/sync/status', TIP_CAP);
    const d = body && typeof body === 'object' ? (body.data && typeof body.data === 'object' ? body.data : body) : null;
    const target = d && d.p2p_sync && d.p2p_sync.target_height;
    return Number.isSafeInteger(target) && target >= 0 ? target : null;
}

// Pure: null when the node is the configured chain, else { status, field } (field names only, never values).
// Chain id and network id are compared as exact strings: a node answering chain_id 111 (a JSON number), "0111" or
// the testnet's "888" is a different chain. The genesis pin, when set, must match once the node has block one.
// `tip` (rotation): the height the decision was made on. A node reporting height 0 under a positive tip is not the
// node that served the tip: a mismatch, never "block one".
// An UNREADABLE identity is fail-closed on mainnet and whenever a genesis is pinned. A testnet heartbeat with no pin
// keeps the earlier behaviour (log it, still mine): a flaky /network/info must not stop chain 888.
function identityProblem(identity, info, tip) {
    const unreadable = () => (identity.networkId === 'testnet' && !identity.genesis
        ? { status: 'identity_unreadable', proceed: true } : { status: 'identity_unreadable' });
    if (!info) return unreadable();
    if (typeof info.chainId !== 'string' || info.chainId !== identity.chainId) return { status: 'identity_mismatch', field: 'chain_id' };
    if (typeof info.networkId !== 'string' || info.networkId !== identity.networkId) return { status: 'identity_mismatch', field: 'network_id' };
    // Reported ids are checked above even when the height is missing; only then is a missing height "unreadable".
    if (!Number.isSafeInteger(info.height)) return unreadable();
    if (Number.isSafeInteger(tip) && tip > 0 && info.height === 0) return { status: 'identity_mismatch', field: 'chain_height' };
    if (info.height >= 1) {
        if (identity.genesis && info.genesis !== identity.genesis) return { status: 'identity_mismatch', field: 'genesis_hash' };
        if (!identity.genesis && identity.networkId === 'mainnet') return { status: 'genesis_unpinned' };
    }
    return null;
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
                let parsed = {};
                try { parsed = JSON.parse(data) || {}; } catch { /* never log response bodies */ }
                const { height } = parsed;
                const hash = hashHex(parsed.hash);
                const code = parsed.error && parsed.error.code;
                done({ status: response.statusCode,
                    ...(Number.isSafeInteger(height) && height >= 0 ? { height } : {}),
                    ...(hash ? { hash } : {}),
                    ...(typeof code === 'string' && /^[A-Z_]{1,40}$/.test(code) ? { code } : {}) });
            });
        });
        // Absolute timeout bounds the entire request, including a trickling body.
        const timer = setTimeout(() => request.destroy(), 10000);
        request.on('close', () => clearTimeout(timer));
        request.on('error', () => done({ status: 'network_error' }));
        request.end(body);
    });
}

// One finding or null. unexpected_height: the node built at a height other than tip+1 (it was not on the decided
// tip). parent_unverified: the returned block (height + hash) is not in a bounded read of the chain (a reorg, a
// missing hash, or the read failed): nothing can be said about its parent. parent_mismatch: it is there and its
// parent is not the decided tip.
async function audit(result, state, summaries) {
    const height = Number.isSafeInteger(result.height) ? result.height : null;
    if (height !== state.tip + 1) return { status: 'unexpected_height', height, expected: state.tip + 1 };
    let view = null;
    try { view = await summaries(6); } catch { view = null; }
    const mined = view && result.hash && view.blocks.find((b) => b.height === height && b.hash === result.hash);
    if (!mined) return { status: 'parent_unverified', height };
    if (mined.prev !== state.hash) return { status: 'parent_mismatch', height };
    return null;
}

async function runRotation(settings, dependencies = {}) {
    const sleep = dependencies.sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    const wall = dependencies.wallNow || (() => Date.now());
    const read = dependencies.read || (() => readTip(settings));
    const streakReads = dependencies.streakReads || {
        entries: (limit) => readProducerEntries(settings, limit),
        header: (height) => readHeaderEntry(settings, height),
    };
    const summaries = dependencies.summaries || ((limit) => readSummaries(settings, limit));
    const request = dependencies.mine || ((parent) => mine(settings, parent));
    const identify = dependencies.identity || (() => readIdentity(settings));
    const syncTarget = dependencies.syncTarget || (() => readSyncTarget(settings));
    const touch = dependencies.touch || (() => {
        fs.writeFileSync(HEALTH_FILE, JSON.stringify({ at: Date.now(), intervalMs: settings.intervalMs }));
    });
    const record = dependencies.record || ((result) => console.log(JSON.stringify(result)));
    const stopped = dependencies.stopped || (() => false);
    let lastSkew = false;
    let lastStreak = null;
    let lastIdentity = null;
    let failedMines = 0;
    let auditFindings = 0;
    const guard = settings.rotation.peerGuard;
    let lowPeersAtMs = wall();   // a heartbeat start counts as a fresh connection: settle before a stale-tip mine
    let lastPeerHold = null;
    let tipSeen = { hash: null, atMs: wall() };   // the newest tip and when this heartbeat first saw it
    while (!stopped()) {
        let pause = POLL_MS;
        let state = null;
        try { state = await read(); } catch { state = null; }
        // Peer guard on: read the node's peer count on every poll, so a dip between this host's turns is seen.
        let polled = null;
        if (guard) {
            try { polled = await identify(); } catch { polled = null; }
            const peers = peersOf(polled);
            if (peers === null || peers < guard.minPeers) lowPeersAtMs = wall();
        }
        if (state && state.empty) {
            // Verified height zero: wait for the operator's block-one cut, stay healthy, never mine.
            if (lastStreak !== 'awaiting_block_one') record({ status: 'awaiting_block_one' });
            lastStreak = 'awaiting_block_one';
            if (failedMines < MAX_FAILED_MINES_HEALTHY && typeof touch === 'function') {
                try { touch(); } catch { /* health is best effort */ }
            }
        } else if (state) {
            if (state.hash !== tipSeen.hash) tipSeen = { hash: state.hash, atMs: wall() };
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
                let streak = 'clear';
                if (verdict.action === 'mine' && maxSelfStreak > 0) {
                    streak = await selfStreak(state, maxSelfStreak, pubkey, streakReads);
                }
                if (streak !== 'clear') {
                    // 'unknown' is held like a streak: an unconfirmed identity never extends this host's own run.
                    const status = streak === 'streak' ? 'self_streak' : 'streak_unknown';
                    if (lastStreak !== status) record({ status });
                    lastStreak = status;
                } else if (verdict.action === 'mine') {
                    lastStreak = null;
                    // Peer guard, early (cheap) check on this poll's read. Not a failure: health stays fresh; logged once.
                    const early = peerHold(guard, { peers: peersOf(polled), lowAtMs: lowPeersAtMs, nowMs: wall(),
                        tipMs: state.tipMs, intervalMs: settings.intervalMs });
                    if (early) {
                        if (lastPeerHold !== early) record({ status: early });
                        lastPeerHold = early;
                        if (stopped()) break;
                        await sleep(pause);
                        continue;
                    }
                    // Identity (and, with the guard on, the peer count) is read fresh right before the mine request,
                    // after every other read: a peer lost during the streak/producer reads must still hold.
                    let info = null;
                    try { info = await identify(); } catch { info = null; }
                    let problem = identityProblem(settings.identity, info, state.tip);
                    if (problem && problem.proceed) {
                        if (lastIdentity !== 'unreadable_proceed') record({ status: problem.status });
                        lastIdentity = 'unreadable_proceed';
                        problem = null;
                    }
                    if (problem) {
                        // Wrong or unproven chain behind the configured address: never mine; unhealthy after 3.
                        const key = JSON.stringify(problem);
                        if (lastIdentity !== key) record(problem);
                        lastIdentity = key;
                        pause = RETRY_MS;
                        failedMines = Math.min(failedMines + 1, MAX_FAILED_MINES_HEALTHY);
                        if (stopped()) break;
                        await sleep(pause);
                        continue;
                    }
                    if (lastIdentity !== 'unreadable_proceed') lastIdentity = null;
                    if (guard) {
                        const peers = peersOf(info);
                        if (peers === null || peers < guard.minPeers) lowPeersAtMs = wall();
                        let late = peerHold(guard, { peers, lowAtMs: lowPeersAtMs, nowMs: wall(),
                            tipMs: state.tipMs, intervalMs: settings.intervalMs });
                        if (!late) {
                            // Peers alone do not mean the node is up to date: after a long outage it fetches for hours.
                            let target = null;
                            try { target = await syncTarget(); } catch { target = null; }
                            late = syncHold({ target, tip: state.tip, tipMs: state.tipMs, tipSeenAtMs: tipSeen.atMs,
                                nowMs: wall(), intervalMs: settings.intervalMs });
                        }
                        if (late) {
                            if (lastPeerHold !== late) record({ status: late });
                            lastPeerHold = late;
                            if (stopped()) break;
                            await sleep(pause);
                            continue;
                        }
                    }
                    lastPeerHold = null;
                    let result;
                    try { result = await request({ hash: state.hash, height: state.tip }); } catch { result = { status: 'network_error' }; }
                    record({ status: result.status,
                        ...(Number.isSafeInteger(result.height) && result.height >= 0 ? { height: result.height } : {}),
                        ...(result.status !== 201 && result.code ? { code: result.code } : {}) });
                    if (result.status === 201) {
                        failedMines = 0;
                        // Audit (detection only): a node without compare-and-mine ignores expected_parent, so check
                        // the block it actually returned, matched by BOTH its height and its hash.
                        const finding = await audit(result, state, summaries);
                        if (finding) {
                            auditFindings += 1;
                            record({ ...finding, count: auditFindings });
                        }
                    } else if (result.status === 409 && result.code === 'CONFLICT') {
                        // Stale tip only (compare-and-mine refused, or a build race): decide again on the next poll.
                        // Any other 409 (PRODUCER_NOT_AUTHORIZED) is a real failure, below.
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
    const identify = dependencies.identity || (() => readIdentity(settings));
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
        let info = null;
        try { info = await identify(); } catch { info = null; }
        let problem = identityProblem(settings.identity, info);
        if (problem && problem.proceed) { record({ status: problem.status }); problem = null; }   // testnet, no pin
        let result;
        if (problem) {
            result = problem;                       // never mine on an unproven chain; counted as a failure
            record(problem);
        } else if (info && info.height === 0 && settings.identity.networkId === 'mainnet') {
            result = { status: 'awaiting_block_one' };   // block one is the operator's cut (README "Block one")
            record(result);
        } else {
            try { result = await request(); } catch { result = { status: 'network_error' }; }
            // Serialize every call; no credentials, response bodies, or error messages reach logs.
            record({ status: result.status,
                ...(Number.isSafeInteger(result.height) && result.height >= 0 ? { height: result.height } : {}) });
        }
        failures = result.status === 201 || result.status === 'awaiting_block_one' ? 0 : Math.min(failures + 1, 10);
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

module.exports = { config, mine, run, runRotation, decide, peerHold, syncHold, readSyncTarget, readTip, readSummaries, readProducerEntries, readHeaderEntry,
    readIdentity, identityProblem,
    producerHex, producerId, selfStreak, audit, healthy,
    ROSTER, PINNED_ADDRESSES, PINNED_PUBKEYS, MAX_FAILED_MINES_HEALTHY };
