"""Offline structural checks. Uses PyYAML only for the test fixture."""
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

import yaml

HERE = Path(__file__).resolve().parent
PINS = {"MAINNET_GENESIS_HASH": "a" * 64, "WRFCOIN_PRESSURE_WORKER_PUBKEY": "b" * 64,
        "PRESSURE_GID": "2101", "BLOCK_ONE_FILE": "/fixtures/block-one.json"}


class Render(unittest.TestCase):
    def setUp(self):
        overlay = (HERE / "compose.identity.yml").read_text()
        self.config = yaml.safe_load(re.sub(r"\$\{(\w+):\?[^}]*\}", lambda m: PINS[m[1]], overlay))
        self.services = self.config["services"]
        self.api = self.services["wrfcoin-backend"]
        self.api["environment"]["UNRELATED"] = "do-not-print"

    def verify(self, good=False):
        run = subprocess.run([sys.executable, "-IB", str(HERE / "check_render.py")],
                             input=json.dumps(self.config), capture_output=True, text=True, env=PINS)
        self.assertNotIn("do-not-print", run.stdout + run.stderr)
        self.assertEqual(run.returncode, 0 if good else 1, run.stderr)
        if not good:
            self.assertIn("REFUSED", run.stderr)

    def test_consistent(self):
        self.verify(True)

    def test_mixed_node(self):
        self.services["wrfcoin-node"]["environment"]["WRFCOIN_NETWORK_ID"] = "testnet"
        self.verify()

    def test_extra_testnet_service(self):
        self.services["collector"] = {"environment": {"WRFCOIN_CHAIN_ID": "888"}}
        self.verify()

    def test_missing_registrar(self):
        del self.services["wrfcoin-station-registrar"]
        self.verify()

    def test_other_genesis(self):
        self.services["wrfcoin-bond-admission"]["environment"]["BOND_ADMISSION_GENESIS_HASH"] = "c" * 64
        self.verify()

    def test_wrong_worker(self):
        self.api["environment"]["WRFCOIN_PRESSURE_WORKER_PUBKEY"] = "c" * 64
        self.verify()

    def test_wrong_socket(self):
        self.api["environment"]["WRFCOIN_PRESSURE_SOCKET"] = "/tmp/other"
        self.verify()

    def test_missing_group(self):
        self.api["group_add"] = []
        self.verify()

    def test_writable_mount(self):
        self.api["volumes"][0]["read_only"] = False
        self.verify()


if __name__ == "__main__":
    unittest.main()
