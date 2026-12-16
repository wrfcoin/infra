"""Render the optional PC/SC transport without secrets, a daemon or USB access."""
import json
import os
import re
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def test_pcscd_broker_is_opt_in_and_owns_only_selected_devices(tmp_path):
    # Exercise actual Compose list merging, including both older USB overlays.
    files = [ROOT / "testnet" / f"docker-compose.{name}.yml" for name in (
        "testnet", "desktop", "yubikey.desktop", "oracle-attester",
        "oracle-attester-yubikey.desktop",
    )]

    def render(*extra):
        cmd = ["docker", "compose", "--env-file", "/dev/null", "--profile", "attester"]
        for path in [*files, *extra]:
            cmd.extend(["-f", str(path)])
        result = subprocess.run(cmd + ["config", "--no-interpolate", "--format", "json"],
                                capture_output=True, text=True, check=True)
        return json.loads(result.stdout)["services"]

    # Render only the transport against a synthetic pair with real interpolation.
    pair = tmp_path / "pair.yml"
    pair.write_text("services:\n  wrfcoin-node: {image: example/node}\n  oracle-attester: {image: example/attester}\n")
    base = render()
    assert "pcscd-broker" not in base
    overlays = []
    flags = ["-f", str(pair)]
    devices = {}
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PCSC_USB_")}
    for count, suffix in enumerate(["pcscd-broker", "pcscd-broker-second-key"], 1):
        source = ROOT / "testnet" / f"docker-compose.{suffix}.yml"
        flags.extend(["-f", str(source)])
        cmd = ["docker", "compose", "--env-file", "/dev/null", *flags, "config", "--format", "json"]
        missing = subprocess.run(cmd, env={**clean, **devices}, capture_output=True)
        assert missing.returncode != 0 and f"PCSC_USB_{count}".encode() in missing.stderr
        devices[f"PCSC_USB_{count}"] = f"/dev/bus/usb/099/00{count}"
        model = json.loads(subprocess.run(cmd, env={**clean, **devices}, capture_output=True,
                                          text=True, check=True).stdout)
        assert len(model["services"]["pcscd-broker"]["devices"]) == count
        # Avoid interpolating other services' settings in the full desktop render.
        overlay = tmp_path / f"{suffix}.yml"
        text = source.read_text()
        for name, path in devices.items():
            text = re.sub(r"\$\{" + name + r":[^}]+\}", path, text)
        overlay.write_text(text)
        overlays.append(overlay)
        services = render(*overlays)
        broker = services["pcscd-broker"]
        assert [d["source"] for d in broker["devices"]] == [
            f"/dev/bus/usb/099/00{i}" for i in range(1, count + 1)]
        assert all(d["source"] == d["target"] and d["permissions"] == "rw" for d in broker["devices"])
        assert broker["network_mode"] == "none" and not broker.get("ports")
        assert broker["read_only"] and broker["cap_drop"] == ["ALL"] and not broker.get("cap_add")
        assert not broker.get("environment") and not broker.get("privileged")
        assert broker["restart"] == "unless-stopped"
        assert "pcscd.comm" in str(broker["healthcheck"]["test"])
        assert broker["volumes"][0]["target"] == "/run/pcscd"
        assert not broker["volumes"][0].get("read_only")
        assert broker["pull_policy"] == "never"
        for name in ("wrfcoin-node", "oracle-attester"):
            before, after = base[name], services[name]
            assert before["devices"] and not after.get("devices")
            assert after["tmpfs"] == [m for m in before["tmpfs"] if m != "/run/pcscd"]
            assert after["depends_on"]["pcscd-broker"]["condition"] == "service_healthy"
            assert after["environment"] == before["environment"]
            socket, = [m for m in after["volumes"] if m["target"] == "/run/pcscd"]
            assert socket["source"] == broker["volumes"][0]["source"] and socket["read_only"]
            assert all(m in after["volumes"] for m in before["volumes"])


def test_broker_image_runs_only_the_foreground_daemon():
    source = (ROOT / "infra/docker/Dockerfile.pcscd-broker").read_text()
    assert "libccid" in source and "pcscd" in source
    assert 'ENTRYPOINT ["/usr/sbin/pcscd", "--foreground", "--disable-polkit"]' in source
    assert "--auto-exit" not in source
