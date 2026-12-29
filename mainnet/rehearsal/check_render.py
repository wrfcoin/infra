"""Validate a rendered Compose JSON stream without printing its environment."""
import ipaddress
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


# Strict allowlist for wrfcoin-node in follow-only recovery posture.
# Sources (core4 e5a1d59f):
#   - WRFCOIN_NETWORK_ID / WRFCOIN_CHAIN_ID: main.rs:1472,2249,16614
#   - WRFCOIN_GENESIS_HASH:                  main.rs:1749,3124,5675
#   - WRFCOIN_SYNC_ONLY:                     main.rs:836-908
#   - WRFCOIN_P2P_PROFILE:                   main.rs:768,806-834
#   - WRFCOIN_P2P_ENABLED:                   main.rs:794-833 (only allowed if "true")
#   - WRFCOIN_P2P_NODE_ROLE:                 main.rs:2022-2038
#   - WRFCOIN_P2P_BOOTSTRAP:                 main.rs:2002-2005,2043-2062
#   - WRFCOIN_DATA_DIR:                      main.rs:2372-2376 (/data/wrfcoin.redb)
# Literal API tokens (WRFCOIN_*_TOKEN), storage keys (WRFCOIN_STORAGE_ENCRYPTION_KEY),
# auth/encryption bypasses, and every signing variable are refused by omission.
RECOVERY_NODE_ALLOWED_ENV = frozenset({
    "WRFCOIN_NETWORK_ID",
    "WRFCOIN_CHAIN_ID",
    "WRFCOIN_GENESIS_HASH",
    "WRFCOIN_SYNC_ONLY",
    "WRFCOIN_P2P_PROFILE",
    "WRFCOIN_P2P_ENABLED",
    "WRFCOIN_P2P_NODE_ROLE",
    "WRFCOIN_P2P_BOOTSTRAP",
    "WRFCOIN_DATA_DIR",
    "RUST_LOG",
    "TZ",
})

RECOVERY_VOLUME_NAME = "wrfcoin_mainnet_111_recovery_data"

# Only non-signing reference-only external secrets are allowed on wrfcoin-node.
RECOVERY_ALLOWED_SECRETS = frozenset({
    "wrfcoin_recovery_reader_token",
    "wrfcoin_recovery_storage_key",
})

_DIGEST_IMAGE_RE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
_BASE58_BTC_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _b58decode_btc(text):
    require(bool(text), "empty peer id")
    num = 0
    for ch in text:
        idx = _BASE58_BTC_ALPHABET.find(ch)
        require(idx >= 0, "peer id contains non-Base58BTC character")
        num = num * 58 + idx
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(text) - len(text.lstrip("1"))
    return b"\x00" * pad + raw


def _read_uvarint(data, offset):
    result = 0
    shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, offset
        shift += 7
        require(shift <= 63, "varint overflow in peer id multihash")
    raise ValueError("truncated varint in peer id multihash")


def _check_peer_id(peer_id):
    raw = _b58decode_btc(peer_id)
    code, pos = _read_uvarint(raw, 0)
    length, pos = _read_uvarint(raw, pos)
    digest = raw[pos:]
    require(len(digest) == length and length > 0, "invalid peer id multihash length")
    # libp2p PeerIds use identity (0x00, <=42 bytes) or sha2-256 (0x12, 32 bytes).
    if code == 0x00:
        require(length <= 42, "identity peer id multihash too long")
    elif code == 0x12:
        require(length == 32, "sha2-256 peer id must be 32 bytes")
    else:
        raise ValueError("unsupported peer id multihash code")


def _check_multiaddr(peer):
    require(peer.startswith("/"), "multiaddr must start with '/'")
    parts = peer[1:].split("/")
    require(len(parts) >= 6 and all(parts), "incomplete multiaddr")
    host_proto, host_val, transport, port_raw = parts[0], parts[1], parts[2], parts[3]
    if host_proto == "ip4":
        try:
            ipaddress.IPv4Address(host_val)
        except ValueError as exc:
            raise ValueError("invalid ip4 address in bootstrap peer") from exc
    elif host_proto == "ip6":
        try:
            ipaddress.IPv6Address(host_val)
        except ValueError as exc:
            raise ValueError("invalid ip6 address in bootstrap peer") from exc
    elif host_proto in ("dns", "dns4", "dns6"):
        labels = host_val.split(".")
        require(all(_DNS_LABEL_RE.fullmatch(lbl) for lbl in labels), "invalid dns host in bootstrap peer")
    else:
        raise ValueError("unsupported host protocol in bootstrap peer")

    require(transport in ("tcp", "udp"), "unsupported transport in bootstrap peer")
    require(re.fullmatch(r"[0-9]+", port_raw) is not None, "invalid port in bootstrap peer")
    port = int(port_raw)
    require(1 <= port <= 65535, "bootstrap peer port out of range 1..65535")

    rest = parts[4:]
    if rest[0] == "quic-v1":
        require(transport == "udp", "quic-v1 requires udp transport")
        rest = rest[1:]
    require(len(rest) == 2 and rest[0] == "p2p", "bootstrap peer must end with /p2p/<peer_id>")
    _check_peer_id(rest[1])


def _parse_bootstrap_peers(raw, label="WRFCOIN_P2P_BOOTSTRAP"):
    require(isinstance(raw, str) and raw.strip(), f"recovery node requires non-empty {label}")
    peers = [p.strip() for p in raw.split(",") if p.strip()]
    require(bool(peers), f"recovery node requires at least one bootstrap peer in {label}")
    for peer in peers:
        _check_multiaddr(peer)
    return peers


def _check_bootstrap_peers(rendered_raw, approved_raw):
    rendered_peers = _parse_bootstrap_peers(rendered_raw, "WRFCOIN_P2P_BOOTSTRAP")
    approved_peers = _parse_bootstrap_peers(approved_raw, "approved RECOVERY_P2P_BOOTSTRAP")
    require(rendered_peers == approved_peers,
            "rendered WRFCOIN_P2P_BOOTSTRAP does not match approved RECOVERY_P2P_BOOTSTRAP")


def _check_recovery_secrets(node, top_secrets):
    node_secrets = node.get("secrets") or []
    sources = []
    for entry in node_secrets:
        require(isinstance(entry, dict), "malformed secret entry on wrfcoin-node")
        src = entry.get("source")
        target = entry.get("target")
        require(src in RECOVERY_ALLOWED_SECRETS, "unexpected secret on wrfcoin-node")
        require(target == f"/run/secrets/{src}", "unexpected secret target path")
        sources.append(src)
    require(set(sources) == RECOVERY_ALLOWED_SECRETS and len(sources) == len(RECOVERY_ALLOWED_SECRETS),
            "wrfcoin-node must mount exactly the approved non-signing secret references")
    for name in RECOVERY_ALLOWED_SECRETS:
        spec = (top_secrets or {}).get(name)
        require(isinstance(spec, dict)
                and spec.get("external") is True
                and spec.get("name") == name
                and not spec.get("file")
                and not spec.get("environment"),
                "recovery secret must be an external reference with exact name")


def check_recovery(config, pins=None):
    """Validate strict follow-only recovery invariants layered on compose.identity.yml."""
    pins = pins or {}
    services = config["services"]
    require("wrfcoin-node" in services, "missing wrfcoin-node")

    # 1. Exactly one runnable service: wrfcoin-node. Refuse inherited side surfaces on EVERY service.
    for name, service in services.items():
        require(not service.get("env_file"), name + " must not set env_file in recovery")
        require(not service.get("configs"), name + " must not mount configs in recovery")
        require(not service.get("devices"), name + " must not pass devices in recovery")
        require(not service.get("privileged"), name + " must not run privileged in recovery")
        require(not service.get("volumes_from"), name + " must not set volumes_from in recovery")
        require(not service.get("post_start"), name + " must not set post_start hooks in recovery")
        require(not service.get("pre_stop"), name + " must not set pre_stop hooks in recovery")
        hc = service.get("healthcheck")
        if isinstance(hc, dict) and hc.get("test") and not hc.get("disable"):
            raise ValueError(name + " must not define healthcheck commands in recovery")
        net_mode = service.get("network_mode")
        require(net_mode is None or (
            net_mode not in ("host", "none") and not str(net_mode).startswith("service:")
        ), name + " must not use host, none, or shared service network_mode")
        deploy = service.get("deploy") or {}
        require(deploy.get("restart_policy") is None,
                name + " must not set deploy.restart_policy in recovery")
        replicas = deploy.get("replicas")
        if name == "wrfcoin-node":
            require(replicas == 1, "wrfcoin-node must have deploy.replicas == 1")
        else:
            require(replicas == 0, name + " must be disabled (deploy.replicas: 0) in recovery")
            require(not service.get("secrets"), name + " must not mount secrets in recovery")
            for vol in service.get("volumes") or []:
                require(vol.get("target") != "/data", name + " must not mount /data")
                require(str(vol.get("source", "")) != RECOVERY_VOLUME_NAME,
                        name + " must not mount recovery volume")

    node = services["wrfcoin-node"]
    env = node.get("environment") or {}

    # 2. Immutable launch contract on wrfcoin-node (image pinned AND equal to approved digest).
    require(node.get("restart") == "no", "recovery node restart must be 'no'")
    approved_image = pins.get("RECOVERY_NODE_IMAGE", "")
    require(_DIGEST_IMAGE_RE.fullmatch(approved_image) is not None,
            "RECOVERY_NODE_IMAGE must be pinned by @sha256 digest")
    require(node.get("image") == approved_image,
            "recovery node image does not match approved RECOVERY_NODE_IMAGE digest")
    require(node.get("command") is None, "recovery node must not override command")
    require(node.get("entrypoint") is None, "recovery node must not override entrypoint")
    require(not node.get("tmpfs"), "recovery node must not mount tmpfs")
    require(not (node.get("ports") or []), "recovery node must not publish ports")

    # 3. Environment posture: sync-only, sentry, required P2P, valid peers, no literal secrets.
    require(env.get("WRFCOIN_SYNC_ONLY") == "1", "recovery node requires WRFCOIN_SYNC_ONLY=1")
    require(env.get("WRFCOIN_P2P_PROFILE") == "required",
            "recovery node requires WRFCOIN_P2P_PROFILE=required")
    enabled = env.get("WRFCOIN_P2P_ENABLED")
    require(enabled is None or enabled == "true", "conflicting WRFCOIN_P2P_ENABLED")
    require(env.get("WRFCOIN_P2P_NODE_ROLE") == "sentry",
            "recovery node requires WRFCOIN_P2P_NODE_ROLE=sentry")
    _check_bootstrap_peers(env.get("WRFCOIN_P2P_BOOTSTRAP"), pins.get("RECOVERY_P2P_BOOTSTRAP"))
    require(env.get("WRFCOIN_DATA_DIR") == "/data", "recovery node requires WRFCOIN_DATA_DIR=/data")
    extra_env = sorted(set(env) - RECOVERY_NODE_ALLOWED_ENV)
    require(not extra_env, "recovery node has non-allowlisted env vars")

    # 4. Reference-only non-signing secrets.
    _check_recovery_secrets(node, config.get("secrets"))

    # 5. Exact single writable root external recovery volume (no read_only, no subpath, exact backing name).
    mounts = node.get("volumes") or []
    require(len(mounts) == 1, "recovery node must have exactly one mount (/data)")
    data_mount = mounts[0]
    vol_opts = data_mount.get("volume") or {}
    require(data_mount.get("type") == "volume"
            and data_mount.get("target") == "/data"
            and data_mount.get("source") == RECOVERY_VOLUME_NAME
            and data_mount.get("read_only") is not True
            and not vol_opts.get("subpath"),
            "recovery node requires exact writable root pre-restored recovery volume mount")
    top_vols = config.get("volumes") or {}
    vol_spec = top_vols.get(RECOVERY_VOLUME_NAME)
    require(isinstance(vol_spec, dict)
            and vol_spec.get("external") is True
            and vol_spec.get("name") == RECOVERY_VOLUME_NAME
            and not vol_spec.get("driver_opts"),
            "recovery volume must be external with exact backing name and no driver_opts")


if __name__ == "__main__":
    recovery_mode = "--recovery" in sys.argv[1:]
    try:
        rendered = json.load(sys.stdin)
        check(rendered, os.environ)
        if recovery_mode:
            check_recovery(rendered, os.environ)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        label = str(exc) if recovery_mode and isinstance(exc, ValueError) else "incomplete or inconsistent rehearsal configuration"
        sys.exit(f"REFUSED: {label}")
    if recovery_mode:
        print(
            "Mainnet recovery overlay and identity inputs agree "
            "(RENDER-ONLY HOLD: cannot attest image contents, inherited image settings, "
            "physical key absence, restored DB contents, or secret delivery; launch_api "
            "lacks *_FILE secret loading and requires a reviewed secret-to-environment "
            "startup shim for WRFCOIN_READER_TOKEN and WRFCOIN_STORAGE_ENCRYPTION_KEY; "
            "no recovery start authorized)"
        )
    else:
        print("Mainnet rehearsal identity and pressure inputs agree")
