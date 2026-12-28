#!/usr/bin/env python3
"""Compare two complete Compose config JSON streams without logging their contents."""

import argparse
import json
import re
from pathlib import Path

NODE = "wrfcoin-node"
INIT = "softhsm-init"
MODULE = "/usr/lib/x86_64-linux-gnu/libykcs11.so"


class Refusal(ValueError):
    """Only static, non-sensitive reasons may be presented to the operator."""


def require(ok, message):
    if not ok:
        raise Refusal(message)


def unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "ambiguous JSON")
        obj[key] = value
    return obj


def canonical(value):
    # Object order is immaterial. Keep list order and distinguish true from 1.
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def verify(before, after):
    require(before["name"] == "testnet", "unexpected project")
    services = before["services"]
    require(not {"pcscd-broker", "softhsm-seed-init", "wrfcoin-seed"}.intersection(services),
            "broker or seed mode is unsupported")
    node = services[NODE]
    env = node["environment"]
    require(env.get("WRFCOIN_HSM_MODE") == "yubikey" and env.get("WRFCOIN_HSM_MODULE_PATH") == MODULE,
            "direct hardware module required")
    require(env["WRFCOIN_SYNC_ONLY"] in ("0", "false", "off", "no")
            and env.get("WRFCOIN_P2P_NODE_ROLE", "").strip().lower() in ("", "public", "validator"),
            "unsupported node role")
    require(not any("${" in value for key, value in env.items() if key.startswith("WRFCOIN_HSM_")),
            "unresolved hardware setting")
    require(env.get("WRFCOIN_HSM_PIN_ENV") == "WRFCOIN_HSM_PIN" and env["WRFCOIN_HSM_PIN"].strip()
            and env["WRFCOIN_HSM_TOKEN_LABEL"].strip(), "missing hardware configuration")
    for suffix in ("KEY_LABEL", "PUBKEY_LABEL"):
        snapshot = env["WRFCOIN_HSM_" + suffix].strip()
        producer = env["WRFCOIN_HSM_PRODUCER_" + suffix].strip()
        require(snapshot and producer and snapshot != producer, "distinct signing labels required")

    device, = node["devices"]
    source = device["source"]
    require(re.fullmatch(r"/dev/bus/usb/[0-9]{3}/[0-9]{3}", source)
            and device["target"] == source and device["permissions"] in ("rw", "rwm"),
            "select one direct USB device")
    require(not node.get("privileged"), "privileged node is unsupported")
    dependencies = {name: {"condition": "service_healthy", "required": True}
                    for name in ("postgres", "redis", INIT)}
    require(dependencies.keys() <= services.keys() and canonical(node["depends_on"]) == canonical(dependencies),
            "unexpected baseline dependencies")
    volumes = before["volumes"]
    require(volumes["node-data"]["name"] == "testnet_node-data"
            and sum(v.get("name") == "testnet_node-data" for v in volumes.values()) == 1,
            "unexpected data volume or alias")
    require(len(services[INIT]["volumes"]) == 1, "unexpected initializer mounts")
    for name, service in services.items():
        require(not service.get("volumes_from"), "inherited volumes cannot establish exclusive access")
        for volume in service.get("volumes", []):
            if volume["type"] == "bind":
                path = volume["source"].rstrip("/")
                # The base monitoring service reads the host filesystem at /host.
                if name == "node-exporter" and path == "" and volume.get("read_only") is True:
                    continue
                require(source != path and not source.startswith(path + "/"), "USB device is bind-mounted")
        if name != NODE:
            require(INIT not in service.get("depends_on", {}), "another service depends on the initializer")
            for other in service.get("devices", []):
                path = other["source"].rstrip("/")
                require(source != path and not source.startswith(path + "/"), "USB device is shared")
        mounts = [v for v in service.get("volumes", []) if v.get("source") == "node-data"]
        if name in (NODE, INIT):
            mount, = mounts
            require(mount["type"] == "volume" and mount["target"] == "/app/data" and not mount.get("read_only"),
                    "unexpected node data mount")
        else:
            require(not mounts, "unexpected node data consumer")

    # Only two removals are permitted. Compare every other rendered field.
    del services[INIT], node["depends_on"][INIT]
    require(canonical(before) == canonical(after), "unexpected change in the rendered project")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    try:
        verify(*(json.loads(p.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
                 for p in (args.before, args.after)))
    except Refusal as error:
        print(f"HOLD: {error}")
        return 1
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError):
        print("HOLD: missing or malformed Compose input")
        return 1
    print("PASS: only the initializer and its node dependency were removed (render comparison only)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
