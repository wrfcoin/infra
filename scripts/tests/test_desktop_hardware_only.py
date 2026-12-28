"""Synthetic Compose renders and a boot-heal fixture. No daemon or USB access."""
from copy import deepcopy
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
NET = ROOT / "testnet"
OVERLAY = NET / "docker-compose.hardware-only.desktop.yml"
CHECK = NET / "scripts/check-desktop-hardware-only.py"
NODE = "wrfcoin-node"
INIT = "softhsm-init"
USB = "/dev/bus/usb/099/003"
SENTINEL = "synthetic-value-must-not-appear"


def render(*extra):
    fixtures = (
        "POSTGRES_PASSWORD REDIS_PASSWORD WRFCOIN_OPERATOR_TOKEN WRFCOIN_CONTRIBUTOR_TOKEN "
        "JWT_SECRET OAUTH_STATE_SECRET RPC_API_KEY ADMIN_TOKEN GRAFANA_ADMIN_PASSWORD "
        "N8N_WEBHOOK_SECRET WRFCOIN_HSM_TOKEN_LABEL WRFCOIN_HSM_PIN"
    )
    env = {k: SENTINEL for k in fixtures.split()}
    env.update({k: os.environ[k] for k in ("HOME", "PATH", "DOCKER_CONFIG") if k in os.environ})
    env["DOCKER_HOST"] = "unix:///nonexistent/compose-render-only.sock"
    files = [NET / f"docker-compose.{suffix}.yml" for suffix in ("testnet", "override", "desktop", "yubikey.desktop")]
    args = ["bash", NET / "tests/render-testnet-compose.sh", "--env-file", "/dev/null"]
    for file in [*files, *extra]:
        args.extend(["-f", file])
    result = subprocess.run([*args, "config", "--format", "json"], env=env, capture_output=True, check=True)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    selected = tmp_path_factory.mktemp("device") / "select.yml"
    selected.write_text(f'services:\n  {NODE}:\n    devices: !override ["{USB}:{USB}:rw"]\n')
    return render(selected), render(selected, OVERLAY)


def check(tmp_path, before, after, accepted=False):
    paths = [tmp_path / "before.json", tmp_path / "after.json"]
    for path, data in zip(paths, (before, after)):
        path.write_text(data if isinstance(data, str) else json.dumps(data))
    result = subprocess.run([sys.executable, CHECK, *paths], capture_output=True, text=True)
    assert SENTINEL not in result.stdout + result.stderr
    assert result.returncode == (0 if accepted else 1), result.stderr
    assert ("PASS" if accepted else "HOLD") in (result.stdout + result.stderr)


def test_real_render(pair, tmp_path):
    before, after = pair
    assert INIT in before["services"] and INIT not in after["services"]
    assert set(after["services"][NODE]["depends_on"]) == {"postgres", "redis"}
    check(tmp_path, before, after, accepted=True)


@pytest.mark.parametrize("image", ["image-local", "image-rollback"])
def test_explicit_image_preserved(tmp_path, image):
    selected = tmp_path / "select.yml"
    selected.write_text(f'services:\n  {NODE}:\n    devices: !override ["{USB}:{USB}:rw"]\n')
    files = [NET / f"docker-compose.{image}.yml", selected]
    check(tmp_path, render(*files), render(*files, OVERLAY), accepted=True)


def test_unrestricted_usb_is_not_a_selected_reader(tmp_path):
    check(tmp_path, render(), render(OVERLAY))


@pytest.mark.parametrize("case", [
    "software", "sync", "other-user", "missing-volume", "changed-mount", "other-dependent",
    "added-dependency", "weak-condition", "optional", "usb-target", "usb-missing", "second-usb",
    "role-alias", "aliased-volume", "project", "broker", "usb-shared",
    "inherited", "whole-bus-bind", "missing-label", "sentry", "unresolved", "extra-init-volume",
])
def test_refuse_unsupported_baseline_even_if_only_init_removed(pair, tmp_path, case):
    before = deepcopy(pair[0])
    services = before["services"]
    node = services[NODE]
    env = node["environment"]
    if case == "software":
        env["WRFCOIN_HSM_MODULE_PATH"] = "/usr/lib/softhsm/libsofthsm2.so"
    elif case == "sync":
        env["WRFCOIN_SYNC_ONLY"] = "1"
    elif case == "other-user":
        services["redis"]["volumes"].append(deepcopy(node["volumes"][0]))
    elif case == "missing-volume":
        services[INIT]["volumes"] = []
    elif case == "changed-mount":
        node["volumes"][0]["target"] = "/tmp"
    elif case == "other-dependent":
        services["redis"]["depends_on"] = {INIT: {"condition": "service_started"}}
    elif case == "added-dependency":
        node["depends_on"]["extra"] = {"condition": "service_healthy", "required": True}
    elif case == "weak-condition":
        node["depends_on"]["redis"]["condition"] = "service_started"
    elif case == "optional":
        node["depends_on"]["postgres"]["required"] = False
    elif case == "usb-target":
        node["devices"][0]["target"] = "/dev/null"
    elif case == "usb-missing":
        del node["devices"]
    elif case == "second-usb":
        node["devices"] *= 2
    elif case == "role-alias":
        env["WRFCOIN_HSM_PRODUCER_KEY_LABEL"] = env["WRFCOIN_HSM_KEY_LABEL"]
    elif case == "aliased-volume":
        before["volumes"]["alias"] = deepcopy(before["volumes"]["node-data"])
    elif case == "project":
        before["name"] = "other"
    elif case == "broker":
        services["pcscd-broker"] = {"image": "example/broker"}
    elif case == "inherited":
        services["redis"]["volumes_from"] = [NODE]
    elif case == "whole-bus-bind":
        node["volumes"].append({"type": "bind", "source": "/dev/bus/usb", "target": "/dev/bus/usb"})
    elif case == "missing-label":
        del env["WRFCOIN_HSM_PRODUCER_PUBKEY_LABEL"]
    elif case == "sentry":
        env["WRFCOIN_P2P_NODE_ROLE"] = "sentry"
    elif case == "unresolved":
        env["WRFCOIN_HSM_TOKEN_LABEL"] = "${WRFCOIN_HSM_TOKEN_LABEL:?required}"
    elif case == "extra-init-volume":
        services[INIT]["volumes"].append({"type": "volume", "source": "extra", "target": "/other"})
    elif case == "usb-shared":
        services["redis"]["devices"] = deepcopy(node["devices"])
    after = deepcopy(before)
    del after["services"][INIT], after["services"][NODE]["depends_on"][INIT]
    check(tmp_path, before, after)


@pytest.mark.parametrize("case", ["unchanged", "image", "env", "db", "required-type", "services", "name", "malformed", "duplicate"])
def test_refuse_render_drift(pair, tmp_path, case):
    before, after = deepcopy(pair)
    node = after["services"][NODE]
    if case == "unchanged":
        after = before
    elif case == "image":
        node["image"] = "example/changed"
    elif case == "env":
        node["environment"]["WRFCOIN_HSM_PIN"] = "different"
    elif case == "db":
        del node["depends_on"]["postgres"]
    elif case == "required-type":
        node["depends_on"]["redis"]["required"] = 1
    elif case == "services":
        del after["services"]["redis"]
    elif case == "name":
        after["name"] = "other"
    elif case == "malformed":
        after = "{" + SENTINEL
    elif case == "duplicate":
        after = '{"name":"' + SENTINEL + '",' + json.dumps(after)[1:]
    check(tmp_path, before, after)


@pytest.mark.parametrize("profiles,missing,proceed", [
    ("seed", "softhsm-init", False),
    ("seed", "softhsm-seed-init", False),
    ("seed", "render-error", False),
    ("seed", "none", True),
    ("", "softhsm-seed-init", True),
    ("", "softhsm-init", False),
])
def test_boot_heal_does_not_accept_orphaned_custody(tmp_path, profiles, missing, proceed):
    # Use a disposable Compose directory and stub every host observation.
    shutil.copy(NET / "boot-heal.sh", tmp_path)
    (tmp_path / "lib").mkdir()
    shutil.copy(NET / "lib/compose-inputs.sh", tmp_path / "lib")
    config = tmp_path / "custody"
    rows = ["HSM_INIT_IMAGE_IDS=sha256:" + "a" * 64]
    for role in (["NODE", "SEED"] if profiles else ["NODE"]):
        rows.append(f"HSM_INIT_{role}_VOLUME_MOUNTPOINT=/fixture")
        for field in ["CMD", "ENTRYPOINT", "HEALTHCHECK", "PUBLIC_KEY"]:
            rows.append(f"HSM_INIT_{role}_{field}_SHA256=" + "f" * 64)
    config.write_text("\n".join(rows) + "\n")
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/bash
case "$*" in
  info) exit 0 ;;
  *" config --services")
    [[ "$MISSING" != render-error ]] || exit 1
    for name in wrfcoin-node softhsm-init softhsm-seed-init; do
      if [[ "$name" != "$MISSING" ]]; then echo "$name"; fi
    done ;;
  *) echo unexpected > unexpected; exit 1 ;;
esac
""")
    docker.chmod(0o700)
    findmnt = tmp_path / "findmnt"
    findmnt.write_text("#!/bin/bash\necho reached > observed; exit 1\n")
    findmnt.chmod(0o700)
    result = subprocess.run(["bash", "boot-heal.sh", "--compose-up-only"], cwd=tmp_path, capture_output=True,
                            text=True, timeout=10, env={"PATH": f"{tmp_path}:/usr/bin:/bin", "MISSING": missing,
                            "COMPOSE_PROFILES": profiles, "WRFCOIN_BOOT_HEAL_HSM_CUSTODY_CONFIG": str(config)})
    assert result.returncode != 0
    assert not (tmp_path / "unexpected").exists()
    assert (tmp_path / "observed").exists() == proceed
    if not proceed:
        assert "initializer custody" in result.stderr


def test_unexpected_dependency_is_preserved_but_refused(tmp_path):
    # Even before the preflight, an overlay must not erase a new dependency.
    extra = tmp_path / "additional.yml"
    extra.write_text(f"""services:
  {NODE}:
    devices: !override ["{USB}:{USB}:rw"]
    depends_on:
      extra: {{condition: service_started}}
  extra:
    image: example/other
""")
    before, after = render(extra), render(extra, OVERLAY)
    assert after["services"][NODE]["depends_on"]["extra"] == before["services"][NODE]["depends_on"]["extra"]
    check(tmp_path, before, after)
