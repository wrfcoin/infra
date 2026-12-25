'use strict';
// Offline cross-repo check. No key files, listeners, network calls or chain writes.
const assert = require('node:assert/strict');
const { generateKeyPairSync } = require('node:crypto');
const { resolve } = require('node:path');
const { issue } = require('../../testnet/services/pressure-worker/worker.cjs');
const relay = require(resolve(process.argv[2] || '../../../backend', 'shared/pressure-profile.cjs'));
const { privateKey, publicKey } = generateKeyPairSync('ed25519');
const pin = Buffer.from(publicKey.export({ format: 'jwk' }).x, 'base64url').toString('hex');
const genesis = 'a'.repeat(64);
const input = relay.jobForNode({
  chain_id: '111', network_id: 'mainnet', genesis_hash: genesis, chain_height: 80,
  sync_status: 'synced', weather_work: { task: relay.TASK, required: true, work_factor: 1000 },
}, genesis, 'b'.repeat(64), 1013.25);
const receipt = issue(input, privateKey);
const answer = relay.verified(input, receipt, pin);
assert.equal(answer.pressureProfile.pressurePa, 101325);
assert.deepEqual(relay.recover(input, receipt, 78, pin), answer);
assert.throws(() => relay.verified(input, receipt, 'c'.repeat(64)));
console.log('PASS: synthetic pressure receipt, relay verification and recovery');
