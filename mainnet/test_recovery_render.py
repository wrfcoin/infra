"""Offline tests for the real mainnet/compose.recovery.yml overlay.

Every test renders through real `docker compose config --format json` (never
up/create/run/pull). A render error or missing docker binary fails the test
rather than silently falling back or skipping. Never logs raw stderr or
environment values.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

MAINNET_DIR = Path(__file__).resolve().parent
IDENTITY_SRC = MAINNET_DIR / "rehearsal" / "compose.identity.yml"
RECOVERY_SRC = MAINNET_DIR / "compose.recovery.yml"
CHECKER = MAINNET_DIR / "rehearsal" / "check_render.py"

# Valid synthetic Base58BTC Ed25519 identity multihash (0x00 0x24 0x08 0x01 0x12 0x20 + 01..20).
VALID_PEER_ID = "12D3KooW9tJMax94Lrqw7Y5Qw36viGQAS2gTEPQ5Wg1vTk7xPfQs"

PINS = {
    "RECOVERY_VOLUME": "wrfcoin_mainnet_111_recovery_data",
    "MAINNET_GENESIS_HASH": "a" * 64,
    "WRFCOIN_PRESSURE_WORKER_PUBKEY": "b" * 64,
    "PRESSURE_GID": "2101",
    "BLOCK_ONE_FILE": "/fixtures/block-one.json",
    "RECOVERY_NODE_IMAGE": "ghcr.io/example/wrfcoin-node@sha256:" + "c" * 64,
    "RECOVERY_P2P_BOOTSTRAP": f"/dns4/seed1.invalid/tcp/8555/p2p/{VALID_PEER_ID}",
    "RECOVERY_SECRETS_DIR": "/run/wrfcoin-recovery-secrets",
}

MINIMAL_BASE = {
    "services": {
        "wrfcoin-node": {"image": "ghcr.io/example/wrfcoin-node:tag"},
        "wrfcoin-backend": {"image": "ghcr.io/example/wrfcoin-backend:tag"},
        "wrfcoin-station-registrar": {"image": "ghcr.io/example/wrfcoin-registrar:tag"},
        "wrfcoin-bond-admission": {"image": "ghcr.io/example/wrfcoin-admission:tag"},
    }
}


def render_with_docker(files: list[Path], extra_env: dict[str, str] | None = None) -> dict:
    docker = shutil.which("docker")
    if docker is None:
        raise AssertionError("Docker Compose required for render tests")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        **PINS,
        **(extra_env or {}),
    }
    cmd = [docker, "compose"]
    for f in files:
        cmd.extend(["-f", str(f)])
    cmd.extend(["config", "--format", "json"])
    res = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if res.returncode != 0:
        # Never print raw stderr (may reference env values).
        raise AssertionError(f"docker compose config failed with exit code {res.returncode}")
    return json.loads(res.stdout)


class RecoveryRenderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "compose.base.yml"
        self.identity = self.tmp / "compose.identity.yml"
        self.recovery = self.tmp / "compose.recovery.yml"
        self.base.write_text(yaml.safe_dump(MINIMAL_BASE))
        shutil.copy2(IDENTITY_SRC, self.identity)
        shutil.copy2(RECOVERY_SRC, self.recovery)

    def run_check(
        self,
        expect_ok: bool,
        extra_env: dict[str, str] | None = None,
        checker_env: dict[str, str] | None = None,
    ) -> str:
        rendered = render_with_docker([self.base, self.identity, self.recovery], extra_env)
        res = subprocess.run(
            [sys.executable, "-IB", str(CHECKER), "--recovery"],
            input=json.dumps(rendered),
            capture_output=True,
            text=True,
            env={**PINS, **(checker_env or {})},
        )
        self.assertEqual(res.returncode, 0 if expect_ok else 1, res.stderr)
        if not expect_ok:
            self.assertIn("REFUSED:", res.stderr)
        return res.stdout

    def test_valid_real_docker_compose_render_passes_and_notes_shim_hold(self):
        out = self.run_check(True)
        self.assertIn("RENDER-ONLY HOLD", out)
        self.assertIn("secret-to-environment startup shim", out)
        self.assertIn("no recovery start authorized", out)

    def test_rejects_missing_or_mismatched_approved_bootstrap_pin(self):
        with self.subTest(case="omitted_pin"):
            self.run_check(False, checker_env={"RECOVERY_P2P_BOOTSTRAP": ""})
        other_peer = f"/dns4/seed2.invalid/tcp/8555/p2p/{VALID_PEER_ID}"
        with self.subTest(case="mismatched_valid_peer"):
            self.run_check(
                False,
                extra_env={"RECOVERY_P2P_BOOTSTRAP": other_peer},
                checker_env={"RECOVERY_P2P_BOOTSTRAP": PINS["RECOVERY_P2P_BOOTSTRAP"]},
            )

    def test_rejects_wrong_identity_in_identity_file(self):
        self.identity.write_text(
            self.identity.read_text().replace('WRFCOIN_CHAIN_ID: "111"', 'WRFCOIN_CHAIN_ID: "888"')
        )
        self.run_check(False)

    def test_rejects_sync_only_disabled_or_null(self):
        for repl in ('WRFCOIN_SYNC_ONLY: "0"', "WRFCOIN_SYNC_ONLY: null"):
            with self.subTest(repl=repl):
                self.recovery.write_text(
                    RECOVERY_SRC.read_text().replace('WRFCOIN_SYNC_ONLY: "1"', repl)
                )
                self.run_check(False)

    def test_rejects_validator_role(self):
        self.recovery.write_text(
            self.recovery.read_text().replace(
                "WRFCOIN_P2P_NODE_ROLE: sentry", "WRFCOIN_P2P_NODE_ROLE: validator"
            )
        )
        self.run_check(False)

    def test_rejects_p2p_profile_missing_or_disabled(self):
        for repl in (
            "WRFCOIN_P2P_PROFILE: disabled",
            "WRFCOIN_P2P_PROFILE: developer",
            "",
        ):
            with self.subTest(repl=repl or "<omitted>"):
                self.recovery.write_text(
                    RECOVERY_SRC.read_text().replace(
                        "      WRFCOIN_P2P_PROFILE: required\n",
                        f"      {repl}\n" if repl else "",
                    )
                )
                self.run_check(False)

    def test_rejects_invalid_peers_and_ports(self):
        with self.subTest(bootstrap="env_empty"):
            with self.assertRaises(AssertionError):
                render_with_docker(
                    [self.base, self.identity, self.recovery],
                    extra_env={"RECOVERY_P2P_BOOTSTRAP": ""},
                )
        with self.subTest(bootstrap="yaml_empty"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "WRFCOIN_P2P_BOOTSTRAP: ${RECOVERY_P2P_BOOTSTRAP:?explicit approved multiaddr peer list required}",
                    'WRFCOIN_P2P_BOOTSTRAP: ""',
                )
            )
            self.run_check(False)
        for label, bad in (
            ("not_multiaddr", "not-a-multiaddr"),
            ("missing_peer_id", "/ip4/127.0.0.1/tcp/8555"),
            ("invalid_base58_O", "/dns4/seed1.invalid/tcp/8555/p2p/12D3KooWTestPeerOne"),
            ("bad_multihash", "/dns4/seed1.invalid/tcp/8555/p2p/123456789ABCDEFGHJKLMNPQRSTUVWXYZ"),
            ("port_99999", f"/dns4/seed1.invalid/tcp/99999/p2p/{VALID_PEER_ID}"),
            ("port_zero", f"/dns4/seed1.invalid/tcp/0/p2p/{VALID_PEER_ID}"),
            ("bad_ipv4", f"/ip4/999.1.1.1/tcp/8555/p2p/{VALID_PEER_ID}"),
        ):
            with self.subTest(case=label):
                self.run_check(False, extra_env={"RECOVERY_P2P_BOOTSTRAP": bad})

    def test_rejects_literal_credentials_storage_key_and_signer_env(self):
        for var, val in (
            ("WRFCOIN_READER_TOKEN", "literal-token"),
            ("WRFCOIN_OPERATOR_TOKEN", "literal-token"),
            ("WRFCOIN_STORAGE_ENCRYPTION_KEY", "literal-key"),
            ("WRFCOIN_ALLOW_NO_AUTH", "1"),
            ("WRFCOIN_HSM_LIBRARY", "/usr/lib/libsofthsm2.so"),
            ("WRFCOIN_PRODUCER_SIGNER_KEY_FILE", "/keys/producer.key"),
            ("WRFCOIN_SNAPSHOT_SERVER_KEY_FILE", "/keys/snapshot.key"),
            ("WRFCOIN_PQ_SEALED_ENVELOPE", "/keys/pq.env"),
            ("UNALLOWLISTED_EXTRA", "1"),
        ):
            with self.subTest(var=var):
                self.recovery.write_text(
                    RECOVERY_SRC.read_text().replace(
                        "WRFCOIN_DATA_DIR: /data",
                        f'WRFCOIN_DATA_DIR: /data\n      {var}: "{val}"',
                    )
                )
                self.run_check(False)

    def test_rejects_volumes_from_post_start_pre_stop_and_healthcheck(self):
        cases = (
            ("volumes_from", None),
            ("post_start", {"post_start": [{"command": ["/bin/true"]}]}),
            ("pre_stop", {"pre_stop": [{"command": ["/bin/true"]}]}),
            ("healthcheck", {"healthcheck": {"test": ["CMD", "/bin/true"]}}),
        )
        for label, extra in cases:
            for target_svc in ("wrfcoin-node", "wrfcoin-backend"):
                with self.subTest(case=label, service=target_svc):
                    base = yaml.safe_load(yaml.safe_dump(MINIMAL_BASE))
                    if label == "volumes_from":
                        other = "wrfcoin-backend" if target_svc == "wrfcoin-node" else "wrfcoin-node"
                        base["services"][target_svc]["volumes_from"] = [other]
                    else:
                        base["services"][target_svc].update(extra)
                    self.base.write_text(yaml.safe_dump(base))
                    self.run_check(False)

    def test_rejects_network_mode_none_and_host_on_every_service(self):
        for mode in ("none", "host"):
            for target_svc in ("wrfcoin-node", "wrfcoin-backend"):
                with self.subTest(mode=mode, service=target_svc):
                    base = yaml.safe_load(yaml.safe_dump(MINIMAL_BASE))
                    base["services"][target_svc]["network_mode"] = mode
                    self.base.write_text(yaml.safe_dump(base))
                    self.run_check(False)

    def test_rejects_deploy_restart_policy_override(self):
        for target_svc in ("wrfcoin-node", "wrfcoin-backend"):
            with self.subTest(service=target_svc):
                base = yaml.safe_load(yaml.safe_dump(MINIMAL_BASE))
                base["services"][target_svc]["deploy"] = {"restart_policy": {"condition": "any"}}
                self.base.write_text(yaml.safe_dump(base))
                self.run_check(False)

    def test_rejects_read_only_data_and_volume_subpath(self):
        with self.subTest(case="read_only_data"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "        target: /data\n",
                    "        target: /data\n        read_only: true\n",
                )
            )
            self.run_check(False)
        with self.subTest(case="volume_subpath"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "        target: /data\n",
                    "        target: /data\n        volume:\n          subpath: alternate\n",
                )
            )
            self.run_check(False)

    def test_rejects_mismatched_or_unpinned_image_digest(self):
        with self.subTest(case="unpinned_tag"):
            self.run_check(
                False,
                extra_env={"RECOVERY_NODE_IMAGE": "ghcr.io/example/wrfcoin-node:latest"},
            )
        with self.subTest(case="different_digest"):
            other = "ghcr.io/example/wrfcoin-node@sha256:" + "d" * 64
            self.run_check(
                False,
                extra_env={"RECOVERY_NODE_IMAGE": other},
                checker_env={"RECOVERY_NODE_IMAGE": PINS["RECOVERY_NODE_IMAGE"]},
            )

    def test_rejects_restart_always_extra_bind_and_active_aux_service(self):
        with self.subTest(case="restart_always"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace('restart: "no"', "restart: always")
            )
            self.run_check(False)
        with self.subTest(case="extra_bind"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "        target: /data",
                    "        target: /data\n      - type: bind\n        source: /tmp\n        target: /extra\n        read_only: true",
                )
            )
            self.run_check(False)
        with self.subTest(case="active_aux_data_writer"):
            base = yaml.safe_load(yaml.safe_dump(MINIMAL_BASE))
            base["services"]["helper-sync"] = {
                "image": "ghcr.io/example/helper:tag",
                "volumes": [
                    {
                        "type": "volume",
                        "source": "wrfcoin_mainnet_111_recovery_data",
                        "target": "/data",
                    }
                ],
            }
            self.base.write_text(yaml.safe_dump(base))
            self.run_check(False)

    def test_rejects_two_replicas_command_entrypoint_and_ports(self):
        for label, snippet in (
            ("command", '    command: ["--evil"]\n'),
            ("entrypoint", '    entrypoint: ["/bin/sh"]\n'),
        ):
            with self.subTest(case=label):
                text = RECOVERY_SRC.read_text()
                if label == "entrypoint":
                    text = text.replace(
                        '    entrypoint: ["/usr/local/bin/wrfcoin-recovery-entrypoint.sh"]\n',
                        snippet,
                        1,
                    )
                else:
                    text = text.replace('    restart: "no"\n', '    restart: "no"\n' + snippet, 1)
                self.recovery.write_text(text)
                self.run_check(False)
        with self.subTest(case="two_replicas"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace("      replicas: 1", "      replicas: 2")
            )
            self.run_check(False)
        with self.subTest(case="published_port"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "ports: !reset []", 'ports:\n      - "127.0.0.1:8080:8080"'
                )
            )
            self.run_check(False)

    def test_rejects_remapped_volume_non_external_volume_and_bad_secrets(self):
        with self.subTest(case="remapped_backing_name"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "    name: ${RECOVERY_VOLUME:?reviewed external volume name required}",
                    "    name: wrfcoin_other_volume",
                )
            )
            self.run_check(False)
        with self.subTest(case="non_external_volume"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "    external: true\n    name: ${RECOVERY_VOLUME:?reviewed external volume name required}",
                    "    external: false\n    name: ${RECOVERY_VOLUME:?reviewed external volume name required}",
                )
            )
            self.run_check(False)
        with self.subTest(case="missing_secrets_dir_pin"):
            self.run_check(False, checker_env={"RECOVERY_SECRETS_DIR": ""})
        with self.subTest(case="relative_secrets_dir"):
            self.run_check(
                False,
                extra_env={"RECOVERY_SECRETS_DIR": "relative/secrets"},
                checker_env={"RECOVERY_SECRETS_DIR": "relative/secrets"},
            )
        with self.subTest(case="mismatched_secrets_dir"):
            self.run_check(
                False,
                extra_env={"RECOVERY_SECRETS_DIR": "/run/other-secrets"},
                checker_env={"RECOVERY_SECRETS_DIR": PINS["RECOVERY_SECRETS_DIR"]},
            )
        with self.subTest(case="writable_secrets_bind"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "        target: /run/secrets\n        read_only: true",
                    "        target: /run/secrets\n        read_only: false",
                )
            )
            self.run_check(False)
        with self.subTest(case="create_host_path_true"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "          create_host_path: false",
                    "          create_host_path: true",
                )
            )
            self.run_check(False)
        with self.subTest(case="compose_file_secret_readded"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace(
                    "    secrets: !reset []",
                    "    secrets:\n      - source: wrfcoin_recovery_reader_token\n        target: /run/secrets/wrfcoin_recovery_reader_token",
                )
                + "\nsecrets:\n  wrfcoin_recovery_reader_token:\n    external: true\n    name: wrfcoin_recovery_reader_token\n"
            )
            self.run_check(False)
        with self.subTest(case="wrong_user"):
            self.recovery.write_text(
                RECOVERY_SRC.read_text().replace('user: "1001:1001"', 'user: "0:0"')
            )
            self.run_check(False)

    def test_rejects_env_file_configs_devices_privileged_and_testnet_volume(self):
        for key, value in (
            ("env_file", [".env.secret"]),
            ("configs", ["signing_cfg"]),
            ("devices", ["/dev/tpmrm0:/dev/tpmrm0"]),
            ("privileged", True),
        ):
            with self.subTest(key=key):
                base = yaml.safe_load(yaml.safe_dump(MINIMAL_BASE))
                if key == "env_file":
                    (self.tmp / ".env.secret").write_text("DUMMY=1\n")
                elif key == "configs":
                    base["configs"] = {"signing_cfg": {"file": "./cfg.txt"}}
                    (self.tmp / "cfg.txt").write_text("dummy")
                base["services"]["wrfcoin-node"][key] = value
                self.base.write_text(yaml.safe_dump(base))
                self.run_check(False)
        self.base.write_text(yaml.safe_dump(MINIMAL_BASE))
        self.recovery.write_text(
            self.recovery.read_text().replace(
                "wrfcoin_mainnet_111_recovery_data", "wrfcoin_testnet_888_data"
            )
        )
        self.run_check(False)

    def test_preflight_handoff(self):
        text = (MAINNET_DIR.parent / "docs/MAINNET_V1_DR_RUNBOOK.md").read_text()
        for marker in ("--target recovery", "local-proposal-reservation", "mainnet/recovery_preflight.py",
                       "wrfcoin_mainnet_111_rehearsal_data", "wrfcoin_mainnet_111_recovery_data",
                       "Never copy rehearsal changes back", "OK RENDER_ONLY HOLD"):
            self.assertIn(marker, text)
        self.assertNotIn("docker run ", text[text.index("### Chain 111 Recovery"):])
        workflow = (MAINNET_DIR.parent / ".github/workflows/recovery-target-check.yml").read_text()
        for path in ("recovery-entrypoint.sh", "recovery_preflight.py", "test_recovery_preflight.py"):
            self.assertEqual(workflow.count(f"'mainnet/{path}'"), 2)
        self.assertIn("docker compose version --short", workflow)
        self.assertIn("mainnet.test_recovery_preflight", workflow)

    def test_disposable_volume_only_when_selected(self):
        pins = {"RECOVERY_VOLUME": "wrfcoin_mainnet_111_rehearsal_data"}
        self.run_check(True, extra_env=pins, checker_env=pins)
        self.run_check(False, extra_env=pins)

    def test_runbook_enforces_fence_inventory_restore_order_and_clearance_rules(self):
        runbook = (MAINNET_DIR.parent / "docs" / "MAINNET_V1_DR_RUNBOOK.md").read_text(encoding="utf-8")
        markers = [
            "1. **Stop and fence every writer and scheduled signer for the key:**",
            "2. **Inventory and preserve EVERY surviving local copy (before restoring anything):**",
            "3. **Restore separately into the isolated volume:**",
            "4. **Run DB and identity checks on the restored volume:**",
            "5. **Run the preflight**",
            "6. **HOLD — stop here.**",
        ]
        positions = [runbook.index(m) for m in markers]
        self.assertEqual(positions, sorted(positions), "runbook steps must stay in exact 1..6 order")
        for required in (
            "regardless of height, age, or readability",
            "SHA-256 hash",
            "must equal the step 2 inventory",
            "This first restore into the separate volume is the only write allowed after step 2",
            "the restored volume must equal the restored baseline from step 3",
            "a host or read-only archive that was NOT restored and never rolled back",
            "between any two of: the restored volume, any inventoried copy, and the independent source",
            "**same-height different hash or digest** between",
            "the list of reconciled **local** records",
            "higher vote or proposal record",
            "missing, unreadable, malformed, unverified, or `UNRESOLVED` record",
            "new signing activity, changed inventoried file or evidence, or unexplained change to the restored volume",
            "missing record from the independent source",
            "stop and restart reconciliation",
            "(a) Restored DB file SHA-256:",
            "(b) Block-one JSON file SHA-256:",
            "(c) Canonical block-one hash (offline `core4` CLI):",
            'wrfcoin --mainnet-block-one "$BLOCK_ONE_FILE" --mainnet-block-hash "$MAINNET_GENESIS_HASH" config',
            "no approved standalone identity report exists today",
            'sha256sum -- "${RESTORED_DIR:?}/wrfcoin.redb"',
            "operator-supplied",
        ):
            self.assertIn(required, runbook)
        # Placeholders like <name> are redirections when a command is copied into a shell.
        recovery = runbook[runbook.index(markers[0]):runbook.index(markers[-1])]
        self.assertNotRegex(recovery, r"`(?:sha256sum|docker|wrfcoin|python3)[^`\n]*<[A-Za-z]")


if __name__ == "__main__":
    unittest.main()
