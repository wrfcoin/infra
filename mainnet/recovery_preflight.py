#!/usr/bin/env python3
"""Local, stopped-image recovery checks. Never start a container or mount a volume."""
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from rehearsal import check_render as render

FEATURES = "full-mining,p2p,hsm,upgrade-notice-fetch,local-proposal-reservation,pin-rejection-fence,share-block-slots"
VOLUMES = {"rehearsal": render.REHEARSAL_VOLUME_NAME, "recovery": render.RECOVERY_VOLUME_NAME}
SECRETS = {"wrfcoin_recovery_reader_token", "wrfcoin_recovery_storage_key"}
RESERVATIONS = {"bft_high_water.json", "bft_high_water.proposal.json"}
HEALTH = ["CMD-SHELL", "curl -sf --max-time 5 http://127.0.0.1:8556/readyz >/dev/null"]
HASH = r"[0-9a-f]{64}"
PUBLIC = ("MAINNET_GENESIS_HASH", "WRFCOIN_PRESSURE_WORKER_PUBKEY", "PRESSURE_GID",
          "BLOCK_ONE_FILE", "RECOVERY_NODE_IMAGE", "RECOVERY_P2P_BOOTSTRAP",
          "RECOVERY_SECRETS_DIR", "RECOVERY_VOLUME")


def require(ok):
    if not ok:
        raise ValueError


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def read_json(data):
    return json.loads(data, object_pairs_hook=unique)


def absolute(value):
    p = Path(value)
    require(p.is_absolute() and p != Path("/") and p.resolve(strict=True) == p)
    return p


def digest(path):
    require(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_size > 0)
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pinned(record):
    path = absolute(record["path"])
    require(digest(path) == record["sha256"])
    return path


def version(text):
    require(re.fullmatch(r"v?\d+\.\d+\.\d+", text))
    return tuple(map(int, text.lstrip("v").split(".")))


def docker(*args, pins=None):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", **(pins or {})}
    result = subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", *args],
                            env=env, stdin=subprocess.DEVNULL, capture_output=True,
                            check=True, timeout=120)
    return result.stdout.strip()


def inspect_image(ref, wanted_id):
    image, = read_json(docker("image", "inspect", ref))
    require(image["Id"] == wanted_id and isinstance(image["RepoDigests"], list) and ref in image["RepoDigests"])
    c = image["Config"]
    require(c["User"] == render.RECOVERY_USER and c["Entrypoint"] == [render.RECOVERY_ENTRYPOINT])
    require(not c.get("Cmd") and not c.get("Volumes") and c["Healthcheck"]["Test"] == HEALTH)
    require(c["Labels"]["io.wrfcoin.role"] == "recovery-sync-only")
    require(c["Labels"]["io.wrfcoin.features"] == FEATURES)
    env = unique([item.split("=", 1) for item in c["Env"]])
    require(set(env) == {"PATH", "WRFCOIN_API_HOST", "WRFCOIN_API_PORT", "RUST_LOG"})
    require(env["WRFCOIN_API_PORT"] == "8556" and env["WRFCOIN_API_HOST"] == "0.0.0.0")
    require(all("\n" not in v and "\r" not in v for v in env.values()))


def image_files(spec):
    # No volume arguments, no image-declared volumes, no start. Host tools hash the copies.
    cid = docker("create", "--pull", "never", "--network", "none", "--no-healthcheck",
                 spec["image_id"]).decode()
    require(re.fullmatch(HASH, cid))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for name, src in [("node", "/usr/local/bin/wrfcoin-node"), ("shim", render.RECOVERY_ENTRYPOINT)]:
                dst = Path(tmp) / name
                docker("cp", cid + ":" + src, str(dst))
                require(digest(dst) == spec[name + "_sha256"] and dst.stat().st_mode & 0o001)
    finally:
        docker("rm", cid)


def metadata(path, directory, modes):
    st = path.lstat()
    require((stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode))
    require(st.st_uid == st.st_gid == 1001 and stat.S_IMODE(st.st_mode) in modes)
    require(directory or (st.st_size > 0 and st.st_nlink == 1))


def record(spec, name):
    source = spec[name]
    data = pinned(source).read_bytes()
    require(hashlib.sha256(data).hexdigest() == source["sha256"])
    doc = read_json(data)
    require(doc["block_one_hash"] == spec["MAINNET_GENESIS_HASH"] and doc["verified"] is True)
    files = doc["files"]
    require(isinstance(files, dict) and RESERVATIONS <= {Path(k).name for k in files})
    return files


def files_under(root):
    for path in root.iterdir():
        require(not path.is_symlink())
        if path.is_dir():
            yield from files_under(path)
        else:
            yield path


def is_restricted_top_level(name):
    lower = name.lower()
    return (
        ".pem" in lower
        or ".key" in lower
        or "signing" in lower
        or "producer" in lower
        or "hsm" in lower
        or "pkcs11" in lower
        or lower == "tokens"
    )


def check_data(root, spec):
    metadata(root, True, {0o700})
    metadata(root / "wrfcoin.redb", False, {0o600})
    # Validate every top-level entry (files AND directories, including empty ones)
    # with the same name and peer_identity.key rules as recovery-entrypoint.sh
    # BEFORE descending into subdirectories.
    for entry in root.iterdir():
        require(not entry.is_symlink())
        if entry.name == "peer_identity.key":
            metadata(entry, False, {0o400, 0o600})
        else:
            require(not is_restricted_top_level(entry.name))
    expected = record(spec, "restored_baseline")
    require("wrfcoin.redb" in expected and RESERVATIONS <= expected.keys())
    actual = set()
    for path in files_under(root):
        name = path.relative_to(root).as_posix()
        require(name in expected)
        if name == "peer_identity.key":
            metadata(path, False, {0o400, 0o600})
        else:
            require(not re.search(r"\.key|\.pem|signing|producer|hsm|pkcs11|^tokens$", name, re.I))
        require(digest(path) == expected[name])
        actual.add(name)
    require(actual == expected.keys())


def preflight(spec):
    pins = {k: spec[k] for k in PUBLIC}
    require(all(isinstance(v, str) and v and v.isprintable() for v in pins.values()))
    require(set(spec) == set(PUBLIC) | {"purpose", "image_id", "features", "compose_min",
            "node_sha256", "shim_sha256", "block_one_file_sha256", "mainnet_base", "inventory", "restored_baseline"})
    ref, image_id, volume = pins["RECOVERY_NODE_IMAGE"], spec["image_id"], pins["RECOVERY_VOLUME"]
    require(re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:" + HASH, ref))
    require(re.fullmatch("sha256:" + HASH, image_id) and spec["features"] == FEATURES)
    require(volume == VOLUMES[spec["purpose"]])
    floor = version(spec["compose_min"])
    require(floor >= (2, 24, 4))
    require(re.fullmatch(HASH, pins["MAINNET_GENESIS_HASH"]) and int(pins["MAINNET_GENESIS_HASH"], 16))
    require(digest(absolute(pins["BLOCK_ONE_FILE"])) == spec["block_one_file_sha256"])
    base = pinned(spec["mainnet_base"])
    require(digest(HERE / "recovery-entrypoint.sh") == spec["shim_sha256"])
    require(re.fullmatch(HASH, spec["node_sha256"]))
    print("OK REVIEWED_INPUTS")

    require(version(docker("compose", "version", "--short").decode()) >= floor)
    inspect_image(ref, image_id)
    print("OK IMAGE_METADATA")
    vol, = read_json(docker("volume", "inspect", volume))
    require(vol["Name"] == volume and vol["Driver"] == "local" and not vol.get("Options"))
    root = absolute(vol["Mountpoint"])
    require(not docker("ps", "-aq", "--filter", "volume=" + volume))
    print("OK EXISTING_VOLUME")

    directory = absolute(pins["RECOVERY_SECRETS_DIR"])
    require(not directory.is_relative_to(root) and not root.is_relative_to(directory))
    metadata(directory, True, {0o500, 0o700})
    require({p.name for p in directory.iterdir()} == SECRETS)
    for name in sorted(SECRETS):
        metadata(directory / name, False, {0o400})
    print("OK SECRET_METADATA")
    for name, sha in record(spec, "inventory").items():
        path = absolute(name)
        require(not path.is_relative_to(root) and not path.is_relative_to(directory) and digest(path) == sha)
    print("OK INVENTORY")
    check_data(root, spec)
    print("OK RESTORED_BASELINE")
    image_files(spec)
    print("OK IMAGE_FILES")

    require(pinned(spec["mainnet_base"]) == base)
    inspect_image(ref, image_id)
    config = read_json(docker("compose", "--env-file", "/dev/null", "-f", str(base),
                              "-f", str(HERE / "rehearsal/compose.identity.yml"),
                              "-f", str(HERE / "compose.recovery.yml"), "config", "--format", "json", pins=pins))
    render.check(config, pins)
    render.check_recovery(config, pins)
    print("OK RENDER_ONLY HOLD")


def main():
    try:
        require(len(sys.argv) == 2)
        spec = read_json(Path(sys.argv[1]).read_bytes())
        require(sys.stdin.isatty() and input("Confirm local inspection and stopped container copy (YES): ") == "YES")
        preflight(spec)
        return 0
    except (Exception, KeyboardInterrupt):
        print("REFUSED HOLD", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
