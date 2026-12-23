'use strict';

// The CLI and the node are stand-ins: core4 tests the signature and the chain
// rules. Nothing here reads or writes a real key; the key file path is a
// placeholder that the fake CLI only records.

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const { spawnSync } = require('node:child_process');
const path = require('node:path');
const policy = require('./policy');
const { createFileStore } = require('./store');
const { cliEnv, clientAddress, createAlertSender, createNodeClient, createService, ipLimitKey, loadConfig, validateStartupConfig } = require('./server');

const T0 = 1_800_000_000;
const KEY_FILE = '/run/secrets/test-only-placeholder.key';
const MAINNET_BLOCK_ONE = '/run/station-registrar/mainnet-block-one.json';
const HSM_MODULE = '/usr/lib/softhsm/libsofthsm2.so';
const GOVERNANCE_KEY = '61'.repeat(32);
const REGISTRAR_KEY = '71'.repeat(32);
const MAINNET_HSM_ENV = {
  WRFCOIN_CHAIN_ID: '111',
  WRFCOIN_NETWORK_ID: 'mainnet',
  STATION_REGISTRAR_ALLOW_MAINNET: 'true',
  STATION_REGISTRAR_MAINNET_BLOCK_ONE: MAINNET_BLOCK_ONE,
  STATION_REGISTRAR_PKCS11_MODULE: HSM_MODULE,
  STATION_REGISTRAR_HSM_TOKEN_LABEL: 'wrfcoin-registrar-mainnet',
  STATION_REGISTRAR_HSM_KEY_LABEL: 'station-registrar-111',
  STATION_REGISTRAR_HSM_PIN_ENV: 'REGISTRAR_HSM_PIN',
  STATION_REGISTRAR_KEY_FILE: '',
};

// Mirrors core4 tools/cli/WrfcoinCLI/src/commands/station.rs (RegistrarSign)
// and hsm_args.rs (Pkcs11SignerArgs) clap rules verbatim.
function validateRegistrarSignClapArgs(args) {
  assert.deepEqual(args.slice(0, 2), ['station', 'registrar-sign']);
  const VALUE_FLAGS = new Set([
    '--row-file', '--chain-id', '--network-id', '--genesis-hash', '--expected-nonce',
    '--key-file', '--mainnet-block-one',
    '--pkcs11-module', '--token-label', '--key-label', '--pin-env',
    '--submitted-at', '--out', '--allowlist',
  ]);
  const BOOL_FLAGS = new Set(['--check', '--web']);
  const seen = new Map();
  for (let i = 2; i < args.length; ) {
    const flag = args[i];
    if (BOOL_FLAGS.has(flag)) {
      assert.ok(!seen.has(flag), `duplicate flag: ${flag}`);
      seen.set(flag, true);
      i += 1;
      continue;
    }
    assert.ok(VALUE_FLAGS.has(flag), `unknown station registrar-sign clap flag: ${flag}`);
    const value = args[i + 1];
    assert.ok(typeof value === 'string' && value.length > 0, `missing value for ${flag}`);
    assert.ok(!seen.has(flag), `duplicate flag: ${flag}`);
    seen.set(flag, value);
    i += 2;
  }
  for (const req of ['--row-file', '--chain-id', '--network-id', '--genesis-hash', '--expected-nonce']) {
    assert.ok(seen.has(req), `clap requires ${req}`);
  }
  const HSM_FLAGS = ['--pkcs11-module', '--token-label', '--key-label', '--pin-env'];
  if (seen.has('--check')) {
    for (const conflict of ['--key-file', ...HSM_FLAGS, '--submitted-at', '--out']) {
      assert.ok(!seen.has(conflict), `clap error: --check conflicts with ${conflict}`);
    }
  } else {
    assert.ok(seen.has('--submitted-at'), 'clap requires --submitted-at unless --check');
    assert.ok(seen.has('--out'), 'clap requires --out unless --check');
    assert.equal(seen.get('--allowlist'), GOVERNANCE_KEY, 'core4 needs the governance keys to sign');
  }
  if (seen.has('--key-file')) {
    for (const hsmFlag of HSM_FLAGS) {
      assert.ok(!seen.has(hsmFlag), `clap error: --key-file conflicts with ${hsmFlag}`);
    }
  }
  if (seen.get('--network-id') === 'mainnet') {
    assert.ok(!seen.has('--key-file'), 'core4 refuses --key-file on mainnet');
    assert.ok(seen.has('--mainnet-block-one'), 'core4 requires --mainnet-block-one on mainnet');
    if (!seen.has('--check')) {
      for (const f of HSM_FLAGS) {
        assert.ok(seen.has(f), `core4 mainnet registrar-sign requires ${f}`);
      }
    }
  } else {
    assert.ok(!seen.has('--mainnet-block-one'), 'testnet registrar-sign must not pass --mainnet-block-one');
    for (const f of HSM_FLAGS) {
      assert.ok(!seen.has(f), `testnet registrar-sign must not pass ${f}`);
    }
  }
  return seen;
}

// Every test owner is a real ed25519 key, so rows carry an owner proof that
// verifies over the chain-888 testnet ownership message (as the app signs it).
const OWNER_KEYS = new Map();

function owner() {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  const pubkey = publicKey.export({ format: 'der', type: 'spki' }).subarray(12).toString('hex');
  const address = policy.addressOfPubkey(pubkey);
  OWNER_KEYS.set(address, { pubkey, privateKey });
  return address;
}

// Adds the owner's key and signature unless the test set its own.
function withProof(r, overrides) {
  const key = OWNER_KEYS.get(r.owner_address);
  if (!key) return r;
  const out = { ...r };
  if (!('owner_pubkey' in overrides)) out.owner_pubkey = key.pubkey;
  if (!('owner_signature' in overrides)) {
    const message = policy.stationOwnershipMessage('888', 'testnet', String(out.station_id), out.owner_address);
    out.owner_signature = crypto.sign(null, message, key.privateKey).toString('hex');
  }
  return out;
}

function row(address = owner(), overrides = {}) {
  return withProof({
    station_id: policy.mobileStationId(address, 0),
    owner_address: address,
    owner_pubkey: 'a'.repeat(64),
    owner_signature: 'b'.repeat(128),
    latitude: 37.7,
    longitude: -122.4,
    hardware_model: 'phone-barometer',
    provenance_class: 'real',
    data_quality_tier: 'unverified',
    ...overrides,
  }, overrides);
}

// The node's list row for a test station: a row that already says
// `ceiling_slot` (or is marked `legacy`, an older node) is listed as given;
// otherwise the slot is derived by the chain's rule, as an r4.8 node does.
function asListed(station) {
  if (!station || 'ceiling_slot' in station || station.legacy) return station;
  const free = station.is_active === true && station.owner_suspended !== true;
  const slot = !free ? null
    : station.hardware_model === 'phone-barometer' ? 'phone'
      : station.hardware_model === 'personal-weather-station' ? 'web' : null;
  return { ...station, ceiling_slot: slot };
}

function fakeNode() {
  const chain = {
    height: 100,
    features: ['station_registrar_key', 'station_registration_nonce'],
    chainId: '888',
    registered: new Set(),
    nonces: new Map(),
    stations: [],
    postStatus: 201,
    postThrows: false,
    posts: [],
    gets: [],
    down: false,
  };
  const ok = (data, status = 200) => ({ status, body: { ok: true, data } });
  const node = {
    async get(route) {
      chain.gets.push(route);
      if (chain.down) throw new Error('down');
      if (route === '/network/info') return ok({ chain_id: chain.chainId, network_id: 'testnet', chain_height: chain.height });
      if (route.startsWith('/transactions/oracle/pending')) return ok({ active_features: chain.features });
      const ledger = /^\/transactions\/station\/registrations\/([^/?]+)\/owner-ledger$/.exec(route);
      if (ledger) {
        if (!chain.nonces.has(ledger[1])) return { status: 404, body: null };
        return ok({ owner_ledger: { owner_nonce: chain.nonces.get(ledger[1]) } });
      }
      const one = /^\/transactions\/station\/registrations\/([^/?]+)$/.exec(route);
      if (one) return chain.registered.has(one[1]) ? ok({ station_id: one[1] }) : { status: 404, body: null };
      if (route.startsWith('/transactions/station/registrations?')) {
        return ok({ stations: chain.stations.map(asListed), has_more: false, next_cursor: null });
      }
      return { status: 404, body: null };
    },
    async post(route, body) {
      chain.posts.push({ route, body });
      if (chain.postThrows) throw new Error('reset');
      return { status: chain.postStatus, body: { ok: true, data: { accepted: chain.postStatus === 201 ? 1 : 0 } } };
    },
  };
  return { chain, node };
}

// Stands in for core4 `station registrar-keys`: refuses a registrar key on the list.
function registrarKeysAnswer(args) {
  const list = args[args.indexOf('--allowlist') + 1].split(',');
  if (list.includes(REGISTRAR_KEY)) return { ok: false, message: 'a registrar key must never be a governance key' };
  return { ok: true, data: { registrar_keys: [REGISTRAR_KEY], governance_keys: list } };
}

// `calls` are the registrar-sign calls, `keyCalls` the registrar-keys ones.
function fakeCli() {
  const calls = [];
  const cli = { calls, keyCalls: [], refuseCheck: null, failSign: false, answer: null, keysAnswer: registrarKeysAnswer };
  cli.run = async (args) => {
    if (args[1] === 'registrar-keys') {
      cli.keyCalls.push(args);
      return cli.keysAnswer(args);
    }
    calls.push(args);
    const flag = (name) => args[args.indexOf(name) + 1];
    const file = flag('--row-file');
    const r = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (args.includes('--check')) {
      if (cli.refuseCheck) return { ok: false, message: cli.refuseCheck };
      return { ok: true, data: { station_id: r.station_id, owner_proof: 'valid' } };
    }
    if (cli.failSign) return { ok: false, message: 'no' };
    const out = flag('--out');
    // As core4 writes it: the tx id in the artifact is the hash's bytes.
    const txid = crypto.createHash('sha256').update(`tx-${r.station_id}`).digest();
    fs.writeFileSync(out, JSON.stringify({
      chain_id: '888', network_id: 'testnet',
      transactions: [{ id: [...txid], station_id: r.station_id, submitted_at: Number(flag('--submitted-at')) }],
    }));
    const data = { signed: true, self_verified: true, station_id: r.station_id, transaction_id: txid.toString('hex') };
    return { ok: true, data: cli.answer ? cli.answer(data) : data };
  };
  return cli;
}

function setup(env = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'registrar-test-'));
  const config = loadConfig({
    STATION_REGISTRAR_ENABLED: 'true',
    WRFCOIN_CHAIN_ID: '888',
    WRFCOIN_NETWORK_ID: 'testnet',
    STATION_REGISTRAR_GENESIS_HASH: 'ab'.repeat(32),
    STATION_REGISTRAR_KEY_FILE: KEY_FILE,
    STATION_REGISTRAR_GOVERNANCE_KEYS: GOVERNANCE_KEY,
    STATION_REGISTRAR_STATE_FILE: path.join(dir, 'state.json'),
    STATION_REGISTRAR_NODE_TOKEN: 'test-token-not-real',
    STATION_REGISTRAR_IP_SALT: 'test-salt-0123456789',
    STATION_REGISTRAR_TRUSTED_PROXIES: '127.0.0.1',
    STATION_REGISTRAR_STOP_FILE: path.join(dir, 'STOP'),
    ...env,
  });
  const store = createFileStore(config.stateFile, config);
  store.load();
  const { chain, node } = fakeNode();
  const cli = fakeCli();
  const clock = { now: T0 * 1000 };
  const service = createService({ config, store, runCli: cli.run, node, now: () => clock.now });
  return { dir, config, store, chain, cli, clock, service };
}

async function withServer(service, fn) {
  const server = http.createServer((req, res) => service.handle(req, res));
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    return await fn(base);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

async function post(base, body, ip = '203.0.113.7') {
  const res = await fetch(`${base}/station-registrar/requests`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-forwarded-for': ip },
    body: JSON.stringify(body),
  });
  return { status: res.status, body: await res.json(), headers: res.headers };
}

test('off by default, and the stop file pauses it', async () => {
  const off = loadConfig({});
  assert.equal(off.enabled, false);
  assert.equal(off.limits.dailyTotal, 20);
  assert.equal(off.limits.dailyPerIp, 3);
  assert.equal(off.limits.dailyPerCell, 3);
  assert.equal(off.limits.holdSeconds, 86400);
  assert.equal(off.softCeiling, 128);
  // The soft ceiling can never be set above the chain's.
  assert.equal(loadConfig({ STATION_REGISTRAR_SOFT_CEILING: '500' }).softCeiling, 128);
  assert.equal(loadConfig({ STATION_REGISTRAR_HOLD_SECONDS: '60' }).limits.holdSeconds, 86400);

  const s = setup({ STATION_REGISTRAR_ENABLED: 'false' });
  await withServer(s.service, async (base) => {
    const r = await post(base, row());
    assert.equal(r.status, 503);
    assert.equal(r.body.error.code, 'REGISTRAR_STOPPED');
  });
  const t = setup();
  fs.writeFileSync(t.config.stopFile, '');
  await withServer(t.service, async (base) => {
    assert.equal((await post(base, row())).body.error.code, 'REGISTRAR_STOPPED');
  });
  assert.deepEqual(await t.service.tick(), { action: 'idle' });
  assert.equal(t.cli.calls.length, 0);
});

test('not configured is refused', async () => {
  const s = setup({ STATION_REGISTRAR_IP_SALT: 'short' });
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row())).body.error.code, 'REGISTRAR_UNAVAILABLE');
  });
  const m = setup({ WRFCOIN_NETWORK_ID: 'mainnet' });
  assert.equal(m.service.configured(), false);
  const mOptIn = setup(MAINNET_HSM_ENV);
  assert.equal(mOptIn.service.configured(), true);
  assert.equal(mOptIn.config.chainId, '111');
  assert.equal(mOptIn.config.networkId, 'mainnet');
  assert.equal(mOptIn.config.mainnetBlockOne, MAINNET_BLOCK_ONE);
  // String-safety check: leading-zero opaque chain ids remain accepted on testnet without numeric coercion.
  const leadingZero = setup({ WRFCOIN_CHAIN_ID: '007', WRFCOIN_NETWORK_ID: 'testnet' });
  assert.equal(leadingZero.service.configured(), true);
  assert.equal(leadingZero.config.chainId, '007');
});

test('mainnet opt-in preserves opaque chain id 111 end-to-end through owner proof and HSM signing', async () => {
  const s = setup(MAINNET_HSM_ENV);
  const { chain, node } = fakeNode();
  chain.chainId = '111';
  const origGet = node.get;
  node.get = async (route) => {
    if (route === '/network/info') {
      return { status: 200, body: { ok: true, data: { chain_id: '111', network_id: 'mainnet', genesis_hash: '0x' + s.config.genesisHash, chain_height: chain.height } } };
    }
    return origGet(route);
  };
  const cliCalls = [];
  const mainnetCli = async (args) => {
    if (args[1] === 'registrar-keys') {
      assert.equal(args[args.indexOf('--mainnet-block-one') + 1], MAINNET_BLOCK_ONE);
      return registrarKeysAnswer(args);
    }
    cliCalls.push(args);
    const parsed = validateRegistrarSignClapArgs(args);
    const r = JSON.parse(fs.readFileSync(parsed.get('--row-file'), 'utf8'));
    if (parsed.has('--check')) {
      return { ok: true, data: { station_id: r.station_id, owner_proof: 'valid' } };
    }
    const out = parsed.get('--out');
    const txid = crypto.createHash('sha256').update(`mainnet-${r.station_id}`).digest();
    fs.writeFileSync(out, JSON.stringify({
      chain_id: '111', network_id: 'mainnet',
      transactions: [{ id: [...txid], station_id: r.station_id, submitted_at: Number(parsed.get('--submitted-at')) }],
    }));
    return { ok: true, data: { signed: true, self_verified: true, station_id: r.station_id, transaction_id: txid.toString('hex') } };
  };
  const svc = createService({
    config: s.config,
    store: s.store,
    node,
    runCli: mainnetCli,
    now: () => s.clock.now,
    log: () => {},
  });
  const ownerAddr = owner();
  const key = OWNER_KEYS.get(ownerAddr);
  const stationId = policy.mobileStationId(ownerAddr, 0);
  const sig = crypto.sign(
    null,
    policy.stationOwnershipMessage('111', 'mainnet', stationId, ownerAddr),
    key.privateKey,
  ).toString('hex');
  await withServer(svc, async (base) => {
    const res = await post(base, row(ownerAddr, {
      station_id: stationId,
      owner_pubkey: key.pubkey,
      owner_signature: sig,
    }));
    assert.equal(res.status, 202, JSON.stringify(res.body));
  });
  s.clock.now += (policy.DAY_SECONDS + 1) * 1000;
  const tickRes = await svc.tick();
  assert.equal(tickRes.action, 'submitted');
  // Call 0 (--check): --mainnet-block-one present, NO --key-file, NO HSM flags (conflicts_with_all).
  assert.equal(cliCalls[0][cliCalls[0].indexOf('--chain-id') + 1], '111');
  assert.equal(cliCalls[0][cliCalls[0].indexOf('--network-id') + 1], 'mainnet');
  assert.equal(cliCalls[0][cliCalls[0].indexOf('--mainnet-block-one') + 1], MAINNET_BLOCK_ONE);
  assert.equal(cliCalls[0].includes('--pkcs11-module'), false);
  assert.equal(cliCalls[0].includes('--key-file'), false);
  // Call 1 (sign): --mainnet-block-one + PKCS#11 HSM flags present, NO --key-file.
  assert.equal(cliCalls[1][cliCalls[1].indexOf('--mainnet-block-one') + 1], MAINNET_BLOCK_ONE);
  assert.equal(cliCalls[1][cliCalls[1].indexOf('--pkcs11-module') + 1], HSM_MODULE);
  assert.equal(cliCalls[1][cliCalls[1].indexOf('--token-label') + 1], 'wrfcoin-registrar-mainnet');
  assert.equal(cliCalls[1][cliCalls[1].indexOf('--key-label') + 1], 'station-registrar-111');
  assert.equal(cliCalls[1][cliCalls[1].indexOf('--pin-env') + 1], 'REGISTRAR_HSM_PIN');
  assert.equal(cliCalls[1].includes('--key-file'), false);
});

test('mainnet binds the node to the configured first block before admitting a phone', async () => {
  const s = setup({ ...MAINNET_HSM_ENV, STATION_REGISTRAR_SOFT_CEILING: '1' });
  const { chain, node } = fakeNode();
  chain.stations = [{ hardware_model: 'phone-barometer', is_active: true }];
  const original = node.get;
  const info = { chain_id: '111', network_id: 'mainnet', genesis_hash: s.config.genesisHash, chain_height: chain.height };
  let reported;
  node.get = async (route) => route === '/network/info'
    ? { status: 200, body: { ok: true, data: reported } }
    : original(route);
  const ownerAddr = owner();
  const key = OWNER_KEYS.get(ownerAddr);
  const stationId = policy.mobileStationId(ownerAddr, 0);
  const sig = crypto.sign(null, policy.stationOwnershipMessage('111', 'mainnet', stationId, ownerAddr),
    key.privateKey).toString('hex');
  const body = row(ownerAddr, { station_id: stationId, owner_pubkey: key.pubkey, owner_signature: sig });
  let calls = 0;
  const svc = createService({ config: s.config, store: s.store, node, 
    runCli: async (args) => { if (args[1] === 'registrar-keys') return registrarKeysAnswer(args); calls += 1; },
    now: () => s.clock.now, log: () => {} });
  await withServer(svc, async (base) => {
    for (const change of [{ genesis_hash: 'bc'.repeat(32) }, { genesis_hash: undefined },
      { genesis_hash: 'unknown' }, { chain_id: 111 }]) {
      s.clock.now += 31000;
      reported = { ...info, ...change };
      const r = await post(base, body);
      assert.equal(r.status, 503);
      assert.equal(r.body.error.code, 'REGISTRAR_WRONG_CHAIN');
    }
    s.clock.now += 31000;
    reported = info;
    const r = await post(base, body);
    assert.equal(r.status, 409);
    assert.equal(r.body.error.code, 'REGISTRAR_CEILING');
    assert.match(r.body.error.message, /mainnet/i);
  });
  assert.equal(calls, 0);
});

test('no mixed network identity or placeholder Mainnet block pin', () => {
  for (const change of [{ WRFCOIN_NETWORK_ID: 'testnet', STATION_REGISTRAR_KEY_FILE: KEY_FILE },
    { STATION_REGISTRAR_GENESIS_HASH: '0'.repeat(64) }]) {
    const s = setup({ ...MAINNET_HSM_ENV, ...change });
    assert.equal(s.service.configured(), false);
    assert.throws(() => validateStartupConfig(s.config));
  }
});

test('mainnet opt-in requires chain id strictly "111" and a present network_id from the node', async () => {
  for (const badChainId of ['001', '1', '888', '002', '']) {
    const bad = setup({
      ...MAINNET_HSM_ENV,
      WRFCOIN_CHAIN_ID: badChainId,
    });
    assert.equal(bad.service.configured(), false, `expected chain_id=${badChainId} refused on mainnet`);
  }
  // On mainnet, a node omitting network_id in /network/info must fail closed with REGISTRAR_WRONG_CHAIN.
  const s = setup(MAINNET_HSM_ENV);
  assert.equal(s.service.configured(), true);
  const { node } = fakeNode({ chain_id: '111', network_id: undefined });
  const svc = createService({
    config: s.config, store: s.store, node, runCli: s.cli.run, now: () => s.clock.now, log: () => {},
  });
  const ownerAddr = owner();
  const key = OWNER_KEYS.get(ownerAddr);
  const stationId = policy.mobileStationId(ownerAddr, 0);
  const sig = crypto.sign(
    null,
    policy.stationOwnershipMessage('111', 'mainnet', stationId, ownerAddr),
    key.privateKey,
  ).toString('hex');
  await withServer(svc, async (base) => {
    const res = await post(base, row(ownerAddr, {
      station_id: stationId,
      owner_pubkey: key.pubkey,
      owner_signature: sig,
    }));
    assert.equal(res.status, 503);
    assert.equal(res.body.error.code, 'REGISTRAR_WRONG_CHAIN');
  });
});

test('enabled with no trusted proxy is refused, never limited on the proxy address', async () => {
  for (const proxies of ['', ' , ']) {
    const s = setup({ STATION_REGISTRAR_TRUSTED_PROXIES: proxies });
    assert.equal(s.service.configured(), false);
    await withServer(s.service, async (base) => {
      const r = await post(base, row());
      assert.equal(r.status, 503);
      assert.equal(r.body.error.code, 'REGISTRAR_UNAVAILABLE');
    });
    assert.deepEqual(await s.service.tick(), { action: 'idle' });
    assert.equal(s.cli.calls.length, 0);
  }
  assert.equal(setup({ STATION_REGISTRAR_TRUSTED_PROXIES: '10.251.0.20' }).service.configured(), true);
});

test('a good request is held 24 h, then signed once and submitted', async () => {
  const s = setup();
  const r1 = row();
  await withServer(s.service, async (base) => {
    const r = await post(base, r1);
    assert.equal(r.status, 202);
    assert.equal(r.body.data.status, 'held');
    assert.equal(r.body.data.releaseAt, new Date((T0 + 86400) * 1000).toISOString());
    const status = await (await fetch(`${base}/station-registrar/requests/${r1.station_id}`)).json();
    assert.equal(status.data.status, 'held');
  });
  // The keyless check never names the key.
  assert.equal(s.cli.calls.length, 1);
  assert.ok(s.cli.calls[0].includes('--check'));
  assert.ok(!s.cli.calls[0].includes('--key-file'));
  assert.deepEqual(s.cli.calls[0].slice(0, 2), ['station', 'registrar-sign']);
  assert.equal(s.cli.calls[0][s.cli.calls[0].indexOf('--expected-nonce') + 1], '0');

  // Still held one second before the hold ends.
  s.clock.now = (T0 + 86399) * 1000;
  assert.deepEqual(await s.service.tick(), { action: 'idle' });
  assert.equal(s.chain.posts.length, 0);

  s.clock.now = (T0 + 86400) * 1000;
  assert.equal((await s.service.tick()).action, 'submitted');
  assert.equal(s.chain.posts.length, 1);
  const sign = s.cli.calls[1];
  assert.equal(sign[sign.indexOf('--key-file') + 1], KEY_FILE);
  assert.equal(sign[sign.indexOf('--submitted-at') + 1], String(T0 + 86400));
  assert.equal(s.chain.posts[0].route, '/transactions/station/registrations');
  assert.deepEqual(Object.keys(s.chain.posts[0].body).sort(), ['chain_id', 'network_id', 'transactions']);

  // The row (with its coordinates) is gone from the state file once submitted,
  // and no address was ever stored.
  const saved = fs.readFileSync(s.config.stateFile, 'utf8');
  assert.equal(fs.statSync(s.config.stateFile).mode & 0o777, 0o600);
  assert.ok(!saved.includes('203.0.113.7'));
  assert.ok(!saved.includes('122.4'));
  assert.ok(!saved.includes(r1.owner_signature));

  // The id comes from the CLI's answer, as 64 hex.
  const expectedId = crypto.createHash('sha256').update(`tx-${r1.station_id}`).digest('hex');
  assert.equal(s.store.snapshot()[0].transactionId, expectedId);
  await withServer(s.service, async (base) => {
    const status = await (await fetch(`${base}/station-registrar/requests/${r1.station_id}`)).json();
    assert.equal(status.data.status, 'submitted');
    assert.equal(status.data.transactionId, expectedId);
  });

  // In flight: nothing else moves until it is seen on chain.
  assert.equal((await s.service.tick()).reason, 'in-flight');
  s.chain.registered.add(r1.station_id);
  assert.equal((await s.service.tick()).action, 'confirmed');
  assert.equal(s.store.snapshot()[0].status, 'registered');
});

test('at most one registration per block', async () => {
  const s = setup();
  const rows = [row(), row()];
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, rows[0], '198.51.100.1')).status, 202);
    assert.equal((await post(base, rows[1], '198.51.100.2')).status, 202);
  });
  s.clock.now = (T0 + 90000) * 1000;
  assert.equal((await s.service.tick()).stationId, rows[0].station_id);
  s.chain.registered.add(rows[0].station_id);
  assert.equal((await s.service.tick()).action, 'confirmed');
  // Same block height: wait.
  assert.equal((await s.service.tick()).reason, 'same-block');
  s.chain.height += 1;
  assert.equal((await s.service.tick()).stationId, rows[1].station_id);
  assert.equal(s.chain.posts.length, 2);
});

test('one request per station, ever', async () => {
  const s = setup();
  const r1 = row();
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, r1)).status, 202);
    const again = await post(base, r1, '192.0.2.99');
    assert.equal(again.status, 409);
    assert.equal(again.body.error.code, 'ALREADY_REQUESTED');
  });
});

test('3 a day per address, then 429 with a retry hint', async () => {
  const s = setup();
  await withServer(s.service, async (base) => {
    for (let i = 0; i < 3; i += 1) {
      assert.equal((await post(base, row(owner(), { latitude: 10 + i }), '203.0.113.9')).status, 202);
    }
    const r = await post(base, row(owner(), { latitude: 20 }), '203.0.113.9');
    assert.equal(r.status, 429);
    assert.equal(r.body.error.code, 'DAILY_PER_IP');
    assert.equal(r.headers.get('retry-after'), '86400');
    // An IPv6 home shares one /64.
    for (let i = 0; i < 3; i += 1) {
      assert.equal((await post(base, row(owner(), { latitude: 30 + i }), `2001:db8:1:2::${i + 1}`)).status, 202);
    }
    assert.equal((await post(base, row(owner(), { latitude: 40 }), '2001:db8:1:2:ffff::1')).body.error.code, 'DAILY_PER_IP');
  });
  // A day later the address may ask again.
  s.clock.now = (T0 + 86400) * 1000;
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row(owner(), { latitude: 50 }), '203.0.113.9')).status, 202);
  });
});

test('3 a day per 0.1 degree cell, 20 a day in total', async () => {
  const s = setup();
  await withServer(s.service, async (base) => {
    for (let i = 0; i < 3; i += 1) assert.equal((await post(base, row(), `198.51.100.${i}`)).status, 202);
    assert.equal((await post(base, row(), '198.51.100.50')).body.error.code, 'DAILY_PER_CELL');
    for (let i = 3; i < 20; i += 1) {
      assert.equal((await post(base, row(owner(), { latitude: i }), `198.51.100.${i}`)).status, 202);
    }
    const r = await post(base, row(owner(), { latitude: 60 }), '198.51.100.99');
    assert.equal(r.status, 429);
    assert.equal(r.body.error.code, 'DAILY_TOTAL');
  });
  assert.equal(s.store.snapshot().length, 20);
});

test('chain refusals are refused up front, and nothing is stored', async () => {
  const s = setup();
  const r1 = row();
  // The head is reused for one tick; each chain change below is read after it.
  const later = () => { s.clock.now += 31 * 1000; };
  await withServer(s.service, async (base) => {
    const onChain = row();
    s.chain.registered.add(onChain.station_id);
    assert.equal((await post(base, onChain)).body.error.code, 'STATION_ALREADY_REGISTERED');
    const withHistory = row();
    s.chain.nonces.set(withHistory.station_id, 1);
    assert.equal((await post(base, withHistory)).body.error.code, 'STATION_NOT_NEW');

    s.chain.features = ['station_registration_nonce'];
    later();
    assert.equal((await post(base, r1)).body.error.code, 'REGISTRAR_NOT_ACTIVE');
    s.chain.features = ['station_registrar_key', 'station_coordinates_fixed_point'];
    later();
    assert.equal((await post(base, r1)).body.error.code, 'REGISTRAR_FORMAT_UNSUPPORTED');
    s.chain.features = ['station_registrar_key'];
    s.chain.chainId = '777';
    later();
    assert.equal((await post(base, r1)).body.error.code, 'REGISTRAR_WRONG_CHAIN');
    s.chain.chainId = '888';
    later();
    s.chain.down = true;
    assert.equal((await post(base, r1)).body.error.code, 'REGISTRAR_CHAIN_UNAVAILABLE');
    s.chain.down = false;

    s.cli.refuseCheck = 'owner proof does not verify';
    const bad = await post(base, r1);
    assert.equal(bad.status, 422);
    assert.equal(bad.body.error.message, 'owner proof does not verify');
    s.cli.refuseCheck = null;

    const shape = await post(base, row(owner(), { hardware_model: 'davis-vantage' }));
    assert.equal(shape.status, 422);
    assert.equal((await post(base, row(owner(), { latitude: 37.75 }))).body.error.message, 'coordinates must be on the 0.1 degree grid');
  });
  assert.equal(s.store.snapshot().length, 0);
});

test('the phone ceiling counts active phone stations only', async () => {
  const s = setup();
  const phone = (active = true) => ({ hardware_model: 'phone-barometer', is_active: active });
  s.chain.stations = [
    ...Array.from({ length: 127 }, () => phone()),
    phone(false),
    { hardware_model: 'davis-vantage', is_active: true },
  ];
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row())).status, 202);
    s.chain.stations.push(phone());
    s.clock.now += 31 * 1000; // past the one-tick read cache
    const r = await post(base, row(owner(), { latitude: 1 }));
    assert.equal(r.status, 409);
    assert.equal(r.body.error.code, 'REGISTRAR_CEILING');
    assert.equal(r.body.error.ceiling, 128);
  });
  // A held request waits while the ceiling is full, and is not signed.
  s.clock.now = (T0 + 90000) * 1000;
  assert.equal((await s.service.tick()).reason, 'ceiling');
  assert.equal(s.chain.posts.length, 0);
});

test('a held request is checked again before signing', async () => {
  const s = setup();
  const r1 = row();
  await withServer(s.service, async (base) => { await post(base, r1); });
  s.chain.registered.add(r1.station_id); // registered another way during the hold
  s.clock.now = (T0 + 90000) * 1000;
  assert.equal((await s.service.tick()).action, 'refused');
  assert.equal(s.cli.calls.filter((c) => c.includes('--key-file')).length, 0);
  assert.equal(s.store.snapshot()[0].row, undefined);
});

test('stopping during the hold means nothing is signed', async () => {
  const s = setup();
  await withServer(s.service, async (base) => { await post(base, row()); });
  fs.writeFileSync(s.config.stopFile, '');
  s.clock.now = (T0 + 90000) * 1000;
  assert.deepEqual(await s.service.tick(), { action: 'idle' });
  fs.rmSync(s.config.stopFile);
  assert.equal((await s.service.tick()).action, 'submitted');
});

test('a possibly admitted submission pauses releases and is never resent', async () => {
  const s = setup();
  await withServer(s.service, async (base) => {
    await post(base, row(), '198.51.100.1');
    await post(base, row(owner(), { latitude: 1 }), '198.51.100.2');
  });
  s.clock.now = (T0 + 90000) * 1000;
  s.chain.postThrows = true;
  assert.equal((await s.service.tick()).action, 'review');
  s.chain.postThrows = false;
  s.chain.height += 10;
  assert.equal((await s.service.tick()).reason, 'review');
  assert.equal(s.chain.posts.length, 1);
});

test('a submission not seen on chain goes to review, not back in the queue', async () => {
  const s = setup();
  await withServer(s.service, async (base) => { await post(base, row()); });
  s.clock.now = (T0 + 90000) * 1000;
  assert.equal((await s.service.tick()).action, 'submitted');
  s.chain.height += 6;
  assert.equal((await s.service.tick()).action, 'review');
  assert.equal(s.store.snapshot()[0].code, 'NOT_SEEN_ON_CHAIN');
  s.chain.height += 1;
  assert.deepEqual(await s.service.tick(), { action: 'idle' });
  assert.equal(s.chain.posts.length, 1);
});

test('a node refusal or a signer failure is recorded', async () => {
  const s = setup();
  await withServer(s.service, async (base) => { await post(base, row()); });
  s.clock.now = (T0 + 90000) * 1000;
  s.chain.postStatus = 422;
  assert.equal((await s.service.tick()).action, 'refused');
  assert.equal(s.store.snapshot()[0].code, 'NODE_REFUSED');

  const t = setup();
  await withServer(t.service, async (base) => { await post(base, row()); });
  t.clock.now = (T0 + 90000) * 1000;
  t.cli.failSign = true;
  assert.equal((await t.service.tick()).action, 'review');
  assert.equal(t.chain.posts.length, 0);
});

test('state survives a restart', async () => {
  const s = setup();
  const r1 = row();
  await withServer(s.service, async (base) => { await post(base, r1); });
  const again = createFileStore(s.config.stateFile, s.config);
  again.load();
  assert.equal(again.snapshot()[0].stationId, r1.station_id);
  assert.equal(again.snapshot()[0].status, 'held');
  fs.writeFileSync(s.config.stateFile, '{"version":2}');
  assert.throws(() => createFileStore(s.config.stateFile, s.config).load(), /refusing to start/);
});

test('the client address comes from the edge only when the edge is trusted', () => {
  const req = (remoteAddress, xff) => ({ socket: { remoteAddress }, headers: xff ? { 'x-forwarded-for': xff } : {} });
  assert.equal(clientAddress(req('198.51.100.4', '203.0.113.1'), ['127.0.0.1']), '198.51.100.4');
  assert.equal(clientAddress(req('::ffff:127.0.0.1', '203.0.113.1'), ['127.0.0.1']), '203.0.113.1');
  assert.equal(clientAddress(req('127.0.0.1', '203.0.113.1, 10.0.0.1'), ['127.0.0.1']), null);
  assert.equal(clientAddress(req('127.0.0.1', 'garbage'), ['127.0.0.1']), null);
  assert.equal(clientAddress(req('127.0.0.1'), ['127.0.0.1']), null);
  assert.equal(ipLimitKey('2001:db8::1'), '2001:0db8:0000::/48');
  assert.equal(ipLimitKey('2001:db8:0:ffff:1::1'), '2001:0db8:0000::/48');
  assert.equal(ipLimitKey('203.0.113.1'), '203.0.113.1');
});

test('the CLI child gets PATH and HOME only', () => {
  assert.deepEqual(cliEnv({ PATH: '/bin', HOME: '/h', STATION_REGISTRAR_NODE_TOKEN: 'x', STATION_REGISTRAR_IP_SALT: 'y' }),
    { PATH: '/bin', HOME: '/h' });
});

test('a signer answer without a hex transaction id, or for another station, is not submitted', async () => {
  for (const answer of [
    (data) => ({ ...data, transaction_id: undefined }),
    (data) => ({ ...data, transaction_id: 'ab'.repeat(31) }),
    (data) => ({ ...data, transaction_id: 'AB'.repeat(32) }),
    (data) => ({ ...data, station_id: policy.mobileStationId(owner(), 0) }),
  ]) {
    const s = setup();
    await withServer(s.service, async (base) => { await post(base, row()); });
    s.clock.now = (T0 + 90000) * 1000;
    s.cli.answer = answer;
    assert.equal((await s.service.tick()).action, 'review');
    assert.equal(s.store.snapshot()[0].code, 'SIGN_FAILED');
    assert.equal(s.chain.posts.length, 0);
  }
});

test('createNodeClient sends no Sec-Fetch-* headers so core4 OriginGuard admits GET and POST', async () => {
  const seen = [];
  const nodeServer = http.createServer((req, res) => {
    const secFetch = Object.keys(req.headers).filter((k) => k.startsWith('sec-fetch-'));
    seen.push({ method: req.method, url: req.url, auth: req.headers.authorization, secFetch });
    if (secFetch.length > 0 && !req.headers.origin) {
      res.writeHead(403, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ ok: false, error: { code: 'ORIGIN_REQUIRED' } }));
      return;
    }
    res.writeHead(req.method === 'POST' ? 201 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true, data: { stations: [], accepted: 1 } }));
  });
  await new Promise((resolve) => nodeServer.listen(0, '127.0.0.1', resolve));
  try {
    const client = createNodeClient({
      nodeUrl: `http://127.0.0.1:${nodeServer.address().port}`,
      nodeToken: 'test-op-token',
    });
    const getRes = await client.get('/transactions/station/registrations?limit=10');
    assert.equal(getRes.status, 200);
    const postRes = await client.post('/transactions/station/registrations', { transactions: [] });
    assert.equal(postRes.status, 201);
    assert.equal(seen.length, 2);
    for (const call of seen) {
      assert.deepEqual(call.secFetch, []);
      assert.equal(call.auth, 'Bearer test-op-token');
    }
  } finally {
    await new Promise((resolve) => nodeServer.close(resolve));
  }
});

// --- website stations (core4 station_registrar_web_v1) ---------------------

const WEB_SECRET = 'w'.repeat(40);
const WEB_ON = { STATION_REGISTRAR_WEB_ENABLED: 'true', STATION_REGISTRAR_WEB_SHARED_SECRET: WEB_SECRET };

function webRow(address = owner(), overrides = {}) {
  return withProof({
    station_id: `pws-${crypto.randomBytes(8).toString('hex')}`,
    owner_address: address,
    owner_pubkey: 'a'.repeat(64),
    owner_signature: 'b'.repeat(128),
    latitude: 37.7,
    longitude: -122.4,
    hardware_model: 'personal-weather-station',
    provenance_class: 'real',
    data_quality_tier: 'unverified',
    ...overrides,
  }, overrides);
}

function webBody(r, device = crypto.randomBytes(32).toString('hex')) {
  return JSON.stringify({ row: r, device_hash: device });
}

async function postWeb(base, body, { ip = '203.0.113.7', secret = WEB_SECRET, signature } = {}) {
  const sig = signature ?? crypto.createHmac('sha256', secret).update(body).digest('hex');
  const res = await fetch(`${base}/station-registrar/web-requests`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-forwarded-for': ip, 'x-registrar-web-signature': sig },
    body,
  });
  return { status: res.status, body: await res.json() };
}

function webSetup(env = {}) {
  const s = setup({ ...WEB_ON, ...env });
  s.chain.features.push('station_registrar_web_v1');
  return s;
}

test('website requests are off by default and need the shared secret', async () => {
  const off = loadConfig({});
  assert.equal(off.webEnabled, false);
  assert.equal(off.webLimits.dailyTotal, 20);
  assert.equal(off.webLimits.dailyPerOwner, 2);
  assert.equal(off.webLimits.holdSeconds, 86400);
  assert.equal(off.webSoftCeiling, 128);
  assert.equal(off.webPerOwner, 4);
  assert.equal(loadConfig({ STATION_REGISTRAR_WEB_SOFT_CEILING: '999' }).webSoftCeiling, 128);
  assert.equal(loadConfig({ STATION_REGISTRAR_WEB_PER_OWNER: '9' }).webPerOwner, 4);

  const s = setup();
  s.chain.features.push('station_registrar_web_v1');
  await withServer(s.service, async (base) => {
    const r = await postWeb(base, webBody(webRow()));
    assert.equal(r.status, 503);
    assert.equal(r.body.error.code, 'REGISTRAR_WEB_DISABLED');
  });
  const noSecret = setup({ STATION_REGISTRAR_WEB_ENABLED: 'true', STATION_REGISTRAR_WEB_SHARED_SECRET: 'short' });
  await withServer(noSecret.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow()), { secret: 'short' })).body.error.code, 'REGISTRAR_UNAVAILABLE');
  });
  assert.equal(s.cli.calls.length + noSecret.cli.calls.length, 0);
});

test('a website request without the backend HMAC is refused before anything else', async () => {
  const s = webSetup();
  const body = webBody(webRow());
  await withServer(s.service, async (base) => {
    for (const opts of [{ secret: 'x'.repeat(40) }, { signature: '' }, { signature: 'zz' }]) {
      const r = await postWeb(base, body, opts);
      assert.equal(r.status, 403);
      assert.equal(r.body.error.code, 'REQUEST_NOT_AUTHENTICATED');
    }
    // The signature covers the exact bytes: one changed byte fails.
    const sig = crypto.createHmac('sha256', WEB_SECRET).update(body).digest('hex');
    const r = await postWeb(base, body.replace('37.7', '37.8'), { signature: sig });
    assert.equal(r.status, 403);
  });
  assert.equal(s.cli.calls.length, 0);
  assert.equal(s.store.snapshot().length, 0);
});

test('a website request waits for station_registrar_web_v1 on chain', async () => {
  const s = setup(WEB_ON);
  await withServer(s.service, async (base) => {
    const r = await postWeb(base, webBody(webRow()));
    assert.equal(r.status, 503);
    assert.equal(r.body.error.code, 'REGISTRAR_WEB_NOT_ACTIVE');
  });
  assert.equal(s.cli.calls.length, 0);
});

test('a good website request is held 24 h, then signed with --web and submitted', async () => {
  const s = webSetup();
  const r1 = webRow();
  await withServer(s.service, async (base) => {
    const r = await postWeb(base, webBody(r1));
    assert.equal(r.status, 202);
    assert.equal(r.body.data.status, 'held');
    const status = await (await fetch(`${base}/station-registrar/requests/${r1.station_id}`)).json();
    assert.equal(status.data.status, 'held');
  });
  assert.ok(s.cli.calls[0].includes('--check'));
  assert.ok(s.cli.calls[0].includes('--web'));
  const record = s.store.snapshot()[0];
  assert.equal(record.kind, 'web');
  assert.equal(record.owner, r1.owner_address);
  s.clock.now = (T0 + 86400) * 1000;
  assert.equal((await s.service.tick()).action, 'submitted');
  const sign = s.cli.calls[1];
  assert.ok(sign.includes('--web'));
  assert.equal(sign[sign.indexOf('--key-file') + 1], KEY_FILE);
  assert.ok(!fs.readFileSync(s.config.stateFile, 'utf8').includes('203.0.113.7'));
});

test('website shape, duplicate device and per-owner limits', async () => {
  const s = webSetup();
  const me = owner();
  const device = 'd'.repeat(64);
  await withServer(s.service, async (base) => {
    for (const [bad, reason] of [
      [{ station_id: 'my-backyard' }, 'station_id'],
      [{ station_id: policy.mobileStationId(me, 0) }, 'station_id'],
      [{ hardware_model: 'phone-barometer' }, 'hardware_model'],
      [{ latitude: 37.75 }, '0.1 degree'],
      [{ data_quality_tier: 'gold' }, 'data_quality_tier'],
    ]) {
      const r = await postWeb(base, webBody(webRow(me, bad)));
      assert.equal(r.status, 422, JSON.stringify(bad));
      assert.match(r.body.error.message, new RegExp(reason));
    }
    const extra = await postWeb(base, JSON.stringify({ row: webRow(me), device_hash: device, more: 1 }));
    assert.equal(extra.body.error.code, 'INVALID_REQUEST');

    assert.equal((await postWeb(base, webBody(webRow(me), device), { ip: '198.51.100.1' })).status, 202);
    // Same device, another station and wallet.
    const dup = await postWeb(base, webBody(webRow(owner()), device), { ip: '198.51.100.2' });
    assert.equal(dup.status, 409);
    assert.equal(dup.body.error.code, 'DUPLICATE_DEVICE');
    // Two a day per owner by default.
    assert.equal((await postWeb(base, webBody(webRow(me, { latitude: 1.1 })), { ip: '198.51.100.3' })).status, 202);
    const third = await postWeb(base, webBody(webRow(me, { latitude: 2.2 })), { ip: '198.51.100.4' });
    assert.equal(third.status, 429);
    assert.equal(third.body.error.code, 'DAILY_PER_OWNER');
  });
});

test('website ceiling and per-owner chain limit are read from the registry', async () => {
  const s = webSetup({ STATION_REGISTRAR_WEB_SOFT_CEILING: '2' });
  const me = owner();
  s.chain.stations = [
    { hardware_model: 'personal-weather-station', is_active: true, owner_address: owner() },
    { hardware_model: 'personal-weather-station', is_active: false, owner_address: me },
    // Phones never count against the website ceiling.
    ...Array.from({ length: 5 }, () => ({ hardware_model: 'phone-barometer', is_active: true, owner_address: owner() })),
  ];
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow(me)))).status, 202);
    s.chain.stations.push({ hardware_model: 'personal-weather-station', is_active: true, owner_address: owner() });
    s.clock.now += 31 * 1000; // past the one-tick read cache
    const full = await postWeb(base, webBody(webRow(owner())), { ip: '198.51.100.9' });
    assert.equal(full.body.error.code, 'REGISTRAR_CEILING');
  });
  const t = webSetup();
  const heavy = owner();
  t.chain.stations = Array.from({ length: 4 }, () => ({
    hardware_model: 'personal-weather-station', is_active: true, owner_address: heavy.replace(/^0x/, 'wrf'),
  }));
  await withServer(t.service, async (base) => {
    const r = await postWeb(base, webBody(webRow(heavy)));
    assert.equal(r.status, 409);
    assert.equal(r.body.error.code, 'REGISTRAR_OWNER_LIMIT');
  });
});

// Rows as core4's GET /transactions/station/registrations answers them. A node
// with the registrar ceiling fields (r4.8+) lists hardware_model,
// owner_suspended and ceiling_slot; an older node lists none of them.
const listedRow = (stationId, slot, extra = {}) => ({
  station_id: stationId, owner_address: owner(), provenance_class: 'real', is_active: true,
  latitude: 37.7, longitude: -122.4, elevation_meters: null,
  hardware_model: stationId.startsWith('pws-') ? 'personal-weather-station' : 'phone-barometer',
  owner_suspended: false, ceiling_slot: slot, ...extra,
});
const hex = (n, i) => i.toString(16).padStart(n, '0');

test('the phone ceiling counts the node ceiling_slot, not suspended or other-model stations', async () => {
  const s = setup();
  s.chain.stations = [
    ...Array.from({ length: 127 }, (_, i) => listedRow(`mob-${hex(32, i)}`, 'phone')),
    // Registry-active but owner-suspended, inactive, and a mob- id on another
    // model: none holds a slot, none may block a registration.
    ...Array.from({ length: 5 }, (_, i) => listedRow(`mob-${hex(32, 900 + i)}`, null, { owner_suspended: true })),
    listedRow(`mob-${hex(32, 950)}`, null, { is_active: false }),
    listedRow(`mob-${hex(32, 951)}`, null, { hardware_model: 'davis-vantage' }),
    listedRow(`pws-${hex(16, 1)}`, 'web'),
  ];
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row())).status, 202);
    s.chain.stations.push(listedRow(`mob-${hex(32, 500)}`, 'phone'));
    s.clock.now += 31 * 1000; // past the one-tick read cache
    const r = await post(base, row(owner(), { latitude: 1 }));
    assert.equal(r.status, 409);
    assert.equal(r.body.error.code, 'REGISTRAR_CEILING');
    assert.equal(r.body.error.phoneStations, 128);
  });
});

test('the website ceiling and per-owner limit count the node ceiling_slot', async () => {
  const s = webSetup({ STATION_REGISTRAR_WEB_SOFT_CEILING: '2' });
  s.chain.stations = [
    listedRow(`pws-${hex(16, 1)}`, 'web'),
    listedRow(`pws-${hex(16, 9)}`, null, { owner_suspended: true }),
    ...Array.from({ length: 5 }, (_, i) => listedRow(`mob-${hex(32, i)}`, 'phone')),
  ];
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow(owner())))).status, 202);
    s.chain.stations.push(listedRow(`pws-${hex(16, 2)}`, 'web'));
    s.clock.now += 31 * 1000; // past the one-tick read cache
    const full = await postWeb(base, webBody(webRow(owner())), { ip: '198.51.100.9' });
    assert.equal(full.status, 409);
    assert.equal(full.body.error.code, 'REGISTRAR_CEILING');
  });
  const t = webSetup();
  const heavy = owner();
  const mine = (i, slot, extra) => listedRow(`pws-${hex(16, i)}`, slot, { owner_address: heavy.replace(/^0x/, 'wrf'), ...extra });
  // Three of this owner's four are suspended: below the per-owner limit.
  t.chain.stations = [mine(0, 'web'), ...[1, 2, 3].map((i) => mine(i, null, { owner_suspended: true }))];
  await withServer(t.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow(heavy)))).status, 202);
  });
  const u = webSetup();
  u.chain.stations = Array.from({ length: 4 }, (_, i) => listedRow(`pws-${hex(16, i)}`, 'web', { owner_address: heavy.replace(/^0x/, 'wrf') }));
  await withServer(u.service, async (base) => {
    const r = await postWeb(base, webBody(webRow(heavy)));
    assert.equal(r.status, 409);
    assert.equal(r.body.error.code, 'REGISTRAR_OWNER_LIMIT');
  });
});

test('a station-list row counts only by its ceiling_slot', () => {
  const { listedStationClass } = require('./policy');
  assert.equal(listedStationClass({ ceiling_slot: 'phone' }), 'phone');
  assert.equal(listedStationClass({ ceiling_slot: 'web' }), 'web');
  assert.equal(listedStationClass({ ceiling_slot: null, hardware_model: 'phone-barometer', is_active: true }), null);
  // An older node (no ceiling fields): never guessed from the id or model.
  assert.equal(listedStationClass({ station_id: `mob-${hex(32, 1)}`, is_active: true }), null);
  assert.equal(listedStationClass({ station_id: `pws-${hex(16, 1)}`, hardware_model: 'personal-weather-station', is_active: true }), null);
  assert.equal(listedStationClass({ ceiling_slot: 'other' }), null);
  assert.equal(listedStationClass(null), null);
});

test('website limits are counted apart from phones, and phones are unchanged', async () => {
  const s = webSetup({ STATION_REGISTRAR_WEB_DAILY_TOTAL: '1', STATION_REGISTRAR_DAILY_TOTAL: '1' });
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow()))).status, 202);
    // The website request did not use the phone day.
    assert.equal((await post(base, row(), '198.51.100.20')).status, 202);
    assert.equal((await post(base, row(), '198.51.100.21')).body.error.code, 'DAILY_TOTAL');
    assert.equal((await postWeb(base, webBody(webRow()), { ip: '198.51.100.22' })).body.error.code, 'DAILY_TOTAL');
  });
});

test('held website records wait while the website switch or feature is off; phones still go', async () => {
  const s = webSetup();
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow()))).status, 202);
  });
  s.clock.now = (T0 + 10) * 1000;
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row(), '198.51.100.30')).status, 202);
  });
  // The feature disappears (e.g. a node on an older binary answers): the
  // website record waits, the later phone record is released.
  s.chain.features.splice(s.chain.features.indexOf('station_registrar_web_v1'), 1);
  s.clock.now = (T0 + 86400 + 10) * 1000;
  assert.equal((await s.service.tick()).action, 'submitted');
  const sign = s.cli.calls.at(-1);
  assert.ok(!sign.includes('--web'));
  assert.equal(s.store.snapshot().find((r) => r.kind === 'web').status, 'held');
});

test('a website record blocked at release by its owner limit does not stall the phones behind it', async () => {
  const s = webSetup();
  const heavy = owner();
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow(heavy)))).status, 202);
  });
  s.clock.now = (T0 + 10) * 1000;
  const phoneRow = row();
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, phoneRow, '198.51.100.40')).status, 202);
  });
  // During the hold the owner reaches the chain's per-owner limit (e.g. the manual batch).
  s.chain.stations = Array.from({ length: 4 }, () => ({
    hardware_model: 'personal-weather-station', is_active: true, owner_address: heavy,
  }));
  s.clock.now = (T0 + 86400 + 10) * 1000;
  const step = await s.service.tick();
  assert.equal(step.action, 'submitted');
  assert.equal(step.stationId, phoneRow.station_id);
  const web = s.store.snapshot().find((r) => r.kind === 'web');
  assert.equal(web.status, 'held', 'the blocked website record waits, unchanged');
  // Nothing else is eligible: the next steps wait (in flight, then ceiling), never sign it.
  s.chain.registered.add(phoneRow.station_id);
  assert.equal((await s.service.tick()).action, 'confirmed');
  s.chain.height += 1;
  assert.deepEqual(await s.service.tick(), { action: 'wait', reason: 'ceiling' });
  assert.equal(s.cli.calls.filter((c) => c.includes('--key-file')).length, 1);
});

test('a chain read failure at release is a wait, not a skip', async () => {
  const s = webSetup();
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow()))).status, 202);
  });
  s.clock.now = (T0 + 86400) * 1000;
  const realGet = s.service; // unchanged service; break only the station list
  s.chain.stations = null; // the list answers without an array
  assert.deepEqual(await realGet.tick(), { action: 'wait', reason: 'chain' });
  assert.equal(s.cli.calls.filter((c) => c.includes('--key-file')).length, 0);
});

// Copies the one website record posted over HTTP into `count` held records,
// each from its own owner and each older than anything posted later.
async function seedWebBacklog(s, count, { ownerFor = () => owner() } = {}) {
  await withServer(s.service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow()))).status, 202);
  });
  const owners = [];
  await s.store.transact(T0, (records) => {
    const template = records.find((r) => r.kind === 'web');
    records.splice(records.indexOf(template), 1);
    for (let i = 0; i < count; i += 1) {
      const who = ownerFor(i);
      owners.push(who);
      const stationId = `pws-${crypto.randomBytes(8).toString('hex')}`;
      records.push({
        ...template,
        stationId,
        owner: who,
        deviceHash: crypto.randomBytes(32).toString('hex'),
        acceptedAt: T0 - 1000 + i,
        releaseAt: T0 - 1000 + i,
        row: { ...template.row, station_id: stationId, owner_address: who },
      });
    }
  });
  return owners;
}

test('more blocked website records than one scan holds do not hide an eligible phone record', async () => {
  const s = webSetup({ STATION_REGISTRAR_WEB_PER_OWNER: '1' });
  const owners = await seedWebBacklog(s, 40);
  // Every website owner reached their limit during the hold.
  s.chain.stations = owners.map((o) => ({ hardware_model: 'personal-weather-station', is_active: true, owner_address: o }));
  s.clock.now = (T0 + 10) * 1000;
  const phoneRow = row();
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, phoneRow, '198.51.100.50')).status, 202);
  });
  s.clock.now = (T0 + 86400 + 10) * 1000;
  const step = await s.service.tick();
  assert.deepEqual(step, { action: 'submitted', stationId: phoneRow.station_id });
  assert.equal(s.store.snapshot().filter((r) => r.kind === 'web' && r.status === 'held').length, 40);
});

test('an eligible website record behind more blocked ones than one scan holds is reached', async () => {
  const s = webSetup({ STATION_REGISTRAR_WEB_PER_OWNER: '1' });
  const owners = await seedWebBacklog(s, 40);
  // The first 39 owners are at their limit; the 40th (the youngest record) is not.
  s.chain.stations = owners.slice(0, 39).map((o) => ({ hardware_model: 'personal-weather-station', is_active: true, owner_address: o }));
  s.clock.now = (T0 + 86400) * 1000;
  const youngest = s.store.snapshot().filter((r) => r.kind === 'web').sort((a, b) => b.acceptedAt - a.acceptedAt)[0];
  const actions = [];
  for (let i = 0; i < 3; i += 1) {
    const step = await s.service.tick();
    actions.push(step.action);
    if (step.action === 'submitted') {
      assert.equal(step.stationId, youngest.stationId);
      break;
    }
  }
  assert.ok(actions.includes('submitted'), `ticks were ${actions.join(',')}`);
  assert.equal(s.cli.calls.filter((c) => c.includes('--key-file')).length, 1);
});

test('concurrent release steps sign at most one record', async () => {
  const s = webSetup();
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row(), '198.51.100.60')).status, 202);
    assert.equal((await post(base, row(), '198.51.100.61')).status, 202);
    assert.equal((await postWeb(base, webBody(webRow()))).status, 202);
  });
  s.clock.now = (T0 + 86400 + 10) * 1000;
  const steps = await Promise.all([s.service.tick(), s.service.tick(), s.service.tick()]);
  assert.equal(steps.filter((x) => x.action === 'submitted').length, 1);
  assert.equal(s.cli.calls.filter((c) => c.includes('--key-file')).length, 1);
  assert.equal(s.store.snapshot().filter((r) => r.status === 'submitted').length, 1);
});

// --- cost of a request before it is accepted -------------------------------

test('a row with a bad owner proof costs no node read and no CLI process', async () => {
  const s = setup();
  const me = owner();
  const other = owner();
  await withServer(s.service, async (base) => {
    for (const [bad, reason] of [
      [{ owner_signature: '0'.repeat(128) }, 'owner_signature does not verify'],
      [{ owner_signature: row(me).owner_signature.replace(/^./, (c) => (c === '0' ? '1' : '0')) }, 'owner_signature does not verify'],
      // A valid proof for another chain.
      [{ owner_signature: crypto.sign(null, policy.stationOwnershipMessage('777', 'testnet', policy.mobileStationId(me, 0), me),
        OWNER_KEYS.get(me).privateKey).toString('hex') }, 'owner_signature does not verify'],
      // Someone else's key for this address.
      [{ owner_pubkey: OWNER_KEYS.get(other).pubkey }, 'owner proof must be bound to owner_address'],
    ]) {
      const r = await post(base, row(me, bad));
      assert.equal(r.status, 422, JSON.stringify(bad));
      assert.equal(r.body.error.code, 'REGISTRATION_REFUSED');
      assert.equal(r.body.error.message, reason);
    }
  });
  assert.deepEqual(s.chain.gets, []);
  assert.equal(s.cli.calls.length, 0);
  assert.equal(s.store.snapshot().length, 0);
});

test('the core4 golden owner proof verifies locally, and only on its own chain', () => {
  // core4 station_ownership_message_with_domain + PrivateKey::sign, seed [7u8; 32]
  // (the same vector the phone app pins in station_signing_test.dart).
  const golden = {
    station_id: 'mob-0123456789abcdef0123456789abcdef',
    owner_address: '0x791026e25cc1ba461167ffb5c6dc095c284bd92c',
    owner_pubkey: 'ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c',
    owner_signature: '4983b317ac64e109c15426fa4378452bd0053838a27e12608a4c1242280fd9c0'
      + 'b5fe97437f65bce97b8e24876ea81da33e8b9eae5f8ab173bbd8ebd597e4210a',
  };
  assert.equal(policy.stationOwnershipMessage('777', 'testnet', golden.station_id, golden.owner_address).toString('hex'),
    '777266636f696e5f73746174696f6e5f6f776e6572736869705f76310300000037373707000000746573746e6574'
    + '240000006d6f622d30313233343536373839616263646566303132333435363738396162636465662a000000'
    + '307837393130323665323563633162613436313136376666623563366463303935633238346264393263');
  assert.equal(policy.addressOfPubkey(golden.owner_pubkey), golden.owner_address);
  assert.equal(policy.ownerProofRefusal(golden, '777', 'testnet'), null);
  assert.equal(policy.ownerProofRefusal(golden, '888', 'testnet'), 'owner_signature does not verify');
  assert.equal(policy.ownerProofRefusal({ ...golden, station_id: 'mob-0123456789abcdef0123456789abcdee' }, '777', 'testnet'),
    'owner_signature does not verify');
});

test('a request the daily limits refuse costs no node read and no CLI process', async () => {
  const s = setup({ STATION_REGISTRAR_DAILY_TOTAL: '2' });
  await withServer(s.service, async (base) => {
    const first = row();
    assert.equal((await post(base, first, '198.51.100.1')).status, 202);
    assert.equal((await post(base, row(owner(), { latitude: 1 }), '198.51.100.2')).status, 202);
    const reads = s.chain.gets.length;
    const cliCalls = s.cli.calls.length;
    const total = await post(base, row(owner(), { latitude: 2 }), '198.51.100.3');
    assert.equal(total.body.error.code, 'DAILY_TOTAL');
    assert.ok(Number(total.headers.get('retry-after')) > 0);
    assert.equal((await post(base, first, '198.51.100.4')).body.error.code, 'ALREADY_REQUESTED');
    assert.equal(s.chain.gets.length, reads);
    assert.equal(s.cli.calls.length, cliCalls);
  });
});

test('requests within one tick share one chain-head read and one station-list read', async () => {
  const s = setup();
  await withServer(s.service, async (base) => {
    for (let i = 0; i < 3; i += 1) {
      assert.equal((await post(base, row(owner(), { latitude: i }), `198.51.100.${i}`)).status, 202);
    }
  });
  const count = (prefix) => s.chain.gets.filter((r) => r.startsWith(prefix)).length;
  assert.equal(count('/network/info'), 1);
  assert.equal(count('/transactions/oracle/pending'), 1);
  assert.equal(count('/transactions/station/registrations?'), 1);
  // After the cache ages out the next request reads again.
  s.clock.now += 31 * 1000;
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, row(owner(), { latitude: 9 }), '198.51.100.9')).status, 202);
  });
  assert.equal(count('/network/info'), 2);
  // The release loop never uses the cached head.
  s.clock.now = (T0 + 90000) * 1000;
  await s.service.tick();
  const before = count('/network/info');
  await s.service.tick();
  assert.equal(count('/network/info'), before + 1);
});

test('a station already on chain is read once, not on every request', async () => {
  const s = setup();
  const onChain = row();
  s.chain.registered.add(onChain.station_id);
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, onChain)).body.error.code, 'STATION_ALREADY_REGISTERED');
    const reads = s.chain.gets.length;
    for (let i = 0; i < 5; i += 1) {
      assert.equal((await post(base, onChain)).body.error.code, 'STATION_ALREADY_REGISTERED');
    }
    assert.equal(s.chain.gets.length, reads);
  });
});

test('a release step reads the station list once however many candidates are blocked', async () => {
  const s = webSetup();
  // Every website candidate's owner is already at the chain's per-owner limit.
  const owners = Array.from({ length: 6 }, () => owner());
  s.chain.stations = owners.flatMap((o) => Array.from({ length: 4 }, (_, i) => listedRow(`pws-${crypto.randomBytes(8).toString('hex')}`, 'web', {
    owner_address: o, station_id: `pws-${hex(16, i)}`,
  })));
  for (const [i, o] of owners.entries()) {
    await s.store.transact(T0, (records) => {
      const r = webRow(o);
      records.push({
        kind: 'web', stationId: r.station_id, ipHash: `ip${i}`, cell: `c${i}`, owner: o, deviceHash: `${i}`.repeat(64).slice(0, 64),
        acceptedAt: T0, releaseAt: T0 + 86400, status: 'held', row: r, updatedAt: T0,
      });
    });
  }
  const held = s.store.snapshot().filter((r) => r.status === 'held');
  assert.equal(held.length, 6);
  s.clock.now = (T0 + 90000) * 1000;
  assert.equal((await s.service.tick()).reason, 'ceiling');
  assert.equal(s.chain.gets.filter((r) => r.startsWith('/transactions/station/registrations?')).length, 1);
  // Every one of the six candidates was looked at (its registry entry read), each once.
  for (const r of held) {
    assert.equal(s.chain.gets.filter((g) => g === `/transactions/station/registrations/${r.stationId}`).length, 1, r.stationId);
  }
  assert.equal(s.chain.posts.length, 0);
});

test('IPv6 requests count per /48', async () => {
  const s = setup();
  await withServer(s.service, async (base) => {
    for (let i = 0; i < 3; i += 1) {
      assert.equal((await post(base, row(owner(), { latitude: 30 + i }), `2001:db8:1:${i + 1}::1`)).status, 202);
    }
    const r = await post(base, row(owner(), { latitude: 40 }), '2001:db8:1:ffff::1');
    assert.equal(r.body.error.code, 'DAILY_PER_IP');
    assert.equal((await post(base, row(owner(), { latitude: 41 }), '2001:db8:2::1')).status, 202);
  });
});

test('reaching DAILY_TOTAL sends a critical alert each tick it lasts, with counts only', async () => {
  const sent = [];
  const s = setup({ STATION_REGISTRAR_DAILY_TOTAL: '2' });
  const service = createService({
    config: s.config, store: s.store, runCli: s.cli.run, node: fakeNode().node, now: () => s.clock.now,
    alert: async (alerts) => { sent.push(alerts); },
  });
  await service.tick();
  assert.equal(sent.length, 0);
  await withServer(service, async (base) => {
    assert.equal((await post(base, row(), '198.51.100.1')).status, 202);
    await service.tick();
    assert.equal(sent.length, 0);
    assert.equal((await post(base, row(owner(), { latitude: 1 }), '198.51.100.2')).status, 202);
    assert.equal((await post(base, row(owner(), { latitude: 2 }), '198.51.100.3')).body.error.code, 'DAILY_TOTAL');
  });
  await service.tick();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].length, 1);
  const [a] = sent[0];
  assert.deepEqual(a.labels, {
    alertname: 'StationRegistrarDailyTotalReached', severity: 'critical', service: 'station-registrar', kind: 'phone',
  });
  assert.equal(a.endsAt, new Date((T0 + 90) * 1000).toISOString());
  assert.doesNotMatch(JSON.stringify(sent), /mob-|0x[0-9a-f]{40}|198\.51\.100|test-salt/);
  // A day later the window has moved on, and nothing is sent.
  s.clock.now = (T0 + 86401) * 1000;
  await service.tick();
  assert.equal(sent.length, 1);
});

test('the alert sender posts to the Alertmanager v2 API and is off without a URL', async () => {
  const got = [];
  const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => { got.push({ method: req.method, url: req.url, body: JSON.parse(body) }); res.writeHead(200); res.end(); });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    await createAlertSender(`http://127.0.0.1:${server.address().port}/`)([{ labels: { alertname: 'X' } }]);
    assert.deepEqual(got, [{ method: 'POST', url: '/api/v2/alerts', body: [{ labels: { alertname: 'X' } }] }]);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
  await createAlertSender('')([{ labels: { alertname: 'X' } }]);
  assert.equal(got.length, 1);
  assert.equal(loadConfig({}).alertmanagerUrl, '');
});

// Resolves to 'hung' if `promise` has not settled within `ms`.
function settledWithin(promise, ms) {
  let timer;
  return Promise.race([
    promise.then(() => 'resolved', () => 'rejected'),
    new Promise((resolve) => { timer = setTimeout(() => resolve('hung'), ms); }),
  ]).finally(() => clearTimeout(timer));
}

test('the alert sender settles when the response is cut off or stalls after its headers', async () => {
  const sockets = new Set();
  const server = http.createServer((req, res) => {
    req.resume();
    req.on('end', () => {
      res.writeHead(200, { 'content-type': 'application/json', 'content-length': '100' });
      res.write('{"partial":');
      if (req.url.startsWith('/cut/')) setTimeout(() => res.socket.destroy(), 20);
      // '/stall/': the body never finishes and the socket stays open.
    });
  });
  server.on('connection', (socket) => { sockets.add(socket); socket.on('close', () => sockets.delete(socket)); });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  try {
    const cut = createAlertSender(`http://127.0.0.1:${port}/cut`, { deadlineMs: 300 })([{ labels: { alertname: 'X' } }]);
    assert.equal(await settledWithin(cut, 2000), 'rejected');
    const stall = createAlertSender(`http://127.0.0.1:${port}/stall`, { deadlineMs: 300 })([{ labels: { alertname: 'X' } }]);
    assert.equal(await settledWithin(stall, 2000), 'rejected');
  } finally {
    for (const socket of sockets) socket.destroy();
    await new Promise((resolve) => server.close(resolve));
  }
});

test('an alert that never settles does not stop later ticks from releasing registrations', async () => {
  const s = setup({ STATION_REGISTRAR_DAILY_TOTAL: '1', STATION_REGISTRAR_HOLD_SECONDS: '3600' });
  let calls = 0;
  const service = createService({
    config: s.config, store: s.store, runCli: s.cli.run, node: fakeNode().node, now: () => s.clock.now,
    alert: () => { calls += 1; return new Promise(() => {}); },
    alertDeadlineMs: 50,
  });
  const r1 = row();
  await withServer(service, async (base) => {
    assert.equal((await post(base, r1, '198.51.100.1')).status, 202);
  });
  // DAILY_TOTAL is reached, so every tick in the next 24 h sends an alert.
  s.clock.now = (T0 + 3700) * 1000;
  const first = service.tick();
  assert.equal(await settledWithin(first, 2000), 'resolved');
  assert.equal((await first).stationId, r1.station_id);
  assert.equal(calls, 1);
  // The loop is not stuck: the next tick runs (and alerts) again.
  const second = service.tick();
  assert.equal(await settledWithin(second, 2000), 'resolved');
  assert.equal((await second).reason, 'in-flight');
  assert.equal(calls, 2);
});

test('the read-only limit check drops records past retention, as the deciding transaction does', async () => {
  const s = setup();
  const r1 = row();
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, r1, '198.51.100.1')).status, 202);
  });
  // Refused, and then nothing touches the store until retention has passed.
  await s.store.transact(T0, (records) => { records[0].status = 'refused'; delete records[0].row; });
  s.clock.now = (T0 + s.config.retentionSeconds + 10) * 1000;
  await withServer(s.service, async (base) => {
    const retry = await post(base, r1, '198.51.100.1');
    assert.equal(retry.status, 202);
    assert.equal(retry.body.data.status, 'held');
  });
  assert.deepEqual(s.store.snapshot().map((r) => [r.stationId, r.status]), [[r1.station_id, 'held']]);
});

test('IPv6 with an embedded dotted IPv4 tail counts in its /48, in every spelling', () => {
  assert.equal(ipLimitKey('2001:db8:1::192.0.2.1'), '2001:0db8:0001::/48');
  assert.equal(ipLimitKey('2001:db8:1::192.0.2.2'), '2001:0db8:0001::/48');
  assert.equal(ipLimitKey('2001:db8:1:ffff::c000:201'), '2001:0db8:0001::/48');
  assert.equal(ipLimitKey('2001:0DB8:0001:0:0:0:192.0.2.1'), '2001:0db8:0001::/48');
  assert.equal(ipLimitKey('2001:db8:2::192.0.2.1'), '2001:0db8:0002::/48');
  // An IPv4-mapped address counts as its IPv4 address, dotted or hex.
  assert.equal(ipLimitKey('::ffff:192.0.2.1'), '192.0.2.1');
  assert.equal(ipLimitKey('::ffff:c000:201'), '192.0.2.1');
});

test('IPv6 requests with dotted IPv4 tails share the /48 limit', async () => {
  const s = setup();
  await withServer(s.service, async (base) => {
    for (let i = 0; i < 3; i += 1) {
      assert.equal((await post(base, row(owner(), { latitude: 50 + i }), `2001:db8:1::192.0.2.${i + 1}`)).status, 202);
    }
    const r = await post(base, row(owner(), { latitude: 60 }), '2001:db8:1:ffff::1');
    assert.equal(r.body.error.code, 'DAILY_PER_IP');
  });
});

// Waits until `cond()` is true (checked every few ms); fails instead of hanging.
async function until(cond, label, ms = 5000) {
  const end = Date.now() + ms;
  while (!cond()) {
    if (Date.now() > end) throw new Error(`timed out waiting for ${label}`);
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
}

test('a request-side station-list read finishing late does not change what a release tick checks', async () => {
  const s = webSetup({ STATION_REGISTRAR_SOFT_CEILING: '2' });
  const { chain, node } = fakeNode();
  chain.features.push('station_registrar_web_v1');
  let held = null;
  let onStation = null;
  const gated = {
    async get(route) {
      if (held && route.startsWith('/transactions/station/registrations?')) {
        const gate = held;
        held = null;
        gate.acquired = true;
        const snapshot = chain.stations.slice();
        await gate.promise;
        const saved = chain.stations;
        chain.stations = snapshot;
        try { return await node.get(route); } finally { chain.stations = saved; gate.done = true; }
      }
      if (onStation) await onStation(route);
      return node.get(route);
    },
    post: (route, body) => node.post(route, body),
  };
  const service = createService({ config: s.config, store: s.store, runCli: s.cli.run, node: gated, now: () => s.clock.now });
  const heavy = owner();
  chain.stations = [listedRow(`mob-${hex(32, 1)}`, 'phone')];
  const web = webRow(heavy);
  const phone = row();
  await withServer(service, async (base) => {
    assert.equal((await postWeb(base, webBody(web))).status, 202);
    s.clock.now += 1000;
    assert.equal((await post(base, phone, '198.51.100.30')).status, 202);
  });
  // Past the hold: both are due, the website one first. Caches are cold.
  s.clock.now = (T0 + 90000) * 1000;
  const listReads = () => chain.gets.filter((r) => r.startsWith('/transactions/station/registrations?')).length;
  const readsBefore = listReads();
  let release;
  const gate = { promise: new Promise((resolve) => { release = resolve; }), acquired: false, done: false };
  held = gate;
  // Whatever fails, the held read is let go so the server can close.
  try {
  // A request-side read starts now and sees the list as it is now (1 phone, no website).
  const late = withServer(service, (base) => post(base, row(owner(), { latitude: 5 }), '198.51.100.31'));
  await until(() => gate.acquired, 'the request to hold the station-list read');
  // Then the chain fills: the phone ceiling is reached and this owner is at the per-owner limit.
  chain.stations = [
    listedRow(`mob-${hex(32, 1)}`, 'phone'), listedRow(`mob-${hex(32, 2)}`, 'phone'),
    ...Array.from({ length: 4 }, (_, i) => listedRow(`pws-${hex(16, i)}`, 'web', { owner_address: heavy.replace(/^0x/, 'wrf') })),
  ];
  // The late request-side read finishes while the tick reads the phone station.
  onStation = async (route) => {
    if (route === `/transactions/station/registrations/${phone.station_id}`) {
      onStation = null;
      release();
      await until(() => gate.done, 'the held read to finish');
      await new Promise((resolve) => setImmediate(resolve));
    }
  };
  const result = await service.tick();
  // The website record is at its owner's limit and the phone ceiling is reached: nothing is signed.
  assert.deepEqual(result, { action: 'wait', reason: 'ceiling' });
  assert.equal(s.cli.calls.filter((a) => !a.includes('--check')).length, 0);
  // The tick read the list itself; it did not join the request's read.
  assert.equal(listReads() - readsBefore, 2);
  await late;
  // Both reads started in the same millisecond. The request-side read started
  // first and finished last; it must not replace the tick's newer list in the
  // cache: the next request is checked against the full registry.
  await withServer(service, async (base) => {
    const after = await post(base, row(owner(), { latitude: 6 }), '198.51.100.32');
    assert.equal(after.status, 409);
    assert.equal(after.body.error.code, 'REGISTRAR_CEILING');
    assert.equal(after.body.error.phoneStations, 2);
  });
  assert.equal(listReads() - readsBefore, 2);
  } finally {
    release();
  }
});

test('a shared request-side read older than the cache window is not joined', async () => {
  const s = setup();
  const { node } = fakeNode();
  let gate = null;
  let listStarts = 0;
  const routes = [];
  const gated = {
    async get(route) {
      routes.push(route);
      if (route.startsWith('/transactions/station/registrations?')) listStarts += 1;
      if (gate && route.startsWith('/transactions/station/registrations?')) {
        const g = gate;
        gate = null;
        await g;
      }
      return node.get(route);
    },
    post: (route, body) => node.post(route, body),
  };
  const service = createService({ config: s.config, store: s.store, runCli: s.cli.run, node: gated, now: () => s.clock.now });
  const listReads = () => listStarts;
  let release;
  gate = new Promise((resolve) => { release = resolve; });
  // Whatever happens, the held read is let go so the server can close.
  try {
  await withServer(service, async (base) => {
    // On any failure the held read is let go here, before the server closes.
    try {
    // A first request's station-list read hangs.
    const slow = post(base, row(owner(), { latitude: 1 }), '198.51.100.50');
    await until(() => listReads() === 1, 'the first request to start its station-list read');
    // Still inside the window: a second request joins it (no new read).
    const second = row(owner(), { latitude: 2 });
    const joined = post(base, second, '198.51.100.51');
    // Its last node read before the list is its own owner ledger; once that is
    // answered, it reaches the shared list read within a few turns.
    await until(() => routes.includes(`/transactions/station/registrations/${second.station_id}/owner-ledger`), 'the second request to reach the list');
    for (let k = 0; k < 20; k += 1) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(listReads(), 1);
    // Past the window: a third request reads for itself and is answered.
    s.clock.now += 31 * 1000;
    let timer;
    const third = await Promise.race([
      post(base, row(owner(), { latitude: 3 }), '198.51.100.52'),
      new Promise((_resolve, reject) => { timer = setTimeout(() => reject(new Error('the third request joined the held read')), 3000); }),
    ]).finally(() => clearTimeout(timer));
    assert.equal(third.status, 202);
    assert.equal(listReads(), 2);
    release();
    assert.equal((await slow).status, 202);
    assert.equal((await joined).status, 202);
    } finally {
      release();
    }
  });
  } finally {
    release();
  }
});

test('a burst of requests on a cold cache makes one head read and one station-list read', async () => {
  const s = setup();
  const { chain, node } = fakeNode();
  const slow = {
    async get(route) {
      await new Promise((resolve) => setTimeout(resolve, 20));
      return node.get(route);
    },
    post: (route, body) => node.post(route, body),
  };
  const service = createService({ config: s.config, store: s.store, runCli: s.cli.run, node: slow, now: () => s.clock.now });
  await withServer(service, async (base) => {
    const answers = await Promise.all(Array.from({ length: 5 }, (_, i) =>
      post(base, row(owner(), { latitude: 20 + i }), `198.51.100.${40 + i}`)));
    assert.deepEqual(answers.map((a) => a.status), [202, 202, 202, 202, 202]);
  });
  const count = (prefix) => chain.gets.filter((r) => r.startsWith(prefix)).length;
  assert.equal(count('/network/info'), 1);
  assert.equal(count('/transactions/oracle/pending'), 1);
  assert.equal(count('/transactions/station/registrations?'), 1);
  // A release tick still reads for itself.
  s.clock.now = (T0 + 90000) * 1000;
  await service.tick();
  assert.equal(count('/network/info'), 2);
  assert.equal(count('/transactions/station/registrations?'), 2);
});

test('confirmation reads the chain each time: a half-seen registration is confirmed once it is listed', async () => {
  const s = setup();
  const r1 = row();
  await withServer(s.service, async (base) => {
    assert.equal((await post(base, r1)).status, 202);
  });
  s.clock.now = (T0 + 90000) * 1000;
  assert.equal((await s.service.tick()).action, 'submitted');
  s.chain.height += 1;
  // The owner ledger has moved but the registry does not list it yet (the
  // registration landed between the two reads).
  s.chain.nonces.set(r1.station_id, 1);
  assert.equal((await s.service.tick()).reason, 'in-flight');
  // Now it is listed: the next tick confirms it.
  s.chain.registered.add(r1.station_id);
  assert.equal((await s.service.tick()).action, 'confirmed');
  assert.equal(s.store.snapshot()[0].status, 'registered');
});

test('two requests that both pass the early limit check with one daily slot left: exactly one is accepted', async () => {
  const s = setup({ STATION_REGISTRAR_DAILY_TOTAL: '2' });
  const { node } = fakeNode();
  // Both requests' own registry reads are held until both have passed the
  // early (read-only) limit check and reached the node; then both go on.
  const waiting = new Map();
  let open = null;
  const gated = {
    async get(route) {
      const one = /^\/transactions\/station\/registrations\/(mob-[0-9a-f]{32})$/.exec(route);
      if (one && open) {
        await new Promise((resolve) => { waiting.set(one[1], resolve); if (waiting.size === 2) open(); });
      }
      return node.get(route);
    },
    post: (route, body) => node.post(route, body),
  };
  const service = createService({ config: s.config, store: s.store, runCli: s.cli.run, node: gated, now: () => s.clock.now });
  await withServer(service, async (base) => {
    // One of the two daily slots is used.
    assert.equal((await post(base, row(owner(), { latitude: 1 }), '198.51.100.60')).status, 202);
    const bothWaiting = new Promise((resolve) => { open = resolve; });
    const a = row(owner(), { latitude: 2 });
    const b = row(owner(), { latitude: 3 });
    const first = post(base, a, '198.51.100.61');
    const second = post(base, b, '198.51.100.62');
    let timer;
    await Promise.race([
      bothWaiting,
      new Promise((_resolve, reject) => { timer = setTimeout(() => reject(new Error('both requests did not pass the early check')), 5000); }),
    ]).finally(() => clearTimeout(timer));
    open = null;
    for (const release of waiting.values()) release();
    const answers = await Promise.all([first, second]);
    assert.deepEqual(answers.map((r) => r.status).sort(), [202, 429]);
    assert.equal(answers.find((r) => r.status === 429).body.error.code, 'DAILY_TOTAL');
  });
  // Exactly one more record was written: two in all, both held.
  assert.equal(s.store.snapshot().length, 2);
  const persisted = JSON.parse(fs.readFileSync(s.config.stateFile, 'utf8')).records;
  assert.equal(persisted.length, 2);
  assert.ok(persisted.every((r) => r.status === 'held'));
});

test('website release eligibility is read from the tick\'s own fresh head, not a later read', async () => {
  const s = webSetup();
  const { chain, node } = fakeNode();
  // The chain has phone registration but not website registration yet.
  let pendingReads = 0;
  let onHeadRead = null;
  const watched = {
    async get(route) {
      const answer = await node.get(route);
      if (route.startsWith('/transactions/oracle/pending')) {
        pendingReads += 1;
        if (onHeadRead) { const f = onHeadRead; onHeadRead = null; f(); }
      }
      return answer;
    },
    post: (route, body) => node.post(route, body),
  };
  const service = createService({ config: s.config, store: s.store, runCli: s.cli.run, node: watched, now: () => s.clock.now });
  chain.features.push('station_registrar_web_v1');
  await withServer(service, async (base) => {
    assert.equal((await postWeb(base, webBody(webRow()))).status, 202);
  });
  // At release time the tick's own head read shows website registration off;
  // right after that read the chain turns it on and the read cache ages out.
  s.clock.now = (T0 + 90000) * 1000;
  chain.features = chain.features.filter((f) => f !== 'station_registrar_web_v1');
  onHeadRead = () => {
    // A new list: the answer already given keeps what it said.
    chain.features = [...chain.features, 'station_registrar_web_v1'];
    s.clock.now += 31 * 1000;
  };
  const before = pendingReads;
  const result = await service.tick();
  // The tick saw website registration off: the website record stays held.
  assert.notEqual(result.action, 'submitted');
  assert.equal(s.cli.calls.filter((a) => !a.includes('--check')).length, 0);
  assert.equal(s.store.snapshot()[0].status, 'held');
  // One head read in the tick: eligibility did not read the head again.
  assert.equal(pendingReads - before, 1);
});

async function getHealth(base) {
  const res = await fetch(`${base}/health`);
  return { status: res.status, body: await res.json() };
}

test('GET /health tracks last release tick and answers 503 when ticks go stale', async () => {
  const s = setup({ STATION_REGISTRAR_TICK_SECONDS: '30' });
  await withServer(s.service, async (base) => {
    // Within startup grace (default maxTickAgeSeconds = max(30 * 3, 90) = 90) the
    // missing tick is no fault, but the keys are not checked yet: 503.
    let h = await getHealth(base);
    assert.equal(h.status, 503);
    assert.equal(h.body.governanceKeys, 'unchecked');
    assert.equal(h.body.stale, false);
    assert.equal(h.body.maxTickAgeSeconds, 90);
    assert.equal(h.body.lastTickAt, null);
    assert.equal(h.body.lastOkTickAt, null);

    // After a healthy tick: 200 with fresh timestamps and action.
    s.clock.now = (T0 + 30) * 1000;
    await s.service.tick();
    h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.ok, true);
    assert.equal(h.body.stale, false);
    assert.equal(h.body.lastTickOk, true);
    assert.equal(h.body.lastTickAction, 'idle');
    assert.equal(h.body.lastTickAgeSeconds, 0);
    assert.equal(h.body.lastTickAt, new Date((T0 + 30) * 1000).toISOString());
    assert.equal(h.body.lastOkTickAt, h.body.lastTickAt);

    // At the boundary (90 s since last healthy tick): still 200.
    s.clock.now = (T0 + 120) * 1000;
    h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.stale, false);
    assert.equal(h.body.lastTickAgeSeconds, 90);

    // Past 90 s with no tick: 503 so blackbox http_2xx probe alerts.
    s.clock.now = (T0 + 121) * 1000;
    h = await getHealth(base);
    assert.equal(h.status, 503);
    assert.equal(h.body.ok, false);
    assert.equal(h.body.stale, true);
    assert.equal(h.body.lastTickAgeSeconds, 91);

    // Next healthy tick brings /health back to 200.
    await s.service.tick();
    h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.ok, true);
    assert.equal(h.body.stale, false);
    assert.equal(h.body.lastTickAgeSeconds, 0);
  });
});

test('GET /health answers 503 when the node is unreachable past the staleness window', async () => {
  const s = setup({ STATION_REGISTRAR_TICK_SECONDS: '30' });
  await s.service.tick();
  await withServer(s.service, async (base) => {
    s.chain.down = true;
    // Failing ticks record lastTickOk: false without advancing lastOkTickAt.
    s.clock.now = (T0 + 60) * 1000;
    assert.deepEqual(await s.service.tick(), { action: 'wait', reason: 'chain' });
    let h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.lastTickOk, false);
    assert.equal(h.body.lastTickReason, 'chain');

    s.clock.now = (T0 + 91) * 1000;
    assert.deepEqual(await s.service.tick(), { action: 'wait', reason: 'chain' });
    h = await getHealth(base);
    assert.equal(h.status, 503);
    assert.equal(h.body.ok, false);
    assert.equal(h.body.stale, true);
    assert.equal(h.body.lastTickOk, false);
    assert.equal(h.body.lastTickReason, 'chain');

    // Chain recovers -> next tick succeeds -> 200.
    s.chain.down = false;
    await s.service.tick();
    h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.ok, true);
    assert.equal(h.body.stale, false);
    assert.equal(h.body.lastTickOk, true);
  });
});

test('GET /health still answers 200 when paused by stop file or disabled, and honors custom max tick age', async () => {
  const s = setup({ STATION_REGISTRAR_HEALTH_MAX_TICK_AGE_SECONDS: '45' });
  await withServer(s.service, async (base) => {
    // Past custom 45 s grace without a tick -> 503.
    s.clock.now = (T0 + 46) * 1000;
    let h = await getHealth(base);
    assert.equal(h.status, 503);
    assert.equal(h.body.maxTickAgeSeconds, 45);
    assert.equal(h.body.stale, true);

    // Stop file is a chosen pause, not an outage -> 200.
    fs.writeFileSync(s.config.stopFile, '');
    h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.ok, true);
    assert.equal(h.body.stopped, true);
    assert.equal(h.body.stale, false);
  });

  const disabled = setup({ STATION_REGISTRAR_ENABLED: 'false' });
  await withServer(disabled.service, async (base) => {
    disabled.clock.now = (T0 + 3600) * 1000;
    const h = await getHealth(base);
    assert.equal(h.status, 200);
    assert.equal(h.body.ok, true);
    assert.equal(h.body.enabled, false);
    assert.equal(h.body.stale, false);
  });
});

test('mainnet requires block-one + PKCS#11 HSM config, forwards PIN env safely, and matches core4 clap contract', async () => {
  // 1. Missing block-one or HSM config on mainnet fails both validateStartupConfig and configured().
  for (const [override, pattern] of [
    [{ STATION_REGISTRAR_MAINNET_BLOCK_ONE: '' }, /STATION_REGISTRAR_MAINNET_BLOCK_ONE/],
    [{ STATION_REGISTRAR_GOVERNANCE_KEYS: '' }, /STATION_REGISTRAR_GOVERNANCE_KEYS/],
    [{ STATION_REGISTRAR_PKCS11_MODULE: '' }, /STATION_REGISTRAR_PKCS11_MODULE/],
    [{ STATION_REGISTRAR_HSM_TOKEN_LABEL: '' }, /STATION_REGISTRAR_HSM_TOKEN_LABEL/],
    [{ STATION_REGISTRAR_HSM_KEY_LABEL: '' }, /STATION_REGISTRAR_HSM_KEY_LABEL/],
    [{ STATION_REGISTRAR_HSM_PIN_ENV: 'STATION_REGISTRAR_NODE_TOKEN' }, /STATION_REGISTRAR_HSM_PIN_ENV/],
    [{ STATION_REGISTRAR_HSM_PIN_ENV: 'bad-name' }, /STATION_REGISTRAR_HSM_PIN_ENV/],
    [{ STATION_REGISTRAR_WEB_ENABLED: 'true' }, /STATION_REGISTRAR_WEB_ENABLED/],
  ]) {
    const bad = setup({ ...MAINNET_HSM_ENV, ...override });
    assert.equal(bad.service.configured(), false);
    assert.throws(() => validateStartupConfig(bad.config), pattern);
  }

  // Real process startup check: spawning server.js on mainnet 111 without block-one / HSM exits non-zero.
  const proc = spawnSync(process.execPath, [path.join(__dirname, 'server.js')], {
    encoding: 'utf8',
    timeout: 5000,
    env: {
      PATH: process.env.PATH,
      HOME: process.env.HOME,
      WRFCOIN_CHAIN_ID: '111',
      WRFCOIN_NETWORK_ID: 'mainnet',
      STATION_REGISTRAR_ALLOW_MAINNET: 'true',
      STATION_REGISTRAR_GENESIS_HASH: 'ab'.repeat(32),
      STATION_REGISTRAR_ENABLED: 'false',
    },
  });
  assert.notEqual(proc.status, 0);
  assert.match(proc.stderr, /STATION_REGISTRAR_MAINNET_BLOCK_ONE/);

  // Real process startup check: spawning server.js on mainnet 111 with WEB_ENABLED=true exits non-zero.
  const webProc = spawnSync(process.execPath, [path.join(__dirname, 'server.js')], {
    encoding: 'utf8',
    timeout: 5000,
    env: {
      PATH: process.env.PATH,
      HOME: process.env.HOME,
      ...MAINNET_HSM_ENV,
      STATION_REGISTRAR_GENESIS_HASH: 'ab'.repeat(32),
      STATION_REGISTRAR_WEB_ENABLED: 'true',
      STATION_REGISTRAR_ENABLED: 'false',
    },
  });
  assert.notEqual(webProc.status, 0);
  assert.match(webProc.stderr, /STATION_REGISTRAR_WEB_ENABLED/);

  // 2. Testnet stays unchanged: validateStartupConfig passes without block-one/HSM, CLI omits them and uses --key-file.
  const t = setup();
  assert.doesNotThrow(() => validateStartupConfig(t.config));
  await withServer(t.service, async (base) => {
    const res = await post(base, row());
    assert.equal(res.status, 202, JSON.stringify(res.body));
  });
  t.clock.now += (policy.DAY_SECONDS + 1) * 1000;
  assert.equal((await t.service.tick()).action, 'submitted');
  assert.equal(t.cli.calls.length, 2);
  for (const args of t.cli.calls) validateRegistrarSignClapArgs(args);
  assert.equal(t.cli.calls[0].includes('--mainnet-block-one'), false);
  assert.equal(t.cli.calls[1].includes('--key-file'), true);
  assert.equal(t.cli.calls[1].includes('--pkcs11-module'), false);

  // 3. cliEnv forwards ONLY PATH, HOME and the named PIN env var (never service secrets or forbidden names).
  const envOut = cliEnv(
    {
      PATH: '/bin', HOME: '/h', REGISTRAR_HSM_PIN: 'super-secret-pin',
      STATION_REGISTRAR_NODE_TOKEN: 'tok', STATION_REGISTRAR_IP_SALT: 'salt', STATION_REGISTRAR_WEB_SHARED_SECRET: 'web',
    },
    ['REGISTRAR_HSM_PIN', 'STATION_REGISTRAR_NODE_TOKEN', 'STATION_REGISTRAR_WEB_SHARED_SECRET'],
  );
  assert.deepEqual(envOut, { PATH: '/bin', HOME: '/h', REGISTRAR_HSM_PIN: 'super-secret-pin' });

  // 4. Clap conflict guard: passing --pkcs11-module with --check fails the real clap rule.
  assert.throws(
    () => validateRegistrarSignClapArgs([
      'station', 'registrar-sign', '--row-file', '/tmp/r.json', '--chain-id', '111', '--network-id', 'mainnet',
      '--genesis-hash', 'ab'.repeat(32), '--expected-nonce', '0', '--mainnet-block-one', MAINNET_BLOCK_ONE,
      '--pkcs11-module', HSM_MODULE, '--check',
    ]),
    /--check conflicts with --pkcs11-module/,
  );

  // If a sibling core4 checkout is present, verify clap attributes in station.rs + hsm_args.rs match verbatim.
  const core4Dir = process.env.CORE4_DIR || path.resolve(__dirname, '../../../../core4');
  const stationRs = path.join(core4Dir, 'tools/cli/WrfcoinCLI/src/commands/station.rs');
  const hsmRs = path.join(core4Dir, 'tools/cli/WrfcoinCLI/src/commands/hsm_args.rs');
  if (fs.existsSync(stationRs) && fs.existsSync(hsmRs)) {
    const stationSrc = fs.readFileSync(stationRs, 'utf8');
    const hsmSrc = fs.readFileSync(hsmRs, 'utf8');
    assert.match(stationSrc, /mainnet_block_one:\s*Option<PathBuf>/);
    assert.match(stationSrc, /conflicts_with_all\s*=\s*\[\s*"key_file",\s*"pkcs11_module",\s*"token_label",\s*"key_label",\s*"pin_env"/);
    for (const field of ['pub pkcs11_module', 'pub token_label', 'pub key_label', 'pub pin_env']) {
      assert.ok(hsmSrc.includes(field), `core4 hsm_args.rs missing ${field}`);
    }
  }
});

// Refused from the start, on both routes, and nothing is stored or signed.
async function assertRefusesEverything(s) {
  await withServer(s.service, async (base) => {
    for (const r of [await post(base, row()), await postWeb(base, webBody(webRow()))]) {
      assert.equal(r.status, 503);
      assert.equal(r.body.error.code, 'REGISTRAR_UNAVAILABLE');
    }
    assert.equal((await getHealth(base)).status, 503);
    await s.service.tick();
    const h = await getHealth(base);
    assert.equal(h.status, 503);
    assert.equal(h.body.ok, false);
    assert.notEqual(h.body.governanceKeys, 'ok');
    assert.equal((await post(base, row())).status, 503);
  });
  assert.equal(s.store.snapshot().length, 0);
  assert.equal(s.cli.calls.length, 0);
}

for (const [name, value] of [
  ['missing', undefined],
  ['empty', ' , '],
  ['mistyped', GOVERNANCE_KEY.slice(1)],
  ['partly mistyped', `${GOVERNANCE_KEY},${GOVERNANCE_KEY}0`],
]) {
  test(`governance keys ${name}: nothing is accepted and /health is not green`, async () => {
    const s = setup({ ...WEB_ON, STATION_REGISTRAR_GOVERNANCE_KEYS: value });
    assert.equal(s.service.configured(), false);
    await assertRefusesEverything(s);
    assert.equal(s.cli.keyCalls.length, 0);
  });
}

test('a registrar key on the governance list: nothing is accepted and /health is not green', async () => {
  const s = setup({ ...WEB_ON, STATION_REGISTRAR_GOVERNANCE_KEYS: `${GOVERNANCE_KEY},${REGISTRAR_KEY.toUpperCase()}` });
  await assertRefusesEverything(s);
  // One check for the first requests, one per release step; no request repeats a refused one.
  assert.equal(s.cli.keyCalls.length, 2);
  assert.deepEqual(await s.service.tick(), { action: 'wait', reason: 'governance-keys' });
});

test('a key check answer that shows no usable registrar key counts as refused', async () => {
  for (const answer of [
    { ok: true, data: {} },
    { ok: true, data: { registrar_keys: [] } },
    { ok: true, data: { registrar_keys: [GOVERNANCE_KEY] } },
    { ok: false, message: 'CLI output unreadable' },
  ]) {
    const s = setup(WEB_ON);
    s.cli.keysAnswer = () => answer;
    await assertRefusesEverything(s);
  }
});

test('a held request is not signed while the key check fails, and goes on once it passes', async () => {
  const s = setup();
  const body = row();
  await withServer(s.service, async (base) => assert.equal((await post(base, body)).status, 202));
  s.clock.now += (policy.DAY_SECONDS + 1) * 1000;
  // A new process over the same records.
  const cli = fakeCli();
  cli.keysAnswer = () => ({ ok: false, message: 'refused' });
  const { chain, node } = fakeNode();
  const service = createService({ config: s.config, store: s.store, runCli: cli.run, node, now: () => s.clock.now });
  assert.deepEqual(await service.tick(), { action: 'wait', reason: 'governance-keys' });
  assert.equal(s.store.snapshot()[0].status, 'held');
  assert.equal(chain.posts.length + cli.calls.length, 0);
  cli.keysAnswer = registrarKeysAnswer;
  assert.equal((await service.tick()).action, 'submitted');
  await withServer(service, async (base) => assert.equal((await getHealth(base)).status, 200));
  await service.tick();
  assert.equal(cli.keyCalls.length, 2, 'a pass is kept');
});

test('the log says why signing failed, and never quotes the row', async (t) => {
  const logged = [];
  t.mock.method(console, 'error', (...parts) => logged.push(parts.join(' ')));
  const body = row();
  const secrets = [body.station_id, body.owner_address, '37.7', 'test-token-not-real'];
  for (const [message, expected] of [
    ['this key is a governance key; the registrar signer never signs with one', 'this key is a governance key'],
    [`the row is not a registrar row: ${secrets.join(' ')}`, 'another reason'],
    [`no governance allowlist ${secrets.join(' ')}`, 'no governance allowlist'],
  ]) {
    const s = setup();
    await withServer(s.service, async (base) => assert.equal((await post(base, body)).status, 202));
    s.clock.now += (policy.DAY_SECONDS + 1) * 1000;
    const run = s.cli.run;
    const service = createService({ config: s.config, store: s.store, node: fakeNode().node, now: () => s.clock.now,
      runCli: async (args) => (args.includes('--out') ? { ok: false, message } : run(args)) });
    logged.length = 0;
    assert.equal((await service.tick()).action, 'review');
    assert.equal(logged.length, 1);
    assert.ok(logged[0].includes(`signing failed: ${expected}`), logged[0]);
    for (const secret of secrets) assert.ok(!logged[0].includes(secret), logged[0]);
  }
});
