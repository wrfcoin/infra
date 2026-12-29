"""Unit tests (plus red controls) for mainnet/recovery-entrypoint.sh using a fake node binary."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SHIM_SRC = Path(__file__).resolve().parent / "recovery-entrypoint.sh"
CANARY_READER = "CANARY_READER_SECRET_VALUE_111"
CANARY_STORAGE = "CANARY_STORAGE_SECRET_VALUE_222"


class RecoveryShimTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.secrets = self.tmp / "secrets"
        self.data = self.tmp / "data"
        self.secrets.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        self.db = self.data / "wrfcoin.redb"
        self.db.write_bytes(b"synthetic restored database")
        self.db.chmod(0o600)
        self.capture = self.tmp / "captured.txt"
        self.fake_node = self.tmp / "fake-node"
        self.fake_node.write_text(
            "#!/bin/sh\n"
            f'printf "READER=%s\\nSTORAGE=%s\\nSYNC=%s\\n" '
            '"${WRFCOIN_READER_TOKEN:-}" "${WRFCOIN_STORAGE_ENCRYPTION_KEY:-}" "${WRFCOIN_SYNC_ONLY:-}" '
            f'> "{self.capture}"\n'
            'echo "FAKE_NODE_STARTED"\n'
        )
        self.fake_node.chmod(0o755)
        self.write_secret("wrfcoin_recovery_reader_token", CANARY_READER, 0o400)
        self.write_secret("wrfcoin_recovery_storage_key", CANARY_STORAGE, 0o600)
        self.shim = self.make_shim(SHIM_SRC.read_text())

    def make_shim(self, source: str) -> Path:
        patched = (
            source.replace('SECRETS_DIR="/run/secrets"', f'SECRETS_DIR="{self.secrets}"', 1)
            .replace('DATA_DIR="/data"', f'DATA_DIR="{self.data}"', 1)
            .replace('NODE_BIN="/usr/local/bin/wrfcoin-node"', f'NODE_BIN="{self.fake_node}"', 1)
        )
        shim = self.tmp / "shim.sh"
        shim.write_text(patched)
        shim.chmod(0o755)
        return shim

    def write_secret(self, name: str, value: str, mode: int = 0o600) -> Path:
        p = self.secrets / name
        if p.exists() or p.is_symlink():
            p.unlink()
        p.write_text(value + "\n")
        p.chmod(mode)
        return p

    def run_shim(self, shim: Path | None = None, env: dict[str, str] | None = None, args: list[str] | None = None):
        base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "WRFCOIN_SYNC_ONLY": "1"}
        if env is not None:
            base_env.update(env)
        res = subprocess.run(
            ["/bin/sh", str(shim or self.shim), *(args or [])],
            env=base_env,
            capture_output=True,
            text=True,
        )
        combined = res.stdout + res.stderr
        # Never print secret values on success OR failure.
        self.assertNotIn(CANARY_READER, combined)
        self.assertNotIn(CANARY_STORAGE, combined)
        return res

    def test_happy_path_exports_both_secrets_and_execs_node(self):
        res = self.run_shim()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("FAKE_NODE_STARTED", res.stdout)
        got = self.capture.read_text()
        self.assertIn(f"READER={CANARY_READER}\n", got)
        self.assertIn(f"STORAGE={CANARY_STORAGE}\n", got)
        self.assertIn("SYNC=1\n", got)

    def test_refuses_sync_only_missing_or_zero(self):
        for val in ("", "0", "true"):
            res = self.run_shim(env={"WRFCOIN_SYNC_ONLY": val})
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(self.capture.exists())

    def test_refuses_direct_env_secret_override(self):
        for key in ("WRFCOIN_READER_TOKEN", "WRFCOIN_STORAGE_ENCRYPTION_KEY"):
            res = self.run_shim(env={key: "override"})
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(self.capture.exists())

    def test_refuses_signing_or_hsm_env_var(self):
        for key in ("WRFCOIN_HSM_PIN", "WRFCOIN_SIGNER_KEY", "WRFCOIN_PRODUCER_ID", "SOFTHSM2_CONF", "PKCS11_MODULE"):
            res = self.run_shim(env={key: ""})
            self.assertNotEqual(res.returncode, 0, key)
            self.assertFalse(self.capture.exists())

    def test_refuses_unexpected_secret_or_key_file(self):
        (self.secrets / "extra_key.pem").write_text("x")
        res = self.run_shim()
        self.assertNotEqual(res.returncode, 0)
        (self.secrets / "extra_key.pem").unlink()

        (self.data / "producer.key").write_text("x")
        res = self.run_shim()
        self.assertNotEqual(res.returncode, 0)
        (self.data / "producer.key").unlink()

    def test_refuses_missing_empty_symlink_or_world_readable_secret(self):
        # Missing
        (self.secrets / "wrfcoin_recovery_reader_token").unlink()
        self.assertNotEqual(self.run_shim().returncode, 0)

        # Empty
        self.write_secret("wrfcoin_recovery_reader_token", "", 0o600)
        self.assertNotEqual(self.run_shim().returncode, 0)

        # Symlink
        target = self.tmp / "sym-target"
        target.write_text(CANARY_READER)
        target.chmod(0o600)
        (self.secrets / "wrfcoin_recovery_reader_token").unlink()
        (self.secrets / "wrfcoin_recovery_reader_token").symlink_to(target)
        self.assertNotEqual(self.run_shim().returncode, 0)

        # World-readable (0644)
        self.write_secret("wrfcoin_recovery_reader_token", CANARY_READER, 0o644)
        self.assertNotEqual(self.run_shim().returncode, 0)

    def test_restored_db_required(self):
        self.db.unlink()
        self.assertNotEqual(self.run_shim().returncode, 0)
        self.db.touch(mode=0o600)
        self.assertNotEqual(self.run_shim().returncode, 0)
        self.db.write_bytes(b"data")
        self.db.chmod(0o400)
        self.assertNotEqual(self.run_shim().returncode, 0)
        self.db.chmod(0o600)
        wrong = SHIM_SRC.read_text().replace('DB_UID="$RUNTIME_UID"', 'DB_UID="99999"')
        self.assertNotEqual(self.run_shim(self.make_shim(wrong)).returncode, 0)
        other = self.data / "other"
        self.db.rename(other)
        self.db.symlink_to(other)
        result = self.run_shim(self.make_shim(SHIM_SRC.read_text()))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restored database missing or inaccessible", result.stderr)
        self.assertFalse(self.capture.exists())

    def test_refuses_extra_args(self):
        self.assertNotEqual(self.run_shim(args=["--sign"]).returncode, 0)

    def test_second_boot_allows_only_valid_peer_identity_key(self):
        peer_key = self.data / "peer_identity.key"
        peer_key.write_text("synthetic-p2p-transport-key")
        for good_mode in (0o400, 0o600):
            peer_key.chmod(good_mode)
            res = self.run_shim()
            self.assertEqual(res.returncode, 0, f"mode {oct(good_mode)}: {res.stderr}")
            self.assertIn("FAKE_NODE_STARTED", res.stdout)

        # Group-readable (0640), world-readable (0644), and executable (0700) are refused
        # to match core4 shared-protocol/src/security/key_file.rs DISALLOWED_MASK = 0o177.
        for bad_mode in (0o640, 0o644, 0o700):
            peer_key.chmod(bad_mode)
            self.assertNotEqual(self.run_shim().returncode, 0, f"mode {oct(bad_mode)} must fail")

        # Wrong owner (runtime UID != file owner) is refused.
        peer_key.chmod(0o600)
        wrong_uid_shim = self.make_shim(
            SHIM_SRC.read_text().replace('if [ "$owner" != "$RUNTIME_UID" ];', 'if [ "$owner" != "99999" ];', 1)
        )
        self.assertNotEqual(self.run_shim(shim=wrong_uid_shim).returncode, 0, "wrong owner must fail")

        # Symlink peer_identity.key is refused.
        sym_target = self.tmp / "sym-peer"
        sym_target.write_text("synthetic")
        sym_target.chmod(0o600)
        peer_key.unlink()
        peer_key.symlink_to(sym_target)
        self.assertNotEqual(self.run_shim().returncode, 0)
        peer_key.unlink()

        # Directory named peer_identity.key is refused.
        peer_key.mkdir(mode=0o700)
        self.assertNotEqual(self.run_shim().returncode, 0)
        peer_key.rmdir()

        # Any other *.key remains refused.
        for bad in ("other.key", "peer_identity.key.bak", "producer.key"):
            p = self.data / bad
            p.write_text("x")
            p.chmod(0o600)
            self.assertNotEqual(self.run_shim().returncode, 0, bad)
            p.unlink()

    def _extract_recovery_ldd_guard(self, dockerfile: str) -> str:
        rec_start = dockerfile.index("FROM runtime-deps AS recovery")
        rt_start = dockerfile.index("FROM runtime-deps AS runtime")
        stage = dockerfile[rec_start:rt_start]
        lines = stage.splitlines()
        block: list[str] = []
        capturing = False
        for line in lines:
            if not capturing and line.startswith("RUN ") and "ldd /usr/local/bin/wrfcoin-node" not in line and "set -eu;" in line:
                capturing = True
                block.append(line[len("RUN "):].rstrip("\\").rstrip())
                continue
            if capturing:
                stripped = line.rstrip()
                cont = stripped.endswith("\\")
                block.append(stripped[:-1].rstrip() if cont else stripped)
                if not cont:
                    break
        script = "\n".join(block)
        self.assertIn("ldd /usr/local/bin/wrfcoin-node", script)
        return script

    def _run_ldd_guard(self, script: str, stub_body: str) -> subprocess.CompletedProcess[str]:
        bin_dir = self.tmp / "stub-bin"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / "ldd"
        stub.write_text("#!/bin/sh\n" + stub_body + "\n")
        stub.chmod(0o755)
        patched = script.replace("ldd /usr/local/bin/wrfcoin-node", f"{stub} /usr/local/bin/wrfcoin-node")
        return subprocess.run(
            ["/bin/sh", "-c", patched],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
        )

    def test_recovery_stage_ldd_guard_fails_on_ldd_error_and_missing_lib(self):
        dockerfile = (SHIM_SRC.resolve().parents[1] / "infra" / "docker" / "Dockerfile.core").read_text()
        guard = self._extract_recovery_ldd_guard(dockerfile)
        # Clean linked output succeeds.
        self.assertEqual(self._run_ldd_guard(guard, "echo 'libc.so.6 => /lib/libc.so.6'; exit 0").returncode, 0)
        # Missing library text fails even when ldd exits 0.
        self.assertNotEqual(self._run_ldd_guard(guard, "echo 'libfoo.so => not found'; exit 0").returncode, 0)
        # ldd command failure fails.
        res = self._run_ldd_guard(guard, "echo 'not a dynamic executable'; exit 1")
        self.assertNotEqual(res.returncode, 0, "ldd exit 1 must fail the recovery build guard")
        # Red control: restoring the old unguarded assignment lets ldd exit 1 pass.
        broken = guard.replace(
            'if ! out="$(ldd /usr/local/bin/wrfcoin-node 2>&1)"; then',
            'out="$(ldd /usr/local/bin/wrfcoin-node 2>&1)" || true; if false; then',
            1,
        )
        self.assertEqual(self._run_ldd_guard(broken, "echo 'not a dynamic executable'; exit 1").returncode, 0)

    def test_dockerfile_recovery_target_is_clean_nonroot_and_preserves_default(self):
        dockerfile = (SHIM_SRC.resolve().parents[1] / "infra" / "docker" / "Dockerfile.core").read_text()
        self._assert_recovery_stage(dockerfile)

        # Red controls on the static stage validator.
        with self.assertRaises(AssertionError):
            self._assert_recovery_stage(dockerfile.replace("USER 1001:1001\n", "", 1))
        with self.assertRaises(AssertionError):
            self._assert_recovery_stage(
                dockerfile.replace(
                    "ENV RUST_LOG=info\n\nEXPOSE 8556 9000",
                    "ENV RUST_LOG=info\nENV WRFCOIN_HSM_PIN_ENV=WRFCOIN_HSM_PIN\n\nEXPOSE 8556 9000",
                    1,
                )
            )
        with self.assertRaises(AssertionError):
            self._assert_recovery_stage(
                dockerfile.replace(
                    "http://127.0.0.1:8556/readyz",
                    "http://127.0.0.1:8556/metrics WRFCOIN_READER_TOKEN",
                    1,
                )
            )

    def _assert_recovery_stage(self, text: str) -> None:
        rec_marker = "FROM runtime-deps AS recovery"
        rt_marker = "FROM runtime-deps AS runtime"
        self.assertIn(rec_marker, text)
        self.assertIn(rt_marker, text)
        # recovery must appear BEFORE final default target runtime.
        rec_idx = text.index(rec_marker)
        rt_idx = text.index(rt_marker)
        self.assertLess(rec_idx, rt_idx)
        stage = text[rec_idx:rt_idx]
        code_lines = "\n".join(line for line in stage.splitlines() if not line.lstrip().startswith("#"))
        self.assertIn("COPY infra/mainnet/recovery-entrypoint.sh /usr/local/bin/wrfcoin-recovery-entrypoint.sh", code_lines)
        self.assertIn("chmod 0755 /usr/local/bin/wrfcoin-recovery-entrypoint.sh", code_lines)
        self.assertIn("chown 1001:1001 /data", code_lines)
        self.assertIn("USER 1001:1001", code_lines)
        self.assertIn('ENTRYPOINT ["/usr/local/bin/wrfcoin-recovery-entrypoint.sh"]', code_lines)
        self.assertIn("/readyz", code_lines)
        self.assertNotIn("WRFCOIN_READER_TOKEN", code_lines)
        self.assertNotIn("WRFCOIN_STORAGE_ENCRYPTION_KEY", code_lines)
        self.assertNotIn("WRFCOIN_HSM_", code_lines)
        self.assertNotIn("WRFCOIN_SIGN", code_lines)

    def test_red_controls_prove_guards_are_active(self):
        src = SHIM_SRC.read_text()
        # Removing sync-only guard lets SYNC=0 through.
        no_sync = self.make_shim(src.replace('if [ "${WRFCOIN_SYNC_ONLY:-}" != "1" ]; then', "if false; then", 1))
        self.assertEqual(self.run_shim(shim=no_sync, env={"WRFCOIN_SYNC_ONLY": "0"}).returncode, 0)
        # Removing world-readable check lets 0644 through.
        self.write_secret("wrfcoin_recovery_reader_token", CANARY_READER, 0o644)
        no_mode = self.make_shim(
            src.replace('  if [ "$other_bits" != "0" ]; then\n    die "${label} must not be world-accessible"', "  if false; then\n    die noop", 1)
        )
        self.assertEqual(self.run_shim(shim=no_mode).returncode, 0)
        # Removing 0400|600 peer_identity.key check lets 0640 through.
        self.write_secret("wrfcoin_recovery_reader_token", CANARY_READER, 0o600)
        peer_key = self.data / "peer_identity.key"
        peer_key.write_text("synthetic")
        peer_key.chmod(0o640)
        no_peer_mode = self.make_shim(
            src.replace(
                '  case "$mode" in\n    400|600) ;;\n    *) die "peer_identity.key must have mode 0400 or 0600" ;;\n  esac',
                "  : # mutated: mode check removed",
                1,
            )
        )
        self.assertEqual(self.run_shim(shim=no_peer_mode).returncode, 0)
        # Removing owner check lets wrong-owner peer_identity.key through.
        peer_key.chmod(0o600)
        no_peer_owner = self.make_shim(
            src.replace('if [ "$owner" != "$RUNTIME_UID" ];', 'if [ "$owner" != "99999" ];', 1).replace(
                '  if [ "$owner" != "99999" ]; then\n    die "peer_identity.key must be owned by runtime UID"',
                "  if false; then\n    die noop",
                1,
            )
        )
        self.assertEqual(self.run_shim(shim=no_peer_owner).returncode, 0)
        peer_key.unlink()
        # Removing HSM env check lets WRFCOIN_HSM_PIN through.
        no_hsm = self.make_shim(src.replace("if env | grep -qE '^(WRFCOIN_HSM_", "if false && env | grep -qE '^(WRFCOIN_HSM_", 1))
        self.assertEqual(self.run_shim(shim=no_hsm, env={"WRFCOIN_HSM_PIN": "x"}).returncode, 0)


if __name__ == "__main__":
    unittest.main()
