"""Execute the CLI with synthetic files, simulated UID metadata and no Docker daemon."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mainnet import recovery_preflight as pf
from mainnet.test_recovery_render import PINS


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Preflight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data, self.keys = self.root / "data", self.root / "synthetic"
        self.data.mkdir(mode=0o700)
        self.keys.mkdir(mode=0o700)
        for name in pf.SECRETS:
            (self.keys / name).write_bytes(b"fixture")
            (self.keys / name).chmod(0o400)
        self.spec = dict(PINS, purpose="recovery", RECOVERY_SECRETS_DIR=str(self.keys),
                         image_id="sha256:" + "d"*64, features=pf.FEATURES, compose_min="2.24.4",
                         node_sha256=sha(b"node"), shim_sha256=pf.digest(pf.HERE/"recovery-entrypoint.sh"))
        self.node = b"node"
        self.shim = (pf.HERE/"recovery-entrypoint.sh").read_bytes()
        self.conf = dict(User="1001:1001", Entrypoint=[pf.render.RECOVERY_ENTRYPOINT],
                         Healthcheck=dict(Test=pf.HEALTH.copy()),
                         Labels={"io.wrfcoin.role":"recovery-sync-only", "io.wrfcoin.features":pf.FEATURES},
                         Env=["PATH=/usr/bin", "RUST_LOG=info", "WRFCOIN_API_PORT=8556", "WRFCOIN_API_HOST=0.0.0.0"])
        self.ref = PINS["RECOVERY_NODE_IMAGE"]
        self.vol = dict(Name=PINS["RECOVERY_VOLUME"], Driver="local", Mountpoint=str(self.data))
        self.spec["mainnet_base"] = self.put("base", b"fixture")
        block = self.put("block", b'{"height":1}')
        self.spec.update(BLOCK_ONE_FILE=block["path"], block_one_file_sha256=block["sha256"])
        inventory, baseline = {}, {}
        for name in pf.RESERVATIONS | {"wrfcoin.redb"}:
            path = self.data / name
            path.write_bytes(b"restored")
            path.chmod(0o600)
            baseline[name] = pf.digest(path)
            if name in pf.RESERVATIONS:
                saved = self.put(name, b"preserved")
                inventory[saved["path"]] = saved["sha256"]
        for k, files in (("inventory", inventory), ("restored_baseline", baseline)):
            self.spec[k] = self.put(k, json.dumps(dict(verified=True, files=files,
                                         block_one_hash=PINS["MAINNET_GENESIS_HASH"])).encode())
        self.version, self.users, self.uid = "2.30.0", "", 1001
        self.change = self.fail_verb = None
        self.bad_render = False
        self.calls = []

    def put(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return dict(path=str(path), sha256=sha(data))

    def docker(self, cmd, **kwargs):
        verb, *args = cmd[3:]
        self.calls.append(verb)
        if self.fail_verb == verb:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"CANARY")
        if verb == "compose" and args[0] == "version":
            out = self.version
        elif verb == "image":
            item = dict(Id=self.spec["image_id"], RepoDigests=[self.ref], Config=self.conf)
            if self.change and self.calls.count("image") == 2:
                item[self.change] = ["other/node@sha256:" + "e"*64] if self.change == "RepoDigests" else "sha256:" + "f"*64
            out = json.dumps([item])
        elif verb == "volume":
            out = json.dumps([self.vol])
        elif verb == "ps":
            out = self.users
        elif verb == "create":
            if not (args == ["--pull","never","--network","none","--no-healthcheck",self.spec["image_id"]]):
                raise ValueError
            out = "e"*64
        elif verb == "cp":
            dst = Path(args[-1])
            dst.write_bytes({("e"*64)+":/usr/local/bin/wrfcoin-node": self.node,
                             ("e"*64)+":"+pf.render.RECOVERY_ENTRYPOINT: self.shim}[args[0]])
            dst.chmod(0o755)
            out = ""
        elif verb == "rm":
            out = ""
        elif verb == "compose":
            out = json.dumps(self.render(kwargs["env"]))
        else:
            raise ValueError
        return subprocess.CompletedProcess(cmd, 0, stdout=out.encode())

    def render(self, env):
        services = {}
        for name, prefix in (("node","WRFCOIN"), ("backend","WRFCOIN"),
                             ("station-registrar","STATION_REGISTRAR"), ("bond-admission","BOND_ADMISSION")):
            e = dict(WRFCOIN_CHAIN_ID="111", WRFCOIN_NETWORK_ID="mainnet")
            e[prefix+"_GENESIS_HASH"] = env["MAINNET_GENESIS_HASH"]
            svc = services["wrfcoin-"+name] = dict(environment=e,deploy=dict(replicas=0))
            if name == "node":
                continue
            src, target = env["BLOCK_ONE_FILE"], "/run/wrfcoin/block-one.json"
            if name == "backend":
                src = target = "/run/wrfcoin-pressure"
                svc["group_add"] = [env["PRESSURE_GID"]]
                e.update(WRFCOIN_PRESSURE_SOCKET=target+"/worker.sock", NETWORK_NODES_READ_ENABLED="false",
                         WRFCOIN_PRESSURE_WORKER_PUBKEY=env["WRFCOIN_PRESSURE_WORKER_PUBKEY"])
            else:
                e[prefix+"_MAINNET_BLOCK_ONE"] = target
            svc["volumes"] = [dict(type="bind",source=src,target=target,read_only=True)]
        node = services["wrfcoin-node"]
        v = pf.render.RECOVERY_VOLUME_NAME
        node.update(user="1001:1001", image=self.ref, restart="no",deploy=dict(replicas=1),
                    entrypoint=[pf.render.RECOVERY_ENTRYPOINT], volumes=[
                        dict(type="volume",source=v,target="/data"),
                        dict(type="bind",source=str(self.keys),target="/run/secrets",read_only=True,
                             bind=dict(create_host_path=False))])
        node["environment"].update(WRFCOIN_SYNC_ONLY="0" if self.bad_render else "1",
            WRFCOIN_P2P_PROFILE="required", WRFCOIN_P2P_NODE_ROLE="sentry", WRFCOIN_DATA_DIR="/data",
            WRFCOIN_P2P_BOOTSTRAP=env["RECOVERY_P2P_BOOTSTRAP"])
        return dict(services=services,volumes={v:dict(external=True,name=env["RECOVERY_VOLUME"])})

    def execute(self, success=False, answer="YES"):
        self.calls.clear()
        path = self.root / "review.json"
        path.write_text(json.dumps(self.spec))
        real = Path.lstat
        def metadata(path):
            st = real(path)
            return os.stat_result((*st[:4], self.uid, 1001, *st[6:]))
        output = io.StringIO()
        with patch.object(sys, "argv", ["preflight", str(path)]), patch.object(sys.stdin,"isatty",return_value=True), \
             patch("builtins.input",return_value=answer), patch.object(Path,"lstat",metadata), \
             patch.object(subprocess,"run",side_effect=self.docker), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            rc = pf.main()
        self.assertEqual(rc, 0 if success else 1, output.getvalue())
        self.assertIn("RENDER_ONLY HOLD" if success else "REFUSED HOLD",output.getvalue())
        self.assertNotIn("CANARY",output.getvalue())
        self.assertNotIn(str(self.root),output.getvalue())
        self.assertNotIn(self.ref,output.getvalue())

    def test_both_paths_and_yes(self):
        self.execute(answer="no")
        self.assertFalse(self.calls)
        for kind, volume in pf.VOLUMES.items():
            self.spec["purpose"] = kind
            self.vol["Name"] = self.spec["RECOVERY_VOLUME"] = volume
            self.execute(True)
            self.assertEqual(self.calls, ["compose","image","volume","ps","create","cp","cp","rm","image","compose"])

    def _run_shim_against_data(self, shim_src: str, data_dir: Path) -> subprocess.CompletedProcess[str]:
        secrets = self.root / "shim-secrets"
        secrets.mkdir(mode=0o700, exist_ok=True)
        for name in pf.SECRETS:
            p = secrets / name
            if not p.exists():
                p.write_bytes(b"fixture-secret\n")
                p.chmod(0o400)
        fake_node = self.root / "fake-node"
        if not fake_node.exists():
            fake_node.write_text("#!/bin/sh\necho FAKE_NODE_STARTED\n")
            fake_node.chmod(0o755)
        patched = (
            shim_src.replace('SECRETS_DIR="/run/secrets"', f'SECRETS_DIR="{secrets}"', 1)
            .replace('DATA_DIR="/data"', f'DATA_DIR="{data_dir}"', 1)
            .replace('NODE_BIN="/usr/local/bin/wrfcoin-node"', f'NODE_BIN="{fake_node}"', 1)
            .replace('RUNTIME_UID="$(id -u)"', 'RUNTIME_UID="1001"', 1)
            .replace('DB_UID="$RUNTIME_UID"', f'DB_UID="{os.getuid()}"', 1)
        )
        shim = self.root / "paired-shim.sh"
        shim.write_text(patched)
        shim.chmod(0o755)
        return subprocess.run(
            ["/bin/sh", str(shim)],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "WRFCOIN_SYNC_ONLY": "1"},
            capture_output=True,
            text=True,
        )

    def test_paired_top_level_refusals_match_preflight_and_shim(self):
        # Shared list of restricted/invalid top-level entries run against BOTH
        # recovery_preflight.py and recovery-entrypoint.sh.
        cases = (
            ("empty_dir_peer_identity_key", "dir", "peer_identity.key", 0o700),
            ("empty_dir_tokens", "dir", "tokens", 0o700),
            ("empty_dir_producer_key", "dir", "producer.key", 0o700),
            ("empty_dir_hsm", "dir", "hsm-cache", 0o700),
            ("file_peer_key_0640", "file", "peer_identity.key", 0o640),
            ("file_peer_key_0644", "file", "peer_identity.key", 0o644),
            ("file_peer_key_bak", "file", "peer_identity.key.bak", 0o600),
            ("file_other_key", "file", "other.key", 0o600),
            ("file_cert_pem", "file", "cert.pem", 0o600),
        )
        shim_src = (pf.HERE / "recovery-entrypoint.sh").read_text()
        for label, kind, entry_name, mode in cases:
            with self.subTest(case=label):
                target = self.data / entry_name
                if kind == "dir":
                    target.mkdir(mode=mode)
                else:
                    target.write_bytes(b"synthetic")
                    target.chmod(mode)
                try:
                    # Preflight must refuse.
                    self.execute(False)
                    # Shim must also refuse (use real uid for owner check when testing mode/name).
                    uid_shim = shim_src.replace('RUNTIME_UID="$(id -u)"', f'RUNTIME_UID="{os.getuid()}"', 1)
                    res = self._run_shim_against_data(uid_shim, self.data)
                    self.assertNotEqual(res.returncode, 0, f"shim failed to refuse {label}")
                    self.assertNotIn("FAKE_NODE_STARTED", res.stdout)
                finally:
                    if kind == "dir":
                        target.rmdir()
                    else:
                        target.unlink()

        # Red control: without top-level pre-scan, empty dir peer_identity.key slips past check_data.
        peer_dir = self.data / "peer_identity.key"
        peer_dir.mkdir(mode=0o700)
        try:
            with patch.object(pf, "is_restricted_top_level", return_value=False):
                with self.assertRaises(ValueError):
                    pf.check_data(self.data, self.spec)
            # Confirm empty dir tokens passes if top-level restriction check is disabled.
            peer_dir.rmdir()
            tok_dir = self.data / "tokens"
            tok_dir.mkdir(mode=0o700)
            real_lstat = Path.lstat
            def fake_uid_lstat(p):
                st = real_lstat(p)
                return os.stat_result((*st[:4], 1001, 1001, *st[6:]))
            with patch.object(pf, "is_restricted_top_level", return_value=False), \
                 patch.object(Path, "lstat", fake_uid_lstat):
                pf.check_data(self.data, self.spec)
            tok_dir.rmdir()
            # Shim red control: removing the case restriction lets empty dir tokens start fake-node.
            tok_dir.mkdir(mode=0o700)
            weak_shim = shim_src.replace('RUNTIME_UID="$(id -u)"', f'RUNTIME_UID="{os.getuid()}"', 1).replace(
                "*.pem*|*.key*|*signing*|*producer*|*hsm*|*pkcs11*|tokens)",
                "__disabled_rule__)",
                1,
            )
            res_weak = self._run_shim_against_data(weak_shim, self.data)
            self.assertEqual(res_weak.returncode, 0, res_weak.stderr)
            tok_dir.rmdir()
        finally:
            if peer_dir.exists():
                peer_dir.rmdir()

    def test_input_checks(self):
        for key in list(self.spec):
            with self.subTest(key=key), patch.dict(self.spec,{key: "CANARY"}):
                self.execute()
        with patch.dict(self.spec, {"compose_min":"2.23.0"}):
            self.execute()
        self.version = "2.24.3"
        self.execute()
        self.assertEqual(self.calls, ["compose"])

    def test_metadata(self):
        for key, value in [("User","0"), ("Entrypoint",["CANARY"]), ("Healthcheck",dict(Test=["CANARY"])),
                           ("Cmd",["CANARY"]), ("Volumes",{"/data":{}}),
                           ("Env",self.conf["Env"]+["UNREVIEWED=CANARY"]),
                           ("Env",["PATH=/bin\nCANARY"]+self.conf["Env"][1:]),
                           ("Labels",{**self.conf["Labels"],"io.wrfcoin.features":"p2p"})]:
            with self.subTest(key=key), patch.dict(self.conf,{key:value}):
                self.execute()
                self.assertEqual(self.calls[-1],"image")
        for key in ("RepoDigests","Id"):
            self.change = key
            self.execute()
            self.assertEqual(self.calls[-2:],["rm","image"])

    def test_volume_and_cleanup(self):
        for field,value in (("Name","missing"),("Driver","other"),("Options",{"device":"other"})):
            with patch.dict(self.vol,{field:value}):
                self.execute()
                self.assertNotIn("create",self.calls)
        self.users = "occupied"
        self.execute()
        self.assertNotIn("create",self.calls)
        self.users = ""
        for verb in ("compose","image","volume","ps","create","cp","rm"):
            self.fail_verb = verb
            self.execute()
            self.assertEqual(self.calls[-1],"rm" if verb == "cp" else verb)
        self.fail_verb = None
        self.node = b"other"
        self.execute()
        self.assertEqual(self.calls[-2:],["cp","rm"])
        self.node = b"node"
        self.shim = b"changed"
        self.execute()
        self.assertEqual(self.calls[-3:],["cp","cp","rm"])
        self.shim = (pf.HERE/"recovery-entrypoint.sh").read_bytes()
        self.bad_render = True
        self.execute()
        self.assertEqual(self.calls[-1],"compose")

    def test_independent_records(self):
        for name in ("inventory", "restored_baseline"):
            doc = json.loads(Path(self.spec[name]["path"]).read_text())
            for change in (dict(verified=False), dict(block_one_hash="f"*64), dict(files={})):
                with patch.dict(self.spec, {name: self.put("modified",json.dumps({**doc,**change}).encode())}):
                    self.execute()
                    self.assertNotIn("create",self.calls)
        path = self.data/"wrfcoin.redb"
        path.unlink()
        self.execute()
        path.symlink_to(self.root/"block")
        self.execute()
        self.assertNotIn("create",self.calls)

    def test_records_and_permissions(self):
        self.uid = 42
        self.execute()
        self.uid = 1001
        for path in (self.keys, self.keys / sorted(pf.SECRETS)[0], self.data, self.data/"wrfcoin.redb"):
            mode = path.stat().st_mode
            path.chmod(0o444)
            self.execute()
            path.chmod(mode)
        for folder in (self.keys,self.data):
            extra = folder/"extra"
            extra.touch()
            self.execute()
            extra.unlink()
        for path in (self.root/"base", self.root/"block",self.root/"inventory",self.root/"restored_baseline",
                     self.root/"bft_high_water.json",self.data/"wrfcoin.redb",self.data/"bft_high_water.proposal.json"):
            original=path.read_bytes()
            path.write_bytes(b"changed")
            self.execute()
            self.assertNotIn("create",self.calls)
            path.write_bytes(original)
        secret=self.keys/sorted(pf.SECRETS)[0]
        secret.unlink()
        self.execute()
        secret.symlink_to(self.root/"block")
        self.execute()
