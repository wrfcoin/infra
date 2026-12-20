'use strict';

// Offline worker. The only interface is a local Unix stream socket.
// A socket request is a single bounded JSON job followed by EOF.
const fs = require('node:fs');
const net = require('node:net');
const { createPrivateKey, createPublicKey, sign } = require('node:crypto');
const profile = require('./profile.cjs');

function issue(input, key, now = Math.floor(Date.now() / 1000)) {
  if (!Number.isSafeInteger(now) || now <= 0 || key.type !== 'private' || key.asymmetricKeyType !== 'ed25519') {
    throw new Error('Invalid worker configuration');
  }
  const publicKey = createPublicKey(key).export({ format: 'jwk' });
  const id = Buffer.from(publicKey.x, 'base64url').toString('hex');
  // Only the nine public pressure-independent coefficient tables are
  // cached. Rebuild every level for this pressure and sign this commit.
  const output = profile.result(input, true);
  const receipt = { task_id: profile.TASK, worker_id: id, work_hash: output.hash,
    work_factor: input.factor, completed_at: now, nonce: input.commit };
  return { ...receipt, signature: sign(null, profile.message(receipt), key).toString('hex') };
}

function serve(key) {
  const server = net.createServer({ allowHalfOpen: true }, socket => {
    const chunks = [];
    let size = 0;
    const timer = setTimeout(() => socket.destroy(), 12000);
    socket.on('error', () => socket.destroy());
    socket.once('close', () => clearTimeout(timer));
    socket.on('data', part => {
      size += part.length;
      if (size > 512) socket.destroy();
      else chunks.push(part);
    });
    socket.once('end', () => {
      try {
        if (socket.destroyed || size > 512) return;
        const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        const receipt = issue(input, key);
        socket.end(JSON.stringify(receipt) + '\n');
      } catch { socket.destroy(); }
    });
  });
  server.maxConnections = 16;
  return server;
}

if (require.main === module) {
  process.umask(0o077);
  const [path, file] = process.argv.slice(2);
  try {
    const supervised = path === '--supervised';
    if (process.argv.length !== 4 || !file?.startsWith('/')) throw new Error();
    if (supervised) {
      if (process.env.WRF_PRESSURE_FD_PID !== String(process.pid)
          || !fs.fstatSync(3).isSocket()) throw new Error();
    } else if (!path?.startsWith('/') || fs.existsSync(path)) throw new Error();
    const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.uid !== process.getuid() || (st.mode & 0o077) || st.size > 4096) throw new Error();
    const pem = fs.readFileSync(fd);
    fs.closeSync(fd);
    let key;
    try { key = createPrivateKey(pem); }
    finally { pem.fill(0); }
    if (key.asymmetricKeyType !== 'ed25519') throw new Error();
    const server = serve(key);
    server.once('error', () => { process.stderr.write('Worker socket failed\n'); process.exitCode = 1; });
    server.listen(supervised ? { fd: 3 } : path);
  } catch {
    process.stderr.write('Worker startup refused\n');
    process.exitCode = 1;
  }
}
module.exports = { issue, serve };
