"""The shipped source pins agree, and check-source-pins.py fails when any one of them differs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/check-source-pins.py'
A, B = 'a' * 40, 'b' * 40


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=30)


class SourcePins(unittest.TestCase):
    def fixture(self, cut=A, rc=A, node=A, cli=A):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, root)
        (root / 'testnet').mkdir()
        (root / 'testnet/cut-pins.env').write_text('WRFCOIN_CUT_CORE4_COMMIT=%s\n' % cut)
        (root / 'testnet/release-pins.env').write_text('WRFCOIN_RC_CORE4_COMMIT=%s\n' % rc)
        manifest = root / 'manifest.json'
        manifest.write_text(json.dumps({'artifacts': [{'id': 'node-source', 'commit': node},
                                                      {'id': 'cli-source', 'commit': cli}]}))
        return ['--root', str(root), '--downloads-manifest', str(manifest)]

    def test_shipped_pins_agree(self):
        result = run()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_agreement_passes(self):
        self.assertEqual(run(*self.fixture()).returncode, 0)

    def test_each_single_difference_fails(self):
        for name in ('cut', 'rc', 'node', 'cli'):
            result = run(*self.fixture(**{name: B}))
            self.assertEqual(result.returncode, 1, name)
            self.assertIn('disagree', result.stdout)

    def test_short_or_missing_pin_fails(self):
        self.assertEqual(run(*self.fixture(cut='abc1234')).returncode, 1)


if __name__ == '__main__':
    unittest.main()
