"""Validate a rendered Compose JSON stream without printing its environment."""
import json
import os
import re
import sys


def require(ok, label):
    if not ok:
        raise ValueError(label)


def check(config, pins):
    genesis = pins.get("MAINNET_GENESIS_HASH", "")
    worker = pins.get("WRFCOIN_PRESSURE_WORKER_PUBKEY", "")
    for pin in (genesis, worker):
        require(re.fullmatch("[0-9a-f]{64}", pin) and pin != "0" * 64, "invalid release pin")
    require(genesis != worker, "identical release pins")
    gid = pins.get("PRESSURE_GID", "")
    require(re.fullmatch("[1-9][0-9]{0,9}", gid) and int(gid) < 4294967295, "socket group")
    block = pins.get("BLOCK_ONE_FILE", "")
    require(os.path.isabs(block) and block != "/", "block-one file")
    services = config["services"]
    roles = {"wrfcoin-node": "WRFCOIN", "wrfcoin-backend": "WRFCOIN",
             "wrfcoin-station-registrar": "STATION_REGISTRAR", "wrfcoin-bond-admission": "BOND_ADMISSION"}
    for name, service in services.items():
        env = service.get("environment") or {}
        if name in roles or "WRFCOIN_CHAIN_ID" in env or "WRFCOIN_NETWORK_ID" in env:
            require(env.get("WRFCOIN_CHAIN_ID") == "111" and env.get("WRFCOIN_NETWORK_ID") == "mainnet",
                    "mixed or missing chain identity")
    for name, prefix in roles.items():
        require(name in services, "missing " + name)
        service = services[name]
        env = service["environment"]
        require(env.get(prefix + "_GENESIS_HASH") == genesis, name + " genesis")
        if name == "wrfcoin-node":
            continue
        if name == "wrfcoin-backend":
            source = target = "/run/wrfcoin-pressure"
            require(env.get("WRFCOIN_PRESSURE_SOCKET") == target + "/worker.sock", "socket path")
            require(env.get("WRFCOIN_PRESSURE_WORKER_PUBKEY") == worker, "worker pin")
            require(gid in service.get("group_add", []), "missing socket group")
            require(env.get("NETWORK_NODES_READ_ENABLED") == "false", "testnet roster")
        else:
            source, target = block, "/run/wrfcoin/block-one.json"
            require(env.get(prefix + "_MAINNET_BLOCK_ONE") == target, name + " block-one path")
        mounts = [m for m in service.get("volumes", []) if m.get("target") == target]
        require(len(mounts) == 1 and mounts[0].get("source") == source
                and mounts[0].get("type") == "bind" and mounts[0].get("read_only") is True,
                name + " read-only mount")


if __name__ == "__main__":
    try:
        check(json.load(sys.stdin), os.environ)
    except (KeyError, TypeError, ValueError, AttributeError):
        sys.exit("REFUSED: incomplete or inconsistent rehearsal configuration")
    print("Mainnet rehearsal identity and pressure inputs agree")
