#!/usr/bin/env python3
"""Offline tabletop tests for testnet/scripts/recovery_tabletop.py.

Synthetic model fixtures only; no live commands, networks, Docker, real keys,
station identifiers, or external services.

Run: python3 scripts/tests/test_recovery_tabletop.py
"""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "testnet" / "fixtures" / "recovery-tabletop-scenarios.json"
sys.path.insert(0, str(REPO_ROOT / "testnet" / "scripts"))
import recovery_tabletop as rt  # noqa: E402


def h(label):
    return hashlib.sha256(label.encode()).hexdigest()


class ThresholdTests(unittest.TestCase):
    def test_oracle_quorum_matches_formula(self):
        # max(2, floor(n * 2 / 3) + 1)
        expected = {
            0: 2,
            1: 2,
            2: 2,
            3: 3,  # unanimous for 3-seat oracle set
            4: 3,  # tolerates 1 fault
            5: 4,
            6: 5,
            12: 9,
        }
        for n, want in expected.items():
            with self.subTest(n=n):
                self.assertEqual(rt.compute_oracle_quorum(n), want)

    def test_bft_supermajority_matches_strict_two_thirds(self):
        # 3 equal-weight seats (100 each, total 300): required = 201 (3 of 3)
        self.assertEqual(rt.bft_required_weight(300), 201)
        self.assertFalse(rt.bft_is_supermajority(200, 300))
        self.assertTrue(rt.bft_is_supermajority(300, 300))
        # Unit weights: total 3 -> required 3
        self.assertEqual(rt.bft_required_weight(3), 3)
        self.assertFalse(rt.bft_is_supermajority(2, 3))
        self.assertTrue(rt.bft_is_supermajority(3, 3))
        # 4 equal-weight seats (100 each, total 400): required = 267 (3 of 4)
        self.assertEqual(rt.bft_required_weight(400), 267)
        self.assertFalse(rt.bft_is_supermajority(200, 400))
        self.assertTrue(rt.bft_is_supermajority(300, 400))
        # Zero total weight never reaches supermajority
        self.assertFalse(rt.bft_is_supermajority(0, 0))


class ScenarioTests(unittest.TestCase):
    def load_fixture(self):
        return json.loads(FIXTURE.read_text())

    def test_shipped_fixture_passes_all_tabletop_scenarios(self):
        report = rt.evaluate_bundle(self.load_fixture())
        self.assertTrue(report["model_only"])
        self.assertTrue(report["launch_hold_preserved"])
        self.assertTrue(report["approved_topology_preserved"])
        for name in (
            "real_outage",
            "physical_recovery",
            "cryptographic_signatures",
            "device_receipts",
            "external_availability",
        ):
            self.assertIn(name, report["not_demonstrated"])
        self.assertEqual(report["status"], "MODEL_CHECKS_OK_HOLD_PRESERVED")
        self.assertEqual(report["failures"], [])
        self.assertEqual(len(report["scenarios"]), 4)

    def test_lost_producer_and_oracle_separates_production_from_finality(self):
        result = rt.eval_lost_producer_and_oracle(self.load_fixture()["scenarios"]["lost_producer_and_oracle_3seat"])
        self.assertEqual(result["block_production"], "may_continue")
        self.assertEqual(result["bft_finalization"], "stalled")
        self.assertEqual(result["bft_required_weight"], 201)
        self.assertEqual(result["bft_online_weight"], 200)
        self.assertEqual(result["oracle_quorum_status"], "stalled")
        self.assertEqual(result["oracle_required"], 3)
        self.assertEqual(result["oracle_online_distinct"], 2)
        self.assertTrue(result["approved_topology_preserved"])
        self.assertTrue(result["launch_hold_preserved"])

        # Duplicate process using same oracle key must still count as 1 distinct key.
        dup_case = json.loads(json.dumps(self.load_fixture()["scenarios"]["lost_producer_and_oracle_3seat"]))
        dup_case["online_oracles"] = [
            dup_case["registered_oracles"][0],
            dup_case["registered_oracles"][0],
            dup_case["registered_oracles"][1],
        ]
        dup_result = rt.eval_lost_producer_and_oracle(dup_case)
        self.assertEqual(dup_result["oracle_online_distinct"], 2)
        self.assertEqual(dup_result["oracle_quorum_status"], "stalled")
        self.assertIn("duplicate-oracle-key-deduplicated", dup_result["notes"])

        # Unanimous 3-of-3 progresses.
        full_case = json.loads(json.dumps(self.load_fixture()["scenarios"]["lost_producer_and_oracle_3seat"]))
        full_case["online_producers"] = [p["id"] for p in full_case["registered_producers"]]
        full_case["online_oracles"] = list(full_case["registered_oracles"])
        full_result = rt.eval_lost_producer_and_oracle(full_case)
        self.assertEqual(full_result["bft_finalization"], "progressing")
        self.assertEqual(full_result["oracle_quorum_status"], "progressing")

    def test_cross_network_and_wrong_oracle_identity_refused(self):
        result = rt.eval_cross_network_and_oracle_identity(
            self.load_fixture()["scenarios"]["cross_network_and_wrong_oracle_identity"]
        )
        codes = {item["reason"] for item in result["rejected"]}
        self.assertTrue(
            {
                "wrong-chain-id",
                "wrong-network-id",
                "wrong-genesis-hash",
                "wrong-epoch",
                "wrong-validator-set-hash",
                "unregistered-oracle-key",
                "duplicate-oracle-key",
            }
            <= codes,
            codes,
        )
        self.assertEqual(result["accepted_distinct_oracles"], 1)
        self.assertEqual(result["oracle_quorum_status"], "stalled")

    def test_mixed_binary_rollout_halts_cleanly_before_unsupported_activation(self):
        result = rt.eval_mixed_binary_rollout(
            self.load_fixture()["scenarios"]["mixed_binary_rollout_clean_halt"]
        )
        self.assertEqual(result["exit_code_upgrade_required"], 70)
        self.assertEqual(result["exit_code_rollback_refused"], 71)
        self.assertTrue(result["mixed_fleet_detected"])
        self.assertTrue(result["old_binary_accepts_before_activation"])
        self.assertTrue(result["old_binary_halts_at_activation"])
        self.assertEqual(result["old_binary_halt_height"], result["activation_height"] - 1)
        self.assertTrue(result["volume_preserved"])
        self.assertTrue(result["atomic_upgrade_required"])

    def test_missing_vote_history_after_restore_fences_producer(self):
        result = rt.eval_missing_vote_history_restore(
            self.load_fixture()["scenarios"]["missing_vote_history_after_restore"]
        )
        by_case = {c["case"]: c for c in result["cases"]}
        self.assertFalse(by_case["enrolled_missing_external_record"]["producer_startup_allowed"])
        self.assertFalse(by_case["enrolled_missing_external_record"]["authorized_to_produce"])
        self.assertFalse(by_case["enrolled_missing_external_record"]["signing_enabled"])
        self.assertTrue(by_case["enrolled_missing_external_record"]["sync_only_allowed"])

        # Explicit sync-only ignores unusable signing history in Core4 main.rs:752-760
        # while conservative operator guidance is surfaced separately.
        for name in ("corrupt_external_record", "symlink_external_record", "conflicting_same_height_hash"):
            with self.subTest(name=name):
                self.assertFalse(by_case[name]["producer_startup_allowed"])
                self.assertFalse(by_case[name]["authorized_to_produce"])
                self.assertFalse(by_case[name]["signing_enabled"])
                self.assertTrue(by_case[name]["sync_only_allowed"])
                self.assertEqual(
                    by_case[name]["operator_recommendation"],
                    "isolate-clone-for-forensics-before-sync-only",
                )

        lead = by_case["external_record_leads_db_tip"]
        self.assertTrue(lead["bft_recovery_fenced"])
        self.assertEqual(lead["effective_role"], "sync_only")
        self.assertFalse(lead["signing_enabled"])
        self.assertFalse(lead["authorized_to_produce"])
        self.assertTrue(lead["producer_startup_allowed"])

    def test_fence_equality_local_ahead_and_external_only_past_tip(self):
        base = {
            "enrolled": True,
            "external_record": "present",
            "local_vote": {"height": 120, "block_hash": "h-120"},
            "external_vote": {"height": 125, "block_hash": "h-125"},
            "db_tip_height": 125,
        }
        # External vote leads local and tip == external height -> STILL FENCED
        # even when archived_block_hash matches at that height (core4 bft_high_water.rs).
        eq = rt.eval_missing_vote_history_restore({
            "cases": [{**base, "case": "eq", "archived_block_hash": "h-125"}]
        })["cases"][0]
        self.assertTrue(eq["bft_recovery_fenced"])
        self.assertEqual(eq["effective_role"], "sync_only")
        self.assertFalse(eq["authorized_to_produce"])
        self.assertFalse(eq["signing_enabled"])

        # Local vote ahead of tip (126 > 125) -> FENCED even though external is 125.
        loc = rt.eval_missing_vote_history_restore({
            "cases": [{
                **base,
                "case": "local_ahead",
                "local_vote": {"height": 126, "block_hash": "h-126"},
                "db_tip_height": 125,
            }]
        })["cases"][0]
        self.assertTrue(loc["bft_recovery_fenced"])
        self.assertEqual(loc["effective_role"], "sync_only")
        self.assertFalse(loc["authorized_to_produce"])

        # Local vote at tip (126 == 126) -> not fenced by storage guard, still not authorized in DR.
        loc_caught = rt.eval_missing_vote_history_restore({
            "cases": [{
                **base,
                "case": "local_at_tip",
                "local_vote": {"height": 126, "block_hash": "h-126"},
                "db_tip_height": 126,
            }]
        })["cases"][0]
        self.assertFalse(loc_caught["bft_recovery_fenced"])
        self.assertFalse(loc_caught["authorized_to_produce"])

        # Tip past external-only high-water mark: missing or mismatched archived block stays fenced.
        for label, arch_hash, want_fenced in (
            ("missing_archived", None, True),
            ("wrong_archived", "h-125-other", True),
            ("matching_archived", "h-125", False),
        ):
            res = rt.eval_missing_vote_history_restore({
                "cases": [{
                    **base,
                    "case": label,
                    "db_tip_height": 130,
                    "archived_block_hash": arch_hash,
                }]
            })["cases"][0]
            with self.subTest(label=label):
                self.assertEqual(res["bft_recovery_fenced"], want_fenced)
                self.assertFalse(res["authorized_to_produce"])
                self.assertFalse(res["signing_enabled"])

    def test_malformed_scenarios_nonbool_flags_duplicates_and_nonpositive_weights_refused(self):
        # Empty restore cases & missing required case.
        b = self.load_fixture()
        b["scenarios"]["missing_vote_history_after_restore"]["cases"] = []
        with self.assertRaises(rt.Refused):
            rt.evaluate_bundle(b)

        b = self.load_fixture()
        b["scenarios"]["missing_vote_history_after_restore"]["cases"].pop()
        with self.assertRaises(rt.Refused):
            rt.evaluate_bundle(b)

        # external_record == "present" with external_vote == None refused.
        b = self.load_fixture()
        b["scenarios"]["missing_vote_history_after_restore"]["cases"][-1]["external_vote"] = None
        with self.assertRaises(rt.Refused):
            rt.evaluate_bundle(b)

        # external_record == "missing" with non-null external_vote refused.
        b = self.load_fixture()
        b["scenarios"]["missing_vote_history_after_restore"]["cases"][0]["external_vote"] = {"height": 1, "block_hash": "x"}
        with self.assertRaises(rt.Refused):
            rt.evaluate_bundle(b)

        # Non-boolean flags refused.
        for val in (1, "true", None):
            b = self.load_fixture()
            b["launch_hold"] = val
            with self.assertRaises(rt.Refused):
                rt.evaluate_bundle(b)
            b = self.load_fixture()
            b["scenarios"]["missing_vote_history_after_restore"]["cases"][0]["enrolled"] = val
            with self.assertRaises(rt.Refused):
                rt.evaluate_bundle(b)

        # Duplicate / conflicting producer seats and non-positive weights refused.
        for bad_producers in (
            [{"id": "a", "weight": 0}, {"id": "b", "weight": 100}, {"id": "c", "weight": 100}],
            [{"id": "a", "weight": -1}, {"id": "b", "weight": 100}, {"id": "c", "weight": 100}],
            [{"id": "a", "weight": True}, {"id": "b", "weight": 100}, {"id": "c", "weight": 100}],
            [{"id": "a", "weight": 100}, {"id": "a", "weight": 200}, {"id": "c", "weight": 100}],
            [{"id": "a", "weight": 100}, {"id": "a", "weight": 100}, {"id": "c", "weight": 100}],
        ):
            b = self.load_fixture()
            b["scenarios"]["lost_producer_and_oracle_3seat"]["registered_producers"] = bad_producers
            with self.assertRaises(rt.Refused):
                rt.evaluate_bundle(b)

        # Duplicate registered oracle keys refused.
        b = self.load_fixture()
        b["scenarios"]["lost_producer_and_oracle_3seat"]["registered_oracles"] = ["o1", "o1", "o2"]
        with self.assertRaises(rt.Refused):
            rt.evaluate_bundle(b)

        # Vote with height 0 refused.
        b = self.load_fixture()
        b["scenarios"]["missing_vote_history_after_restore"]["cases"][-1]["local_vote"]["height"] = 0
        with self.assertRaises(rt.Refused):
            rt.evaluate_bundle(b)

    def test_cli_text_json_duplicate_key_and_symlink_refusals(self):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = rt.main([str(FIXTURE)])
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertIn("MODEL_CHECKS_OK_HOLD_PRESERVED", out.getvalue())
        self.assertIn("NOT demonstrated", out.getvalue())

        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = rt.main([str(FIXTURE), "--format", "json"])
        self.assertEqual((code, err.getvalue()), (0, ""))
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "MODEL_CHECKS_OK_HOLD_PRESERVED")

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dup = root / "dup.json"
            dup.write_text('{"schema": "x", "schema": "y"}')
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = rt.main([str(dup)])
            self.assertEqual(code, 1)
            self.assertIn("duplicate-key", err.getvalue())

            sym = root / "sym.json"
            os.symlink(FIXTURE, sym)
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = rt.main([str(sym)])
            self.assertEqual(code, 1)
            self.assertIn("symlink", err.getvalue())

            # Tampered bundle trying to drop launch hold is refused.
            bad = self.load_fixture()
            bad["launch_hold"] = False
            bad_path = root / "bad.json"
            bad_path.write_text(json.dumps(bad))
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = rt.main([str(bad_path)])
            self.assertEqual(code, 1)
            self.assertIn("launch-hold-not-preserved", out.getvalue())


if __name__ == "__main__":
    unittest.main()
