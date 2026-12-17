#!/usr/bin/env python3
"""Check the local chain 888 tip or a trusted tip from stdin against the rotation.

Another chain must be named in full: --chain-id, --network-id, --genesis and --port.
"""

import argparse
import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from functools import partial
from http.client import HTTPConnection, HTTPException
from pathlib import Path


GENESIS = "553a3758386d9631037d7469686acb4a121ced81dcf5cde256e2d05667c5f332"
PORT = 8556
BUDGET = Path.home() / ".local/state/wrfcoin-pcscd/tip-reads"


def require(ok):
    if not ok:
        raise ValueError("unverified local tip")


def reserve_read(port=PORT):
    # Shared by successive guard processes. Charge failed requests too.
    # The limit protects one node, so a node on another port has its own ledger.
    name = BUDGET.name if port == PORT else f"{BUDGET.name}-{port}"
    BUDGET.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkdir's mode only applies to a new directory. Keep the correction
    # on the opened directory even if the pathname changes.
    directory = os.open(BUDGET.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(directory, 0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        fd = os.open(name, flags, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "a+") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        now = time.time_ns()
        ledger.seek(0)
        recent = [t for t in map(int, ledger) if now - t <= 60_000_000_000]
        require(len(recent) < 30)
        ledger.truncate(0)
        ledger.writelines(f"{t}\n" for t in [*recent, now])


def get_local(path, port=PORT):
    reserve_read(port)
    # Direct loopback only. No proxy lookup, credentials or redirect handling.
    conn = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        require(response.status == 200)
        body = response.read(4_194_305)
        require(len(body) <= 4_194_304)
        obj = json.loads(body)
        require(isinstance(obj, dict) and obj.get("success", True) is True)
        data = obj.get("data", obj)
        require(isinstance(data, dict))
        return data
    finally:
        conn.close()


def verified_tip(chain_id="888", network_id="testnet", genesis=GENESIS, port=PORT):
    read = get_local if port == PORT else partial(get_local, port=port)
    info = read("/network/info")
    h = info["chain_height"]
    require(
        info["network_id"] == network_id
        and info["chain_id"] == chain_id
        and info["genesis_hash"] in (genesis, "0x" + genesis)
        and info["sync_status"] == "synced"
        and type(info["peer_count"]) is int
        and info["peer_count"] > 0
        and type(h) is int
        and h > 0
    )
    block = read(f"/chain/block/{h}")
    latest = read("/chain/blocks?limit=1")
    # Re-read the tip last. A block arriving during the check closes the window.
    require(isinstance(latest["blocks"], list) and len(latest["blocks"]) == 1)
    summary = latest["blocks"][0]
    require(
        all(
            type(n) is int and n == h
            for n in (block["height"], latest["chain_height"], summary["height"])
        )
    )
    digest = block["hash"]
    require(
        digest == summary["hash"]
        and re.fullmatch("[0-9a-f]{64}", digest)
        and int(digest, 16)
    )
    key = block["producer_pubkey"]
    require(
        isinstance(key, list)
        and len(key) == 32
        and any(key)
        and all(type(n) is int and 0 <= n <= 255 for n in key)
    )
    raw = block["timestamp"]
    require(isinstance(raw, str) and raw == summary["timestamp"])
    # Chrono can emit nanoseconds. Python 3.10 accepts at most six digits.
    raw = re.sub(r"(\.\d{6})\d{3}(?=Z$|\+00:00$)", r"\1", raw)
    stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    require(stamp.tzinfo == timezone.utc)
    return dict(
        height=h, hash=digest, producer=bytes(key).hex(), stamp=stamp.timestamp()
    )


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
    parser.add_argument(
        "--local", action="store_true", help="Read the loopback node instead of stdin"
    )
    # The node reports its chain id as a string. Compare it as one, never as a number.
    parser.add_argument("--chain-id", help="expected chain id, default 888")
    parser.add_argument("--network-id", help="expected network id, default testnet")
    parser.add_argument("--genesis", help="expected genesis hash, lowercase hex")
    parser.add_argument("--port", type=int, help="loopback API port, default 8556")
    args = parser.parse_args()
    chain = (args.chain_id, args.network_id, args.genesis, args.port)
    if any(v is not None for v in chain):
        # Never mix one chain's expectations with another's defaults.
        if None in chain or not args.local:
            parser.error("another chain needs --local and all four chain options")
        if not (
            args.chain_id
            and args.network_id
            and re.fullmatch("[0-9a-f]{64}", args.genesis)
            and int(args.genesis, 16)
            and 0 < args.port < 65536
        ):
            parser.error("invalid chain options")
    else:
        chain = ()
    try:
        point = verified_tip(*chain) if args.local else json.load(sys.stdin)
        sys.exit(0 if allowed(point, args.slot, args.producer, time.time()) else 1)
    except (HTTPException, OSError, KeyError, TypeError, ValueError, OverflowError):
        sys.exit(1)
