#!/usr/bin/env python3
"""Check a trusted, peer-agreed chain 888 tip from stdin against the local rotation."""

import argparse
import json
import re
import sys
import time


def allowed(point, slot, producer, now):
    # Three producers, indexed by height modulo three. Reserve the 30 s
    # Docker stop grace period inside the 40 s post-primary window.
    height = point["height"]
    return (
        type(height) is int
        and height > 0
        and height % 3 == slot
        and re.fullmatch(r"[0-9a-f]{64}", producer) is not None
        and int(producer, 16) != 0
        and point["producer"] == producer
        and re.fullmatch(r"[0-9a-f]{64}", point["hash"]) is not None
        and int(point["hash"], 16) != 0
        and -2 <= now - point["stamp"] <= 10
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slot", type=int, choices=range(3), required=True)
    parser.add_argument("--producer", required=True, help="pinned lowercase public key")
    args = parser.parse_args()
    try:
        point = json.load(sys.stdin)
        sys.exit(0 if allowed(point, args.slot, args.producer, time.time()) else 1)
    except (KeyError, TypeError, ValueError, OverflowError):
        sys.exit(1)
