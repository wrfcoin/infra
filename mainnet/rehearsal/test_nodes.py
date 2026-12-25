import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_nodes import check

PIN = "a" * 64
NODE = dict(chain_id="111", network_id="mainnet", genesis_hash="0x" + PIN, chain_height=2,
            sync_status="synced", weather_work=dict(task="pressure-profile-v1", required=True, work_factor=1000))


class Nodes(unittest.TestCase):
    def test_raw_and_wrapped(self):
        self.assertTrue(check(NODE, PIN))
        self.assertTrue(check({"ok": True, "data": NODE}, PIN))

    def test_mismatch(self):
        self.assertFalse(check({"ok": False, "data": NODE}, PIN))
        for field, value in (("chain_id", "888"), ("chain_id", 111), ("network_id", "testnet"),
                             ("sync_status", "syncing"), ("genesis_hash", "b"*64),
                             ("weather_work", {}), ("chain_height", False)):
            with self.subTest(field=field):
                self.assertFalse(check({**NODE, field: value}, PIN))


if __name__ == "__main__":
    unittest.main()
