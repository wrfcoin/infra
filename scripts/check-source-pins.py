#!/usr/bin/env python3
"""Fail when the public core4 source pins disagree. Local files only.

Compares testnet/cut-pins.env (what a new node builds) with testnet/release-pins.env (the next release
candidate) and, when given, the node-source and cli-source rows of the website downloads manifest.
"""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
PINS = (('testnet/cut-pins.env', 'WRFCOIN_CUT_CORE4_COMMIT'),
        ('testnet/release-pins.env', 'WRFCOIN_RC_CORE4_COMMIT'))


def read_pin(path, key):
    found = re.findall(r'^%s=(.*)$' % key, path.read_text(), re.M)
    if len(found) != 1 or not re.fullmatch(r'[0-9a-f]{40}', found[0]):
        raise ValueError('%s must carry exactly one 40-hex %s' % (path.name, key))
    return found[0]


def pins(root, manifest=None):
    values = {key: read_pin(root / name, key) for name, key in PINS}
    if manifest is not None:
        rows = json.loads(manifest.read_text())['artifacts']
        for name in ('node-source', 'cli-source'):
            match = [row for row in rows if row.get('id') == name]
            if len(match) != 1 or not match[0].get('commit'):
                raise ValueError('downloads manifest needs exactly one %s row with a commit' % name)
            values['downloads ' + name] = match[0]['commit']
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--downloads-manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        values = pins(args.root, args.downloads_manifest)
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
        print('FAIL: %s' % error)
        return 1
    if len(set(values.values())) != 1:
        print('FAIL: source pins disagree')
        for name, value in values.items():
            print('  %s = %s' % (name, value))
        return 1
    print('PASS: %d source pins name %s' % (len(values), next(iter(values.values()))))
    return 0


if __name__ == '__main__':
    sys.exit(main())
