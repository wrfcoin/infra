'use strict';
// Disposable fixture producer. Writes public test vectors to stdout only.
// The signing key exists only for this invocation.
const crypto = require('node:crypto');
const { issue } = require('./worker.cjs');
const p = require('./profile.cjs');
const key = crypto.generateKeyPairSync('ed25519').privateKey;
const tiers = [1,1000,5000,25000,100000,500000,1000000,5000000,10000000];
const pressures = [1013.25,999.81,300,1200,890.01,1013,1012.34,920.21,888.99];
const vectors = tiers.map((height,i) => {
  const data = {humidity_pct:0,pressure_hpa:pressures[i],rainfall_mm:0,temperature_c:0,wind_mps:0};
  const reveal = {station_id:'synthetic-pressure',nonce:'sample-'+i,timestamp:1800000000,contribution_type:'contribution',data};
  const commit = crypto.createHash('sha3-256').update(
    [JSON.stringify(data),reveal.nonce,reveal.station_id,reveal.timestamp,reveal.contribution_type].join('||')).digest('hex');
  const job = p.job(commit,p.pressurePa(data.pressure_hpa),height);
  reveal.commit_id = commit;
  reveal.compute_receipt = issue(job,key,1800000001);
  return {reveal,job,result:p.result(job,true)};
});
console.log(JSON.stringify({vectors,rounding:[[1013.255,101326],[1013.254,101325],[300,30000],[1200,120000]]},null,2));
