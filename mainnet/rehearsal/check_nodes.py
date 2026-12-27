"""Compare two saved /network/info responses to the independently released pin."""
import json
import os
import re
import sys


def check(info, genesis):
    if not isinstance(info, dict) or info.get("success") is False or info.get("ok") is False:
        return False
    data = info.get("data", info)
    if not isinstance(data, dict):
        return False
    digest = data.get("genesis_hash")
    work = data.get("weather_work")
    return (data.get("chain_id") == "111" and data.get("network_id") == "mainnet"
            and data.get("sync_status") == "synced"
            and type(data.get("chain_height")) is int and data["chain_height"] >= 1
            and isinstance(digest, str) and digest.removeprefix("0x").lower() == genesis
            and isinstance(work, dict) and work.get("required") is True
            and work.get("task") == "pressure-profile-v1"
            and type(work.get("work_factor")) is int and work["work_factor"] > 0)


if __name__ == "__main__":
    pin = os.getenv("MAINNET_GENESIS_HASH", "")
    if len(sys.argv) != 3 or not re.fullmatch("[0-9a-f]{64}", pin) or pin == "0" * 64:
        sys.exit("Expected MAINNET_GENESIS_HASH and two network info files")
    try:
        if os.path.samefile(*sys.argv[1:]):
            sys.exit("Supply separate node and follower captures")
        for path in sys.argv[1:]:
            with open(path, encoding="utf-8") as source:
                if not check(json.load(source), pin):
                    sys.exit("REFUSED: network, genesis, sync or pressure mismatch")
    except (OSError, ValueError):
        sys.exit("REFUSED: unreadable network info")
    print("Both captures match the post-cut network and pressure profile")
