'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { config, mine, run, runRotation, decide, peerHold, syncHold, readSyncTarget, readTip, readIdentity, identityProblem, readSummaries, readProducerEntries, readHeaderEntry, producerHex, producerId, selfStreak, audit, healthy, ROSTER, PINNED_ADDRESSES, PINNED_PUBKEYS,
    MAX_FAILED_MINES_HEALTHY } = require('./heartbeat.cjs');
// The node behind the configured address reports exactly the configured chain (identity check before every mine).
const okIdentity = (settings) => async () => ({ chainId: settings.identity.chainId,
    networkId: settings.identity.networkId, genesis: settings.identity.genesis || 'ab'.repeat(32), height: 5 });
const fixture = { WRFCOIN_CHAIN_ID: '777', WRFCOIN_NETWORK_ID: 'testnet',
    WRFCOIN_MINER_ADDRESS: `0x${'1'.repeat(40)}`, WRFCOIN_OPERATOR_TOKEN: 'test-only' };

test('chain id "1" stays refused: a guard kept unchanged from the first heartbeat (no recorded rationale; not a numeric rule)', () => {
    assert.throws(() => config({ ...fixture, WRFCOIN_CHAIN_ID: '1' }), /invalid network/);
    assert.ok(config({ ...fixture, WRFCOIN_CHAIN_ID: '01' })); // only the exact string "1"
});
test('interval validation and network refusal', () => {
    assert.equal(config(fixture).intervalMs, 77000);
    for (const interval of ['30', '600']) assert.ok(config({ ...fixture, BLOCK_HEARTBEAT_INTERVAL_SECONDS: interval }));
    for (const interval of ['', '29', '601', '77x', '77.5', '-1']) {
        assert.throws(() => config({ ...fixture, BLOCK_HEARTBEAT_INTERVAL_SECONDS: interval }));
    }
    // Chain id is an opaque string: 888 as before, mainnet "111", and a leading-zero id such as "001" is its own id
    // (never parsed as the number 1).
    for (const id of ['888', '111', '777', '001', '0', 'wrfcoin-main', 'a'.repeat(64)]) {
        assert.equal(config({ ...fixture, WRFCOIN_CHAIN_ID: id }).intervalMs, 77000, id);
    }
    for (const id of ['', ' 888', '888 ', '8\n88', '-888', '.888', '888;rm', '88/8', 'a'.repeat(65), undefined]) {
        assert.throws(() => config({ ...fixture, WRFCOIN_CHAIN_ID: id }), /invalid network/, JSON.stringify(id));
    }
    assert.throws(() => config({ ...fixture, WRFCOIN_NETWORK_ID: 'mainnet' }));
});

async function simulation(durations, statuses) {
    let clock = 5000;
    let index = 0;
    let active = 0;
    const starts = [];
    const logs = [];
    await run({ intervalMs: 77000, identity: { chainId: '777', networkId: 'testnet', genesis: null } }, {
        identity: async () => ({ chainId: '777', networkId: 'testnet', genesis: null, height: 5 }),
        now: () => clock,
        sleep: async (ms) => { clock += ms; },
        stopped: () => index === durations.length,
        mine: async () => {
            assert.equal(active++, 0);
            starts.push(clock - 5000);
            clock += durations[index];
            await Promise.resolve();
            active--;
            const status = statuses?.[index] || 201;
            index++;
            return { status, height: 42, token: 'MUST-NOT-LOG' };
        },
        record: (result) => logs.push(result),
    });
    assert.ok(logs.every((result) => Object.keys(result).sort().join() === 'height,status'));
    return starts;
}

test('latency does not accumulate drift', async () => {
    assert.deepEqual(await simulation([4000, 9000, 1000, 500]), [0, 77000, 154000, 231000]);
});
test('overlong calls never overlap or catch up', async () => {
    assert.deepEqual(await simulation([180000, 1000, 1000]), [0, 231000, 308000]);
});
test('503 and network failures back off then return to the original grid', async () => {
    assert.deepEqual(await simulation([1000, 1000, 1000, 1000], [503, 'network_error', 201, 201]),
        [0, 231000, 616000, 693000]);
});
test('HTTP request uses operator auth and miner; response bodies are discarded', async (t) => {
    const server = http.createServer((request, response) => {
        assert.equal(request.url, '/blocks/mine');
        assert.equal(request.headers.authorization, 'Bearer test-only');
        let body = '';
        request.on('data', (data) => { body += data; });
        request.on('end', () => {
            assert.deepEqual(JSON.parse(body), { miner_address: fixture.WRFCOIN_MINER_ADDRESS });
            response.writeHead(201, { 'Content-Type': 'application/json' });
            response.end(JSON.stringify({ height: 123, secret: 'MUST-NOT-LOG' }));
        });
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    assert.deepEqual(await mine({ ...config(fixture), host: '127.0.0.1', port: server.address().port }),
        { status: 201, height: 123 });
});
test('healthcheck requires recent successful production and rejects missing/corrupt state', (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'heartbeat-health-'));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const file = path.join(dir, 'health.json');
    assert.equal(healthy(1000, file), false);
    fs.writeFileSync(file, JSON.stringify({ at: 1000, intervalMs: 77000 }));
    assert.equal(healthy(242000, file), true);
    assert.equal(healthy(242001, file), false);
    assert.equal(healthy(999, file), false);
    fs.writeFileSync(file, 'broken');
    assert.equal(healthy(1000, file), false);
});

// ---- Rotation mode (#1327) ----
const rot = (self, extra = {}) => ({ ...fixture, WRFCOIN_MINER_ADDRESS: PINNED_ADDRESSES[self],
    BLOCK_HEARTBEAT_ROTATION: 'mango-mini,n5-node-a,producer-standby', BLOCK_HEARTBEAT_SELF: self, ...extra });

test('legacy mode is unchanged when rotation env is unset', () => {
    assert.deepEqual(config(fixture), { intervalMs: 77000, host: 'wrfcoin-node', port: 8556,
        miner: fixture.WRFCOIN_MINER_ADDRESS, token: 'test-only',
        identity: { chainId: '777', networkId: 'testnet', genesis: null } });   // checked against the node before every mine
    assert.equal(config({ ...fixture, BLOCK_HEARTBEAT_ROTATION: '' }).rotation, undefined);
});
test('rotation config pins the payout address and defaults', () => {
    const c = config(rot('producer-standby'));
    assert.equal(c.miner, '0x39ee2e595a55c71256282fe5c42a398594985b1a');
    assert.equal(c.rotation.stepMs, 60000);
    assert.equal(c.rotation.maxSkewMs, 5000);
    assert.ok(config({ ...rot('n5-node-a'), WRFCOIN_MINER_ADDRESS: PINNED_ADDRESSES['n5-node-a'].toUpperCase().replace('0X', '0x') }));
});
test('rotation refuses payout mismatch and bad env', () => {
    assert.throws(() => config({ ...rot('n5-node-a'), WRFCOIN_MINER_ADDRESS: PINNED_ADDRESSES['mango-mini'] }), /pinned/);
    assert.throws(() => config({ ...rot('n5-node-a'), WRFCOIN_MINER_ADDRESS: fixture.WRFCOIN_MINER_ADDRESS }));
    assert.throws(() => config(rot('nobody')));
    assert.throws(() => config({ ...rot('n5-node-a'), BLOCK_HEARTBEAT_ROTATION: 'producer-standby,mango-mini,n5-node-a' }));
    assert.throws(() => config({ ...rot('n5-node-a'), BLOCK_HEARTBEAT_ROTATION: undefined }));
    assert.throws(() => config({ ...fixture, BLOCK_HEARTBEAT_SELF: 'n5-node-a' }));
    for (const bad of ['0', '601', 'x', '1.5']) {
        assert.throws(() => config({ ...rot('n5-node-a'), BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS: bad }));
    }
    for (const bad of ['61', '-1', 'x']) {
        assert.throws(() => config({ ...rot('n5-node-a'), BLOCK_HEARTBEAT_MAX_SKEW_SECONDS: bad }));
    }
});
const decideFor = (self, tip, ageS, tipMs = 1_000_000) => decide({ tip, tipMs, nowMs: tipMs + ageS * 1000,
    intervalMs: 77000, rotation: config(rot(self)).rotation });
test('turn rule: owner of tip+1 mines at interval; non-owner waits', () => {
    // Sorted roster (consensus order): h % 3 == 0 -> mango-mini, 1 -> n5-node-a, 2 -> producer-standby.
    // tip 2 -> next 3 -> roster[0] = mango
    assert.equal(decideFor('mango-mini', 2, 76).action, 'wait');
    assert.equal(decideFor('mango-mini', 2, 77).action, 'mine');
    assert.equal(decideFor('n5-node-a', 2, 77).action, 'wait');
    assert.equal(decideFor('producer-standby', 2, 77).action, 'wait');
    // tip 3 -> next 4 -> roster[1] = n5
    assert.equal(decideFor('n5-node-a', 3, 77).action, 'mine');
    assert.equal(decideFor('producer-standby', 3, 77).action, 'wait');
    // tip 4 -> next 5 -> roster[2] = ws
    assert.equal(decideFor('producer-standby', 4, 77).action, 'mine');
    assert.equal(decideFor('mango-mini', 4, 77).action, 'wait');
});
test('fallback ranks: rank 1 at +step, rank 2 at +2*step, never both within one step', () => {
    // next 3 owned by mango; n5 rank 1, ws rank 2
    assert.equal(decideFor('n5-node-a', 2, 136).action, 'wait');
    assert.equal(decideFor('n5-node-a', 2, 137).action, 'mine');
    assert.equal(decideFor('producer-standby', 2, 137).action, 'wait');
    assert.equal(decideFor('producer-standby', 2, 196).action, 'wait');
    assert.equal(decideFor('producer-standby', 2, 197).action, 'mine');
    assert.equal(decideFor('n5-node-a', 2, 137).rank, 1);
    assert.equal(decideFor('producer-standby', 2, 137).rank, 2);
    // wrap-around: next 5 owned by ws (last); mango rank 1, n5 rank 2
    assert.equal(decideFor('mango-mini', 4, 137).action, 'mine');
    assert.equal(decideFor('n5-node-a', 4, 137).action, 'wait');
    assert.equal(decideFor('n5-node-a', 4, 197).action, 'mine');
    // For every age, at most one non-owner is eligible within any single step window after the owner
    for (let age = 77; age < 400; age++) {
        const ready = ['mango-mini', 'n5-node-a', 'producer-standby']
            .filter((id) => decideFor(id, 2, age).action === 'mine').length;
        if (age < 137) assert.equal(ready, 1);
        else if (age < 197) assert.equal(ready, 2); // owner (still mining) + rank 1 only
        else assert.equal(ready, 3);
    }
});
test('clock skew: tip timestamp too far in the future refuses to mine', () => {
    assert.equal(decideFor('n5-node-a', 2, -5).action, 'wait');
    assert.equal(decideFor('n5-node-a', 2, -6).action, 'clock_skew');
});

async function rotationRun({ self, tip, ageS, results = [{ status: 201, height: 3 }] }) {
    const logs = []; let mined = 0; let touched = 0; let loops = 0;
    const tipMs = 1_000_000;
    await runRotation(config(rot(self)), {
        identity: okIdentity(config(rot(self))),
        wallNow: () => tipMs + ageS * 1000,
        read: async () => ({ tip, tipMs, hash: 'a'.repeat(64) }),
        mine: async () => results[mined++] || { status: 201 },
        summaries: async () => null,
        touch: () => { touched++; },
        record: (r) => logs.push(r),
        sleep: async () => { loops++; },
        stopped: () => loops >= 2,
    });
    return { logs, mined, touched };
}

test('rotation loop: owner mines and logs only status/height; non-owner does not call mine', async () => {
    const owner = await rotationRun({ self: 'mango-mini', tip: 2, ageS: 80,
        results: [{ status: 201, height: 3, token: 'MUST-NOT-LOG' }] });
    assert.equal(owner.mined, 2); // two ticks, tip stays stale in this stub
    assert.deepEqual(owner.logs[0], { status: 201, height: 3 });
    // Logs carry only status, height and the audit's own fields; never anything from the response body.
    assert.ok(owner.logs.every((r) => !('token' in r) && Object.keys(r).every((k) => ['status', 'height', 'expected', 'count'].includes(k))));
    const waiter = await rotationRun({ self: 'n5-node-a', tip: 2, ageS: 80 });
    assert.equal(waiter.mined, 0);
    assert.equal(waiter.logs.length, 0);
    assert.ok(waiter.touched > 0);
});
test('rotation loop: clock skew logs once, never mines, no health touch', async () => {
    const r = await rotationRun({ self: 'n5-node-a', tip: 2, ageS: -30 });
    assert.equal(r.mined, 0);
    assert.deepEqual(r.logs, [{ status: 'clock_skew' }]);
    assert.equal(r.touched, 0);
});
test('rotation reads bounded API shapes: /chain/blocks summary for the tip, /chain/header for the producer', async (t) => {
    const ws = PINNED_PUBKEYS['producer-standby'];
    const seen = [];
    const server = http.createServer((request, response) => {
        seen.push(request.url);
        assert.equal(request.headers.authorization, undefined);
        response.writeHead(200, { 'Content-Type': 'application/json' });
        if (request.url === '/chain/blocks?limit=1') {
            return response.end(JSON.stringify({ ok: true, data: { chain_height: 44370, returned: 1, blocks: [
                { height: 44370, hash: 'AB'.repeat(32), prev_block_hash: 'cd'.repeat(32),
                    timestamp: '2026-10-18T07:05:00.123456789+00:00', tx_count: 3 }] } }));
        }
        assert.equal(request.url, '/chain/header/44370');
        response.end(JSON.stringify({ ok: true, data: { header: { height: 44370, producer_pubkey: bytes(ws),
            declared_hash: { hash_type: 'Sha3', bytes: bytes('ab'.repeat(32)) },
            prev_block_hash: { hash_type: 'Sha3', bytes: bytes('cd'.repeat(32)) } }, da_commitment_source: 'served' } }));
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    const at = { host: '127.0.0.1', port: server.address().port };
    assert.deepEqual(await readTip(at),
        { tip: 44370, tipMs: Date.parse('2026-10-18T07:05:00.123Z'), hash: 'ab'.repeat(32) });
    assert.deepEqual(await readHeaderEntry(at, 44370),
        { height: 44370, hash: 'ab'.repeat(32), prev: 'cd'.repeat(32), producer: ws });
    assert.deepEqual(seen, ['/chain/blocks?limit=1', '/chain/header/44370']); // never the full block detail
});

// ---- Self-streak guard and failed-mine health (rotation only) ----
const bytes = (hex) => hex.match(/../g).map((h) => parseInt(h, 16));
test('pinned pubkeys cover exactly the roster; producer_pubkey parses from the API byte array or hex', () => {
    assert.deepEqual(Object.keys(PINNED_PUBKEYS).sort(), [...ROSTER].sort());
    const ws = PINNED_PUBKEYS['producer-standby'];
    assert.equal(producerHex(bytes(ws)), ws);
    assert.equal(producerHex(ws.toUpperCase()), ws);
    assert.equal(producerHex(new Array(32).fill(0)), null); // unsigned block
    for (const bad of [undefined, null, [1, 2], 'zz', bytes(ws).slice(1), [...bytes(ws).slice(1), 256]]) {
        assert.equal(producerHex(bad), null);
    }
});
test('max self streak: default off, 0-10 accepted, anything else refused; alone it does not enable rotation', () => {
    assert.equal(config(rot('producer-standby')).rotation.maxSelfStreak, 0);
    assert.equal(config(rot('producer-standby', { BLOCK_HEARTBEAT_MAX_SELF_STREAK: '1' })).rotation.maxSelfStreak, 1);
    assert.equal(config(rot('mango-mini')).rotation.pubkey, PINNED_PUBKEYS['mango-mini']);
    for (const bad of ['11', '-1', 'x', '1.5', ' 1']) {
        assert.throws(() => config(rot('producer-standby', { BLOCK_HEARTBEAT_MAX_SELF_STREAK: bad })), /self streak/);
    }
    assert.throws(() => config({ ...fixture, BLOCK_HEARTBEAT_MAX_SELF_STREAK: '1' }), /roster/);
});

// Chain stub: producers[h] is the producer id of block h (undefined = unreadable).
const H = (h) => h.toString(16).padStart(64, '0');
// Chain model: producers[h] = producer id of block h (undefined = identity unreadable), block h has hash H(h) and
// parent H(h-1). `listed` = whether the node has GET /chain/producers (else only the header fallback answers).
function chainReads(producers, { listed = true, header = true } = {}) {
    const reads = [];
    const entry = (h) => ({ height: h, hash: H(h), prev: h > 0 ? H(h - 1) : H(0),
        producer: producers[h] === undefined ? null : PINNED_PUBKEYS[producers[h]] });
    return { reads, streakReads: {
        entries: async (limit) => { reads.push(`entries:${limit}`); if (!listed) return null;
            const tip = producers.length - 1; const out = [];
            for (let h = Math.max(0, tip - limit + 1); h <= tip; h++) out.push(entry(h));
            return out; },
        header: async (h) => { reads.push(`header:${h}`); return header ? entry(h) : null; },
    } };
}
async function streakRun({ self, streak, producers, ageS = 400, results = [], listed = true, header = true, tipHash }) {
    const tip = producers.length - 1;
    const tipMs = 1_000_000;
    const env = streak === undefined ? rot(self) : rot(self, { BLOCK_HEARTBEAT_MAX_SELF_STREAK: String(streak) });
    const logs = []; let mined = 0; let loops = 0; let touched = 0;
    const { reads, streakReads } = chainReads(producers, { listed, header });
    await runRotation(config(env), {
        identity: okIdentity(config(env)),
        wallNow: () => tipMs + ageS * 1000,
        read: async () => ({ tip, tipMs, hash: tipHash || H(tip) }),
        streakReads,
        summaries: async () => null,
        mine: async () => results[mined++] || { status: 201 },
        touch: () => { touched++; },
        record: (r) => logs.push(r),
        sleep: async () => { loops++; },
        stopped: () => loops >= 3,
    });
    return { logs: logs.filter((r) => r.status !== 'parent_unverified' && r.status !== 'unexpected_height'), mined, reads, touched };
}
test('self streak 1: never mines on top of its own block, logs self_streak once', async () => {
    // ws produced the tip; the chain is stale (age 400 s, every rank eligible): an isolated ws.
    const r = await streakRun({ self: 'producer-standby', streak: 1, producers: ['n5-node-a', 'producer-standby'] });
    assert.equal(r.mined, 0);
    assert.deepEqual(r.logs, [{ status: 'self_streak' }]);
    assert.deepEqual(r.reads, ['entries:1', 'entries:1', 'entries:1']); // one bounded read per tick, only when about to mine
    assert.ok(r.touched > 0); // a guarded wait is healthy, not a failure
    // On top of another producer's block it mines as before.
    const other = await streakRun({ self: 'producer-standby', streak: 1, producers: ['producer-standby', 'n5-node-a'] });
    assert.equal(other.mined, 3);
});
test('self streak 2: mines on one own block, refuses on two; an unreadable identity is held, not mined on', async () => {
    const one = await streakRun({ self: 'mango-mini', streak: 2, producers: ['n5-node-a', 'mango-mini'] });
    assert.equal(one.mined, 3);
    const two = await streakRun({ self: 'mango-mini', streak: 2, producers: ['n5-node-a', 'mango-mini', 'mango-mini'] });
    assert.equal(two.mined, 0);
    assert.deepEqual(two.logs, [{ status: 'self_streak' }]);
    // An unreadable identity below its own tip is UNKNOWN: it must not let the host extend its own run.
    const gap = await streakRun({ self: 'mango-mini', streak: 2, producers: [undefined, 'mango-mini'] });
    assert.equal(gap.mined, 0);
    assert.deepEqual(gap.logs, [{ status: 'streak_unknown' }]);
    const genesis = await streakRun({ self: 'mango-mini', streak: 2, producers: ['mango-mini'] });
    assert.equal(genesis.mined, 3); // no block below 0 to complete the streak
});
test('self streak off (default) keeps the previous behaviour: mines on its own block', async () => {
    const r = await streakRun({ self: 'n5-node-a', streak: undefined, producers: ['producer-standby', 'n5-node-a'] });
    assert.equal(r.mined, 3);
    assert.deepEqual(r.reads, []); // no producer reads at all when the guard is off
});
test('failed mines: after MAX_FAILED_MINES_HEALTHY refusals health stops refreshing; a 201 restores it', async () => {
    const fails = Array(MAX_FAILED_MINES_HEALTHY).fill({ status: 500 });
    let touched = 0; let mined = 0; let loops = 0;
    const touchedAt = [];
    await runRotation(config(rot('producer-standby')), {
        identity: okIdentity(config(rot('producer-standby'))),
        wallNow: () => 1_000_000 + 400_000,
        read: async () => ({ tip: 3, tipMs: 1_000_000, hash: 'a'.repeat(64) }),
        summaries: async () => null,
        mine: async () => ([...fails, { status: 201 }][mined++] || { status: 201 }),
        touch: () => { touched++; touchedAt.push(loops); },
        record: () => {},
        sleep: async () => { loops++; },
        stopped: () => loops >= MAX_FAILED_MINES_HEALTHY + 3,
    });
    // Loops 0..2 touch (0, 1, 2 failures so far); loop 3 sees 3 failures: no touch, mines (201);
    // loop 4 touches again.
    assert.deepEqual(touchedAt, [0, 1, 2, 4, 5]);
    assert.equal(touched, 5);
});

// ---- Compare-and-mine, parent check, 409, bounded reads, fallback overlap, health timing ----
test('compare-and-mine: rotation sends expected_parent and its height; legacy body stays miner_address only', async (t) => {
    const bodies = [];
    const server = http.createServer((request, response) => {
        let body = '';
        request.on('data', (d) => { body += d; });
        request.on('end', () => { bodies.push(JSON.parse(body)); response.writeHead(201); response.end('{"height":8}'); });
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    const at = { ...config(rot('producer-standby')), host: '127.0.0.1', port: server.address().port };
    assert.deepEqual(await mine(at, { hash: 'ab'.repeat(32), height: 7 }), { status: 201, height: 8 });
    assert.deepEqual(await mine(at), { status: 201, height: 8 });
    assert.deepEqual(bodies, [
        { miner_address: PINNED_ADDRESSES['producer-standby'], expected_parent: 'ab'.repeat(32), expected_parent_height: 7 },
        { miner_address: PINNED_ADDRESSES['producer-standby'] }]);
});

async function loop(self, { tips, results = [], view = null, ageS = 400, maxLoops = 1 }) {
    const parents = []; const logs = []; let i = 0; let loops = 0; let touched = 0; const pauses = [];
    await runRotation(config(rot(self)), {
        identity: okIdentity(config(rot(self))),
        wallNow: () => 1_000_000 + ageS * 1000,
        read: async () => tips[Math.min(i, tips.length - 1)],
        mine: async (parent) => { parents.push(parent); return results[i++] || { status: 201, height: parent.height + 1 }; },
        summaries: async () => view,
        touch: () => { touched++; },
        record: (r) => logs.push(r),
        sleep: async (ms) => { pauses.push(ms); loops++; },
        stopped: () => loops >= maxLoops,
    });
    return { parents, logs, touched, pauses };
}
const tipAt = (h, c) => ({ tip: h, tipMs: 1_000_000, hash: c.repeat(64) });

test('the mine request carries exactly the tip the decision was made on', async () => {
    const r = await loop('producer-standby', { tips: [tipAt(3, 'a')] });
    assert.deepEqual(r.parents, [{ hash: 'a'.repeat(64), height: 3 }]);
});
test('parent check: an older node that built on another parent is logged and counted; the right parent is silent', async () => {
    const wrong = await loop('producer-standby', { tips: [tipAt(3, 'a')], results: [{ status: 201, height: 4, hash: 'f'.repeat(64) }],
        view: { chainHeight: 4, blocks: [{ height: 4, hash: 'f'.repeat(64), prev: 'b'.repeat(64), tipMs: 1 }] } });
    assert.deepEqual(wrong.logs, [{ status: 201, height: 4 }, { status: 'parent_mismatch', height: 4, count: 1 }]);
    const right = await loop('producer-standby', { tips: [tipAt(3, 'a')], results: [{ status: 201, height: 4, hash: 'f'.repeat(64) }],
        view: { chainHeight: 4, blocks: [{ height: 4, hash: 'f'.repeat(64), prev: 'a'.repeat(64), tipMs: 1 }] } });
    assert.deepEqual(right.logs, [{ status: 201, height: 4 }]);
});
test('409 CONFLICT (stale tip) re-decides at the poll interval and never counts toward unhealthy', async () => {
    const r = await loop('producer-standby', { tips: [tipAt(3, 'a')], maxLoops: 6,
        results: Array(6).fill({ status: 409, code: 'CONFLICT' }) });
    assert.equal(r.parents.length, 6);
    assert.equal(r.touched, 6); // all six ticks refresh health
    assert.ok(r.pauses.every((ms) => ms === 5000));
});
test('bounded reads: an oversized tip summary is dropped, and the summary must name the chain tip', async (t) => {
    let mode = 'big';
    const server = http.createServer((request, response) => {
        response.writeHead(200, { 'Content-Type': 'application/json' });
        if (request.url.startsWith('/chain/header/')) {
            return response.end(JSON.stringify({ data: { header: { height: 9, producer_pubkey: bytes(PINNED_PUBKEYS['mango-mini']) } } }));
        }
        if (mode === 'big') {
            return response.end(JSON.stringify({ data: { chain_height: 5, pad: 'x'.repeat(70000), blocks: [
                { height: 5, hash: 'ab'.repeat(32), prev_block_hash: 'cd'.repeat(32), timestamp: '2026-10-18T07:05:00Z' }] } }));
        }
        response.end(JSON.stringify({ data: { chain_height: 6, blocks: [
            { height: 5, hash: 'ab'.repeat(32), prev_block_hash: 'cd'.repeat(32), timestamp: '2026-10-18T07:05:00Z' }] } }));
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    const at = { host: '127.0.0.1', port: server.address().port };
    assert.equal(await readTip(at), null);
    mode = 'lagging';
    assert.equal(await readTip(at), null);
    assert.equal((await readSummaries(at, 1)).blocks[0].height, 5);
    assert.equal(await readHeaderEntry(at, 8), null); // a header for another height is not this block's entry
    assert.equal((await readHeaderEntry(at, 9)).producer, PINNED_PUBKEYS['mango-mini']);
});
test('fallback overlap (documented): with gossip delayed past the step, two producers can build on the same parent', async () => {
    // next = 3 is Mango's turn and Mango is down. At 400 s every rank is eligible: n5 (rank 1) mines on P.
    // If n5's block has not reached ws yet, ws (rank 2) still sees P and also builds on P: two children of
    // one parent. Compare-and-mine cannot stop it (both parents are real tips); fork choice (taller wins, first
    // seen on a tie) keeps one and the other is dropped. With gossip inside the step, ws sees the new tip.
    const n5 = await loop('n5-node-a', { tips: [tipAt(2, 'p')] });
    const wsDelayed = await loop('producer-standby', { tips: [tipAt(2, 'p')] });
    assert.deepEqual(n5.parents, wsDelayed.parents);
    const wsInTime = await loop('producer-standby', { tips: [{ tip: 3, tipMs: 1_000_000 + 400_000, hash: 'w'.repeat(64) }] });
    assert.deepEqual(wsInTime.parents, []); // n5's block is fresh, and next = 4 is n5's own turn, not ws's
});
test('health transition: after the third failed mine, health expires 3 intervals + 10 s after the last refresh', async (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'heartbeat-rot-health-'));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const file = path.join(dir, 'health.json');
    let clock = 10_000_000; let loops = 0; let n = 0; const tipMs = clock - 400_000;
    const settings = config(rot('producer-standby'));
    await runRotation(settings, {
        identity: okIdentity(settings),
        wallNow: () => clock,
        read: async () => ({ tip: 3, tipMs, hash: 'a'.repeat(64) }),
        mine: async () => { n++; return { status: 500 }; },
        summaries: async () => null,
        touch: () => fs.writeFileSync(file, JSON.stringify({ at: clock, intervalMs: settings.intervalMs })),
        record: () => {},
        sleep: async (ms) => { clock += ms; loops++; },
        stopped: () => loops >= 8,
    });
    const last = JSON.parse(fs.readFileSync(file, 'utf8')).at;
    assert.equal(last, 10_000_000 + 2 * 15_000); // refreshed before failures 1, 2 and 3, then never again
    assert.equal(healthy(last + 3 * 77_000 + 10_000, file), true);
    assert.equal(healthy(last + 3 * 77_000 + 10_001, file), false); // 241 s at 77 s; Docker then needs 3 failed 30 s probes
    assert.equal(n, 8);
});

// ---- Review round 2: producer refusals, legacy audit, hash-bound streak identity ----
test('409 PRODUCER_NOT_AUTHORIZED is a failed mine: retried at 15 s and turns health stale after 3', async () => {
    const r = await loop('producer-standby', { tips: [tipAt(3, 'a')], maxLoops: 5,
        results: Array(5).fill({ status: 409, code: 'PRODUCER_NOT_AUTHORIZED' }) });
    assert.equal(r.touched, 3); // refreshed before failures 1-3 only
    assert.ok(r.pauses.every((ms) => ms === 15000));
    assert.deepEqual(r.logs[0], { status: 409, code: 'PRODUCER_NOT_AUTHORIZED' });
    const unknown = await loop('producer-standby', { tips: [tipAt(3, 'a')], maxLoops: 4, results: Array(4).fill({ status: 409 }) });
    assert.equal(unknown.touched, 3); // a 409 without the stale-tip code is not exempt either
});
test('mine() returns the block hash and the error code, never other body fields', async (t) => {
    const replies = [[201, { height: 9, hash: 'AB'.repeat(32), transaction_count: 1 }],
        [409, { ok: false, error: { code: 'PRODUCER_NOT_AUTHORIZED', message: 'MUST-NOT-LOG' } }],
        [409, { error: { code: 'lower case or <script>' } }]];
    let i = 0;
    const server = http.createServer((request, response) => {
        request.resume();
        request.on('end', () => { const [st, b] = replies[i++]; response.writeHead(st); response.end(JSON.stringify(b)); });
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    const at = { ...config(rot('producer-standby')), host: '127.0.0.1', port: server.address().port };
    assert.deepEqual(await mine(at, { hash: 'a'.repeat(64), height: 8 }), { status: 201, height: 9, hash: 'ab'.repeat(32) });
    assert.deepEqual(await mine(at, { hash: 'a'.repeat(64), height: 8 }), { status: 409, code: 'PRODUCER_NOT_AUTHORIZED' });
    assert.deepEqual(await mine(at, { hash: 'a'.repeat(64), height: 8 }), { status: 409 });
});
test('legacy audit: unexpected height is flagged at once; the block is matched by height AND hash; no match is unverified', async () => {
    const state = { tip: 3, hash: 'a'.repeat(64) };
    let reads = 0;
    const view = (blocks) => async () => { reads++; return { chainHeight: 5, blocks }; };
    // tip advanced before an old node handled the request: it built at tip+2. No read needed to flag that.
    assert.deepEqual(await audit({ status: 201, height: 5, hash: 'f'.repeat(64) }, state, view([])),
        { status: 'unexpected_height', height: 5, expected: 4 });
    assert.equal(reads, 0);
    assert.deepEqual(await audit({ status: 201, hash: 'f'.repeat(64) }, state, view([])),
        { status: 'unexpected_height', height: null, expected: 4 });
    const at4 = (hash, prev) => ({ height: 4, hash: hash.repeat(64), prev: prev.repeat(64), tipMs: 1 });
    // Same height, different block (a reorg replaced ours): unverified, not "fine".
    assert.deepEqual(await audit({ status: 201, height: 4, hash: 'f'.repeat(64) }, state, view([at4('e', 'a')])),
        { status: 'parent_unverified', height: 4 });
    assert.deepEqual(await audit({ status: 201, height: 4 }, state, view([at4('f', 'a')])),
        { status: 'parent_unverified', height: 4 }); // no hash returned: cannot be matched
    assert.deepEqual(await audit({ status: 201, height: 4, hash: 'f'.repeat(64) }, state, async () => null),
        { status: 'parent_unverified', height: 4 }); // read failed
    assert.deepEqual(await audit({ status: 201, height: 4, hash: 'f'.repeat(64) }, state, view([at4('f', 'b')])),
        { status: 'parent_mismatch', height: 4 });
    assert.equal(await audit({ status: 201, height: 4, hash: 'f'.repeat(64) }, state, view([at4('f', 'a')])), null);
});
test('audit findings are logged with a running count and never change health', async () => {
    const r = await loop('producer-standby', { tips: [tipAt(3, 'a')], maxLoops: 2,
        results: [{ status: 201, height: 5, hash: 'f'.repeat(64) }, { status: 201, height: 4, hash: 'f'.repeat(64) }], view: null });
    assert.deepEqual(r.logs, [{ status: 201, height: 5 }, { status: 'unexpected_height', height: 5, expected: 4, count: 1 },
        { status: 201, height: 4 }, { status: 'parent_unverified', height: 4, count: 2 }]);
    assert.equal(r.touched, 2);
});
test('streak identity is bound to the decided tip hash and walked by parent hash, not by height', async () => {
    const pub = PINNED_PUBKEYS['producer-standby'];
    const reads = (entries, header) => ({ entries: async () => entries, header: async (h) => header(h) });
    const e = (h, hash, prev, producer) => ({ height: h, hash: hash.repeat(64), prev: prev.repeat(64), producer });
    const state = { tip: 5, hash: 'a'.repeat(64) };
    // The listed tip at height 5 is a DIFFERENT block (same height, other hash): its "other producer" must not count.
    // With no header either, the identity of the decided tip is unknown.
    assert.equal(await selfStreak(state, 1, pub, reads([e(5, 'b', 'c', PINNED_PUBKEYS['n5-node-a'])], () => null)), 'unknown');
    // The header for the decided hash confirms it is ours.
    assert.equal(await selfStreak(state, 1, pub, reads([e(5, 'b', 'c', '')], () => e(5, 'a', 'c', pub))), 'streak');
    // A header whose declared hash is another block is ignored too.
    assert.equal(await selfStreak(state, 1, pub, reads(null, () => e(5, 'b', 'c', PINNED_PUBKEYS['n5-node-a']))), 'unknown');
    // Walk by parent: tip is ours, its parent (hash c) is listed as someone else's -> clear.
    assert.equal(await selfStreak(state, 2, pub, reads([e(4, 'c', 'd', PINNED_PUBKEYS['mango-mini']), e(5, 'a', 'c', pub)], () => null)), 'clear');
    // Height 4 listed under another hash than the tip's parent: unknown, not clear.
    assert.equal(await selfStreak(state, 2, pub, reads([e(4, 'x', 'd', PINNED_PUBKEYS['mango-mini']), e(5, 'a', 'c', pub)], () => null)), 'unknown');
    // An unsigned block (all-zero key) is confirmed not ours; a malformed key is unknown.
    assert.equal(await selfStreak(state, 1, pub, reads([e(5, 'a', 'c', '')], () => null)), 'clear');
    assert.equal(await selfStreak(state, 1, pub, reads([e(5, 'a', 'c', null)], () => null)), 'unknown');
    assert.equal(producerId(new Array(32).fill(0)), '');
    assert.equal(producerId('zz'), null);
});
test('streak on an older node (no /chain/producers): header fallback; an over-cap or missing header is held', async () => {
    const own = await streakRun({ self: 'producer-standby', streak: 1, producers: ['n5-node-a', 'producer-standby'], listed: false });
    assert.equal(own.mined, 0);
    assert.deepEqual(own.logs, [{ status: 'self_streak' }]);
    assert.ok(own.reads.includes('header:1'));
    const other = await streakRun({ self: 'producer-standby', streak: 1, producers: ['producer-standby', 'n5-node-a'], listed: false });
    assert.equal(other.mined, 3);
    const blind = await streakRun({ self: 'producer-standby', streak: 1, producers: ['n5-node-a', 'n5-node-a'], listed: false, header: false });
    assert.equal(blind.mined, 0); // cannot confirm the tip's producer: held, even though it is someone else's
    assert.deepEqual(blind.logs, [{ status: 'streak_unknown' }]);
});
test('readProducerEntries reads the fixed-size, hash-bound /chain/producers shape', async (t) => {
    const server = http.createServer((request, response) => {
        assert.equal(request.url, '/chain/producers?limit=2');
        response.writeHead(200);
        response.end(JSON.stringify({ data: { chain_height: 8, returned: 2, blocks: [
            { height: 7, hash: 'cd'.repeat(32), prev_block_hash: 'ef'.repeat(32), producer_pubkey: '00'.repeat(32) },
            { height: 8, hash: 'AB'.repeat(32), prev_block_hash: 'cd'.repeat(32), producer_pubkey: PINNED_PUBKEYS['mango-mini'] }] } }));
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    assert.deepEqual(await readProducerEntries({ host: '127.0.0.1', port: server.address().port }, 2), [
        { height: 7, hash: 'cd'.repeat(32), prev: 'ef'.repeat(32), producer: '' },
        { height: 8, hash: 'ab'.repeat(32), prev: 'cd'.repeat(32), producer: PINNED_PUBKEYS['mango-mini'] }]);
});

test('the roster is the consensus order: sorted by producer_id; an unsorted roster refuses to start', () => {
    assert.deepEqual(ROSTER, ['mango-mini', 'n5-node-a', 'producer-standby']);
    assert.deepEqual(ROSTER, [...ROSTER].sort());
    for (const order of ['n5-node-a,producer-standby,mango-mini', 'producer-standby,n5-node-a,mango-mini',
        'mango-mini,producer-standby,n5-node-a']) {
        assert.throws(() => config(rot('n5-node-a', { BLOCK_HEARTBEAT_ROTATION: order })), /sorted by producer_id/);
    }
    assert.throws(() => config(rot('n5-node-a', { BLOCK_HEARTBEAT_ROTATION: 'mango-mini,n5-node-a' })), /invalid rotation roster/);
    assert.equal(config(rot('n5-node-a')).rotation.roster.join(','), 'mango-mini,n5-node-a,producer-standby');
});

test('pinned addresses and keys are chain 888s genesis producer set (testnet/cut-pins.env), exactly', () => {
    const pins = fs.readFileSync(path.join(__dirname, '..', '..', 'cut-pins.env'), 'utf8');
    const line = pins.split('\n').find((l) => l.startsWith('WRFCOIN_GENESIS_PRODUCER_SET='));
    assert.ok(line, 'cut-pins.env has WRFCOIN_GENESIS_PRODUCER_SET');
    const value = line.slice(line.indexOf('=') + 1);
    const set = JSON.parse(value.startsWith("'") ? value.slice(1, value.indexOf("'", 1)) : value.split(/\s+#/)[0]);
    const members = Object.fromEntries(set.members.map((m) => [m.producer_id, m]));
    assert.deepEqual(Object.keys(members).sort(), [...ROSTER]);
    for (const id of ROSTER) {
        assert.equal(PINNED_ADDRESSES[id], members[id].payout_address.toLowerCase(), `${id} payout`);
        assert.equal(PINNED_PUBKEYS[id], members[id].public_key.toLowerCase(), `${id} key`);
    }
    assert.equal(PINNED_ADDRESSES['n5-node-a'], '0x19147ee4e2057669db0d9ff98559266ebbff8cf9');
    // Rotation on N5 starts with 888's n5 address and refuses the pre-888 one.
    assert.equal(config(rot('n5-node-a')).miner, '0x19147ee4e2057669db0d9ff98559266ebbff8cf9');
    assert.throws(() => config({ ...rot('n5-node-a'), WRFCOIN_MINER_ADDRESS: '0x680d51f7543ca70029866956376306d47ce60ed0' }), /pinned/);
});

// Mainnet profile: the roster comes from the chain's genesis producer-set file (pinned by sha256), the chain id is an
// opaque string, and the compiled-in testnet roster is never used.
const crypto = require('node:crypto');
const mainnetSet = {
    _README: 'test roster',
    version: 1,
    members: [
        { producer_id: 'n5-node-a', payout_address: `0x${'a1'.repeat(20)}`, public_key: 'a1'.repeat(32) },
        { producer_id: 'producer-standby', payout_address: `0x${'b2'.repeat(20)}`, public_key: 'b2'.repeat(32) },
        { producer_id: 'mango-mini', payout_address: `0x${'c3'.repeat(20)}`, public_key: 'c3'.repeat(32) },
    ],
};
const mainnetRaw = Buffer.from(`${JSON.stringify(mainnetSet, null, 2)}\n`);
const mainnetSha = crypto.createHash('sha256').update(mainnetRaw).digest('hex');
const mainnetEnv = { WRFCOIN_CHAIN_ID: '111', WRFCOIN_NETWORK_ID: 'mainnet', WRFCOIN_OPERATOR_TOKEN: 'test-only',
    WRFCOIN_MINER_ADDRESS: `0x${'b2'.repeat(20)}`, BLOCK_HEARTBEAT_ROSTER_FILE: '/genesis/producer-set.json',
    BLOCK_HEARTBEAT_ROSTER_SHA256: mainnetSha };
const readMainnet = (file) => { assert.equal(file, '/genesis/producer-set.json'); return mainnetRaw; };

test('mainnet: roster from the pinned genesis producer-set file, chain id "111" kept as a string', () => {
    const s = config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROTATION: 'mango-mini,n5-node-a,producer-standby',
        BLOCK_HEARTBEAT_SELF: 'producer-standby' }, readMainnet);
    assert.deepEqual(s.rotation.roster, ['mango-mini', 'n5-node-a', 'producer-standby']);
    assert.equal(s.miner, `0x${'b2'.repeat(20)}`);
    assert.equal(s.rotation.pubkey, 'b2'.repeat(32));
    assert.notEqual(s.rotation.pubkey, PINNED_PUBKEYS['producer-standby']);
    // legacy (single miner) mode on mainnet pays only a seated producer's own address
    assert.equal(config(mainnetEnv, readMainnet).miner, `0x${'b2'.repeat(20)}`);
    assert.throws(() => config({ ...mainnetEnv, WRFCOIN_MINER_ADDRESS: PINNED_ADDRESSES['producer-standby'] }, readMainnet),
        /not a seated producer/);
});

test('mainnet: refuses testnet/default chain ids, a missing or wrong roster pin, and a bad roster file', () => {
    // only the exact string "111"; "001" (the earlier id, leading zeros) and number-like variants are refused
    for (const id of ['888', '777', 'wrfcoin-main', '', '001', '0111', '111 ', ' 111', '111\n', '1.11e2', '+111']) {
        assert.throws(() => config({ ...mainnetEnv, WRFCOIN_CHAIN_ID: id }, readMainnet), /invalid network/, id);
    }
    assert.throws(() => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROSTER_FILE: '' }, readMainnet), /invalid roster pin/);
    assert.throws(() => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROSTER_SHA256: '0'.repeat(64) }, readMainnet), /sha256 mismatch/);
    assert.throws(() => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROSTER_SHA256: mainnetSha.toUpperCase() }, readMainnet),
        /invalid roster pin/);
    const bad = (doc) => {
        const raw = Buffer.from(JSON.stringify(doc));
        const sha = crypto.createHash('sha256').update(raw).digest('hex');
        return () => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROSTER_SHA256: sha }, () => raw);
    };
    assert.throws(bad({ ...mainnetSet, version: 2 }), /invalid roster file/);
    assert.throws(bad({ version: 1, members: [] }), /invalid roster file/);
    assert.throws(bad({ version: 1, members: [mainnetSet.members[0], mainnetSet.members[0]] }), /invalid roster member/);
    assert.throws(bad({ version: 1, members: [{ ...mainnetSet.members[0], public_key: 'A1'.repeat(32) }] }),
        /invalid roster member/);
    assert.throws(bad({ version: 1, members: [{ ...mainnetSet.members[0], producer_id: '__proto__' }] }),
        /invalid roster member/);
});

test('mainnet: rotation roster must equal the file roster; testnet ignores roster-file variables', () => {
    assert.throws(() => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROTATION: 'n5-node-a,producer-standby',
        BLOCK_HEARTBEAT_SELF: 'producer-standby' }, readMainnet), /invalid rotation roster/);
    assert.throws(() => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROTATION: 'mango-mini,n5-node-a,producer-standby',
        BLOCK_HEARTBEAT_SELF: 'producer-standby', WRFCOIN_MINER_ADDRESS: `0x${'a1'.repeat(20)}` }, readMainnet),
    /payout address does not match/);
    const never = () => { throw new Error('testnet must not read a roster file'); };
    const t = config({ ...fixture, WRFCOIN_CHAIN_ID: '888', BLOCK_HEARTBEAT_ROTATION: ROSTER.join(','),
        BLOCK_HEARTBEAT_SELF: 'producer-standby', WRFCOIN_MINER_ADDRESS: PINNED_ADDRESSES['producer-standby'],
        BLOCK_HEARTBEAT_ROSTER_FILE: '/x', BLOCK_HEARTBEAT_ROSTER_SHA256: '0'.repeat(64) }, never);
    assert.equal(t.rotation.pubkey, PINNED_PUBKEYS['producer-standby']);
    assert.throws(() => config({ ...fixture, WRFCOIN_NETWORK_ID: 'devnet' }, never), /invalid network/);
});

// Codex review 2e789955, BLOCKING 1: before any mine, the node behind the configured address must report exactly the
// configured chain id and network id (strings), and the pinned genesis once it has block one. Both modes.
const NODE_888 = { chainId: '888', networkId: 'testnet', genesis: 'cd'.repeat(32), height: 59000 };
const NODE_111 = { chainId: '111', networkId: 'mainnet', genesis: 'ab'.repeat(32), height: 40 };
test('identityProblem: exact strings, genesis pin, mainnet needs a pin past height zero', () => {
    const main = { chainId: '111', networkId: 'mainnet', genesis: 'ab'.repeat(32) };
    const test888 = { chainId: '888', networkId: 'testnet', genesis: null };
    assert.equal(identityProblem(main, NODE_111), null);
    assert.equal(identityProblem(test888, NODE_888), null);
    assert.deepEqual(identityProblem(main, NODE_888), { status: 'identity_mismatch', field: 'chain_id' });
    assert.deepEqual(identityProblem(test888, NODE_111), { status: 'identity_mismatch', field: 'chain_id' });
    assert.deepEqual(identityProblem(main, { ...NODE_111, chainId: 111 }), { status: 'identity_mismatch', field: 'chain_id' });
    assert.deepEqual(identityProblem(main, { ...NODE_111, chainId: '001' }), { status: 'identity_mismatch', field: 'chain_id' });
    assert.deepEqual(identityProblem(main, { ...NODE_111, networkId: 'testnet' }), { status: 'identity_mismatch', field: 'network_id' });
    assert.deepEqual(identityProblem(main, { ...NODE_111, genesis: 'ef'.repeat(32) }), { status: 'identity_mismatch', field: 'genesis_hash' });
    assert.deepEqual(identityProblem({ ...main, genesis: null }, NODE_111), { status: 'genesis_unpinned' });
    assert.equal(identityProblem({ ...main, genesis: null }, { ...NODE_111, height: 0, genesis: null }), null);
    assert.deepEqual(identityProblem(main, null), { status: 'identity_unreadable' });
});

async function serveJson(routes, fn) {
    const server = http.createServer((request, response) => {
        const body = routes[request.url.split('?')[0]];
        response.writeHead(body ? 200 : 404, { 'Content-Type': 'application/json' });
        response.end(body ? JSON.stringify(body) : '{}');
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    try { return await fn({ host: '127.0.0.1', port: server.address().port }); } finally { server.close(); }
}

test('readIdentity reads core4 /network/info (genesis_hash has a 0x prefix) and readTip reads height zero', async () => {
    await serveJson({
        // shapes as core4 serves them (ws chain 888 node, 2026-12-15; height zero from routes/chain.rs)
        '/network/info': { ok: true, data: { chain_id: '888', network_id: 'testnet', chain_height: 59049,
            genesis_hash: `0x${'55'.repeat(32)}` } },
        '/chain/blocks': { ok: true, data: { blocks: [], chain_height: 0, returned: 0 } },
    }, async (s) => {
        assert.deepEqual(await readIdentity(s), { chainId: '888', networkId: 'testnet', genesis: '55'.repeat(32), height: 59049,
            peers: null });
        assert.deepEqual(await readTip(s), { tip: 0, empty: true });
    });
});

const mainnetRot = (self, extra = {}) => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROTATION: 'mango-mini,n5-node-a,producer-standby',
    BLOCK_HEARTBEAT_SELF: self, WRFCOIN_MINER_ADDRESS: mainnetSet.members.find((m) => m.producer_id === self).payout_address,
    WRFCOIN_GENESIS_HASH: 'ab'.repeat(32), ...extra }, readMainnet);

async function identityRun(settings, node, read) {
    const logs = []; let mined = 0; let loops = 0; let touched = 0;
    const deps = { identity: async () => node, mine: async () => { mined++; return { status: 201, height: 41 }; },
        read: read || (async () => ({ tip: 40, tipMs: 1_000_000, hash: 'a'.repeat(64) })), wallNow: () => 1_000_000 + 300_000,
        summaries: async () => null, touch: () => { touched++; }, record: (r) => logs.push(r),
        sleep: async () => { loops++; }, stopped: () => loops >= 3, now: () => 0 };
    await (settings.rotation ? runRotation(settings, deps) : run(settings, deps));
    return { logs, mined, touched };
}

test('a swapped endpoint never mines: mainnet heartbeat on the 888 node, testnet heartbeat on the mainnet node', async () => {
    const m = await identityRun(mainnetRot('producer-standby'), NODE_888);
    assert.equal(m.mined, 0);
    assert.deepEqual(m.logs[0], { status: 'identity_mismatch', field: 'chain_id' });
    const t = await identityRun(config(rot('producer-standby')), NODE_111);
    assert.equal(t.mined, 0);
    assert.deepEqual(t.logs[0], { status: 'identity_mismatch', field: 'chain_id' });
    const legacyTestnet = await identityRun(config({ ...fixture, WRFCOIN_CHAIN_ID: '888' }), NODE_111);
    assert.equal(legacyTestnet.mined, 0);
    const legacyMainnet = await identityRun(config({ ...mainnetEnv, WRFCOIN_GENESIS_HASH: 'ab'.repeat(32) }, readMainnet), NODE_888);
    assert.equal(legacyMainnet.mined, 0);
    // the right node: mines
    assert.ok((await identityRun(mainnetRot('producer-standby'), NODE_111)).mined > 0);
    assert.ok((await identityRun(config({ ...fixture, WRFCOIN_CHAIN_ID: '888' }), NODE_888)).mined > 0);
    // a mainnet heartbeat without a genesis pin refuses once the chain has block one
    const unpinned = await identityRun(mainnetRot('producer-standby', { WRFCOIN_GENESIS_HASH: '' }), NODE_111);
    assert.equal(unpinned.mined, 0);
    assert.deepEqual(unpinned.logs[0], { status: 'genesis_unpinned' });
});

// Codex review 2e789955, BLOCKING 2: block one. At a verified height zero no heartbeat mines; block one is the
// operator's cut (oracle registrations must be in its mempool first). Rotation starts from block one.
test('block one: rotation waits (healthy) at height zero, then takes turns from block one', async () => {
    let tip = 0;
    const read = async () => (tip === 0 ? { tip: 0, empty: true } : { tip, tipMs: 1_000_000, hash: 'a'.repeat(64) });
    const zero = await identityRun(mainnetRot('producer-standby'), { ...NODE_111, height: 0, genesis: null }, read);
    assert.equal(zero.mined, 0);
    assert.deepEqual(zero.logs, [{ status: 'awaiting_block_one' }]);   // logged once over three polls
    assert.ok(zero.touched > 0);                                     // healthy while waiting for the cut
    tip = 1;                                                         // the cut: block 1 exists; h2 is producer-standby's turn
    const after = await identityRun(mainnetRot('producer-standby'), NODE_111, read);
    assert.ok(after.mined > 0);
    const legacyZero = await identityRun(config({ ...mainnetEnv, WRFCOIN_GENESIS_HASH: 'ab'.repeat(32) }, readMainnet),
        { ...NODE_111, height: 0, genesis: null });
    assert.equal(legacyZero.mined, 0);
    assert.deepEqual(legacyZero.logs[0], { status: 'awaiting_block_one' });
});

test('mainnet roster file: the same public key under two producer ids is refused (as core4 does)', () => {
    const doc = { version: 1, members: [mainnetSet.members[0], { ...mainnetSet.members[1], public_key: mainnetSet.members[0].public_key }] };
    const raw = Buffer.from(JSON.stringify(doc));
    const sha = crypto.createHash('sha256').update(raw).digest('hex');
    assert.throws(() => config({ ...mainnetEnv, BLOCK_HEARTBEAT_ROSTER_SHA256: sha }, () => raw), /invalid roster member/);
});

// Codex review becaf5b0: (1) an unreadable /network/info must not stop a testnet (888) heartbeat with no genesis pin,
// as before this PR; it is fail-closed on mainnet and whenever a genesis is pinned. A read that SUCCEEDS with another
// chain still refuses. (2) A positive tip with an identity read at height 0 is a mismatch, never block one.
test('identity read fails: testnet without a pin still mines (logged); pinned testnet and mainnet do not', async () => {
    await serveJson({}, async (s) => assert.equal(await readIdentity(s), null));   // non-200 -> unreadable
    const rot888 = await identityRun(config(rot('producer-standby')), null);
    assert.ok(rot888.mined > 0);
    assert.deepEqual(rot888.logs.filter((l) => l.status === 'identity_unreadable'), [{ status: 'identity_unreadable' }]);
    const legacy888 = await identityRun(config({ ...fixture, WRFCOIN_CHAIN_ID: '888' }), null);
    assert.ok(legacy888.mined > 0);
    assert.equal(legacy888.logs[0].status, 'identity_unreadable');
    const pinned888 = await identityRun(config({ ...rot('producer-standby'), WRFCOIN_GENESIS_HASH: 'cd'.repeat(32) }), null);
    assert.equal(pinned888.mined, 0);
    assert.equal((await identityRun(mainnetRot('producer-standby'), null)).mined, 0);
    assert.equal((await identityRun(config({ ...mainnetEnv, WRFCOIN_GENESIS_HASH: 'ab'.repeat(32) }, readMainnet), null)).mined, 0);
    // a successful read of the wrong chain still refuses on testnet without a pin
    assert.equal((await identityRun(config(rot('producer-standby')), NODE_111)).mined, 0);
});

test('identity height 0 under a positive tip is a mismatch, not block one', async () => {
    const r = await identityRun(mainnetRot('producer-standby'), { ...NODE_111, height: 0, genesis: null });
    assert.equal(r.mined, 0);
    assert.deepEqual(r.logs[0], { status: 'identity_mismatch', field: 'chain_height' });
    const t = await identityRun(config(rot('producer-standby')), { ...NODE_888, height: 0, genesis: null },
        async () => ({ tip: 59000, tipMs: 1_000_000, hash: 'a'.repeat(64) }));
    assert.equal(t.mined, 0);
    assert.deepEqual(identityProblem({ chainId: '111', networkId: 'mainnet', genesis: null },
        { ...NODE_111, height: 0, genesis: null }, 40), { status: 'identity_mismatch', field: 'chain_height' });
});

// Codex review 14d4f81e: "unreadable" is transport/HTTP/JSON failure only. A readable body that reports another
// chain refuses even without chain_height (exact partial response from the review), in both modes.
test('partial /network/info: a reported wrong chain refuses even without a height; right ids without height follow the unreadable rule', async () => {
    const partialWrong = { data: { chain_id: '111', network_id: 'mainnet' } };
    const partialRight = { data: { chain_id: '888', network_id: 'testnet' } };
    const wrong = await serveJson({ '/network/info': partialWrong }, (s) => readIdentity(s));
    const right = await serveJson({ '/network/info': partialRight }, (s) => readIdentity(s));
    assert.deepEqual(wrong, { chainId: '111', networkId: 'mainnet', genesis: null, height: null, peers: null });
    const rot888 = config({ ...rot('producer-standby'), WRFCOIN_CHAIN_ID: '888' });
    const single888 = config({ ...fixture, WRFCOIN_CHAIN_ID: '888' });
    for (const settings of [rot888, single888]) {
        const r = await identityRun(settings, wrong);
        assert.equal(r.mined, 0);
        assert.deepEqual(r.logs[0], { status: 'identity_mismatch', field: 'chain_id' });
        assert.ok((await identityRun(settings, right)).mined > 0);          // unpinned testnet: as before this PR
    }
    const mainRight = { chainId: '111', networkId: 'mainnet', genesis: null, height: null };
    assert.equal((await identityRun(mainnetRot('producer-standby'), mainRight)).mined, 0);
    assert.deepEqual(identityProblem({ chainId: '888', networkId: 'testnet', genesis: null },
        { chainId: '888', networkId: 'mainnet', genesis: null, height: null }), { status: 'identity_mismatch', field: 'network_id' });
});

// --- peer guard (12-15: ws started mining with 0 peers on a 3.5 min old tip and orphaned one block) -----------------
test('peer guard: off by default (N5 keeps mining alone), 1-16 accepted with a 30 s default settle, bad values refused', () => {
    assert.equal(config(rot('n5-node-a')).rotation.peerGuard, null);
    assert.deepEqual(config(rot('producer-standby', { BLOCK_HEARTBEAT_MIN_PEERS: '1' })).rotation.peerGuard,
        { minPeers: 1, settleMs: 30000 });
    assert.deepEqual(config(rot('mango-mini', { BLOCK_HEARTBEAT_MIN_PEERS: '2', BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS: '0' }))
        .rotation.peerGuard, { minPeers: 2, settleMs: 0 });
    assert.equal(config(rot('mango-mini', { BLOCK_HEARTBEAT_MIN_PEERS: '0' })).rotation.peerGuard, null);
    for (const v of ['17', '-1', '1.5', 'x', ' 1']) {
        assert.throws(() => config(rot('mango-mini', { BLOCK_HEARTBEAT_MIN_PEERS: v })), /invalid min peers/, v);
    }
    for (const v of ['601', '-1', '3s']) {
        assert.throws(() => config(rot('mango-mini', { BLOCK_HEARTBEAT_MIN_PEERS: '1', BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS: v })),
            /invalid peer settle/, v);
    }
    // Alone they never switch rotation on, and legacy mode refuses them rather than running without the guard.
    assert.throws(() => config({ ...fixture, BLOCK_HEARTBEAT_MIN_PEERS: '1' }), /peer guard needs rotation mode/);
    assert.throws(() => config({ ...fixture, BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS: '30' }), /peer guard needs rotation mode/);
    assert.ok(config({ ...fixture, BLOCK_HEARTBEAT_MIN_PEERS: '' }));
});

test('peerHold: unknown or too few peers hold; a recent dip holds only on a stale tip', () => {
    const g = { minPeers: 1, settleMs: 30000 };
    const at = (o) => peerHold(g, { peers: 1, lowAtMs: 0, nowMs: 1_000_000, tipMs: 1_000_000 - 80_000, intervalMs: 77000, ...o });
    assert.equal(peerHold(null, { peers: 0 }), null);
    assert.equal(at({ peers: null }), 'peers_unknown');
    assert.equal(at({ peers: 0 }), 'isolated');
    assert.equal(at({}), null);                                                    // long connected, normal turn
    assert.equal(at({ lowAtMs: 1_000_000 - 10_000 }), null);                       // recent dip, tip fresh (80 s < 154 s)
    assert.equal(at({ lowAtMs: 1_000_000 - 10_000, tipMs: 1_000_000 - 200_000 }), 'peer_settle');
    assert.equal(at({ lowAtMs: 1_000_000 - 30_000, tipMs: 1_000_000 - 200_000 }), null);   // settled
});

// Replays 12-15 h59507: ws (producer-standby, owner of tip+1) starts with 0 peers and a 211 s old tip, reconnects,
// then syncs the block N5 made as fallback. Without the guard it mines at once on the stale tip (the orphan).
async function guardRun(extra, peersByPoll, { tipAfter } = {}) {
    const logs = []; let mined = 0; let loops = 0; let touched = 0;
    const t0 = 1_000_000; const tipMs = t0 - 211_000;
    const settings = config(rot('producer-standby', extra));
    await runRotation(settings, {
        identity: async () => ({ ...(await okIdentity(settings)()), peers: peersByPoll[Math.min(loops, peersByPoll.length - 1)] }),
        wallNow: () => t0 + loops * 5000,
        read: async () => (tipAfter !== undefined && loops >= tipAfter
            ? { tip: 59507, tipMs: t0 + 2000, hash: 'b'.repeat(64) } : { tip: 59506, tipMs, hash: 'a'.repeat(64) }),
        mine: async () => { mined++; return { status: 201, height: 59507 }; },
        summaries: async () => null,
        touch: () => { touched++; },
        record: (r) => logs.push(r),
        sleep: async () => { loops++; },
        stopped: () => loops >= peersByPoll.length,
    });
    return { logs, mined, touched };
}

test('peer guard: 0 peers never mines; after reconnecting it settles, and the synced tip ends the turn (12-15 h59507)', async () => {
    // polls 0-1: 0 peers; 2-3: reconnected (within settle); poll 4 the node has synced N5's 59507 (no longer ws's turn)
    const r = await guardRun({ BLOCK_HEARTBEAT_MIN_PEERS: '1' }, [0, 0, 1, 1, 1, 1], { tipAfter: 4 });
    assert.equal(r.mined, 0);
    assert.deepEqual(r.logs, [{ status: 'isolated' }, { status: 'peer_settle' }]);
    assert.ok(r.touched > 0);                       // holding is not a failure: health stays fresh
    // Same start without the guard (today's config): mines immediately on the stale tip.
    const off = await guardRun({}, [0, 0, 1, 1, 1, 1], { tipAfter: 4 });
    assert.ok(off.mined >= 1);
});

test('peer guard: once settled with peers it mines the stale tip; an unreadable peer count holds', async () => {
    const r = await guardRun({ BLOCK_HEARTBEAT_MIN_PEERS: '1' }, [1, 1, 1, 1, 1, 1, 1, 1]);
    // start counts as a dip: polls 0..5 are within 30 s (hold once), poll 6 (30 s) mines
    assert.deepEqual(r.logs[0], { status: 'peer_settle' });
    assert.ok(r.mined >= 1);
    const u = await guardRun({ BLOCK_HEARTBEAT_MIN_PEERS: '1' }, [null, null, null]);
    assert.equal(u.mined, 0);
    assert.deepEqual(u.logs, [{ status: 'peers_unknown' }]);
});

test('readIdentity reads the node peer_count', async () => {
    await serveJson({ '/network/info': { chain_id: '888', network_id: 'testnet', chain_height: 5, peer_count: 2 } },
        async (s) => assert.equal((await readIdentity(s)).peers, 2));
    await serveJson({ '/network/info': { chain_id: '888', network_id: 'testnet', chain_height: 5, peer_count: -1 } },
        async (s) => assert.equal((await readIdentity(s)).peers, null));
});

test('peer guard: a peer lost DURING the streak/producer read still holds (peer count re-read right before the mine)', async () => {
    const logs = []; let mined = 0; let loops = 0; let peersNow = 1;
    const t0 = 1_000_000;
    const settings = config(rot('producer-standby', { BLOCK_HEARTBEAT_MIN_PEERS: '1', BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS: '0',
        BLOCK_HEARTBEAT_MAX_SELF_STREAK: '1' }));
    const other = PINNED_PUBKEYS['n5-node-a'];
    await runRotation(settings, {
        identity: async () => ({ ...(await okIdentity(settings)()), peers: peersNow }),
        wallNow: () => t0 + loops * 5000,
        read: async () => ({ tip: 59506, tipMs: t0 - 211_000, hash: 'a'.repeat(64) }),
        // the producer read takes a while; the node's last peer drops while it runs
        streakReads: { entries: async () => { peersNow = 0;
            return [{ height: 59506, hash: 'a'.repeat(64), prev: 'b'.repeat(64), producer: other }]; },
        header: async () => null },
        mine: async () => { mined++; return { status: 201, height: 59507 }; },
        summaries: async () => null, touch: () => {}, record: (r) => logs.push(r),
        sleep: async () => { loops++; peersNow = 1; }, stopped: () => loops >= 1,
    });
    assert.equal(mined, 0);
    assert.deepEqual(logs, [{ status: 'isolated' }]);
});

// 12-26: ws came back two days behind. It had peers, so the peer guard let it build on its own old tip, twice.
async function syncRun({ target, polls = 4, stepMs = 5000, extra = { BLOCK_HEARTBEAT_MIN_PEERS: '1', BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS: '0' }, tipMs = 0 }) {
    const logs = []; let mined = 0; let loops = 0; let touched = 0;
    const t0 = 100_000_000;
    const settings = config(rot('producer-standby', extra));
    await runRotation(settings, {
        identity: async () => ({ ...(await okIdentity(settings)()), peers: 3 }),
        wallNow: () => t0 + loops * stepMs,
        read: async () => ({ tip: 59506, tipMs, hash: 'a'.repeat(64) }),
        syncTarget: async () => { if (target === 'throws') throw new Error('x'); return target; },
        mine: async () => { mined++; return { status: 409, code: 'CONFLICT' }; },
        summaries: async () => null, touch: () => { touched++; }, record: (r) => logs.push(r.status),
        sleep: async () => { loops++; }, stopped: () => loops >= polls,
    });
    return { logs, mined, touched };
}

test('a node that is still fetching blocks is never asked to mine, and that is not a failure', async () => {
    const r = await syncRun({ target: 59906 });
    assert.equal(r.mined, 0);
    assert.deepEqual(r.logs, ['catching_up']);
    assert.ok(r.touched > 0);
});

test('a node at its target, one block below it, or without a readable target mines as before', async () => {
    for (const target of [null, 'throws', 59506, 59507]) assert.ok((await syncRun({ target })).mined >= 1, String(target));
    // Without the peer guard (N5) nothing changes.
    assert.ok((await syncRun({ target: 59906, extra: {} })).mined >= 1);
});

test('a target nobody reaches holds for 30 minutes at most', async () => {
    const r = await syncRun({ target: 9_000_000, polls: 8, stepMs: 5 * 60_000 });
    assert.equal(r.logs[0], 'catching_up');
    assert.equal(r.mined, 2);   // polls 6 and 7 (30 and 35 minutes)
});

test('syncHold never holds a fresh tip', () => {
    const at = (extra) => syncHold({ target: 200, tip: 100, tipMs: 0, tipSeenAtMs: 900_000, nowMs: 1_000_000, intervalMs: 77_000, ...extra });
    assert.equal(at(), 'catching_up');
    assert.equal(at({ tipMs: 900_000 }), null);
    assert.equal(at({ target: 101 }), null);
    assert.equal(at({ target: 102 }), 'catching_up');
});

test('readSyncTarget reads the height the node syncs to', async () => {
    const read = (body) => { let out; return serveJson({ '/node/sync/status': body }, async (s) => { out = await readSyncTarget(s); }).then(() => out); };
    assert.equal(await read({ chain_height: 5, p2p_sync: { target_height: 9 } }), 9);
    for (const bad of [{}, { p2p_sync: null }, { p2p_sync: { target_height: '9' } }, { p2p_sync: { target_height: -1 } }]) assert.equal(await read(bad), null);
});
