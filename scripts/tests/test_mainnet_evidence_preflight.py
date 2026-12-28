#!/usr/bin/env python3
"""Offline unit and CLI tests for testnet/scripts/mainnet_evidence_preflight.py.

Synthetic fixtures only; no credentials, signer material, station identifiers,
actual endpoints, network access, or live services.

Run: python3 scripts/tests/test_mainnet_evidence_preflight.py
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "testnet" / "scripts"))
import mainnet_evidence_preflight as mep  # noqa: E402

DROP = object()
AS_OF = "2026-12-27T12:00:00Z"
MAX_AGE = 3600


def h(label):
    return hashlib.sha256(label.encode()).hexdigest()


GENESIS = h("mainnet-genesis-synth")
BLOCK_ONE = h("mainnet-block-one-synth")
CONFIG_SHA = h("mainnet-compose-synth")
WORKER_PUBKEY = h("pressure-worker-pubkey-synth")
ACTIVATIONS = {"core_v1": 1, "pressure_profile_v1": 100}
RUN_ID = "rehearsal-run-001"
CONFIG_PATH = "mainnet/docker-compose.mainnet.yml"


def make_bundle(evidence_kind="live_candidate"):
    """Build a structurally complete synthetic bundle for P0 A and P0 B."""
    p0a_services = {}
    for role in ("node", "follower", "registrar", "api"):
        p0a_services[role] = {
            "role": role,
            "run_id": RUN_ID,
            "collected_at": "2026-12-27T11:45:00Z",
            "chain_id": 111,
            "network_id": "mainnet",
            "WRFCOIN_GENESIS_HASH": GENESIS,
            "block_one_hash": BLOCK_ONE,
            "activations": dict(ACTIVATIONS),
            "config_path": CONFIG_PATH,
            "config_sha256": CONFIG_SHA,
            "config_version": "1.0.0-synth",
        }
    p0a_services["mobile"] = {
        "role": "mobile",
        "run_id": RUN_ID,
        "collected_at": "2026-12-27T11:46:00Z",
        "chain_id": 111,
        "network_id": "mainnet",
        "MAINNET_GENESIS_HASH": GENESIS,
        "release_record_sha256": h("mobile-release-record-synth"),
    }

    p0a_restarts = {}
    for role in ("node", "follower", "api"):
        p0a_restarts[role] = {
            "role": role,
            "run_id": RUN_ID,
            "collected_at": "2026-12-27T11:48:00Z",
            "before_timestamp": "2026-12-27T11:40:00Z",
            "after_timestamp": "2026-12-27T11:42:00Z",
            "chain_id": 111,
            "network_id": "mainnet",
            "genesis_hash": GENESIS,
            "block_one_hash": BLOCK_ONE,
            "config_sha256": CONFIG_SHA,
        }

    commit_1 = h("obs-commit-1")
    work_1 = h("obs-work-1")
    receipt_1 = h("obs-receipt-1")
    reveal_1 = h("obs-reveal-1")
    block_hash_1 = h("obs-block-1")

    commit_2 = h("obs-commit-2-retry")
    work_2 = h("obs-work-2-retry")
    receipt_2 = h("obs-receipt-2-retry")

    return {
        "schema": mep.SCHEMA,
        "run_id": RUN_ID,
        "collected_at": "2026-12-27T11:50:00Z",
        "evidence_kind": evidence_kind,
        "p0_a_release_identity": {
            "run_id": RUN_ID,
            "collected_at": "2026-12-27T11:49:00Z",
            "config": {
                "path": CONFIG_PATH,
                "version": "1.0.0-synth",
                "sha256": CONFIG_SHA,
            },
            "services": p0a_services,
            "clean_restarts": p0a_restarts,
        },
        "p0_b_pressure_worker": {
            "run_id": RUN_ID,
            "collected_at": "2026-12-27T11:49:30Z",
            "worker_service": {
                "run_id": RUN_ID,
                "collected_at": "2026-12-27T11:47:00Z",
                "supervised": True,
                "socket_path": "/run/wrfcoin-pressure/pressure.sock",
                "socket_mode": "0660",
                "chain_id": 111,
                "network_id": "mainnet",
                "genesis_hash": GENESIS,
                "WRFCOIN_PRESSURE_WORKER_PUBKEY": WORKER_PUBKEY,
                "instance_id": "worker-inst-1",
            },
            "identities": {
                "pressure_worker": {
                    "role": "pressure_worker",
                    "run_id": RUN_ID,
                    "collected_at": "2026-12-27T11:47:00Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "WRFCOIN_PRESSURE_WORKER_PUBKEY": WORKER_PUBKEY,
                },
                "api": {
                    "role": "api",
                    "run_id": RUN_ID,
                    "collected_at": "2026-12-27T11:47:05Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "WRFCOIN_PRESSURE_WORKER_PUBKEY": WORKER_PUBKEY,
                },
                "mobile": {
                    "role": "mobile",
                    "run_id": RUN_ID,
                    "collected_at": "2026-12-27T11:47:10Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "WRFCOIN_PRESSURE_WORKER_PUBKEY": WORKER_PUBKEY,
                },
            },
            "continuity": {
                "submission": {
                    "event_id": "evt-sub-1",
                    "run_id": RUN_ID,
                    "timestamp": "2026-12-27T11:41:00Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "commit_id": commit_1,
                    "submission_digest": h("sub-digest-1"),
                },
                "worker_receipt": {
                    "event_id": "evt-rcpt-1",
                    "run_id": RUN_ID,
                    "timestamp": "2026-12-27T11:41:10Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "commit_id": commit_1,
                    "worker_pubkey": WORKER_PUBKEY,
                    "worker_instance_id": "worker-inst-1",
                    "work_factor": 1000,
                    "work_hash": work_1,
                    "receipt_digest": receipt_1,
                },
                "inclusion": {
                    "event_id": "evt-incl-1",
                    "run_id": RUN_ID,
                    "timestamp": "2026-12-27T11:41:20Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "commit_id": commit_1,
                    "work_hash": work_1,
                    "receipt_digest": receipt_1,
                    "block_height": 105,
                    "block_hash": block_hash_1,
                },
                "reveal": {
                    "event_id": "evt-rev-1",
                    "run_id": RUN_ID,
                    "timestamp": "2026-12-27T11:41:30Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "commit_id": commit_1,
                    "work_hash": work_1,
                    "receipt_digest": receipt_1,
                    "reveal_digest": reveal_1,
                },
                "mobile_verification": {
                    "event_id": "evt-mob-1",
                    "run_id": RUN_ID,
                    "timestamp": "2026-12-27T11:41:40Z",
                    "chain_id": 111,
                    "network_id": "mainnet",
                    "genesis_hash": GENESIS,
                    "commit_id": commit_1,
                    "worker_pubkey": WORKER_PUBKEY,
                    "work_hash": work_1,
                    "receipt_digest": receipt_1,
                    "reveal_digest": reveal_1,
                    "verified": True,
                },
                "worker_restart": {
                    "run_id": RUN_ID,
                    "before_timestamp": "2026-12-27T11:42:00Z",
                    "after_timestamp": "2026-12-27T11:42:20Z",
                    "before_instance_id": "worker-inst-1",
                    "after_instance_id": "worker-inst-2",
                    "worker_pubkey": WORKER_PUBKEY,
                },
                "retries": [
                    {
                        "attempt_id": "retry-1",
                        "idempotency_key": "idem-retry-1",
                        "run_id": RUN_ID,
                        "timestamp": "2026-12-27T11:43:00Z",
                        "chain_id": 111,
                        "network_id": "mainnet",
                        "genesis_hash": GENESIS,
                        "worker_pubkey": WORKER_PUBKEY,
                        "worker_instance_id": "worker-inst-2",
                        "commit_id": commit_2,
                        "work_hash": work_2,
                        "receipt_digest": receipt_2,
                        "verified": True,
                    }
                ],
            },
        },
    }


def put(doc, path, value):
    doc = copy.deepcopy(doc)
    *parents, last = path.split(".")
    at = doc
    for key in parents:
        at = at[key]
    if value is DROP:
        del at[last]
    else:
        at[last] = value
    return doc


class MainnetEvidenceTests(unittest.TestCase):
    def check(self, doc, *, as_of=AS_OF, max_age=MAX_AGE, fixture_mode=False):
        return mep.evaluate(doc, as_of=as_of, max_age_seconds=max_age, fixture_mode=fixture_mode)

    def codes(self, report):
        return {f["code"] for f in report["findings"]}

    def run_cli(self, argv):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = mep.main(argv)
        return code, err.getvalue(), out.getvalue()

    def test_complete_live_candidate_returns_ready_for_human_review_never_acceptance(self):
        report = self.check(make_bundle("live_candidate"))
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["verdict"], "READY_FOR_HUMAN_REVIEW")
        self.assertNotIn("ACCEPTED", report["verdict"])
        self.assertNotIn("APPROVED", report["verdict"])
        rendered = mep.format_report(report)
        self.assertIn("READY_FOR_HUMAN_REVIEW", rendered)
        self.assertIn("not acceptance", rendered.lower())

    def test_synthetic_evidence_refused_in_preflight_and_never_proof_in_fixture_mode(self):
        syn = make_bundle("synthetic")
        res = self.check(syn, fixture_mode=False)
        self.assertEqual(res["verdict"], "REFUSED")
        self.assertIn("synthetic-evidence-as-proof", self.codes(res))

        # Clean synthetic bundle in fixture mode yields FIXTURE_COMPLETE, never READY_FOR_HUMAN_REVIEW.
        fix = self.check(syn, fixture_mode=True)
        self.assertEqual(fix["findings"], [])
        self.assertEqual(fix["verdict"], "FIXTURE_COMPLETE")
        self.assertNotIn("READY_FOR_HUMAN_REVIEW", mep.format_report(fix))

        # Synthetic claiming proof/acceptance/approval is refused even in fixture mode.
        for key in ("claims_proof", "approved", "accepted", "production_ready"):
            bad = {**syn, key: True}
            r = self.check(bad, fixture_mode=True)
            self.assertEqual(r["verdict"], "REFUSED")
            self.assertIn("synthetic-evidence-as-proof", self.codes(r))

        # Mixing a synthetic flag into a live_candidate bundle is refused.
        mixed = put(make_bundle("live_candidate"), "p0_a_release_identity.services.api.synthetic", True)
        r = self.check(mixed, fixture_mode=False)
        self.assertEqual(r["verdict"], "REFUSED")
        self.assertIn("synthetic-evidence-as-proof", self.codes(r))

    def test_p0_a_missing_and_inconsistent_identity(self):
        # Config inside testnet compose file is refused.
        r = self.check(put(make_bundle(), "p0_a_release_identity.config.path", "testnet/docker-compose.testnet.yml"))
        self.assertIn("config-not-separate-from-testnet", self.codes(r))

        # Wrong chain_id / network_id.
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.node.chain_id", 888))
        self.assertIn("chain-id-invalid", self.codes(r))
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.follower.network_id", "testnet"))
        self.assertIn("network-id-invalid", self.codes(r))

        # Genesis mismatch between API and mobile.
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.mobile.MAINNET_GENESIS_HASH", h("other-gen")))
        self.assertIn("genesis-hash-mismatch", self.codes(r))

        # Block one mismatch across clean restart.
        r = self.check(put(make_bundle(), "p0_a_release_identity.clean_restarts.api.block_one_hash", h("other-b1")))
        self.assertIn("block-one-hash-mismatch", self.codes(r))

        # Activation height mismatch.
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.registrar.activations.pressure_profile_v1", 200))
        self.assertIn("activations-mismatch", self.codes(r))

        # Wrong role label.
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.api.role", "node"))
        self.assertIn("role-mismatch", self.codes(r))

        # Missing service & missing restart.
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.registrar", DROP))
        self.assertIn("missing-evidence", self.codes(r))
        r = self.check(put(make_bundle(), "p0_a_release_identity.clean_restarts.follower", DROP))
        self.assertIn("missing-evidence", self.codes(r))

        # Readable missing-evidence report names the missing gate/item.
        rendered = mep.format_report(r)
        self.assertIn("P0 A", rendered)
        self.assertIn("follower", rendered)

    def test_p0_b_worker_identity_and_continuity(self):
        # Unsupervised or world-accessible socket refused.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.worker_service.supervised", False))
        self.assertIn("worker-not-supervised", self.codes(r))
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.worker_service.socket_path", "relative/pressure.sock"))
        self.assertIn("socket-path-invalid", self.codes(r))
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.worker_service.socket_mode", "0666"))
        self.assertIn("socket-mode-too-open", self.codes(r))

        # Pubkey mismatch across roles.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.identities.mobile.WRFCOIN_PRESSURE_WORKER_PUBKEY", h("other-pk")))
        self.assertIn("worker-pubkey-mismatch", self.codes(r))

        # Cross-gate genesis mismatch.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.worker_service.genesis_hash", h("wrong-gen")))
        self.assertIn("genesis-hash-mismatch", self.codes(r))

        # Broken continuity link between inclusion and reveal.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.reveal.receipt_digest", h("other-rcpt")))
        self.assertIn("continuity-mismatch", self.codes(r))

        # Mobile verification false.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.mobile_verification.verified", False))
        self.assertIn("mobile-verification-failed", self.codes(r))

        # Missing stage & missing retry.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.inclusion", DROP))
        self.assertIn("missing-evidence", self.codes(r))
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.retries", []))
        self.assertIn("missing-evidence", self.codes(r))

        # Worker instance did not change on restart.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.worker_restart.after_instance_id", "worker-inst-1"))
        self.assertIn("restart-instance-unchanged", self.codes(r))

        # Retry served by old instance.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.retries", [
            {**make_bundle()["p0_b_pressure_worker"]["continuity"]["retries"][0], "worker_instance_id": "worker-inst-1"}
        ]))
        self.assertIn("retry-instance-mismatch", self.codes(r))

    def test_stale_mixed_placeholder_timestamp_reversal_and_duplicate_retries(self):
        # Stale evidence.
        r = self.check(put(make_bundle(), "p0_a_release_identity.services.node.collected_at", "2026-12-27T09:00:00Z"))
        self.assertIn("stale-evidence", self.codes(r))

        # Mixed run_id.
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.identities.api.run_id", "other-run"))
        self.assertIn("mixed-record", self.codes(r))

        # Placeholder digests.
        for bad in ("0" * 64, "a" * 64, "TODO", "<genesis>"):
            r = self.check(put(make_bundle(), "p0_a_release_identity.services.node.WRFCOIN_GENESIS_HASH", bad))
            self.assertIn("placeholder-or-invalid-digest", self.codes(r))

        # Timestamp reversal: restart, continuity, future timestamp.
        r = self.check(put(make_bundle(), "p0_a_release_identity.clean_restarts.node.after_timestamp", "2026-12-27T11:39:00Z"))
        self.assertIn("timestamp-reversal", self.codes(r))
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.reveal.timestamp", "2026-12-27T11:41:05Z"))
        self.assertIn("timestamp-reversal", self.codes(r))
        r = self.check(put(make_bundle(), "collected_at", "2026-12-27T12:10:00Z"))
        self.assertIn("future-timestamp", self.codes(r))

        # Duplicate retries: same attempt_id, same commit_id as initial, duplicate idempotency_key.
        base_retry = make_bundle()["p0_b_pressure_worker"]["continuity"]["retries"][0]
        dup_attempt = [base_retry, {**base_retry, "commit_id": h("c3"), "work_hash": h("w3"), "receipt_digest": h("r3"),
                                    "idempotency_key": "idem-3", "timestamp": "2026-12-27T11:43:10Z"}]
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.retries", dup_attempt))
        self.assertIn("duplicate-retry", self.codes(r))

        reused_commit = [{**base_retry, "commit_id": h("obs-commit-1")}]
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.retries", reused_commit))
        self.assertIn("duplicate-retry", self.codes(r))

        reused_idem = [base_retry, {**base_retry, "attempt_id": "retry-2", "commit_id": h("c3"),
                                    "work_hash": h("w3"), "receipt_digest": h("r3"), "timestamp": "2026-12-27T11:43:10Z"}]
        r = self.check(put(make_bundle(), "p0_b_pressure_worker.continuity.retries", reused_idem))
        self.assertIn("duplicate-retry", self.codes(r))

    def test_forbidden_secret_and_station_fields_refused(self):
        for key in ("private_key", "mnemonic", "api_key", "station_id", "nws_station"):
            bad = put(make_bundle(), f"p0_b_pressure_worker.worker_service.{key}", "redacted-val")
            r = self.check(bad)
            self.assertEqual(r["verdict"], "REFUSED")
            self.assertIn("forbidden-field", self.codes(r))

    def test_stale_events_collection_ordering_max_age_and_no_untrusted_echo(self):
        # 1. Stale event timestamps even when collected_at values remain fresh.
        def age_events(obj):
            if isinstance(obj, dict):
                for k, v in list(obj.items()):
                    if k.endswith("timestamp") and isinstance(v, str):
                        obj[k] = v.replace("2026-", "2021-")
                    else:
                        age_events(v)
            elif isinstance(obj, list):
                for item in obj:
                    age_events(item)

        stale_events = make_bundle()
        age_events(stale_events)
        r = self.check(stale_events)
        self.assertEqual(r["verdict"], "REFUSED")
        self.assertIn("stale-evidence", self.codes(r))

        # 2. Collection times must satisfy evidence <= applicable collection <= bundle <= as_of.
        for path, val in (
            ("collected_at", "2026-12-27T11:44:00Z"),
            ("p0_a_release_identity.collected_at", "2026-12-27T11:44:00Z"),
            ("p0_a_release_identity.clean_restarts.node.collected_at", "2026-12-27T11:41:00Z"),
            ("p0_b_pressure_worker.collected_at", "2026-12-27T11:42:30Z"),
        ):
            with self.subTest(path=path):
                r = self.check(put(make_bundle(), path, val))
                self.assertEqual(r["verdict"], "REFUSED")
                self.assertIn("timestamp-reversal", self.codes(r))

        # 3. Unrepresentable max_age_seconds fails cleanly with invalid-max-age (no OverflowError).
        for huge in (10**18, 10**12):
            with self.assertRaises(mep.Refused) as caught:
                self.check(make_bundle(), max_age=huge)
            self.assertEqual(str(caught.exception), "invalid-max-age")
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "bundle.json"
            p.write_text(json.dumps(make_bundle()))
            code, err, _ = self.run_cli([str(p), "--as-of", AS_OF, "--max-age-seconds", str(10**18)])
            self.assertEqual(code, 1)
            self.assertIn("REFUSED: invalid-max-age", err)
            self.assertNotIn("OverflowError", err)

        # 4. Untrusted values from malformed records are never echoed in error messages or reports.
        sentinel = "UNTRUSTED_SENTINEL_9f3a"
        bad = make_bundle("live_candidate")
        bad["evidence_kind"] = sentinel
        bad["p0_a_release_identity"]["services"]["node"]["run_id"] = sentinel
        bad["p0_a_release_identity"]["services"]["node"]["collected_at"] = sentinel
        bad["p0_a_release_identity"]["services"][sentinel] = {}
        bad["p0_b_pressure_worker"]["continuity"]["submission"]["event_id"] = "evt-rcpt-1"
        bad["p0_b_pressure_worker"]["continuity"]["worker_receipt"]["source"] = sentinel
        report = self.check(bad)
        self.assertEqual(report["verdict"], "REFUSED")
        rendered = mep.format_report(report)
        self.assertNotIn(sentinel, json.dumps(report["findings"]))
        self.assertNotIn(sentinel, rendered)

    def test_cli_json_text_duplicate_key_and_symlink_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            live_file = root / "live.json"
            live_file.write_text(json.dumps(make_bundle("live_candidate")))
            syn_file = root / "syn.json"
            syn_file.write_text(json.dumps(make_bundle("synthetic")))

            code, err, out = self.run_cli([
                str(live_file), "--as-of", AS_OF, "--max-age-seconds", str(MAX_AGE),
            ])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("READY_FOR_HUMAN_REVIEW", out)

            code, err, out = self.run_cli([
                str(syn_file), "--as-of", AS_OF, "--max-age-seconds", str(MAX_AGE), "--format", "json",
            ])
            self.assertEqual(code, 1)
            payload = json.loads(out)
            self.assertEqual(payload["verdict"], "REFUSED")

            code, err, out = self.run_cli([
                str(syn_file), "--as-of", AS_OF, "--max-age-seconds", str(MAX_AGE), "--fixture-mode",
            ])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("FIXTURE_COMPLETE", out)

            # Duplicate JSON key refused.
            dup_file = root / "dup.json"
            dup_file.write_text('{"schema": "x", "schema": "y"}')
            code, err, _ = self.run_cli([str(dup_file), "--as-of", AS_OF, "--max-age-seconds", str(MAX_AGE)])
            self.assertEqual(code, 1)
            self.assertIn("duplicate-key", err)

            # Symlink refused.
            sym_file = root / "sym.json"
            os.symlink(live_file, sym_file)
            code, err, _ = self.run_cli([str(sym_file), "--as-of", AS_OF, "--max-age-seconds", str(MAX_AGE)])
            self.assertEqual(code, 1)
            self.assertIn("symlink", err)


if __name__ == "__main__":
    unittest.main()
