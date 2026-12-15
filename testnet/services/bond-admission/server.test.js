'use strict';

// Bond admission service through its real HTTP handler. The core4 CLI and the
// network node are stand-ins: the CLI's packet rules are tested in core4
// (node_bond_admit.rs); here the CLI answer is whatever each scenario needs.
// Redis is the in-memory store; set BOND_ADMISSION_TEST_REDIS_URL to a
// throwaway local Redis to run the store scenarios through the real Lua.
// Every key and seed below is synthetic public test data.

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const { spawnSync } = require('node:child_process');
const path = require('node:path');
const { admissionPeerMessage, verifyAdmissionPeerSignature } = require('./peer');
const { createMemoryStore, createRedisStore } = require('./store');
const { addressGroup, addressHash, createNodeReader, createService, loadConfig, normalizeAddress, parseCliOutput, cliEnv, parseRequest, startupNotes, validateStartupConfig } = require('./server');

const PKCS8 = Buffer.from('302e020100300506032b657004220420', 'hex');
const PEER_PREFIX = Buffer.from('002408011220', 'hex');
const BASE58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
const GENESIS = 'ab'.repeat(32);
const BLOCK_ONE = '/run/bond-admission/mainnet-block-one.json';
const HSM_MODULE = '/usr/lib/softhsm/libsofthsm2.so';

// Mirrors core4 tools/cli/WrfcoinCLI/src/commands/node_bond_admit.rs (AdmitArgs)
// and hsm_args.rs (Pkcs11SignerArgs) clap rules verbatim so mock runCli calls
// fail immediately if any flag name, `requires`, or `conflicts_with_all` drifts.
function validateBondAdmitClapArgs(args) {
  assert.deepEqual(args.slice(0, 3), ['node', 'bond', 'admit']);
  const ALLOWED = new Set([
    '--transaction-file', '--chain-id', '--network-id', '--key-file',
    '--mainnet-block-one', '--genesis-hash',
    '--pkcs11-module', '--token-label', '--key-label', '--pin-env',
    '--out',
  ]);
  const seen = new Map();
  for (let i = 3; i < args.length; i += 2) {
    const flag = args[i];
    const value = args[i + 1];
    assert.ok(ALLOWED.has(flag), `unknown node bond admit clap flag: ${flag}`);
    assert.ok(typeof value === 'string' && value.length > 0, `missing value for ${flag}`);
    assert.ok(!seen.has(flag), `duplicate flag: ${flag}`);
    seen.set(flag, value);
  }
  for (const req of ['--transaction-file', '--chain-id', '--network-id']) {
    assert.ok(seen.has(req), `clap requires ${req}`);
  }
  if (seen.has('--genesis-hash')) {
    assert.ok(seen.has('--mainnet-block-one'), 'clap error: --genesis-hash requires --mainnet-block-one');
  }
  if (seen.has('--mainnet-block-one')) {
    assert.ok(seen.has('--genesis-hash'), 'clap error: --mainnet-block-one requires --genesis-hash');
  }
  if (seen.has('--key-file')) {
    assert.ok(seen.has('--out'), 'clap error: --key-file requires --out');
    for (const hsmFlag of ['--pkcs11-module', '--token-label', '--key-label', '--pin-env']) {
      assert.ok(!seen.has(hsmFlag), `clap error: --key-file conflicts with ${hsmFlag}`);
    }
  }
  const hasHsm = ['--pkcs11-module', '--token-label', '--key-label', '--pin-env'].some((f) => seen.has(f));
  if (seen.get('--network-id') === 'mainnet') {
    assert.ok(!seen.has('--key-file'), 'core4 refuses --key-file on mainnet');
    assert.ok(seen.has('--mainnet-block-one') && seen.has('--genesis-hash'), 'core4 requires --mainnet-block-one + --genesis-hash on mainnet');
    if (seen.has('--out')) {
      assert.ok(hasHsm, 'core4 mainnet sign requires PKCS#11 HSM flags');
      for (const f of ['--pkcs11-module', '--token-label', '--key-label', '--pin-env']) {
        assert.ok(seen.has(f), `core4 mainnet HSM sign requires ${f}`);
      }
    }
  }
  return seen;
}

function seedKey(n) {
  return crypto.createPrivateKey({ key: Buffer.concat([PKCS8, Buffer.alloc(32, n)]), format: 'der', type: 'pkcs8' });
}
function peerIdOf(n) {
  const pub = crypto.createPublicKey(seedKey(n)).export({ format: 'der', type: 'spki' }).subarray(-32);
  let v = BigInt('0x' + Buffer.concat([PEER_PREFIX, pub]).toString('hex'));
  let out = '';
  while (v > 0n) { out = BASE58[Number(v % 58n)] + out; v /= 58n; }
  return '1' + out; // one leading 0x00 byte (identity multihash code)
}
function hex32(n) { return n.toString(16).padStart(2, '0').repeat(32); }

// One node operator: peer seed n, server key hex32(n+100), deployment hex32(n+50).
function node(n, { ip = `81.2.69.${n}`, ip6, action = 'Deposit', epoch = 40, alias } = {}) {
  const peerId = peerIdOf(n);
  const serverKey = hex32(n + 100);
  const summary = {
    action, chain_id: '888', network_id: 'testnet', genesis_hash: GENESIS,
    deployment_id: hex32(n + 50), server_key: serverKey, service_alias: alias ?? `node-${serverKey.slice(0, 8)}`,
    effective_epoch: epoch, authorization_hash: crypto.createHash('sha256').update(`auth-${n}-${epoch}-${action}`).digest('hex'),
  };
  const multiaddr = ip6 ? `/ip6/${ip6}/tcp/9000/p2p/${peerId}` : `/ip4/${ip}/tcp/9000/p2p/${peerId}`;
  const peerSignature = crypto.sign(null, admissionPeerMessage({
    chainId: '888', networkId: 'testnet', authorizationHash: summary.authorization_hash, multiaddr,
  }), seedKey(n)).toString('hex');
  return { n, peerId, summary, body: { transaction: { synthetic: true, __summary: summary }, peerId, multiaddr, peerSignature } };
}

function fakes() {
  const state = {
    peers: [],
    bonds: [],
    probe: (addr) => ({ ok: true, data: { reachable: true, peer_id: addr.split('/p2p/')[1], chain_id: '888', network_id: 'testnet', genesis_hash: GENESIS } }),
    signFails: false,
    calls: [],
  };
  const runCli = async (args) => {
    state.calls.push(args);
    const [, , command] = args;
    if (command === 'probe') return state.probe(args[args.indexOf('--addr') + 1]);
    const parsed = validateBondAdmitClapArgs(args);
    const tx = JSON.parse(fs.readFileSync(parsed.get('--transaction-file'), 'utf8'));
    if (!tx.__summary) return { ok: false, message: 'co-signer is not a bond admission key this binary pins for the packet\'s genesis' };
    if (!parsed.has('--out')) return { ok: true, data: { admissible: true, signed: false, summary: tx.__summary } };
    if (state.signFails) return { ok: false, message: 'admission key file refused (owner-only 64-hex seed file)' };
    fs.writeFileSync(parsed.get('--out'), JSON.stringify({ ...tx, cosigned: true }));
    return { ok: true, data: { admissible: true, signed: true, summary: tx.__summary } };
  };
  const readNode = async (route) => {
    if (route === '/network/info') return { chain_height: 5000 };
    if (route === '/network/peers/sync') return { peers: state.peers };
    if (route.startsWith('/node/bonds')) return { bonds: state.bonds, next_after: null };
    throw new Error('unexpected route');
  };
  return { state, runCli, readNode };
}

function visible(peerId, extra = {}) {
  return { peer_id: peerId, connection_age_secs: 90000, advertised_height: 4999, advertisement_age_secs: 10, banned: false, ...extra };
}

function config(overrides = {}) {
  return {
    ...loadConfig({
      BOND_ADMISSION_ENABLED: 'true', WRFCOIN_CHAIN_ID: '888', WRFCOIN_NETWORK_ID: 'testnet',
      BOND_ADMISSION_KEY_FILE: '/run/secrets/synthetic-admission.seed', BOND_ADMISSION_IP_SALT: 'synthetic-test-salt-0123456789',
    }),
    ...overrides,
  };
}

async function harness({ cfg = config(), store } = {}) {
  const f = fakes();
  let clock = Date.parse('2026-11-20T01:00:00Z');
  const s = store || createMemoryStore(cfg);
  if (s.setClock) s.setClock(() => clock);
  const service = createService({ config: cfg, store: s, runCli: f.runCli, readNode: f.readNode, now: () => new Date(clock) });
  const server = http.createServer((req, res) => service.handle(req, res));
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const post = async (body) => {
    const res = await fetch(`${base}/bond-admission`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
    return { status: res.status, body: await res.json(), retryAfter: res.headers.get('retry-after') };
  };
  return {
    ...f, store: s, post, base,
    advance(seconds) { clock += seconds * 1000; },
    close: () => new Promise((resolve) => { server.closeAllConnections(); server.close(resolve); }),
  };
}

test('peer message matches the frozen core4 vector', () => {
  // core4 node_bond_admit.rs admission_peer_message_layout_is_frozen.
  const multiaddr = '/ip4/203.0.113.7/tcp/9000/p2p/12D3KooWJWoaqZhDaoEFshF7Rh1bpY9ohihFhzcW6d69Lr2NASuq';
  const fields = { chainId: '888', networkId: 'testnet', authorizationHash: 'ab'.repeat(32), multiaddr };
  assert.equal(peerIdOf(2), '12D3KooWJWoaqZhDaoEFshF7Rh1bpY9ohihFhzcW6d69Lr2NASuq');
  const signature = '07fb6838d507d91edb0a9ab6f4b5df81b9be5f26d67d32bbda883cb1ac4f49ebbc1290f4ef89e34017ae85d6cdc26a566ccb406a6461af8684d560bab994f308';
  assert.equal(crypto.sign(null, admissionPeerMessage(fields), seedKey(2)).toString('hex'), signature);
  assert.equal(verifyAdmissionPeerSignature(peerIdOf(2), signature, fields), true);
  assert.equal(verifyAdmissionPeerSignature(peerIdOf(3), signature, fields), false);
  assert.equal(verifyAdmissionPeerSignature(peerIdOf(2), signature, { ...fields, multiaddr: multiaddr.replace('9000', '9001') }), false);
});

test('a synced, reachable, new node is admitted and gets the co-signed packet back', async () => {
  const h = await harness();
  const a = node(1);
  h.state.peers = [visible(a.peerId)];
  const res = await h.post(a.body);
  assert.equal(res.status, 200, JSON.stringify(res.body));
  assert.equal(res.body.data.admitted, true);
  assert.equal(res.body.data.included, false);
  assert.equal(res.body.data.transaction.cosigned, true);
  // Check, then probe, then sign with the key file: the key is named only on the sign call.
  const commands = h.state.calls.map((args) => `${args[2]}${args.includes('--key-file') ? '+key' : ''}`);
  assert.deepEqual(commands, ['admit', 'probe', 'admit+key']);
  const audit = await (await fetch(`${h.base}/bond-admissions`)).json();
  assert.equal(audit.admissions.length, 1);
  assert.equal(audit.admissions[0].serviceAlias, a.summary.service_alias);
  assert.ok(!JSON.stringify(audit).includes('81.2.69'), 'no address in the audit list');
  assert.ok(!JSON.stringify(h.store._keys()).includes('81.2.69'), 'only salted address hashes are stored');
  await h.close();
});

test('switched off, misconfigured, or off testnet: nothing runs', async () => {
  for (const [cfg, status, code] of [
    [config({ enabled: false }), 404, 'ADMISSION_DISABLED'],
    [config({ keyFile: '' }), 503, 'ADMISSION_UNAVAILABLE'],
    [config({ ipSalt: 'short' }), 503, 'ADMISSION_UNAVAILABLE'],
    [config({ networkId: 'mainnet' }), 503, 'ADMISSION_UNAVAILABLE'],
  ]) {
    const h = await harness({ cfg });
    const a = node(1);
    h.state.peers = [visible(a.peerId)];
    const res = await h.post(a.body);
    assert.equal(res.status, status);
    assert.equal(res.body.error.code, code);
    assert.equal(h.state.calls.length, 0);
    await h.close();
  }
  const mainnetAllowed = loadConfig({
    BOND_ADMISSION_ENABLED: 'true',
    BOND_ADMISSION_ALLOW_MAINNET: 'true',
    WRFCOIN_CHAIN_ID: '111',
    WRFCOIN_NETWORK_ID: 'mainnet',
    BOND_ADMISSION_GENESIS_HASH: `0x${GENESIS.toUpperCase()}`,
    BOND_ADMISSION_MAINNET_BLOCK_ONE: BLOCK_ONE,
    BOND_ADMISSION_PKCS11_MODULE: HSM_MODULE,
    BOND_ADMISSION_HSM_TOKEN_LABEL: 'wrfcoin-bond-mainnet',
    BOND_ADMISSION_HSM_KEY_LABEL: 'bond-admission-111',
    BOND_ADMISSION_HSM_PIN_ENV: 'BOND_HSM_PIN',
    BOND_ADMISSION_IP_SALT: 'synthetic-test-salt-0123456789',
  });
  assert.equal(mainnetAllowed.chainId, '111');
  assert.equal(mainnetAllowed.networkId, 'mainnet');
  assert.equal(mainnetAllowed.genesisHash, GENESIS);
  assert.equal(mainnetAllowed.mainnetBlockOne, BLOCK_ONE);
  assert.equal(mainnetAllowed.allowMainnet, true);
  const mh = await harness({ cfg: mainnetAllowed });
  try {
    const a = node(1);
    a.summary.chain_id = '111';
    a.summary.network_id = 'mainnet';
    a.body.peerSignature = crypto.sign(null, admissionPeerMessage({
      chainId: '111', networkId: 'mainnet', authorizationHash: a.summary.authorization_hash, multiaddr: a.body.multiaddr,
    }), seedKey(1)).toString('hex');
    mh.state.peers = [visible(a.peerId)];
    mh.state.probe = (addr) => ({ ok: true, data: { reachable: true, peer_id: addr.split('/p2p/')[1], chain_id: '111', network_id: 'mainnet', genesis_hash: GENESIS } });
    const res = await mh.post(a.body);
    assert.equal(res.status, 200);
    // Check call: --mainnet-block-one + --genesis-hash together, NO --key-file, NO HSM flags.
    assert.equal(mh.state.calls[0][mh.state.calls[0].indexOf('--chain-id') + 1], '111');
    assert.equal(mh.state.calls[0][mh.state.calls[0].indexOf('--network-id') + 1], 'mainnet');
    assert.equal(mh.state.calls[0][mh.state.calls[0].indexOf('--mainnet-block-one') + 1], BLOCK_ONE);
    assert.equal(mh.state.calls[0][mh.state.calls[0].indexOf('--genesis-hash') + 1], GENESIS);
    assert.equal(mh.state.calls[0].includes('--pkcs11-module'), false);
    // Sign call: --mainnet-block-one + --genesis-hash + PKCS#11 HSM flags, NO --key-file.
    assert.equal(mh.state.calls[2][mh.state.calls[2].indexOf('--mainnet-block-one') + 1], BLOCK_ONE);
    assert.equal(mh.state.calls[2][mh.state.calls[2].indexOf('--genesis-hash') + 1], GENESIS);
    assert.equal(mh.state.calls[2][mh.state.calls[2].indexOf('--pkcs11-module') + 1], HSM_MODULE);
    assert.equal(mh.state.calls[2][mh.state.calls[2].indexOf('--token-label') + 1], 'wrfcoin-bond-mainnet');
    assert.equal(mh.state.calls[2][mh.state.calls[2].indexOf('--key-label') + 1], 'bond-admission-111');
    assert.equal(mh.state.calls[2][mh.state.calls[2].indexOf('--pin-env') + 1], 'BOND_HSM_PIN');
    assert.equal(mh.state.calls[2].includes('--key-file'), false);
  } finally {
    await mh.close();
  }
  // String-safety check: leading-zero opaque chain ids remain preserved byte-exact on testnet.
  const leadingZeroCfg = loadConfig({
    BOND_ADMISSION_ENABLED: 'true',
    WRFCOIN_CHAIN_ID: '007',
    WRFCOIN_NETWORK_ID: 'testnet',
    BOND_ADMISSION_KEY_FILE: '/run/secrets/synthetic-admission.seed',
    BOND_ADMISSION_IP_SALT: 'synthetic-test-salt-0123456789',
  });
  assert.equal(leadingZeroCfg.chainId, '007');
  const lzh = await harness({ cfg: leadingZeroCfg });
  try {
    const a = node(1);
    a.summary.chain_id = '007';
    a.summary.network_id = 'testnet';
    a.body.peerSignature = crypto.sign(null, admissionPeerMessage({
      chainId: '007', networkId: 'testnet', authorizationHash: a.summary.authorization_hash, multiaddr: a.body.multiaddr,
    }), seedKey(1)).toString('hex');
    lzh.state.peers = [visible(a.peerId)];
    lzh.state.probe = (addr) => ({ ok: true, data: { reachable: true, peer_id: addr.split('/p2p/')[1], chain_id: '007', network_id: 'testnet', genesis_hash: GENESIS } });
    const res = await lzh.post(a.body);
    assert.equal(res.status, 200);
    assert.equal(lzh.state.calls[0][lzh.state.calls[0].indexOf('--chain-id') + 1], '007');
  } finally {
    await lzh.close();
  }
  // Mainnet opt-in requires chain_id strictly "111" (rejects "001", "1", "888", etc.).
  for (const badChainId of ['001', '1', '888', '002', '']) {
    const badCfg = loadConfig({
      BOND_ADMISSION_ENABLED: 'true',
      BOND_ADMISSION_ALLOW_MAINNET: 'true',
      WRFCOIN_CHAIN_ID: badChainId,
      WRFCOIN_NETWORK_ID: 'mainnet',
      BOND_ADMISSION_KEY_FILE: '/run/secrets/synthetic-admission.seed',
      BOND_ADMISSION_IP_SALT: 'synthetic-test-salt-0123456789',
    });
    const bh = await harness({ cfg: badCfg });
    try {
      const res = await bh.post(node(1).body);
      assert.equal(res.status, 503, `expected chain_id=${badChainId} refused on mainnet`);
      assert.equal(res.body.error.code, 'ADMISSION_UNAVAILABLE');
    } finally {
      await bh.close();
    }
  }
  // Mainnet probe missing network_id fails closed with NODE_WRONG_CHAIN.
  const mhMissingNet = await harness({ cfg: mainnetAllowed });
  try {
    const a = node(1);
    a.summary.chain_id = '111';
    a.summary.network_id = 'mainnet';
    a.body.peerSignature = crypto.sign(null, admissionPeerMessage({
      chainId: '111', networkId: 'mainnet', authorizationHash: a.summary.authorization_hash, multiaddr: a.body.multiaddr,
    }), seedKey(1)).toString('hex');
    mhMissingNet.state.peers = [visible(a.peerId)];
    mhMissingNet.state.probe = (addr) => ({ ok: true, data: { reachable: true, peer_id: addr.split('/p2p/')[1], chain_id: '111', genesis_hash: GENESIS } });
    const res = await mhMissingNet.post(a.body);
    assert.equal(res.status, 409);
    assert.equal(res.body.error.code, 'NODE_WRONG_CHAIN');
  } finally {
    await mhMissingNet.close();
  }
});

test('request shape, address and peer proof are checked before the node is asked', async () => {
  const h = await harness();
  const a = node(1);
  h.state.peers = [visible(a.peerId)];
  const cases = [
    [{ ...a.body, multiaddr: a.body.multiaddr.replace('81.2.69.1', '192.168.0.36') }, 422, 'ADDRESS_NOT_PUBLIC'],
    [{ ...a.body, multiaddr: a.body.multiaddr.replace('81.2.69.1', '100.64.1.2') }, 422, 'ADDRESS_NOT_PUBLIC'],
    [{ ...a.body, multiaddr: `/ip6/::ffff:81.2.69.1/tcp/9000/p2p/${a.peerId}` }, 422, 'ADDRESS_NOT_PUBLIC'],
    [{ ...a.body, multiaddr: `/ip6/2002:5102:4501::1/tcp/9000/p2p/${a.peerId}` }, 422, 'ADDRESS_NOT_PUBLIC'],
    [{ ...a.body, multiaddr: `/ip6/2001:0:5102:4501::1/tcp/9000/p2p/${a.peerId}` }, 422, 'ADDRESS_NOT_PUBLIC'],
    [{ ...a.body, multiaddr: `/dns4/example.org/tcp/9000/p2p/${a.peerId}` }, 400, 'INVALID_ADMISSION_REQUEST'],
    [{ ...a.body, peerId: peerIdOf(9) }, 400, 'INVALID_ADMISSION_REQUEST'],
    [{ ...a.body, peerSignature: 'zz' }, 400, 'INVALID_ADMISSION_REQUEST'],
    [{ ...a.body, transaction: 'x' }, 400, 'INVALID_ADMISSION_REQUEST'],
    // Signed for another address on the same node.
    [{ ...a.body, multiaddr: a.body.multiaddr.replace('/tcp/9000/', '/tcp/9001/') }, 400, 'INVALID_PEER_SIGNATURE'],
    // The CLI refuses the packet (e.g. not the pinned key).
    [{ ...a.body, transaction: { synthetic: true } }, 422, 'ADMISSION_PACKET_REFUSED'],
    [node(1, { alias: 'tony-laptop' }).body, 422, 'ALIAS_NOT_GENERATED'],
  ];
  for (const [body, status, code] of cases) {
    const res = await h.post(body);
    assert.equal(res.status, status, `${code}: ${JSON.stringify(res.body)}`);
    assert.equal(res.body.error.code, code);
  }
  assert.ok(h.state.calls.every((args) => !args.includes('--key-file')), 'never signed');
  assert.equal((await h.store.recent()).length, 0);
  await h.close();
});

test('node must be visible, 24 h connected, synced and reachable', async () => {
  const h = await harness();
  const a = node(1);
  const cases = [
    [[], 409, 'NODE_NOT_VISIBLE'],
    [[visible(a.peerId, { connection_age_secs: 3600 })], 409, 'NODE_TOO_NEW'],
    [[visible(a.peerId, { advertised_height: 4000 })], 409, 'NODE_NOT_SYNCED'],
    [[visible(a.peerId, { banned: true })], 409, 'NODE_NOT_SYNCED'],
  ];
  for (const [peers, status, code] of cases) {
    h.state.peers = peers;
    const res = await h.post(a.body);
    assert.equal(res.status, status);
    assert.equal(res.body.error.code, code);
  }
  h.state.peers = [visible(a.peerId)];
  h.state.probe = () => ({ ok: false, message: 'connect to /ip4/…: timed out' });
  assert.equal((await h.post(a.body)).body.error.code, 'NODE_NOT_REACHABLE');
  h.state.probe = (addr) => ({ ok: true, data: { reachable: true, peer_id: addr.split('/p2p/')[1], chain_id: '777', network_id: 'testnet', genesis_hash: GENESIS } });
  assert.equal((await h.post(a.body)).body.error.code, 'NODE_WRONG_CHAIN');
  assert.ok(h.state.calls.every((args) => !args.includes('--key-file')), 'never signed');
  await h.close();
});

test('soft ceiling stops new Deposits but not Updates', async () => {
  const h = await harness({ cfg: config({ softCeiling: 3 }) });
  h.state.bonds = [{}, {}, {}];
  const a = node(1);
  h.state.peers = [visible(a.peerId)];
  const res = await h.post(a.body);
  assert.equal(res.status, 409);
  assert.equal(res.body.error.code, 'ADMISSION_CEILING');
  const u = node(1, { action: 'Update' });
  assert.equal((await h.post(u.body)).status, 200);
  await h.close();
});

async function limitScenarios(makeStore) {
  const h = await harness({ store: makeStore ? await makeStore() : undefined });
  const peers = [1, 2, 3, 4, 5].map((n) => visible(peerIdOf(n)));
  h.state.peers = peers;

  assert.equal((await h.post(node(1).body)).status, 200);
  // Same server key again, same epoch: refused.
  assert.equal((await h.post(node(1).body)).body.error.code, 'SERVER_KEY_ALREADY_ADMITTED');
  // Another node behind the same public address.
  assert.equal((await h.post(node(2, { ip: '81.2.69.1' }).body)).body.error.code, 'ADDRESS_ALREADY_ADMITTED');
  // A second address within 6 h of the first admission.
  const spaced = await h.post(node(2).body);
  assert.equal(spaced.status, 429);
  assert.equal(spaced.body.error.code, 'ADMISSION_SPACING');
  assert.ok(Number(spaced.retryAfter) > 0);

  h.advance(6 * 3600 + 1);
  assert.equal((await h.post(node(2).body)).status, 200);
  h.advance(6 * 3600 + 1);
  // Two today already (01:00Z and 07:00Z): the third waits for the UTC day.
  const third = await h.post(node(3).body);
  assert.equal(third.status, 429);
  assert.equal(third.body.error.code, 'ADMISSION_DAILY_LIMIT');

  // The first node's packet missed its epoch: a renewal for a later epoch from
  // the same address is allowed and is not charged to today's count.
  assert.equal((await h.post(node(1, { epoch: 41 }).body)).status, 200);
  // But not for an epoch it already had.
  assert.equal((await h.post(node(1, { epoch: 41 }).body)).body.error.code, 'SERVER_KEY_ALREADY_ADMITTED');

  h.advance(24 * 3600);
  assert.equal((await h.post(node(3).body)).status, 200);

  // A failed co-sign releases what it reserved.
  h.advance(6 * 3600 + 1);
  h.state.signFails = true;
  assert.equal((await h.post(node(4).body)).body.error.code, 'ADMISSION_SIGN_FAILED');
  h.state.signFails = false;
  assert.equal((await h.post(node(4).body)).status, 200);

  // Update: one per deployment per effective epoch, no slot limits.
  assert.equal((await h.post(node(1, { action: 'Update', epoch: 50 }).body)).status, 200);
  assert.equal((await h.post(node(1, { action: 'Update', epoch: 50 }).body)).body.error.code, 'UPDATE_ALREADY_ADMITTED');
  await h.close();
}

test('limits: one per server key, one per address, 6 h apart, 2 a day (memory store)', () => limitScenarios());

test('limits through the real Lua (needs BOND_ADMISSION_TEST_REDIS_URL)', { skip: !process.env.BOND_ADMISSION_TEST_REDIS_URL }, async () => {
  // The Lua uses Redis's own clock for TTLs, so this scenario only checks the
  // rules that don't need time to pass.
  const { createClient } = require('redis');
  const client = createClient({ url: process.env.BOND_ADMISSION_TEST_REDIS_URL });
  await client.connect();
  const prefix = `bond-admission-test-${process.pid}:`;
  const store = createRedisStore(client, { prefix, limits: config().limits });
  const now = new Date();
  const r = (n, ip, epoch = 40) => ({ serverKey: hex32(n + 100), deploymentId: hex32(n + 50), effectiveEpoch: epoch, ipHash: `h${ip}` });
  try {
    assert.equal((await store.reserveDeposit(r(1, 1), now)).kind, 'new');
    assert.equal((await store.reserveDeposit(r(1, 1), now)).code, 'SERVER_KEY_ALREADY_ADMITTED');
    assert.equal((await store.reserveDeposit(r(1, 1, 41), now)).kind, 'renewal');
    assert.equal((await store.reserveDeposit(r(2, 1), now)).code, 'ADDRESS_ALREADY_ADMITTED');
    assert.equal((await store.reserveDeposit(r(2, 2), now)).code, 'ADMISSION_SPACING');
    await store.releaseDeposit(r(1, 1, 41), now);
    assert.equal((await store.reserveDeposit(r(2, 2), now)).kind, 'new');

    // A mark written before prefix counting: the server key plus a hash of the address text (here `hold`).
    const legacy = (n, epoch) => ({ ...r(n, 'new', epoch), legacyIpHash: 'hold' });
    await client.set(`${prefix}server:${hex32(103)}`, `${hex32(53)}:40`);
    await client.set(`${prefix}ip:hold`, hex32(53), { EX: 86400 });
    // It still holds the address against another node, and a renewal that matches it moves it to the prefix mark.
    assert.equal((await store.reserveDeposit(legacy(4, 40), now)).code, 'ADDRESS_ALREADY_ADMITTED');
    assert.equal((await store.reserveDeposit(legacy(3, 40), now)).code, 'SERVER_KEY_ALREADY_ADMITTED');
    assert.equal((await store.reserveDeposit(legacy(3, 41), now)).kind, 'renewal');
    assert.equal(await client.get(`${prefix}ip:hold`), null);
    assert.equal(await client.get(`${prefix}ip:hnew`), hex32(53));
    assert.ok((await client.ttl(`${prefix}ip:hnew`)) > 0);
    assert.equal(await client.get(`${prefix}server:${hex32(103)}`), `${hex32(53)}:41`);
    assert.equal((await store.reserveDeposit(legacy(3, 42), now)).kind, 'renewal');
    assert.equal((await store.reserveDeposit(r(4, 'new'), now)).code, 'ADDRESS_ALREADY_ADMITTED');

    // A legacy renewal never takes over a prefix mark another node holds: node 6 has the prefix mark `hshared`,
    // node 5 only a legacy mark `hold5` in the same prefix.
    await client.set(`${prefix}server:${hex32(106)}`, `${hex32(56)}:40`);
    await client.set(`${prefix}ip:hshared`, hex32(56), { EX: 86400 });
    await client.set(`${prefix}server:${hex32(105)}`, `${hex32(55)}:40`);
    await client.set(`${prefix}ip:hold5`, hex32(55), { EX: 86400 });
    const five = (epoch) => ({ ...r(5, 'shared', epoch), legacyIpHash: 'hold5' });
    assert.equal((await store.reserveDeposit(five(41), now)).kind, 'renewal');
    assert.equal(await client.get(`${prefix}ip:hshared`), hex32(56));
    assert.equal(await client.get(`${prefix}ip:hold5`), hex32(55));
    assert.equal((await store.reserveDeposit(r(6, 'shared', 41), now)).kind, 'renewal');
    assert.equal((await store.reserveDeposit(five(42), now)).kind, 'renewal');
    assert.equal(await client.get(`${prefix}ip:hshared`), hex32(56));
  } finally {
    const keys = await client.keys(`${prefix}*`);
    if (keys.length) await client.del(keys);
    await client.quit();
  }
});

test('the CLI child gets no service secrets, and its output is parsed safely', () => {
  const env = cliEnv({ PATH: '/usr/bin', HOME: '/home/x', BOND_ADMISSION_IP_SALT: 's', BOND_ADMISSION_READER_TOKEN: 't', REDIS_URL: 'r' });
  assert.deepEqual(Object.keys(env).sort(), ['HOME', 'PATH']);
  assert.deepEqual(parseCliOutput('{"ok":true,"data":{"a":1}}\n'), { ok: true, data: { a: 1 } });
  assert.deepEqual(parseCliOutput('{"ok":false,"error":{"message":"refused"}}'), { ok: false, message: 'refused' });
  assert.equal(parseCliOutput('garbage').ok, false);
  assert.throws(() => parseRequest(null));
});

test('busy service refuses rather than queueing CLI work', async () => {
  const cfg = config({ maxInFlight: 1 });
  const f = fakes();
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const slowCli = async (args) => { await gate; return f.runCli(args); };
  const lines = [];
  const service = createService({ config: cfg, store: createMemoryStore(cfg), runCli: slowCli, readNode: f.readNode, log: (line) => lines.push(line) });
  const server = http.createServer((req, res) => service.handle(req, res));
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const url = `http://127.0.0.1:${server.address().port}/bond-admission`;
  const a = node(1);
  f.state.peers = [visible(a.peerId)];
  const first = fetch(url, { method: 'POST', body: JSON.stringify(a.body) });
  await new Promise((resolve) => setTimeout(resolve, 50));
  const second = await fetch(url, { method: 'POST', body: JSON.stringify(node(2).body) });
  assert.equal(second.status, 429);
  assert.deepEqual(lines, ['[bond-admission] decision=ADMISSION_BUSY']);
  release();
  assert.equal((await first).status, 200);
  assert.equal(lines.length, 2);
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
});

test('an IPv6 address counts as its network prefix, however it is written', async () => {
  assert.equal(addressGroup('ip4', '81.2.69.1'), '81.2.69.1');
  for (const text of ['3fff:4f8:1c1c:9a1::1', '3FFF:04F8:1C1C:09A1:0:0:0:1', '3fff:4f8:1c1c:9a1:ffff:ffff:ffff:ffff', '3fff:4f8:1c1c:9a1::81.2.69.1']) {
    assert.equal(addressGroup('ip6', text), '3fff:4f8:1c1c:9a1::/64');
  }
  assert.equal(addressGroup('ip6', '3fff:4f8:1c1c:9a2::1'), '3fff:4f8:1c1c:9a2::/64');
  assert.equal(addressGroup('ip6', '3fff:4f8:1c1c:9a2::1', 56), '3fff:4f8:1c1c:900::/56');
  assert.equal(addressGroup('ip6', '3fff:4f8:1c1c:9a2::1', 48), '3fff:4f8:1c1c:0::/48');
  assert.equal(addressGroup('ip6', '3fff::1'), '3fff:0:0:0::/64');
  assert.equal(addressGroup('ip6', '2000::1'), '2000:0:0:0::/64');
  assert.equal(addressGroup('ip6', '2a00:1450:4001:81b::200e'), '2a00:1450:4001:81b::/64');
  assert.equal(parseRequest(node(1, { ip6: '3FFF:4F8:1C1C:9A1::7' }).body).address, '3fff:4f8:1c1c:9a1::/64');
  assert.equal(loadConfig({}).limits.ipv6PrefixBits, 64);
  assert.equal(loadConfig({ BOND_ADMISSION_IPV6_PREFIX_BITS: '56' }).limits.ipv6PrefixBits, 56);
  assert.equal(loadConfig({ BOND_ADMISSION_IPV6_PREFIX_BITS: '48' }).limits.ipv6PrefixBits, 48);
  assert.equal(loadConfig({ BOND_ADMISSION_IPV6_PREFIX_BITS: '60' }).limits.ipv6PrefixBits, 60);
  assert.deepEqual(startupNotes(loadConfig({})), []);
  assert.deepEqual(startupNotes(loadConfig({ BOND_ADMISSION_IPV6_PREFIX_BITS: '56' })), []);
  // Strict: only the digits of an integer from 48 to 64. Anything else is ignored, and said once at startup.
  for (const bad of ['0', '47', '65', ' 56 ', '56 ', '5.6e1', '56.0', '0x38', '+56', '056', 'abc']) {
    const cfg = loadConfig({ BOND_ADMISSION_IPV6_PREFIX_BITS: bad });
    assert.equal(cfg.limits.ipv6PrefixBits, 64, bad);
    assert.deepEqual(startupNotes(cfg), [`[bond-admission] BOND_ADMISSION_IPV6_PREFIX_BITS=${JSON.stringify(bad)} is not an integer from 48 to 64; using 64`]);
  }

  const h = await harness();
  h.state.peers = [1, 2, 3].map((n) => visible(peerIdOf(n)));
  assert.equal((await h.post(node(1, { ip6: '3fff:4f8:1c1c:9a1::1' }).body)).status, 200);
  // Another node in the same /64, written differently: the same public address.
  assert.equal((await h.post(node(2, { ip6: '3FFF:04F8:1C1C:09A1:0:0:0:2' }).body)).body.error.code, 'ADDRESS_ALREADY_ADMITTED');
  // The same deployment re-asking for a later epoch from another address of its /64 is still a renewal.
  const renewal = await h.post(node(1, { ip6: '3fff:4f8:1c1c:9a1:dead:beef:0:1', epoch: 41 }).body);
  assert.equal(renewal.status, 200);
  await h.close();
});

test('each decision is logged once, with no address, peer id or key', async () => {
  const lines = [];
  const f = fakes();
  const cfg = config();
  const service = createService({ config: cfg, store: createMemoryStore(cfg), runCli: f.runCli, readNode: f.readNode, log: (line) => lines.push(line) });
  const server = http.createServer((req, res) => { service.handle(req, res); });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const post = (body) => fetch(`http://127.0.0.1:${server.address().port}/bond-admission`, { method: 'POST', body: JSON.stringify(body) });
  const a = node(1);
  f.state.peers = [visible(a.peerId)];
  assert.equal((await post(a.body)).status, 200);
  assert.equal((await post(node(2, { ip: '192.168.0.2' }).body)).status, 422);
  server.close();
  assert.deepEqual(lines, [
    `[bond-admission] decision=ADMITTED action=Deposit deployment=${a.summary.deployment_id.slice(0, 8)} epoch=40`,
    '[bond-admission] decision=ADDRESS_NOT_PUBLIC',
  ]);
  for (const secret of ['81.2.69', '192.168', a.peerId, a.summary.server_key]) assert.ok(!lines.join('\n').includes(secret));
});

test('an IPv4 address written as IPv6 is never a separate address', async () => {
  // IPv4-mapped, every spelling: it is that IPv4 address.
  const mapped = ['::ffff:81.2.69.1', '::FFFF:81.2.69.1', '0:0:0:0:0:ffff:81.2.69.1', '0:0:0:0:0:ffff:5102:4501', '::0:ffff:81.2.69.1', '0::ffff:5102:4501', '::ffff:5102:4501', '0000:0000:0000:0000:0000:FFFF:5102:4501'];
  for (const text of mapped) {
    assert.deepEqual(normalizeAddress('ip6', text), { family: 'ip4', address: '81.2.69.1', mapped: true }, text);
    assert.equal(addressGroup('ip6', text), '81.2.69.1', text);
  }
  // The rest of ::/80: IPv4-compatible, unspecified, loopback. Not an address at all.
  const refused = [
    '::81.2.69.1', '::5102:4501', '0:0:0:0:0:0:81.2.69.1', '::', '::1', '0:0:0:0:0:1:5102:4501',
    // Outside global unicast 2000::/3: IPv4-translated, odd low ranges, NAT64 (well-known and local), ULA, link-local, multicast, and above 3fff.
    '::ffff:0:81.2.69.1', '::ffff:0:5102:4501', '::1:0:0:1', '1::1', '64:ff9b::5102:4501', '64:ff9b:1::1', '64:ff9b:1:ffff::1',
    'fc00::1', 'fd12:3456::1', 'fe80::1', 'ff02::1', '1fff:ffff::1', '4000::1', 'e000::1',
  ];
  for (const text of refused) {
    assert.equal(normalizeAddress('ip6', text), null, text);
    assert.throws(() => addressGroup('ip6', text), (error) => error.code === 'ADDRESS_NOT_PUBLIC', text);
  }

  const h = await harness();
  h.state.peers = [1, 2].map((n) => visible(peerIdOf(n)));
  assert.equal((await h.post(node(1).body)).status, 200); // admitted on 81.2.69.1
  for (const text of [...mapped, ...refused]) {
    const res = await h.post(node(2, { ip6: text }).body);
    assert.equal(res.status, 422, text);
    assert.equal(res.body.error.code, 'ADDRESS_NOT_PUBLIC', text);
  }
  await h.close();
});

test('a renewal matches a mark written before prefix counting, and rewrites it', async () => {
  const cfg = config();
  const store = createMemoryStore(cfg);
  const h = await harness({ cfg, store });
  const text = '3fff:4f8:1c1c:9a1::1';
  const a = node(1, { ip6: text, epoch: 41 });
  h.state.peers = [1, 2].map((n) => visible(peerIdOf(n)));
  // What the earlier version stored for this node's first admission (epoch 40): the hash of the address text.
  const legacyKey = `${cfg.prefix}ip:${addressHash(cfg.ipSalt, text)}`;
  const prefixKey = `${cfg.prefix}ip:${addressHash(cfg.ipSalt, '3fff:4f8:1c1c:9a1::/64')}`;
  store._set(`${cfg.prefix}server:${a.summary.server_key}`, `${a.summary.deployment_id}:40`);
  store._set(legacyKey, a.summary.deployment_id, 86400);
  // Another node at that exact legacy address is still refused.
  assert.equal((await h.post(node(2, { ip6: text }).body)).body.error.code, 'ADDRESS_ALREADY_ADMITTED');
  // The same deployment re-asking for a later epoch is a renewal.
  const renewal = await h.post(a.body);
  assert.equal(renewal.status, 200);
  assert.equal((await store.recent())[0].renewal, true);
  assert.ok(store._keys().includes(prefixKey));
  assert.ok(!store._keys().includes(legacyKey));
  // From now on the prefix mark holds the address: another node in the /64 is refused.
  assert.equal((await h.post(node(2, { ip6: '3fff:4f8:1c1c:9a1::2' }).body)).body.error.code, 'ADDRESS_ALREADY_ADMITTED');
  await h.close();
});

test('a legacy renewal never takes over a prefix mark another node holds', async () => {
  const cfg = config();
  const store = createMemoryStore(cfg);
  const h = await harness({ cfg, store });
  h.state.peers = [1, 2, 3].map((n) => visible(peerIdOf(n)));
  const textA = '3fff:4f8:1c1c:9a1::a';
  const a = node(1, { ip6: textA, epoch: 41 });
  const legacyKey = `${cfg.prefix}ip:${addressHash(cfg.ipSalt, textA)}`;
  const prefixKey = `${cfg.prefix}ip:${addressHash(cfg.ipSalt, '3fff:4f8:1c1c:9a1::/64')}`;
  // A was admitted before prefix counting (legacy mark); B, in the same /64, was admitted after and holds the prefix mark.
  const b = node(2, { ip6: '3fff:4f8:1c1c:9a1::b' });
  assert.equal((await h.post(b.body)).status, 200);
  store._set(`${cfg.prefix}server:${a.summary.server_key}`, `${a.summary.deployment_id}:40`);
  store._set(legacyKey, a.summary.deployment_id, 86400);
  // A renews through its legacy mark: admitted, but B keeps the prefix mark and A stays on the legacy one.
  assert.equal((await h.post(a.body)).status, 200);
  assert.equal((await store.recent())[0].renewal, true);
  assert.ok(store._keys().includes(legacyKey));
  assert.ok(store._keys().includes(prefixKey));
  // B can still renew, and so can A again.
  assert.equal((await h.post(node(2, { ip6: '3fff:4f8:1c1c:9a1::b', epoch: 41 }).body)).status, 200);
  assert.equal((await h.post(node(1, { ip6: textA, epoch: 42 }).body)).status, 200);
  // A third node in that /64 is still refused.
  assert.equal((await h.post(node(3, { ip6: '3fff:4f8:1c1c:9a1::c' }).body)).body.error.code, 'ADDRESS_ALREADY_ADMITTED');
  await h.close();
});

test('createNodeReader sends no Sec-Fetch-* headers so core4 OriginGuard admits node reads', async () => {
  let seenSecFetch = null;
  let seenAuth = null;
  const nodeServer = http.createServer((req, res) => {
    seenSecFetch = Object.keys(req.headers).filter((k) => k.startsWith('sec-fetch-'));
    seenAuth = req.headers.authorization;
    if (seenSecFetch.length > 0 && !req.headers.origin) {
      res.writeHead(403, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ ok: false, error: { code: 'ORIGIN_REQUIRED' } }));
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true, data: { height: 50000 } }));
  });
  await new Promise((resolve) => nodeServer.listen(0, '127.0.0.1', resolve));
  try {
    const read = createNodeReader({
      nodeUrl: `http://127.0.0.1:${nodeServer.address().port}`,
      readerToken: 'test-reader-token',
    });
    const data = await read('/network/info');
    assert.deepEqual(data, { height: 50000 });
    assert.deepEqual(seenSecFetch, []);
    assert.equal(seenAuth, 'Bearer test-reader-token');
  } finally {
    await new Promise((resolve) => nodeServer.close(resolve));
  }
});

test('BOND_ADMISSION_GENESIS_HASH + BOND_ADMISSION_MAINNET_BLOCK_ONE + HSM are required on mainnet and omitted on testnet', async () => {
  // 1. Testnet stays unchanged: passes NEITHER --genesis-hash NOR --mainnet-block-one, even if set in env.
  for (const extra of [{}, { BOND_ADMISSION_GENESIS_HASH: GENESIS, BOND_ADMISSION_MAINNET_BLOCK_ONE: BLOCK_ONE }]) {
    const testnetCfg = loadConfig({
      BOND_ADMISSION_ENABLED: 'true',
      WRFCOIN_CHAIN_ID: '888',
      WRFCOIN_NETWORK_ID: 'testnet',
      BOND_ADMISSION_KEY_FILE: '/run/secrets/synthetic-admission.seed',
      BOND_ADMISSION_IP_SALT: 'synthetic-test-salt-0123456789',
      ...extra,
    });
    assert.doesNotThrow(() => validateStartupConfig(testnetCfg));
    const th = await harness({ cfg: testnetCfg });
    try {
      const a = node(1);
      th.state.peers = [visible(a.peerId)];
      const res = await th.post(a.body);
      assert.equal(res.status, 200);
      assert.equal(th.state.calls[0].includes('--genesis-hash'), false);
      assert.equal(th.state.calls[0].includes('--mainnet-block-one'), false);
      assert.equal(th.state.calls[2].includes('--genesis-hash'), false);
      assert.equal(th.state.calls[2].includes('--mainnet-block-one'), false);
      assert.equal(th.state.calls[2].includes('--key-file'), true);
    } finally {
      await th.close();
    }
  }

  // 2. Mainnet (111 / mainnet) refuses startup & HTTP when genesis hash, block-one path, or HSM settings are missing/invalid.
  const baseMainnet = {
    BOND_ADMISSION_ENABLED: 'true',
    BOND_ADMISSION_ALLOW_MAINNET: 'true',
    WRFCOIN_CHAIN_ID: '111',
    WRFCOIN_NETWORK_ID: 'mainnet',
    BOND_ADMISSION_GENESIS_HASH: GENESIS,
    BOND_ADMISSION_MAINNET_BLOCK_ONE: BLOCK_ONE,
    BOND_ADMISSION_PKCS11_MODULE: HSM_MODULE,
    BOND_ADMISSION_HSM_TOKEN_LABEL: 'wrfcoin-bond-mainnet',
    BOND_ADMISSION_HSM_KEY_LABEL: 'bond-admission-111',
    BOND_ADMISSION_HSM_PIN_ENV: 'BOND_HSM_PIN',
    BOND_ADMISSION_IP_SALT: 'synthetic-test-salt-0123456789',
  };
  for (const [override, pattern] of [
    [{ BOND_ADMISSION_GENESIS_HASH: '' }, /BOND_ADMISSION_GENESIS_HASH/],
    [{ BOND_ADMISSION_GENESIS_HASH: 'not-hex' }, /BOND_ADMISSION_GENESIS_HASH/],
    [{ BOND_ADMISSION_MAINNET_BLOCK_ONE: '' }, /BOND_ADMISSION_MAINNET_BLOCK_ONE/],
    [{ BOND_ADMISSION_PKCS11_MODULE: '' }, /BOND_ADMISSION_PKCS11_MODULE/],
    [{ BOND_ADMISSION_HSM_TOKEN_LABEL: '' }, /BOND_ADMISSION_HSM_TOKEN_LABEL/],
    [{ BOND_ADMISSION_HSM_KEY_LABEL: '' }, /BOND_ADMISSION_HSM_KEY_LABEL/],
    [{ BOND_ADMISSION_HSM_PIN_ENV: 'BOND_ADMISSION_IP_SALT' }, /BOND_ADMISSION_HSM_PIN_ENV/],
    [{ BOND_ADMISSION_HSM_PIN_ENV: 'bad-name' }, /BOND_ADMISSION_HSM_PIN_ENV/],
  ]) {
    const mainnetBad = loadConfig({ ...baseMainnet, ...override });
    assert.throws(() => validateStartupConfig(mainnetBad), pattern);
    const bh = await harness({ cfg: mainnetBad });
    try {
      const res = await bh.post(node(1).body);
      assert.equal(res.status, 503);
      assert.equal(res.body.error.code, 'ADMISSION_UNAVAILABLE');
      assert.equal(bh.state.calls.length, 0);
    } finally {
      await bh.close();
    }
  }

  // Real process startup check: spawning server.js on mainnet 111 without BOND_ADMISSION_GENESIS_HASH or BLOCK_ONE exits non-zero.
  for (const envExtra of [
    {},
    { BOND_ADMISSION_GENESIS_HASH: GENESIS },
  ]) {
    const proc = spawnSync(process.execPath, [path.join(__dirname, 'server.js')], {
      encoding: 'utf8',
      timeout: 5000,
      env: {
        PATH: process.env.PATH,
        HOME: process.env.HOME,
        WRFCOIN_CHAIN_ID: '111',
        WRFCOIN_NETWORK_ID: 'mainnet',
        BOND_ADMISSION_ALLOW_MAINNET: 'true',
        BOND_ADMISSION_ENABLED: 'false',
        ...envExtra,
      },
    });
    assert.notEqual(proc.status, 0);
    assert.match(proc.stderr, /BOND_ADMISSION_(GENESIS_HASH|MAINNET_BLOCK_ONE)/);
  }

  // 3. cliEnv forwards ONLY PATH, HOME and the named PIN env var (never service secrets or forbidden names).
  const envOut = cliEnv(
    { PATH: '/usr/bin', HOME: '/home/x', BOND_HSM_PIN: 'pin-val', BOND_ADMISSION_IP_SALT: 'salt', REDIS_URL: 'r', BOND_ADMISSION_READER_TOKEN: 't' },
    ['BOND_HSM_PIN', 'BOND_ADMISSION_IP_SALT', 'REDIS_URL'],
  );
  assert.deepEqual(envOut, { PATH: '/usr/bin', HOME: '/home/x', BOND_HSM_PIN: 'pin-val' });

  // 4. Clap parity check: passing --genesis-hash without --mainnet-block-one fails the real clap rule.
  assert.throws(
    () => validateBondAdmitClapArgs(['node', 'bond', 'admit', '--transaction-file', '/tmp/a', '--chain-id', '111', '--network-id', 'mainnet', '--genesis-hash', GENESIS]),
    /--genesis-hash requires --mainnet-block-one/,
  );

  // If a sibling core4 checkout is present (workstation / cross-repo CI), assert our clap schema matches core4 Rust source verbatim.
  const core4Dir = process.env.CORE4_DIR || path.resolve(__dirname, '../../../../core4');
  const admitRs = path.join(core4Dir, 'tools/cli/WrfcoinCLI/src/commands/node_bond_admit.rs');
  const hsmRs = path.join(core4Dir, 'tools/cli/WrfcoinCLI/src/commands/hsm_args.rs');
  if (fs.existsSync(admitRs) && fs.existsSync(hsmRs)) {
    const admitSrc = fs.readFileSync(admitRs, 'utf8');
    const hsmSrc = fs.readFileSync(hsmRs, 'utf8');
    assert.match(admitSrc, /#\[clap\(long,\s*requires\s*=\s*"genesis_hash"\)\]\s*pub mainnet_block_one/);
    assert.match(admitSrc, /#\[clap\(long,\s*requires\s*=\s*"mainnet_block_one"\)\]\s*pub genesis_hash/);
    assert.match(admitSrc, /conflicts_with_all\s*=\s*\["pkcs11_module",\s*"token_label",\s*"key_label",\s*"pin_env"\]/);
    for (const field of ['pub pkcs11_module', 'pub token_label', 'pub key_label', 'pub pin_env']) {
      assert.ok(hsmSrc.includes(field), `core4 hsm_args.rs missing ${field}`);
    }
  }

  // 5. Mainnet refuses a CLI summary whose genesis_hash differs from BOND_ADMISSION_GENESIS_HASH.
  const otherGenesis = 'cd'.repeat(32);
  const mainnetMismatch = loadConfig(baseMainnet);
  const mmh = await harness({ cfg: mainnetMismatch });
  try {
    const a = node(3);
    a.summary.chain_id = '111';
    a.summary.network_id = 'mainnet';
    a.summary.genesis_hash = otherGenesis;
    a.body.peerSignature = crypto.sign(null, admissionPeerMessage({
      chainId: '111', networkId: 'mainnet', authorizationHash: a.summary.authorization_hash, multiaddr: a.body.multiaddr,
    }), seedKey(3)).toString('hex');
    mmh.state.peers = [visible(a.peerId)];
    const res = await mmh.post(a.body);
    assert.equal(res.status, 503);
    assert.equal(res.body.error.code, 'ADMISSION_UNAVAILABLE');
  } finally {
    await mmh.close();
  }
});
