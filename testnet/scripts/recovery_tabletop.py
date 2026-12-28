#!/usr/bin/env python3
"""Offline recovery tabletop evaluator matching core4 consensus and recovery rules.

Stdlib only. Pure model evaluation of synthetic JSON scenarios. Does not execute
live commands, contact networks, invoke Docker, touch storage volumes, verify
cryptographic signatures, or authorize recovery or launch.

Usage:
  recovery_tabletop.py FIXTURE.json [--format text|json]
"""
import errno
import json
import os
import pathlib
import stat
import sys

SCHEMA = "wrfcoin-recovery-tabletop/1"
DEFAULT_ORACLE_QUORUM = 2
DYNAMIC_QUORUM_ACTIVATION_HEIGHT = 0
EXIT_CODE_UPGRADE_REQUIRED = 70
EXIT_CODE_ROLLBACK_REFUSED = 71
REQUIRED_SCENARIOS = (
    "lost_producer_and_oracle_3seat",
    "cross_network_and_wrong_oracle_identity",
    "mixed_binary_rollout_clean_halt",
    "missing_vote_history_after_restore",
)
REQUIRED_RESTORE_CASES = (
    "enrolled_missing_external_record",
    "corrupt_external_record",
    "symlink_external_record",
    "conflicting_same_height_hash",
    "external_record_leads_db_tip",
)
NOT_DEMONSTRATED = [
    "real_outage",
    "physical_recovery",
    "cryptographic_signatures",
    "device_receipts",
    "external_availability",
    "live_network_execution",
]
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


class Refused(Exception):
    pass


def _pairs(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise Refused("duplicate-key")
    return out


def _no_constant(token):
    raise ValueError(f"non-standard JSON constant: {token}")


def _require_bool(value, code="invalid-boolean-flag"):
    if type(value) is not bool:
        raise Refused(code)
    return value


def _require_int(value, code="invalid-integer", min_value=0):
    if type(value) is not int or value < min_value:
        raise Refused(code)
    return value


def _require_str(value, code="invalid-string"):
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise Refused(code)
    return value


def _validate_vote(value, code="invalid-vote"):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"height", "block_hash"}:
        raise Refused(code)
    height = _require_int(value["height"], code, min_value=1)
    block_hash = _require_str(value["block_hash"], code)
    return (height, block_hash)


def _read_json_file(path):
    try:
        fd = os.open(os.fspath(path), _OPEN_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Refused("fixture-is-symlink")
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise Refused("fixture-missing")
        raise Refused("fixture-not-regular-file")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("fixture-not-regular-file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read().decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("not-json")
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Refused("not-json")


def compute_oracle_quorum(oracle_set_size):
    """Exact mirror of core4 shared-protocol/src/common/constants.rs."""
    if type(oracle_set_size) is not int or oracle_set_size < 0:
        raise ValueError("oracle_set_size must be a non-negative integer")
    return max(DEFAULT_ORACLE_QUORUM, (oracle_set_size * 2 // 3) + 1)


def bft_required_weight(total_weight):
    """Exact mirror of core4 BftFinalityGadget / TaggedBftFinalityGadget required_weight()."""
    if type(total_weight) is not int or total_weight < 0:
        raise ValueError("total_weight must be a non-negative integer")
    return (total_weight * 2 // 3) + 1


def bft_is_supermajority(accumulated, total):
    """Exact mirror of core4 strict > 2/3 integer predicate: accumulated * 3 > total * 2."""
    if type(accumulated) is not int or type(total) is not int or accumulated < 0 or total < 0:
        raise ValueError("weights must be non-negative integers")
    if total == 0:
        return False
    return accumulated * 3 > total * 2


def eval_lost_producer_and_oracle(cfg):
    """Model one lost producer and oracle in the equal-weight three-seat configuration."""
    if not isinstance(cfg, dict):
        raise Refused("malformed-scenario")
    producers = cfg.get("registered_producers")
    oracles = cfg.get("registered_oracles")
    if not isinstance(producers, list) or not producers:
        raise Refused("empty-seat-set")
    if not isinstance(oracles, list) or not oracles:
        raise Refused("empty-seat-set")

    weights = {}
    for entry in producers:
        if not isinstance(entry, dict) or set(entry) != {"id", "weight"}:
            raise Refused("malformed-scenario")
        pid = _require_str(entry["id"], "malformed-scenario")
        weight = _require_int(entry["weight"], "invalid-weight", min_value=1)
        if pid in weights:
            raise Refused("duplicate-registered-producer")
        weights[pid] = weight

    oracle_keys = set()
    for key in oracles:
        key_str = _require_str(key, "malformed-scenario")
        if key_str in oracle_keys:
            raise Refused("duplicate-registered-oracle")
        oracle_keys.add(key_str)

    online_producers = cfg.get("online_producers")
    online_oracles = cfg.get("online_oracles")
    if not isinstance(online_producers, list) or not isinstance(online_oracles, list):
        raise Refused("malformed-scenario")

    approved_topology = _require_bool(cfg.get("approved_topology_preserved"))
    launch_hold = _require_bool(cfg.get("launch_hold_preserved"))
    height = _require_int(cfg.get("block_height", 0), "malformed-scenario", min_value=0)
    static_quorum = _require_int(
        cfg.get("static_oracle_quorum", DEFAULT_ORACLE_QUORUM),
        "malformed-scenario",
        min_value=1,
    )

    total_weight = sum(weights.values())
    required_weight = bft_required_weight(total_weight)

    seen_prod = set()
    online_weight = 0
    notes = []
    for pid in online_producers:
        pid_str = _require_str(pid, "malformed-scenario")
        if pid_str not in weights:
            notes.append("unregistered-producer-ignored")
            continue
        if pid_str in seen_prod:
            notes.append("duplicate-producer-seat-deduplicated")
            continue
        seen_prod.add(pid_str)
        online_weight += weights[pid_str]

    finalized = bft_is_supermajority(online_weight, total_weight)
    block_production = "may_continue" if online_weight > 0 else "halted"
    bft_finalization = "progressing" if finalized else "stalled"

    oracle_required = (
        compute_oracle_quorum(len(oracle_keys))
        if height >= DYNAMIC_QUORUM_ACTIVATION_HEIGHT and len(oracle_keys) >= 3
        else max(1, static_quorum)
    )
    seen_oracles = set()
    for key in online_oracles:
        key_str = _require_str(key, "malformed-scenario")
        if key_str not in oracle_keys:
            notes.append("unregistered-oracle-ignored")
            continue
        if key_str in seen_oracles:
            notes.append("duplicate-oracle-key-deduplicated")
            continue
        seen_oracles.add(key_str)
    oracle_online_distinct = len(seen_oracles)
    oracle_status = "progressing" if oracle_online_distinct >= oracle_required else "stalled"

    return {
        "scenario": "lost_producer_and_oracle_3seat",
        "seat_count_producers": len(weights),
        "seat_count_oracles": len(oracle_keys),
        "block_production": block_production,
        "bft_total_weight": total_weight,
        "bft_required_weight": required_weight,
        "bft_online_weight": online_weight,
        "bft_finalization": bft_finalization,
        "oracle_required": oracle_required,
        "oracle_online_distinct": oracle_online_distinct,
        "oracle_quorum_status": oracle_status,
        "approved_topology_preserved": approved_topology,
        "launch_hold_preserved": launch_hold,
        "notes": sorted(set(notes)),
    }


def eval_cross_network_and_oracle_identity(cfg):
    """Model cross-network, stale-committee, and wrong/duplicate oracle identity refusal."""
    if not isinstance(cfg, dict):
        raise Refused("malformed-scenario")
    expected = cfg.get("expected_scope")
    if not isinstance(expected, dict) or set(expected) != {
        "chain_id", "network_id", "genesis_hash", "epoch", "validator_set_hash"
    }:
        raise Refused("malformed-scenario")
    _require_str(expected["chain_id"], "malformed-scenario")
    _require_str(expected["network_id"], "malformed-scenario")
    _require_str(expected["genesis_hash"], "malformed-scenario")
    _require_int(expected["epoch"], "malformed-scenario", min_value=0)
    _require_str(expected["validator_set_hash"], "malformed-scenario")

    oracles = cfg.get("registered_oracles")
    messages = cfg.get("messages")
    if not isinstance(oracles, list) or not oracles:
        raise Refused("malformed-scenario")
    if not isinstance(messages, list) or not messages:
        raise Refused("malformed-scenario")

    registered_oracles = set()
    for key in oracles:
        key_str = _require_str(key, "malformed-scenario")
        if key_str in registered_oracles:
            raise Refused("duplicate-registered-oracle")
        registered_oracles.add(key_str)
    oracle_required = compute_oracle_quorum(len(registered_oracles))

    accepted_oracles = set()
    rejected = []
    for item in messages:
        if not isinstance(item, dict):
            raise Refused("malformed-scenario")
        msg_id = _require_str(item.get("id"), "malformed-scenario")
        role = _require_str(item.get("role"), "malformed-scenario")
        reason = None
        if item.get("chain_id") != expected["chain_id"]:
            reason = "wrong-chain-id"
        elif item.get("network_id") != expected["network_id"]:
            reason = "wrong-network-id"
        elif item.get("genesis_hash") != expected["genesis_hash"]:
            reason = "wrong-genesis-hash"
        elif role == "bft_vote":
            if item.get("epoch") != expected["epoch"]:
                reason = "wrong-epoch"
            elif item.get("validator_set_hash") != expected["validator_set_hash"]:
                reason = "wrong-validator-set-hash"
        elif role == "oracle_attestation":
            key = _require_str(item.get("signer_pubkey"), "malformed-scenario")
            if key not in registered_oracles:
                reason = "unregistered-oracle-key"
            elif key in accepted_oracles:
                reason = "duplicate-oracle-key"
            else:
                accepted_oracles.add(key)
        else:
            reason = "unknown-role"

        if reason is not None:
            rejected.append({"id": msg_id, "role": role, "reason": reason})

    return {
        "scenario": "cross_network_and_wrong_oracle_identity",
        "oracle_required": oracle_required,
        "accepted_distinct_oracles": len(accepted_oracles),
        "oracle_quorum_status": "progressing" if len(accepted_oracles) >= oracle_required else "stalled",
        "rejected": rejected,
    }


def eval_mixed_binary_rollout(cfg):
    """Model mixed binary rollout with clean halt before unsupported activation."""
    if not isinstance(cfg, dict):
        raise Refused("malformed-scenario")
    feature = _require_str(cfg.get("scheduled_feature"), "malformed-scenario")
    activation_height = _require_int(cfg.get("activation_height"), "invalid-activation-height", min_value=1)
    volume_preserved = _require_bool(cfg.get("volume_preserved_on_halt"))
    nodes = cfg.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise Refused("malformed-scenario")

    seen_ids = set()
    old_nodes = []
    new_nodes = []
    for node in nodes:
        if not isinstance(node, dict) or set(node) != {"id", "supported_features"}:
            raise Refused("malformed-scenario")
        nid = _require_str(node["id"], "malformed-scenario")
        if nid in seen_ids:
            raise Refused("duplicate-node-id")
        seen_ids.add(nid)
        feats = node["supported_features"]
        if not isinstance(feats, list) or not all(isinstance(f, str) and f.strip() == f and f for f in feats):
            raise Refused("malformed-scenario")
        if feature in feats:
            new_nodes.append(nid)
        else:
            old_nodes.append(nid)

    mixed_fleet = bool(old_nodes and new_nodes)
    pre_height = activation_height - 1
    old_accepts_before = bool(old_nodes) and pre_height < activation_height
    old_halts_at_activation = bool(old_nodes)
    old_halt_height = pre_height if old_nodes else None

    return {
        "scenario": "mixed_binary_rollout_clean_halt",
        "scheduled_feature": feature,
        "activation_height": activation_height,
        "old_node_ids": old_nodes,
        "new_node_ids": new_nodes,
        "mixed_fleet_detected": mixed_fleet,
        "old_binary_accepts_before_activation": old_accepts_before,
        "old_binary_halts_at_activation": old_halts_at_activation,
        "old_binary_halt_height": old_halt_height,
        "exit_code_upgrade_required": EXIT_CODE_UPGRADE_REQUIRED,
        "exit_code_rollback_refused": EXIT_CODE_ROLLBACK_REFUSED,
        "volume_preserved": volume_preserved,
        "atomic_upgrade_required": mixed_fleet,
    }


def eval_missing_vote_history_restore(cfg, *, require_all_cases=False):
    """Model core4 bft_high_water.rs (e925d5d2) and main.rs startup fencing behavior.

    Explicit WRFCOIN_SYNC_ONLY=1 skips bft_recovery_fenced and META_BFT_LAST_VOTED
    (main.rs:752-760) so read-only catch-up ignores unusable signing history while
    signing remains disabled. Conservative operator guidance is returned separately
    in `operator_recommendation`.
    """
    if not isinstance(cfg, dict):
        raise Refused("malformed-scenario")
    cases = cfg.get("cases")
    if not isinstance(cases, list) or not cases:
        raise Refused("missing-required-cases")

    seen_names = set()
    outcomes = []
    for entry in cases:
        if not isinstance(entry, dict):
            raise Refused("malformed-scenario")
        name = _require_str(entry.get("case"), "malformed-scenario")
        if name in seen_names:
            raise Refused("duplicate-restore-case")
        seen_names.add(name)

        enrolled = _require_bool(entry.get("enrolled"))
        ext = entry.get("external_record")
        if ext not in ("missing", "corrupt", "symlink", "present"):
            raise Refused("malformed-scenario")
        tip = _require_int(entry.get("db_tip_height"), "malformed-scenario", min_value=0)
        local_vote = _validate_vote(entry.get("local_vote"))
        ext_vote = _validate_vote(entry.get("external_vote"))
        archived_block_hash = entry.get("archived_block_hash")
        if archived_block_hash is not None:
            archived_block_hash = _require_str(archived_block_hash, "malformed-scenario")

        if ext == "present" and ext_vote is None:
            raise Refused("missing-external-vote")
        if ext != "present" and ext_vote is not None:
            raise Refused("unexpected-external-vote")

        # Core4 explicit sync-only skips unusable signing history (signing disabled).
        sync_only_allowed = True
        signing_enabled = False
        authorized_to_produce = False
        producer_allowed = False
        fenced = False
        effective_role = "refused"
        operator_rec = "reconcile-before-reentry"
        reason = "refused"

        if ext in ("corrupt", "symlink"):
            producer_allowed = False
            reason = f"external-record-{ext}"
            operator_rec = "isolate-clone-for-forensics-before-sync-only"
        elif ext == "missing" and enrolled:
            producer_allowed = False
            reason = "enrolled-missing-external-record"
            operator_rec = "verify-external-high-water-before-producer-start"
        elif ext == "missing" and not enrolled:
            if local_vote is None:
                producer_allowed = True
                effective_role = "non_producing_rehearsal"
                reason = "fresh-store-no-vote-history"
                operator_rec = "confirm-not-wiped-validator-before-reentry"
            elif tip < local_vote[0]:
                producer_allowed = True
                fenced = True
                effective_role = "sync_only"
                reason = "bft_recovery_fenced"
                operator_rec = "catch-up-fenced-then-verify-custody-before-restart"
            else:
                producer_allowed = True
                effective_role = "non_producing_rehearsal"
                reason = "records-consistent-signing-held"
        else:
            # ext == "present" and ext_vote is guaranteed non-None.
            if (
                local_vote is not None
                and local_vote[0] == ext_vote[0]
                and local_vote[1] != ext_vote[1]
            ):
                producer_allowed = False
                reason = "conflicting-same-height-hash"
                operator_rec = "isolate-clone-for-forensics-before-sync-only"
            else:
                highest = ext_vote if local_vote is None else max(local_vote, ext_vote)
                height, target_hash = highest
                if local_vote == highest:
                    fenced = tip < height
                elif tip <= height:
                    # External vote leads local history: fenced at equality too.
                    fenced = True
                else:
                    # Tip passed external-only high-water mark: require matching history.
                    fenced = archived_block_hash != target_hash
                producer_allowed = True
                if fenced:
                    effective_role = "sync_only"
                    reason = "bft_recovery_fenced"
                    operator_rec = "catch-up-fenced-then-verify-custody-before-restart"
                else:
                    effective_role = "non_producing_rehearsal"
                    reason = "records-consistent-signing-held"

        outcomes.append({
            "case": name,
            "producer_startup_allowed": producer_allowed,
            "effective_role": effective_role,
            "sync_only_allowed": sync_only_allowed,
            "signing_enabled": signing_enabled,
            "authorized_to_produce": authorized_to_produce,
            "bft_recovery_fenced": fenced,
            "operator_recommendation": operator_rec,
            "reason": reason,
        })

    if require_all_cases and not set(REQUIRED_RESTORE_CASES).issubset(seen_names):
        raise Refused("missing-required-cases")

    return {
        "scenario": "missing_vote_history_after_restore",
        "cases": outcomes,
    }


def evaluate_bundle(bundle):
    if not isinstance(bundle, dict) or bundle.get("schema") != SCHEMA:
        raise Refused("schema-mismatch")
    launch_hold = _require_bool(bundle.get("launch_hold"))
    topology_ok = _require_bool(bundle.get("approved_topology_preserved"))

    failures = []
    if not launch_hold:
        failures.append("launch-hold-not-preserved")
    if not topology_ok:
        failures.append("approved-topology-not-preserved")

    scenarios = bundle.get("scenarios")
    if not isinstance(scenarios, dict) or set(scenarios) != set(REQUIRED_SCENARIOS):
        raise Refused("missing-scenarios")

    results = [
        eval_lost_producer_and_oracle(scenarios["lost_producer_and_oracle_3seat"]),
        eval_cross_network_and_oracle_identity(scenarios["cross_network_and_wrong_oracle_identity"]),
        eval_mixed_binary_rollout(scenarios["mixed_binary_rollout_clean_halt"]),
        eval_missing_vote_history_restore(
            scenarios["missing_vote_history_after_restore"],
            require_all_cases=True,
        ),
    ]
    if not results[0]["launch_hold_preserved"] or not results[0]["approved_topology_preserved"]:
        failures.append("scenario-dropped-hold-or-topology")

    status = "MODEL_CHECKS_OK_HOLD_PRESERVED" if not failures else "REFUSED"
    return {
        "schema": SCHEMA,
        "status": status,
        "model_only": True,
        "launch_hold_preserved": launch_hold,
        "approved_topology_preserved": topology_ok,
        "not_demonstrated": list(NOT_DEMONSTRATED),
        "failures": failures,
        "scenarios": results,
    }


def format_report(report):
    lines = [
        f"STATUS: {report['status']}",
        f"MODEL_ONLY: {report['model_only']} | LAUNCH_HOLD_PRESERVED: {report['launch_hold_preserved']} | APPROVED_TOPOLOGY_PRESERVED: {report['approved_topology_preserved']}",
    ]
    if report["failures"]:
        lines.append("FAILURES: " + ", ".join(report["failures"]))
    for s in report["scenarios"]:
        lines.append(f"\n[{s['scenario']}]")
        if s["scenario"] == "lost_producer_and_oracle_3seat":
            lines.append(
                f"  block_production={s['block_production']} "
                f"bft_finalization={s['bft_finalization']} ({s['bft_online_weight']}/{s['bft_total_weight']}, need {s['bft_required_weight']})"
            )
            lines.append(
                f"  oracle_quorum={s['oracle_quorum_status']} ({s['oracle_online_distinct']}/{s['seat_count_oracles']} distinct, need {s['oracle_required']})"
            )
        elif s["scenario"] == "cross_network_and_wrong_oracle_identity":
            lines.append(
                f"  accepted_distinct_oracles={s['accepted_distinct_oracles']} oracle_quorum={s['oracle_quorum_status']} rejected={len(s['rejected'])}"
            )
        elif s["scenario"] == "mixed_binary_rollout_clean_halt":
            lines.append(
                f"  mixed_fleet={s['mixed_fleet_detected']} halt_height={s['old_binary_halt_height']} "
                f"exit_upgrade_required={s['exit_code_upgrade_required']} exit_rollback_refused={s['exit_code_rollback_refused']}"
            )
        elif s["scenario"] == "missing_vote_history_after_restore":
            for c in s["cases"]:
                lines.append(
                    f"  case={c['case']} producer={c['producer_startup_allowed']} "
                    f"role={c['effective_role']} sync_only={c['sync_only_allowed']} "
                    f"signing={c['signing_enabled']} auth_produce={c['authorized_to_produce']} "
                    f"fenced={c['bft_recovery_fenced']} reason={c['reason']} "
                    f"op_rec={c['operator_recommendation']}"
                )
    lines.append(
        "\nNOT demonstrated by this offline model: "
        + ", ".join(report["not_demonstrated"])
        + "."
    )
    return "\n".join(lines)


def main(argv):
    if not argv or argv[0].startswith("-"):
        print("REFUSED: usage", file=sys.stderr)
        return 1
    fixture_path = pathlib.Path(argv[0])
    fmt = "text"
    if len(argv) == 3 and argv[1] == "--format" and argv[2] in ("text", "json"):
        fmt = argv[2]
    elif len(argv) != 1:
        print("REFUSED: usage", file=sys.stderr)
        return 1
    try:
        bundle = _read_json_file(fixture_path)
        report = evaluate_bundle(bundle)
    except (Refused, KeyError, TypeError, ValueError, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    if fmt == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0 if not report["failures"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
