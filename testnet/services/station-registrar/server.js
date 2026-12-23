'use strict';

// Station registrar service (design: STATION_REGISTRAR.md). Default OFF.
//
// A phone owner asks for their station to be registered on chain. The service
// checks the request against the chain's own registrar limits and the
// off-chain abuse limits, holds it for 24 h, and only then has the core4 CLI
// sign it with the online `station_registrar_key` key and submits it, at most
// one per block.
//
// This process never holds key material. The CLI reads the key file
// (STATION_REGISTRAR_KEY_FILE, provisioned by the operator, mode 0600) only on
// the final sign call, after every rule passed. The service never generates,
// copies, prints or logs a key. The chain refuses every registrar
// registration until Tony pins the keys in a release and schedules
// `station_registrar_key`.

const http = require('node:http');
const https = require('node:https');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const net = require('node:net');
const { execFile } = require('node:child_process');
const policy = require('./policy');
const { createFileStore } = require('./store');

const MAX_BODY_BYTES = 8 * 1024;
// An Alertmanager POST is given up after this long, whatever the connection does.
const ALERT_DEADLINE_MS = 5000;
const HEX64 = /^[0-9a-f]{64}$/;
const ENV_NAME = /^[A-Z_][A-Z0-9_]*$/;
const DEFAULT_HSM_PIN_ENV = 'WRFCOIN_HSM_PIN';
const FORBIDDEN_PIN_ENVS = new Set([
  'STATION_REGISTRAR_NODE_TOKEN',
  'WRFCOIN_REGISTRAR_TOKEN',
  'STATION_REGISTRAR_IP_SALT',
  'STATION_REGISTRAR_WEB_SHARED_SECRET',
]);
const STATION_ID = /^mob-[0-9a-f]{32}$/;
const FEATURE = 'station_registrar_key';
// Website stations (core4 `station_registrar_web_v1`), behind their own switch.
const WEB_FEATURE = 'station_registrar_web_v1';
const WEB_SIGNATURE_HEADER = 'x-registrar-web-signature';
// How many held records one release step looks at past blocked ones.
const MAX_CANDIDATES_PER_TICK = 25;
// From this feature a registration needs integer coordinates; the CLI
// contract below does not build them yet, so the service stops rather than
// sign a registration the chain would apply as nothing.
const UNSUPPORTED_FEATURES = ['station_coordinates_fixed_point'];
// How long a request may reuse the chain head and the station counts read by
// an earlier request or tick. A request never makes those reads itself while
// one this young is at hand; the release loop always reads them fresh.
const READ_CACHE_MAX_MS = 30 * 1000;
// Station ids already known to be registered or to have owner history. Both
// are permanent on chain, so they are remembered rather than re-read.
const NOT_NEW_MEMORY = 10000;

class RegistrarError extends Error {
  constructor(status, code, message, extra = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

function int(value, fallback, min, max) {
  if (value === undefined || value === '') return fallback;
  if (!/^\d+$/.test(String(value))) return fallback;
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= min && n <= max ? n : fallback;
}

// The governance public keys (hex, comma-separated), lowercase. One entry that
// is not a key makes the whole list unusable: a mistyped key matches nothing.
function publicKeyList(value) {
  const keys = (value || '').split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);
  return keys.every((key) => HEX64.test(key)) ? keys : [];
}

function loadConfig(env = process.env) {
  return {
    enabled: env.STATION_REGISTRAR_ENABLED === 'true',
    stopFile: env.STATION_REGISTRAR_STOP_FILE || '',
    chainId: env.WRFCOIN_CHAIN_ID || '',
    networkId: env.WRFCOIN_NETWORK_ID || '',
    allowMainnet: env.STATION_REGISTRAR_ALLOW_MAINNET === 'true',
    genesisHash: (env.STATION_REGISTRAR_GENESIS_HASH || '').toLowerCase(),
    mainnetBlockOne: (env.STATION_REGISTRAR_MAINNET_BLOCK_ONE || '').trim(),
    governanceKeys: publicKeyList(env.STATION_REGISTRAR_GOVERNANCE_KEYS),
    cli: env.STATION_REGISTRAR_CLI || 'wrfcoin',
    keyFile: env.STATION_REGISTRAR_KEY_FILE || '',
    hsmModule: (env.STATION_REGISTRAR_PKCS11_MODULE || '').trim(),
    hsmTokenLabel: (env.STATION_REGISTRAR_HSM_TOKEN_LABEL || '').trim(),
    hsmKeyLabel: (env.STATION_REGISTRAR_HSM_KEY_LABEL || '').trim(),
    hsmPinEnv: (env.STATION_REGISTRAR_HSM_PIN_ENV || DEFAULT_HSM_PIN_ENV).trim(),
    stateFile: env.STATION_REGISTRAR_STATE_FILE || '',
    nodeUrl: (env.STATION_REGISTRAR_NODE_URL || 'http://127.0.0.1:8556').replace(/\/+$/, ''),
    nodeToken: env.STATION_REGISTRAR_NODE_TOKEN || '',
    ipSalt: env.STATION_REGISTRAR_IP_SALT || '',
    trustedProxies: (env.STATION_REGISTRAR_TRUSTED_PROXIES || '').split(',').map((s) => s.trim()).filter(Boolean),
    port: int(env.PORT, 8095, 1, 65535),
    // Where the daily-total alert goes (Alertmanager's API; it routes
    // severity=critical to the ntfy receiver). Empty: no alert is sent.
    alertmanagerUrl: (env.STATION_REGISTRAR_ALERTMANAGER_URL || '').replace(/\/+$/, ''),
    softCeiling: int(env.STATION_REGISTRAR_SOFT_CEILING, policy.CHAIN_PHONE_CEILING, 1, policy.CHAIN_PHONE_CEILING),
    tickSeconds: int(env.STATION_REGISTRAR_TICK_SECONDS, 30, 5, 3600),
    // Maximum seconds since the last healthy release tick before GET /health
    // answers 503. 0 derives max(tickSeconds * 3, 90).
    healthMaxTickAgeSeconds: int(env.STATION_REGISTRAR_HEALTH_MAX_TICK_AGE_SECONDS, 0, 0, 86400),
    confirmBlocks: int(env.STATION_REGISTRAR_CONFIRM_BLOCKS, 6, 1, 1000),
    retentionSeconds: int(env.STATION_REGISTRAR_RETENTION_SECONDS, 30 * policy.DAY_SECONDS, policy.DAY_SECONDS, 365 * policy.DAY_SECONDS),
    limits: {
      dailyTotal: int(env.STATION_REGISTRAR_DAILY_TOTAL, 20, 1, 100),
      dailyPerIp: int(env.STATION_REGISTRAR_DAILY_PER_IP, 3, 1, 100),
      dailyPerCell: int(env.STATION_REGISTRAR_DAILY_PER_CELL, 3, 1, 100),
      holdSeconds: int(env.STATION_REGISTRAR_HOLD_SECONDS, policy.DAY_SECONDS, 3600, 7 * policy.DAY_SECONDS),
    },
    // Website stations: OFF unless STATION_REGISTRAR_WEB_ENABLED=true AND the
    // backend's shared secret is set. Their own limits, counted apart from phones.
    webEnabled: env.STATION_REGISTRAR_WEB_ENABLED === 'true',
    webSharedSecret: env.STATION_REGISTRAR_WEB_SHARED_SECRET || '',
    webSoftCeiling: int(env.STATION_REGISTRAR_WEB_SOFT_CEILING, policy.CHAIN_WEB_CEILING, 1, policy.CHAIN_WEB_CEILING),
    webPerOwner: int(env.STATION_REGISTRAR_WEB_PER_OWNER, policy.CHAIN_WEB_PER_OWNER, 1, policy.CHAIN_WEB_PER_OWNER),
    webLimits: {
      dailyTotal: int(env.STATION_REGISTRAR_WEB_DAILY_TOTAL, 20, 1, 100),
      dailyPerIp: int(env.STATION_REGISTRAR_WEB_DAILY_PER_IP, 3, 1, 100),
      dailyPerCell: int(env.STATION_REGISTRAR_WEB_DAILY_PER_CELL, 3, 1, 100),
      dailyPerOwner: int(env.STATION_REGISTRAR_WEB_DAILY_PER_OWNER, 2, 1, 100),
      holdSeconds: int(env.STATION_REGISTRAR_WEB_HOLD_SECONDS, policy.DAY_SECONDS, 3600, 7 * policy.DAY_SECONDS),
    },
  };
}

// --- client address --------------------------------------------------------

function normalizeIp(address) {
  if (typeof address !== 'string') return null;
  const bare = address.replace(/^::ffff:(?=\d+\.\d+\.\d+\.\d+$)/i, '');
  return net.isIP(bare) ? bare.toLowerCase() : null;
}

// The limit key for an address: the IPv4 address, or the /48 an IPv6 address
// sits in. One home gets a whole /64 and a free tunnel broker hands out a
// whole /48, so counting per address or per /64 stops nothing.
function ipLimitKey(address) {
  if (net.isIP(address) === 4) return address;
  const groups = expandIpv6(address);
  // An IPv4-mapped address in any spelling counts as that IPv4 address.
  if (groups.slice(0, 5).every((g) => g === '0000') && groups[5] === 'ffff') {
    return [groups[6], groups[7]].flatMap((g) => [parseInt(g.slice(0, 2), 16), parseInt(g.slice(2), 16)]).join('.');
  }
  return `${groups.slice(0, 3).join(':')}::/48`;
}

// Eight 4-digit lowercase groups. An embedded dotted IPv4 tail
// ('2001:db8::192.0.2.1') becomes its two hex groups first, so every textual
// form of one address expands the same way.
function expandIpv6(input) {
  let address = input.toLowerCase();
  const dotted = address.match(/^(.*:)(\d+)\.(\d+)\.(\d+)\.(\d+)$/);
  if (dotted) {
    const [a, b, c, d] = dotted.slice(2).map(Number);
    address = `${dotted[1]}${((a << 8) | b).toString(16)}:${((c << 8) | d).toString(16)}`;
  }
  const [head, tail = ''] = address.split('::');
  const a = head ? head.split(':') : [];
  const b = tail ? tail.split(':') : [];
  const fill = address.includes('::') ? Array(8 - a.length - b.length).fill('0') : [];
  return [...a, ...fill, ...b].map((group) => group.padStart(4, '0'));
}

// The visitor's address. Behind the public edge it is the single value the edge
// writes into X-Forwarded-For, trusted only from a listed proxy address.
function clientAddress(req, trustedProxies) {
  const peer = normalizeIp(req.socket?.remoteAddress);
  if (!peer) return null;
  if (!trustedProxies.includes(peer)) return peer;
  const forwarded = req.headers['x-forwarded-for'];
  if (typeof forwarded !== 'string' || forwarded.includes(',')) return null;
  return normalizeIp(forwarded.trim());
}

function ipHash(salt, address) {
  return crypto.createHmac('sha256', salt).update(ipLimitKey(address)).digest('hex');
}

// --- the core4 CLI ---------------------------------------------------------

function isValidPinEnvName(name) {
  return typeof name === 'string' && ENV_NAME.test(name) && !FORBIDDEN_PIN_ENVS.has(name);
}

// The CLI gets PATH and HOME only (plus the named HSM PIN env var on mainnet):
// never this service's token, web shared secret or salt.
function cliEnv(env = process.env, extraNames = []) {
  const out = {};
  const allow = ['PATH', 'HOME'];
  for (const name of extraNames) {
    if (isValidPinEnvName(name)) allow.push(name);
  }
  for (const name of allow) if (env[name]) out[name] = env[name];
  return out;
}

function parseCliOutput(stdout) {
  let envelope;
  try {
    envelope = JSON.parse(String(stdout).trim().split('\n').pop());
  } catch (_error) {
    return { ok: false, message: 'CLI output unreadable' };
  }
  if (envelope && envelope.ok === true) return { ok: true, data: envelope.data };
  const message = envelope?.error?.message;
  return { ok: false, message: typeof message === 'string' ? message.slice(0, 300) : 'CLI refused' };
}

// Why signing failed, for the log. The CLI's own text can quote the row (a
// station id, an address, a position), so only these fixed phrases are written.
const SIGN_FAILURES = [
  'no governance allowlist',
  'governance allowlist:',
  'this key is a governance key',
  'not a station registrar key pinned',
  'does not match block-one',
  'pins no station registrar key',
  'PIN LOGIN FAILED',
  'PKCS#11',
  'cannot write artifact',
  'CLI output unreadable',
];

function signFailure(result) {
  if (result.ok) return 'unexpected answer';
  return SIGN_FAILURES.find((phrase) => String(result.message).includes(phrase))
    || 'another reason; run the CLI by hand to see it';
}

function createCliRunner(cli, { timeoutMs = 60000, extraEnv = [] } = {}) {
  return (args) => new Promise((resolve) => {
    execFile(cli, ['--json', ...args], { env: cliEnv(process.env, extraEnv), timeout: timeoutMs, maxBuffer: 512 * 1024 }, (error, stdout) => {
      const parsed = parseCliOutput(stdout || '');
      if (!error && parsed.ok) return resolve(parsed);
      resolve(parsed.ok ? { ok: false, message: 'CLI failed' } : parsed);
    });
  });
}

// --- the node --------------------------------------------------------------

function createNodeClient({ nodeUrl, nodeToken }) {
  // Use node:http(s) directly rather than Node's global fetch() (undici), which
  // injects `Sec-Fetch-Mode: cors` and triggers core4's #2136 OriginGuard
  // (403 ORIGIN_REQUIRED) on server-to-node admin routes.
  const MAX_RESPONSE_BYTES = 4 * 1024 * 1024;
  function request(method, route, body) {
    return new Promise((resolve, reject) => {
      const target = new URL(`${nodeUrl}${route}`);
      const transport = target.protocol === 'https:' ? https : target.protocol === 'http:' ? http : null;
      if (!transport) return reject(new Error(`unsupported nodeUrl protocol: ${target.protocol}`));
      const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
      const headers = nodeToken ? { Authorization: `Bearer ${nodeToken}` } : {};
      if (payload !== null) {
        headers['content-type'] = 'application/json';
        headers['content-length'] = String(payload.length);
      }
      const req = transport.request(target, { method, headers }, (res) => {
        const chunks = [];
        let size = 0;
        res.on('data', (chunk) => {
          size += chunk.length;
          if (size > MAX_RESPONSE_BYTES) {
            res.destroy();
            req.destroy();
            reject(new Error('node answer too large'));
            return;
          }
          chunks.push(chunk);
        });
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          let parsed = null;
          try {
            parsed = text ? JSON.parse(text) : null;
          } catch (_error) {
            parsed = null;
          }
          resolve({ status: res.statusCode || 0, body: parsed });
        });
        res.on('error', reject);
      });
      req.setTimeout(10000, () => req.destroy(new Error('node request timed out')));
      req.on('error', reject);
      if (payload !== null) req.write(payload);
      req.end();
    });
  }
  return {
    get: (route) => request('GET', route),
    post: (route, body) => request('POST', route, body),
  };
}

function unwrap(body) {
  return body && typeof body === 'object' && 'data' in body ? body.data : body;
}

// --- the service -----------------------------------------------------------

function createService({
  config, store, runCli, node, now = () => Date.now(), alert = async () => {}, alertDeadlineMs = 2 * ALERT_DEADLINE_MS,
}) {
  const seconds = () => Math.floor(now() / 1000);
  const startedAt = seconds();
  const maxTickAgeSeconds = config.healthMaxTickAgeSeconds > 0
    ? config.healthMaxTickAgeSeconds
    : Math.max(config.tickSeconds * 3, 90);
  let lastTick = null;
  let lastOkTickAt = null;
  let ticking = false;
  // Per kind: where the last full scan of blocked records stopped, so the next
  // tick looks at the records behind them (see tick()).
  const scanCursor = { phone: null, web: null };

  function stopped() {
    if (!config.enabled) return true;
    return Boolean(config.stopFile) && fs.existsSync(config.stopFile);
  }

  // The service is only ever reached through the backend proxy. With no trusted
  // proxy every request would be keyed on the proxy's own address, so the
  // per-address limit would become one shared limit for everyone: refuse instead.
  function configured() {
    const isMainnet = config.networkId === 'mainnet';
    const networkAllowed = config.networkId === 'testnet'
      || (isMainnet && config.allowMainnet);
    const chainIdAllowed = isMainnet
      ? config.chainId === '111' && config.genesisHash !== '0'.repeat(64)
      : config.chainId !== '111' && /^[0-9A-Za-z_-]{1,32}$/.test(config.chainId);
    const signerAllowed = isMainnet
      ? Boolean(
          config.mainnetBlockOne
          && config.hsmModule
          && config.hsmTokenLabel
          && config.hsmKeyLabel
          && isValidPinEnvName(config.hsmPinEnv)
          && !config.webEnabled
        )
      : Boolean(config.keyFile);
    return Boolean(chainIdAllowed && networkAllowed && HEX64.test(config.genesisHash)
      && signerAllowed && config.stateFile && config.nodeToken && config.ipSalt.length >= 16
      && config.trustedProxies.length > 0 && config.governanceKeys.length > 0);
  }

  // The CLI compares this chain's registrar keys with the governance keys: a
  // registrar key must never be one of them. It reads no private key. Nothing
  // is accepted or signed until it has passed. Neither side changes while this
  // process runs, so a pass is kept; after a refusal the release loop asks
  // again, requests do not.
  let keyCheck = 'unchecked';
  let keyCheckRun = null;

  function checkKeys({ retry = false } = {}) {
    if (keyCheck === 'ok' || (keyCheck === 'refused' && !retry)) return Promise.resolve(keyCheck === 'ok');
    if (!keyCheckRun) {
      keyCheckRun = runKeyCheck().finally(() => { keyCheckRun = null; });
    }
    return keyCheckRun;
  }

  async function runKeyCheck() {
    const args = ['station', 'registrar-keys', '--chain-id', config.chainId, '--network-id', config.networkId,
      '--genesis-hash', config.genesisHash, ...allowlistArgs()];
    if (config.networkId === 'mainnet') args.push('--mainnet-block-one', config.mainnetBlockOne);
    let result;
    try {
      result = await runCli(args);
    } catch (_error) {
      result = { ok: false, message: 'CLI failed' };
    }
    const keys = result.ok ? result.data?.registrar_keys : null;
    const passed = Array.isArray(keys) && keys.length > 0
      && keys.every((key) => HEX64.test(key) && !config.governanceKeys.includes(key));
    keyCheck = passed ? 'ok' : 'refused';
    if (!passed) {
      // This command gets no request data, so its text is safe to log.
      console.error('[station-registrar] key check refused:', result.ok ? 'unexpected answer' : result.message);
    }
    return passed;
  }

  function allowlistArgs() {
    return ['--allowlist', config.governanceKeys.join(',')];
  }

  async function assertKeysChecked() {
    if (!await checkKeys()) {
      throw new RegistrarError(503, 'REGISTRAR_UNAVAILABLE', 'Station registration is not configured');
    }
  }

  function unavailable(message) {
    return new RegistrarError(503, 'REGISTRAR_CHAIN_UNAVAILABLE', message);
  }

  async function readJson(route) {
    const { status, body } = await node.get(route);
    return { status, data: unwrap(body) };
  }

  // One-tick memory of the node reads every request would otherwise repeat.
  const cacheMs = Math.min(config.tickSeconds * 1000, READ_CACHE_MAX_MS);
  // Request-side reads that are already under way are shared: a burst on a
  // cold cache makes one read, not one per request, but only while the shared
  // read is younger than the cache window; past it a new read starts. A fresh
  // read (the release loop) never joins one and always reads for itself.
  // Every read takes the next sequence number when it starts, and it only
  // replaces the cached value if it started after the one cached, so an older
  // read finishing late never overwrites a newer one (even in the same ms).
  const cache = { head: null, counts: null };
  const inflight = { head: null, counts: null };
  const notNew = new Map();
  let readSeq = 0;
  const young = (entry) => entry && now() - entry.at >= 0 && now() - entry.at < cacheMs;

  function startRead() {
    readSeq += 1;
    return { seq: readSeq, at: now() };
  }

  function remember(key, started, value) {
    if (!cache[key] || started.seq > cache[key].seq) cache[key] = { ...started, value };
  }

  function shared(key, read) {
    if (young(inflight[key])) return inflight[key].pending;
    const entry = { at: now(), pending: null };
    entry.pending = read().finally(() => {
      if (inflight[key] === entry) inflight[key] = null;
    });
    inflight[key] = entry;
    return entry.pending;
  }

  async function readHead(fresh) {
    if (fresh) return readHeadNow();
    if (young(cache.head)) return cache.head.value;
    return shared('head', readHeadNow);
  }

  async function readHeadNow() {
    const started = startRead();
    let info;
    let pending;
    try {
      info = await readJson('/network/info');
      pending = await readJson('/transactions/oracle/pending?limit=1');
    } catch (_error) {
      throw unavailable('The service cannot read the chain right now; try later');
    }
    const height = Number(info.data?.chain_height ?? info.data?.height);
    const features = pending.data?.active_features;
    if (info.status !== 200 || pending.status !== 200 || !Number.isSafeInteger(height) || height < 1
      || !Array.isArray(features)) {
      throw unavailable('The service cannot read the chain right now; try later');
    }
    const value = { info: info.data, height, features };
    remember('head', started, value);
    return value;
  }

  // Chain identity, height and the features that decide whether a registrar
  // registration can apply at all.
  async function chainHead({ web = false, fresh = false } = {}) {
    const { info, height, features } = await readHead(fresh);
    const nodeNetworkId = config.networkId === 'mainnet'
      ? info?.network_id
      : (info?.network_id ?? config.networkId);
    // Rehearsal and production have the same 111/mainnet labels. Require
    // the independently pinned block-one hash on every Mainnet head check.
    const wrongInstance = config.networkId === 'mainnet' && (
      info?.chain_id !== config.chainId || typeof info.genesis_hash !== 'string'
      || info.genesis_hash.replace(/^0x/, '').toLowerCase() !== config.genesisHash
    );
    if (wrongInstance || String(info?.chain_id) !== config.chainId
      || typeof nodeNetworkId !== 'string' || nodeNetworkId !== config.networkId) {
      throw new RegistrarError(503, 'REGISTRAR_WRONG_CHAIN', 'The node is on another chain');
    }
    if (!features.includes(FEATURE)) {
      throw new RegistrarError(503, 'REGISTRAR_NOT_ACTIVE', 'Registrar registration is not active on this chain yet');
    }
    if (web && !features.includes(WEB_FEATURE)) {
      throw new RegistrarError(503, 'REGISTRAR_WEB_NOT_ACTIVE', 'Website station registration is not active on this chain yet');
    }
    if (UNSUPPORTED_FEATURES.some((name) => features.includes(name))) {
      throw new RegistrarError(503, 'REGISTRAR_FORMAT_UNSUPPORTED', 'The chain needs a registration form this service does not build yet');
    }
    // Whether website registration is active, from this same read.
    return { height, webActive: features.includes(WEB_FEATURE) };
  }

  // Is the station new on chain? Not in the registry and owner-ledger nonce 0.
  async function stationState(stationId) {
    const known = notNew.get(stationId);
    if (known) return known;
    const state = await readStationState(stationId);
    if (state.registered || state.nonce !== 0) {
      if (notNew.size >= NOT_NEW_MEMORY) notNew.delete(notNew.keys().next().value);
      notNew.set(stationId, state);
    }
    return state;
  }

  async function readStationState(stationId) {
    let reg;
    let ledger;
    try {
      reg = await readJson(`/transactions/station/registrations/${stationId}`);
      ledger = await readJson(`/transactions/station/registrations/${stationId}/owner-ledger`);
    } catch (_error) {
      throw unavailable('The service cannot read the station registry right now; try later');
    }
    if (reg.status === 200) return { registered: true };
    if (reg.status !== 404) throw unavailable('The service cannot read the station registry right now; try later');
    if (ledger.status === 404) return { registered: false, nonce: 0 };
    const nonce = ledger.data?.owner_ledger?.owner_nonce;
    if (ledger.status !== 200 || !Number.isSafeInteger(nonce) || nonce < 0) {
      throw unavailable('The service cannot read the owner ledger right now; try later');
    }
    return { registered: false, nonce };
  }

  // Active stations in the registry, by class. The chain's own counts also
  // leave out owner-suspended stations, so these are never below the chain's:
  // stopping here is never later than the chain would. `owner` (website only)
  // also counts that owner's active website stations.
  // `counts` (the release loop): an already-read list, used as it is. Otherwise
  // the cached list, or one shared read.
  async function stationCounts(owner = null, { counts = null } = {}) {
    let value = counts;
    if (!value) value = young(cache.counts) ? cache.counts.value : await shared('counts', readStationCounts);
    const { phone, web, webByOwner } = value;
    return { phone, web, webOwner: owner ? webByOwner.get(String(owner).toLowerCase()) || 0 : 0 };
  }

  async function readStationCounts() {
    const started = startRead();
    const counts = await readStationList();
    remember('counts', started, counts);
    return counts;
  }

  async function readStationList() {
    const counts = { phone: 0, web: 0, webByOwner: new Map() };
    let after = '';
    for (let page = 0; page < 100; page += 1) {
      let answer;
      try {
        answer = await readJson(`/transactions/station/registrations?limit=1000${after ? `&after=${encodeURIComponent(after)}` : ''}`);
      } catch (_error) {
        throw unavailable('The service cannot read the station list right now; try later');
      }
      const rows = answer.data?.stations;
      if (answer.status !== 200 || !Array.isArray(rows)) throw unavailable('The service cannot read the station list right now; try later');
      for (const s of rows) {
        if (s?.is_active !== true) continue;
        const stationClass = policy.listedStationClass(s);
        if (stationClass === 'phone') counts.phone += 1;
        if (stationClass === 'web') {
          counts.web += 1;
          if (typeof s.owner_address === 'string') {
            const listedOwner = s.owner_address.toLowerCase().replace(/^wrf/, '0x');
            counts.webByOwner.set(listedOwner, (counts.webByOwner.get(listedOwner) || 0) + 1);
          }
        }
      }
      if (answer.data.has_more !== true) return counts;
      after = answer.data.next_cursor;
      if (typeof after !== 'string' || !after) throw unavailable('The station list could not be paged');
    }
    throw unavailable('The station list is longer than this service reads');
  }

  async function assertBelowCeiling(record = null, { counts: given = null } = {}) {
    if (record && policy.kindOf(record) === 'web') {
      const owner = record.owner || record.row?.owner_address;
      const counts = await stationCounts(owner, { counts: given });
      if (counts.web >= config.webSoftCeiling) {
        throw new RegistrarError(409, 'REGISTRAR_CEILING', 'The testnet website station ceiling is reached; no new website stations for now', {
          webStations: counts.web, ceiling: config.webSoftCeiling,
        });
      }
      if (counts.webOwner >= config.webPerOwner) {
        throw new RegistrarError(409, 'REGISTRAR_OWNER_LIMIT', 'This wallet has the most website stations allowed');
      }
      return;
    }
    const count = (await stationCounts(null, { counts: given })).phone;
    if (count >= config.softCeiling) {
      throw new RegistrarError(409, 'REGISTRAR_CEILING', `The ${config.networkId} phone station ceiling is reached. No new phone stations for now.`, {
        phoneStations: count, ceiling: config.softCeiling,
      });
    }
  }

  async function withDir(fn) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'station-registrar-'));
    try {
      return await fn(dir);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  function cliArgs(file, kind = 'phone') {
    const args = ['station', 'registrar-sign', '--row-file', file, '--chain-id', config.chainId,
      '--network-id', config.networkId, '--genesis-hash', config.genesisHash, '--expected-nonce', '0'];
    if (config.networkId === 'mainnet') args.push('--mainnet-block-one', config.mainnetBlockOne);
    return kind === 'web' ? [...args, '--web'] : args;
  }

  function signerArgs() {
    if (config.networkId === 'mainnet') {
      return [
        '--pkcs11-module', config.hsmModule,
        '--token-label', config.hsmTokenLabel,
        '--key-label', config.hsmKeyLabel,
        '--pin-env', config.hsmPinEnv,
        ...allowlistArgs(),
      ];
    }
    return ['--key-file', config.keyFile, ...allowlistArgs()];
  }

  // Keyless: the CLI checks the owner proof and the registrar shape exactly as
  // the chain will. No key file is read.
  async function checkRow(row, kind = 'phone') {
    return withDir(async (dir) => {
      const file = path.join(dir, 'row.json');
      fs.writeFileSync(file, JSON.stringify(row), { mode: 0o600 });
      const result = await runCli([...cliArgs(file, kind), '--check']);
      if (!result.ok) throw new RegistrarError(422, 'REGISTRATION_REFUSED', result.message);
      if (result.data?.station_id !== row.station_id || result.data?.owner_proof !== 'valid') {
        throw new RegistrarError(503, 'REGISTRAR_UNAVAILABLE', 'The registration check returned an unexpected answer');
      }
    });
  }

  function assertOwnerProof(row) {
    const refusal = policy.ownerProofRefusal(row, config.chainId, config.networkId);
    if (refusal) throw new RegistrarError(422, 'REGISTRATION_REFUSED', refusal);
  }

  // The daily limits. Run read-only on a snapshot before any node read, and
  // again inside the store transaction, which is the one that decides.
  function assertWithinLimits(limits, records, entry, at) {
    const code = policy.limitRefusal(limits, records, entry, at);
    if (!code) return;
    const status = ['ALREADY_REQUESTED', 'DUPLICATE_DEVICE'].includes(code) ? 409 : 429;
    let message = `Registration is refused by the ${config.networkId} limits. Try later.`;
    if (code === 'ALREADY_REQUESTED') message = 'This station was already requested';
    if (status === 409 && policy.kindOf(entry) === 'web') message = 'This station or device was already requested';
    throw new RegistrarError(status, code, message, {
      retryAfterSeconds: policy.limitRetryAfter(code, records, entry, at),
    });
  }

  async function request(body, address) {
    if (stopped()) throw new RegistrarError(503, 'REGISTRAR_STOPPED', 'Station registration is paused');
    if (!configured()) throw new RegistrarError(503, 'REGISTRAR_UNAVAILABLE', 'Station registration is not configured');
    await assertKeysChecked();
    if (!address) throw new RegistrarError(400, 'CLIENT_ADDRESS_UNKNOWN', 'The service could not tell where the request came from');
    const refusal = policy.shapeRefusal(body);
    if (refusal) throw new RegistrarError(422, 'REGISTRATION_REFUSED', refusal);
    const row = Object.fromEntries(policy.ROW_KEYS.map((key) => [key, body[key]]));
    // Everything that needs no I/O comes first, so a request that would be
    // refused anyway costs no node read and no CLI process.
    assertOwnerProof(row);
    const entry = {
      stationId: row.station_id,
      ipHash: ipHash(config.ipSalt, address),
      cell: policy.cellOf(row.latitude, row.longitude),
    };
    const checkedAt = seconds();
    assertWithinLimits(config.limits, store.snapshot(checkedAt), entry, checkedAt);

    await chainHead();
    const station = await stationState(row.station_id);
    if (station.registered) throw new RegistrarError(409, 'STATION_ALREADY_REGISTERED', 'This station is already on chain');
    if (station.nonce !== 0) throw new RegistrarError(409, 'STATION_NOT_NEW', 'This station has owner history; the registrar registers new stations only');
    await assertBelowCeiling();
    await checkRow(row);

    const at = seconds();
    return store.transact(at, (records) => {
      assertWithinLimits(config.limits, records, entry, at);
      const releaseAt = at + config.limits.holdSeconds;
      records.push({ ...entry, acceptedAt: at, releaseAt, status: 'held', row, updatedAt: at });
      return { stationId: row.station_id, status: 'held', releaseAt: new Date(releaseAt * 1000).toISOString() };
    });
  }

  function webConfigured() {
    return configured() && config.webSharedSecret.length >= 32;
  }

  // The backend's request for a WEBSITE station. The backend has already shown,
  // with the owner's own brand account, that the device is theirs and reporting,
  // and that the device was never registered before; the HMAC over the exact
  // body is how this service knows the request came through that check.
  async function webRequest(rawBody, signature, address) {
    if (stopped()) throw new RegistrarError(503, 'REGISTRAR_STOPPED', 'Station registration is paused');
    if (!config.webEnabled) throw new RegistrarError(503, 'REGISTRAR_WEB_DISABLED', 'Website station registration is not enabled');
    if (!webConfigured()) throw new RegistrarError(503, 'REGISTRAR_UNAVAILABLE', 'Website station registration is not configured');
    const expected = crypto.createHmac('sha256', config.webSharedSecret).update(rawBody).digest();
    const given = typeof signature === 'string' && HEX64.test(signature) ? Buffer.from(signature, 'hex') : null;
    if (!given || !crypto.timingSafeEqual(given, expected)) {
      throw new RegistrarError(403, 'REQUEST_NOT_AUTHENTICATED', 'Website requests come from the backend only');
    }
    await assertKeysChecked();
    if (!address) throw new RegistrarError(400, 'CLIENT_ADDRESS_UNKNOWN', 'The service could not tell where the request came from');
    let body;
    try {
      body = JSON.parse(rawBody.toString('utf8'));
    } catch (_error) {
      throw new RegistrarError(400, 'INVALID_REQUEST', 'Body must be JSON');
    }
    if (!body || typeof body !== 'object' || Object.keys(body).sort().join(',') !== 'device_hash,row'
      || typeof body.device_hash !== 'string' || !HEX64.test(body.device_hash)) {
      throw new RegistrarError(400, 'INVALID_REQUEST', 'Body must be { row, device_hash }');
    }
    const refusal = policy.webShapeRefusal(body.row);
    if (refusal) throw new RegistrarError(422, 'REGISTRATION_REFUSED', refusal);
    const row = Object.fromEntries(policy.ROW_KEYS.map((key) => [key, body.row[key]]));
    assertOwnerProof(row);
    const entry = {
      kind: 'web',
      stationId: row.station_id,
      ipHash: ipHash(config.ipSalt, address),
      cell: policy.cellOf(row.latitude, row.longitude),
      owner: row.owner_address,
      deviceHash: body.device_hash,
    };
    const checkedAt = seconds();
    assertWithinLimits(config.webLimits, store.snapshot(checkedAt), entry, checkedAt);

    await chainHead({ web: true });
    const station = await stationState(row.station_id);
    if (station.registered) throw new RegistrarError(409, 'STATION_ALREADY_REGISTERED', 'This station is already on chain');
    if (station.nonce !== 0) throw new RegistrarError(409, 'STATION_NOT_NEW', 'This station has owner history; the registrar registers new stations only');
    await assertBelowCeiling({ kind: 'web', owner: row.owner_address });
    await checkRow(row, 'web');

    const at = seconds();
    return store.transact(at, (records) => {
      assertWithinLimits(config.webLimits, records, entry, at);
      const releaseAt = at + config.webLimits.holdSeconds;
      records.push({ ...entry, acceptedAt: at, releaseAt, status: 'held', row, updatedAt: at });
      return { stationId: row.station_id, status: 'held', releaseAt: new Date(releaseAt * 1000).toISOString() };
    });
  }

  function publicStatus(record) {
    const out = { stationId: record.stationId, status: record.status };
    if (record.status === 'held') out.releaseAt = new Date(record.releaseAt * 1000).toISOString();
    if (record.transactionId) out.transactionId = record.transactionId;
    if (record.code) out.code = record.code;
    return out;
  }

  async function update(stationId, at, fields) {
    await store.transact(at, (records) => {
      const record = records.find((r) => r.stationId === stationId);
      if (record) Object.assign(record, fields, { updatedAt: at });
    });
  }

  // Sign with the online key and submit. Only here does the CLI read the key.
  async function signAndSubmit(record, at) {
    return withDir(async (dir) => {
      const file = path.join(dir, 'row.json');
      const out = path.join(dir, 'signed.json');
      fs.writeFileSync(file, JSON.stringify(record.row), { mode: 0o600 });
      const result = await runCli([...cliArgs(file, policy.kindOf(record)), '--submitted-at', String(at), ...signerArgs(), '--out', out]);
      // The CLI's answer names the signed tx: its id as 64 hex (the artifact
      // serializes the id as bytes) and the station it signed for.
      const transactionId = result.data?.transaction_id;
      if (!result.ok || result.data?.signed !== true || !HEX64.test(transactionId || '')
        || result.data?.station_id !== record.stationId) {
        console.error('[station-registrar] signing failed:', signFailure(result));
        return { signed: false };
      }
      let artifact;
      try {
        artifact = JSON.parse(fs.readFileSync(out, 'utf8'));
      } catch (_error) {
        return { signed: false };
      }
      const transactions = artifact?.transactions;
      if (String(artifact?.chain_id) !== config.chainId || artifact?.network_id !== config.networkId
        || !Array.isArray(transactions) || transactions.length !== 1) {
        return { signed: false };
      }
      let answer;
      try {
        answer = await node.post('/transactions/station/registrations', {
          chain_id: artifact.chain_id, network_id: artifact.network_id, transactions,
        });
      } catch (_error) {
        return { signed: true, submitted: 'unknown' };
      }
      const accepted = unwrap(answer.body)?.accepted;
      if (answer.status === 201 && accepted === 1) {
        return { signed: true, submitted: 'yes', transactionId };
      }
      if (answer.status >= 400 && answer.status < 500) return { signed: true, submitted: 'refused' };
      return { signed: true, submitted: 'unknown' };
    });
  }

  // While a kind's trailing-24 h count is at DAILY_TOTAL, real owners are
  // being refused: page someone. Counts only, no station, address or cell.
  // Sent every tick while it lasts; Alertmanager resolves it once ticks stop
  // re-sending it (endsAt).
  async function alertDailyTotal(at) {
    const alerts = [];
    for (const [kind, limits] of [['phone', config.limits], ['web', config.webLimits]]) {
      const accepted = store.snapshot().filter((r) => policy.kindOf(r) === kind && r.acceptedAt + policy.DAY_SECONDS > at).length;
      if (accepted < limits.dailyTotal) continue;
      alerts.push({
        labels: { alertname: 'StationRegistrarDailyTotalReached', severity: 'critical', service: 'station-registrar', kind },
        annotations: {
          summary: `Station registrar: ${kind} DAILY_TOTAL reached`,
          description: `${accepted} ${kind} requests accepted in the last 24 h (limit ${limits.dailyTotal}). `
            + 'New owners get DAILY_TOTAL until the oldest ages out. Check state.json for one requester taking every slot.',
        },
        endsAt: new Date((at + 3 * config.tickSeconds) * 1000).toISOString(),
      });
    }
    if (alerts.length === 0) return;
    // An alert never holds up the release loop: whatever the sender does, the
    // tick goes on after ALERT_DEADLINE_MS.
    let timer;
    try {
      await Promise.race([
        Promise.resolve().then(() => alert(alerts)),
        new Promise((_resolve, reject) => {
          timer = setTimeout(() => reject(new Error('alert deadline')), alertDeadlineMs);
        }),
      ]);
    } catch (error) {
      console.error('[station-registrar] alert not sent:', error && error.name);
    } finally {
      clearTimeout(timer);
    }
  }

  function recordTick(at, result) {
    const action = result && typeof result.action === 'string' ? result.action : 'unknown';
    const reason = result && typeof result.reason === 'string' ? result.reason : null;
    const ok = action !== 'error' && !(action === 'wait' && ['chain', 'governance-keys'].includes(reason));
    lastTick = { at, ok, action, reason };
    if (ok) lastOkTickAt = at;
  }

  // One step of the release loop. At most one registration is in flight: the
  // next is signed only when the previous one is in the registry, or it is
  // marked for review, and the chain has moved past the block it went into.
  async function tick() {
    if (ticking || stopped() || !configured()) return { action: 'idle' };
    ticking = true;
    const at = seconds();
    try {
      const result = await runTick(at);
      recordTick(at, result);
      return result;
    } catch (error) {
      recordTick(at, { action: 'error', reason: (error && error.name) || 'Error' });
      throw error;
    } finally {
      ticking = false;
    }
  }

  async function runTick(at) {
    if (!await checkKeys({ retry: true })) return { action: 'wait', reason: 'governance-keys' };
    await alertDailyTotal(at);
    let head;
    try {
      // The release loop never works from a cached head.
      head = await chainHead({ fresh: true });
    } catch (_error) {
      return { action: 'wait', reason: 'chain' };
    }
      const records = store.snapshot();
      const inFlight = records.find((r) => r.status === 'submitted');
      if (inFlight) {
        // Read the chain itself, never the not-new memory: a read that saw the
        // owner ledger move before the registry did must not stick.
        const state = await readStationState(inFlight.stationId).catch(() => null);
        if (state?.registered) {
          await update(inFlight.stationId, at, { status: 'registered' });
          return { action: 'confirmed', stationId: inFlight.stationId };
        }
        if (head.height >= inFlight.submittedHeight + config.confirmBlocks) {
          // Mined as a no-op, dropped, or still queued. Never resubmitted by
          // the service: a person reads it back first.
          await update(inFlight.stationId, at, { status: 'needs_review', code: 'NOT_SEEN_ON_CHAIN' });
          return { action: 'review', stationId: inFlight.stationId };
        }
        return { action: 'wait', reason: 'in-flight' };
      }
      // A possibly admitted submission, or a signer that failed, pauses
      // releases until a person has read it back and cleared it.
      if (records.some((r) => r.status === 'needs_review' && ['SUBMIT_UNKNOWN', 'SIGN_FAILED'].includes(r.code))) {
        return { action: 'wait', reason: 'review' };
      }
      const last = Math.max(0, ...records.map((r) => r.submittedHeight || 0));
      if (head.height <= last) return { action: 'wait', reason: 'same-block' };

      // A website record is released only while its switch is on and the
      // chain has `station_registrar_web_v1`; until then it waits, held. Read
      // from this tick's own fresh head, never from another (cached) read, so
      // one tick decides on one view of the chain.
      const webReady = config.webEnabled && webConfigured() && head.webActive === true;
      // Oldest first; equal times keep the order they were stored in.
      const position = new Map(records.map((r, i) => [r.stationId, i]));
      const byAge = (a, b) => (a.acceptedAt - b.acceptedAt) || (position.get(a.stationId) - position.get(b.stationId));
      const held = records.filter((r) => r.status === 'held' && r.releaseAt <= at
        && (policy.kindOf(r) !== 'web' || webReady)).sort(byAge);
      if (held.length === 0) return { action: 'idle' };

      // One queue per kind, each with its own scan budget, so a backlog of
      // blocked website records can never hide an eligible phone record, or
      // the other way round. Within a kind, when a whole window is blocked the
      // next tick starts after it (wrapping round), so blocked records at the
      // front cannot hide eligible ones behind them either.
      const windows = {};
      for (const kind of ['phone', 'web']) {
        const queue = held.filter((r) => policy.kindOf(r) === kind);
        const cursor = scanCursor[kind];
        let start = 0;
        if (cursor && queue.length > MAX_CANDIDATES_PER_TICK) {
          const found = queue.findIndex((r) => r.stationId === cursor.stationId);
          start = found >= 0 ? found + 1 : queue.findIndex((r) => r.acceptedAt > cursor.acceptedAt);
          if (start < 0 || start >= queue.length) start = 0;
        }
        windows[kind] = [...queue.slice(start), ...queue.slice(0, start)].slice(0, MAX_CANDIDATES_PER_TICK);
      }
      const candidates = [...windows.phone, ...windows.web].sort(byAge);

      // The oldest candidate whose ceiling allows it. A record blocked by a
      // ceiling or an owner limit stays held and is skipped. A kind at its
      // ceiling, or an owner at its limit, is skipped for the rest of the
      // tick without more reads. Still at most one signed per tick.
      const blockedKinds = new Set();
      const blockedOwners = new Set();
      // The station list is read once per tick, fresh, however many
      // candidates are looked at, and kept here: no request-side read can
      // change what this tick checks against.
      let tickCounts = null;
      const ownerOf = (r) => String(r.owner || r.row?.owner_address || '').toLowerCase();
      let next = null;
      for (const candidate of candidates) {
        const kind = policy.kindOf(candidate);
        if (blockedKinds.has(kind) || (kind === 'web' && blockedOwners.has(ownerOf(candidate)))) continue;
        let state;
        try {
          state = await stationState(candidate.stationId);
        } catch (_error) {
          return { action: 'wait', reason: 'chain' };
        }
        if (state.registered || state.nonce !== 0) {
          await update(candidate.stationId, at, {
            status: 'refused', code: state.registered ? 'STATION_ALREADY_REGISTERED' : 'STATION_NOT_NEW', row: undefined,
          });
          return { action: 'refused', stationId: candidate.stationId };
        }
        try {
          if (!tickCounts) tickCounts = await readStationCounts();
          await assertBelowCeiling(candidate, { counts: tickCounts });
        } catch (error) {
          if (error instanceof RegistrarError && error.status === 409) {
            if (error.code === 'REGISTRAR_OWNER_LIMIT') blockedOwners.add(ownerOf(candidate));
            else blockedKinds.add(kind);
            continue;
          }
          return { action: 'wait', reason: 'chain' };
        }
        next = candidate;
        break;
      }
      for (const kind of ['phone', 'web']) {
        const window = windows[kind];
        if (next && policy.kindOf(next) === kind) scanCursor[kind] = null;
        else if (!next && !blockedKinds.has(kind) && window.length === MAX_CANDIDATES_PER_TICK) {
          const last = window[window.length - 1];
          scanCursor[kind] = { acceptedAt: last.acceptedAt, stationId: last.stationId };
        }
      }
      if (!next) return { action: 'wait', reason: 'ceiling' };
      if (stopped()) return { action: 'idle' };

      const outcome = await signAndSubmit(next, at);
      if (!outcome.signed) {
        await update(next.stationId, at, { status: 'needs_review', code: 'SIGN_FAILED' });
        return { action: 'review', stationId: next.stationId };
      }
      if (outcome.submitted === 'yes') {
        await update(next.stationId, at, {
          status: 'submitted', submittedAt: at, submittedHeight: head.height, transactionId: outcome.transactionId, row: undefined,
        });
        return { action: 'submitted', stationId: next.stationId };
      }
      if (outcome.submitted === 'refused') {
        await update(next.stationId, at, { status: 'refused', code: 'NODE_REFUSED', row: undefined });
        return { action: 'refused', stationId: next.stationId };
      }
      // Possibly admitted: stop releasing until a person reads it back.
      await update(next.stationId, at, {
        status: 'needs_review', code: 'SUBMIT_UNKNOWN', submittedHeight: head.height, row: undefined,
      });
      return { action: 'review', stationId: next.stationId };
  }

  function healthStatus() {
    const at = seconds();
    const isStopped = stopped();
    const isConfigured = configured();
    const active = config.enabled && isConfigured && !isStopped;
    const referenceAt = lastOkTickAt !== null ? lastOkTickAt : startedAt;
    const okAgeSeconds = Math.max(0, at - referenceAt);
    const stale = active && okAgeSeconds > maxTickAgeSeconds;
    // Without a checked list nothing is accepted or signed: never healthy,
    // unless the service is off or paused on purpose.
    const governanceKeys = config.governanceKeys.length === 0 ? 'missing-or-invalid' : keyCheck;
    const keysBad = config.enabled && !isStopped
      && (config.governanceKeys.length === 0 || (isConfigured && keyCheck !== 'ok'));
    return {
      status: stale || keysBad ? 503 : 200,
      body: {
        ok: !stale && !keysBad,
        enabled: config.enabled,
        stopped: isStopped,
        configured: isConfigured,
        governanceKeys,
        webEnabled: config.webEnabled,
        stale,
        maxTickAgeSeconds,
        lastTickAt: lastTick ? new Date(lastTick.at * 1000).toISOString() : null,
        lastOkTickAt: lastOkTickAt !== null ? new Date(lastOkTickAt * 1000).toISOString() : null,
        lastTickAgeSeconds: lastTick ? Math.max(0, at - lastTick.at) : null,
        lastTickOk: lastTick ? lastTick.ok : null,
        lastTickAction: lastTick ? lastTick.action : null,
        lastTickReason: lastTick ? lastTick.reason : null,
      },
    };
  }

  function send(res, status, body, headers = {}) {
    res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store', ...headers });
    res.end(JSON.stringify(body));
  }

  function sendError(res, error) {
    if (error instanceof RegistrarError) {
      const headers = error.extra.retryAfterSeconds ? { 'retry-after': String(error.extra.retryAfterSeconds) } : {};
      return send(res, error.status, { ok: false, error: { code: error.code, message: error.message, ...error.extra } }, headers);
    }
    console.error('[station-registrar] unexpected failure:', error && error.name);
    return send(res, 500, { ok: false, error: { code: 'REGISTRAR_FAILED', message: 'Station registration failed' } });
  }

  async function handle(req, res) {
    const url = new URL(req.url, 'http://local');
    if (req.method === 'GET' && url.pathname === '/health') {
      const h = healthStatus();
      return send(res, h.status, h.body);
    }
    if (req.method === 'GET' && url.pathname.startsWith('/station-registrar/requests/')) {
      const stationId = url.pathname.slice('/station-registrar/requests/'.length);
      if (!STATION_ID.test(stationId) && !policy.WEB_STATION_ID.test(stationId)) {
        return sendError(res, new RegistrarError(400, 'INVALID_STATION_ID', 'Not a station id'));
      }
      const record = store.snapshot().find((r) => r.stationId === stationId);
      if (!record) return sendError(res, new RegistrarError(404, 'NOT_REQUESTED', 'No request for this station'));
      return send(res, 200, { ok: true, data: publicStatus(record) });
    }
    if (req.method === 'POST' && url.pathname === '/station-registrar/requests') {
      try {
        const body = await readBody(req);
        const data = await request(body, clientAddress(req, config.trustedProxies));
        return send(res, 202, { ok: true, data });
      } catch (error) {
        return sendError(res, error);
      }
    }
    if (req.method === 'POST' && url.pathname === '/station-registrar/web-requests') {
      try {
        const raw = await readRawBody(req);
        const data = await webRequest(raw, req.headers[WEB_SIGNATURE_HEADER], clientAddress(req, config.trustedProxies));
        return send(res, 202, { ok: true, data });
      } catch (error) {
        return sendError(res, error);
      }
    }
    return send(res, 404, { ok: false, error: { code: 'NOT_FOUND', message: 'Not found' } });
  }

  return { handle, request, webRequest, tick, stopped, configured };
}

// POST alerts to Alertmanager's v2 API, as the webhook receiver's own
// alerts arrive. node:http directly, same reason as createNodeClient.
function createAlertSender(alertmanagerUrl, { deadlineMs = ALERT_DEADLINE_MS } = {}) {
  if (!alertmanagerUrl) return async () => {};
  return (alerts) => new Promise((resolve, reject) => {
    const target = new URL(`${alertmanagerUrl.replace(/\/+$/, '')}/api/v2/alerts`);
    const transport = target.protocol === 'https:' ? https : target.protocol === 'http:' ? http : null;
    if (!transport) return reject(new Error('unsupported alertmanager protocol'));
    const payload = Buffer.from(JSON.stringify(alerts), 'utf8');
    // Settles exactly once: on the response's end, on any request or response
    // failure, on a close before the end, or at the absolute deadline.
    let settled = false;
    let req = null;
    const settle = (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      if (error) {
        if (req) req.destroy();
        reject(error);
      } else {
        resolve();
      }
    };
    const deadline = setTimeout(() => settle(new Error('alertmanager timed out')), deadlineMs);
    req = transport.request(target, {
      method: 'POST', headers: { 'content-type': 'application/json', 'content-length': String(payload.length) },
    }, (res) => {
      res.on('error', (error) => settle(error));
      res.on('aborted', () => settle(new Error('alertmanager response aborted')));
      res.on('end', () => settle(res.statusCode === 200 ? null : new Error(`alertmanager answered ${res.statusCode}`)));
      res.on('close', () => settle(new Error('alertmanager response closed early')));
      res.resume();
    });
    req.setTimeout(deadlineMs, () => settle(new Error('alertmanager timed out')));
    req.on('error', (error) => settle(error));
    req.end(payload);
  });
}

function readBody(req) {
  return readRawBody(req).then((raw) => {
    try {
      return JSON.parse(raw.toString('utf8'));
    } catch (_error) {
      throw new RegistrarError(400, 'INVALID_REQUEST', 'Body must be JSON');
    }
  });
}

function readRawBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        reject(new RegistrarError(413, 'REQUEST_TOO_LARGE', 'Request too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

function validateStartupConfig(config) {
  if (config.networkId === 'mainnet' || config.chainId === '111') {
    if (config.networkId !== 'mainnet' || config.chainId !== '111') {
      throw new Error('Mainnet registration requires exactly 111/mainnet');
    }
    if (config.webEnabled) {
      throw new Error('STATION_REGISTRAR_WEB_ENABLED=true is refused on mainnet (chain 111); core4 does not support --web on mainnet');
    }
    if (!HEX64.test(config.genesisHash) || config.genesisHash === '0'.repeat(64)) {
      throw new Error('STATION_REGISTRAR_GENESIS_HASH (64 hex) is required on mainnet (chain 111)');
    }
    if (!config.mainnetBlockOne) {
      throw new Error('STATION_REGISTRAR_MAINNET_BLOCK_ONE is required on mainnet (chain 111)');
    }
    if (config.governanceKeys.length === 0) {
      throw new Error('STATION_REGISTRAR_GOVERNANCE_KEYS (64 hex, comma-separated) is required on mainnet (chain 111)');
    }
    if (!config.hsmModule || !config.hsmTokenLabel || !config.hsmKeyLabel || !isValidPinEnvName(config.hsmPinEnv)) {
      throw new Error('STATION_REGISTRAR_PKCS11_MODULE, STATION_REGISTRAR_HSM_TOKEN_LABEL, STATION_REGISTRAR_HSM_KEY_LABEL and a valid STATION_REGISTRAR_HSM_PIN_ENV are required on mainnet (chain 111)');
    }
  }
}

async function main() {
  const config = loadConfig();
  validateStartupConfig(config);
  if (config.enabled && !config.stateFile) throw new Error('STATION_REGISTRAR_STATE_FILE is required when enabled');
  const store = createFileStore(config.stateFile || path.join(os.tmpdir(), 'station-registrar-disabled.json'), config);
  if (config.stateFile) store.load();
  const extraEnv = config.networkId === 'mainnet' ? [config.hsmPinEnv] : [];
  const service = createService({
    config,
    store,
    runCli: createCliRunner(config.cli, { extraEnv }),
    node: createNodeClient(config),
    alert: createAlertSender(config.alertmanagerUrl),
  });
  http.createServer((req, res) => { service.handle(req, res); }).listen(config.port, () => {
    console.log(`[station-registrar] listening on ${config.port}; enabled=${config.enabled}`);
  });
  service.tick().catch((error) => console.error('[station-registrar] initial release step failed:', error && error.name));
  setInterval(() => {
    service.tick().catch((error) => console.error('[station-registrar] release step failed:', error && error.name));
  }, config.tickSeconds * 1000).unref();
}

if (require.main === module) {
  main().catch((error) => {
    console.error('[station-registrar] failed to start:', error.message);
    process.exit(1);
  });
}

module.exports = {
  RegistrarError, clientAddress, cliEnv, createAlertSender, createCliRunner, createNodeClient, createService, ipHash, ipLimitKey,
  loadConfig, normalizeIp, parseCliOutput, validateStartupConfig,
};
