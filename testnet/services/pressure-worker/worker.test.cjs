'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { generateKeyPairSync } = require('node:crypto');
const { once } = require('node:events');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const profile = require('./profile.cjs');
const { issue, serve } = require('./worker.cjs');

const zero = '0'.repeat(64);
const sample = profile.job(zero, 101325, 70);
const key = generateKeyPairSync('ed25519');
const pin = Buffer.from(key.publicKey.export({ format: 'jwk' }).x, 'base64url').toString('hex');

test('one metre levels match independent Python and the analytic pressure solution', () => {
  for (const [height, factor] of [[1,1000], [996,2000], [4996,4000], [24996,24000]]) {
    const req = profile.job('1'.repeat(64), 101325, height);
    assert.equal(req.factor, factor);
    const r = profile.result(req);
    const py = spawnSync('python3', ['-IB', path.join(__dirname,'reference.py'),req.commit,'101325', String(factor)]);
    assert.equal(py.status,0);
    const ref = JSON.parse(py.stdout);
    assert.equal(r.hash, ref.work_hash);
    assert.deepEqual(r.microPa, ref.micro_pa);
    for (const [index,z] of [100,500,1000].entries()) {
      const expected = 101325 * Math.exp(-9.80665 * z / (287.05 * 288.15));
      assert.ok(Math.abs(expected - r.microPa[index]/1e6) < 0.0001);
    }
  }
});

test('decimals are rounded once and non-measurements cannot start a task', () => {
  for (const [input, pa] of [[1013.25,101325],[1013.255,101326],[875,87500]]) {
    assert.equal(profile.pressurePa(input),pa);
  }
  for (const input of ['1013', null, NaN, Infinity, 0, -1, 1e22, 299.99, 1200.01]) {
    assert.throws(() => profile.pressurePa(input));
  }
});

test('only a matching job, pinned worker, signature and result are accepted', () => {
  const signed = issue(sample,key.privateKey);
  assert.equal(profile.verified(sample,signed,pin).pressureProfile.pressurePa,101325);
  for (const change of [{ task_id:'wrong' },{ nonce: 'a'.repeat(64) }, { work_factor:0 },
    { signature:'0'.repeat(128) }, { work_hash:zero }, { completed_at:signed.completed_at-1 }]) {
    assert.throws(() => profile.verified(sample, {...signed,...change},pin));
  }
  assert.throws(() => profile.verified(sample,signed,'a'.repeat(64)));
  assert.throws(() => profile.verified({...sample,pa:101324},signed,pin));
  for (const bad of [{factor:0},{factor:2000},{factor:Number.MAX_SAFE_INTEGER},{time:0},
                      {task:'other'},{commit:'bad'},{pa:0},{height:0}]) {
    assert.throws(() => issue({...sample,...bad},key.privateKey));
  }
});

test('isolated socket returns a verified result, survives invalid jobs and fails closed when unavailable', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'profile-'));
  const socket = path.join(dir,'worker.sock');
  const server = serve(key.privateKey);
  t.after(() => { if (server.listening) server.close(); fs.rmdirSync(dir); });
  server.listen(socket);
  await once(server,'listening');
  const reply = await profile.requestReceipt(sample,socket,pin);
  assert.equal(reply.computeReceipt.nonce,zero);
  await assert.rejects(profile.requestReceipt(sample,socket,'e'.repeat(64)));
  server.close();
  await once(server,'close');
  await assert.rejects(profile.requestReceipt(sample,socket,pin));
});

test('each released work tier is reproduced and survives recovery at a later tip', () => {
  const vectors = require('./vectors.json');
  assert.equal(vectors.vectors.length,9);
  for (const {job: input,reveal,result} of vectors.vectors) {
    assert.equal(profile.factorAt(input.height),input.factor);
    const r = reveal.compute_receipt;
    assert.deepEqual(profile.result(input),result);
    const later = profile.job(input.commit,input.pa,input.height+10000);
    assert.equal(profile.recover(later,r,input.height,r.worker_id).computeReceipt.signature,r.signature);
  }
  for (const [hpa,pa] of vectors.rounding) assert.equal(profile.pressurePa(hpa),pa);
});

test('new work covers a delayed commit and a complete reveal window at all eight transitions', () => {
  for (const [b,window] of [[1000,3],[5000,3],[25000,3],[100000,3],[500000,6],
    [1000000,24],[5000000,48],[10000000,144]]) {
    const first = b - 2 * window;
    const old = profile.factorAt(b - 1);
    const next = profile.factorAt(b);
    assert.equal(profile.job(zero,101325,first - 2).factor,old);
    assert.equal(profile.job(zero,101325,first - 1).factor,next);
    const input = profile.job(zero,101325,b - 6);
    assert.equal(input.factor,next, 'commit at B-5 and delayed inclusion');
    const receipt = issue(input,key.privateKey);
    assert.equal(profile.recover(profile.job(zero,101325,b+1),receipt,b+1,pin).computeReceipt.work_factor, next);
    assert.equal(profile.recover(profile.job(zero,101325,b+1),receipt,first,pin).computeReceipt.work_factor, next);
    assert.throws(() => profile.recover(input,receipt,first-1,pin));
  }
});

test('same tier reuses only coefficients, every reading and commitment has its own result', () => {
  const seen = new Set();
  const input = profile.job('a'.repeat(64),101325,5000);
  const jobs = [input,{...input,pa:101326},{...input,commit:'b'.repeat(64)}];
  for (const job of jobs) {
    const signed=issue(job,key.privateKey);
    assert.equal(signed.work_hash,profile.result(job,false).hash);
    assert.equal(profile.verified(job,signed,pin).computeReceipt.nonce,job.commit);
    seen.add(signed.work_hash);
    for (const other of jobs) {
      if (job!==other) assert.throws(()=>profile.verified(other,signed,pin));
    }
  }
  assert.equal(seen.size,3);
});
