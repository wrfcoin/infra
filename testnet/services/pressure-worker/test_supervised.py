"""Private Unix socket activation fixture, isolated from services and networks."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


class SupervisedWorker(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pressure-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.endpoint = str(self.root / "worker.sock")
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.endpoint)
        os.chmod(self.endpoint, 0o660)
        self.listener.listen(4)
        self.key = str(self.root / "fixture")
        # Only the disposable public half crosses the fixture process boundary.
        self.public = subprocess.check_output([
            NODE, "-e",
            """const k = require('node:crypto').generateKeyPairSync('ed25519');
            require('node:fs').writeFileSync(process.argv[1], k.privateKey.export({
              format:'pem',type:'pkcs8'}),{flag:'wx',mode:0o600});
            process.stdout.write(Buffer.from(k.publicKey.export({format:'jwk'}).x,'base64url').toString('hex'))""",
            self.key,
        ]).decode("ascii")

    def start(self, *extra, listener=None, endpoint=None):
        fd = (listener or self.listener).fileno()
        process = subprocess.Popen([
            sys.executable, "-IB", "-c",
            """import os,sys
fd=int(sys.argv[1])
os.dup2(fd, 3)
os.set_inheritable(3,True)
if fd!=3:os.close(fd)
env={'LISTEN_FDS':'1','LISTEN_PID':str(os.getpid()),'LISTEN_FDNAMES':'pressure'}
env.update(item.split('=',1) for item in sys.argv[6:])
os.execve(sys.executable,[sys.executable,'-IB',*sys.argv[2:6]],env)
""", str(fd), str(HERE / "supervised.py"), NODE,
            endpoint or self.endpoint, self.key, *extra,
        ], pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop, process)
        return process

    @staticmethod
    def stop(child):
        if child.poll() is None:
            child.kill()
            child.wait(timeout=4)

    def request(self, commit):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(self.endpoint)
            data = {"task": "pressure-profile-v1", "commit": commit, "height": 27,
                    "pa": 101325, "factor": 1000}
            client.sendall(json.dumps(data).encode("ascii") + b"\n")
            client.shutdown(socket.SHUT_WR)
            with client.makefile("rb") as f:
                reply = json.loads(f.readline(2048))
            # Recheck the exact value, domain, and fresh signature in the client.
            subprocess.run([
                NODE,"-e", """const p=require('./profile.cjs');
                p.verified(...JSON.parse(require('node:fs').readFileSync(0,'utf8')));"""
            ], cwd=HERE, check=True, input=json.dumps([data,reply,self.public]).encode(),
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)

    def test_supervisor_keeps_the_same_listener_across_a_forced_worker_exit(self):
        inode = os.stat(self.endpoint).st_ino
        for commit in ("1" * 64, "2" * 64):
            child = self.start()
            self.request(commit)
            self.assertIsNone(child.poll())
            self.stop(child)
            self.assertEqual(os.stat(self.endpoint).st_ino, inode)

    def test_other_descriptors_names_permissions_and_paths_are_rejected(self):
        for setting in (("LISTEN_PID=0",), ("LISTEN_FDS=2",), ("LISTEN_FDNAMES=other",)):
            self.assertEqual(self.start(*setting).wait(timeout=4), 1)
        self.assertEqual(self.start(endpoint=self.endpoint + "-other").wait(timeout=4), 1)
        with socket.socket(socket.AF_UNIX) as unbound:
            self.assertEqual(self.start(listener=unbound).wait(timeout=4), 1)
        os.chmod(self.endpoint, 0o666)
        self.assertEqual(self.start().wait(timeout=4), 1)
        os.chmod(self.endpoint, 0o660)
        os.chmod(self.key, 0o644)
        self.assertEqual(self.start().wait(timeout=4), 1)
        self.assertTrue(Path(self.endpoint).is_socket())


if __name__ == "__main__":
    unittest.main()
