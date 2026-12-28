#!/usr/bin/env python3
"""Offline evidence preflight for the two P0 gates in docs/MAINNET_V1_DR_RUNBOOK.md.

Stdlib only. No network, Docker, secrets, signer material, station identifiers,
or live services. At best returns READY_FOR_HUMAN_REVIEW (never acceptance or
production approval); synthetic bundles are refused in preflight mode and yield
only FIXTURE_COMPLETE under --fixture-mode.

Usage:
  mainnet_evidence_preflight.py BUNDLE.json --max-age-seconds N [--as-of ISO8601]
      [--format text|json] [--fixture-mode]
"""
import datetime as dt
import errno
import json
import os
import pathlib
import re
import stat
import sys

SCHEMA = "wrfcoin-mainnet-evidence-preflight/1"
MAINNET_CHAIN_ID = 111
MAINNET_NETWORK_ID = "mainnet"
TESTNET_COMPOSE = "testnet/docker-compose.testnet.yml"

P0A_CONFIG_ROLES = ("node", "follower", "registrar", "api")
P0A_ALL_ROLES = ("node", "follower", "registrar", "api", "mobile")
P0A_RESTART_ROLES = ("node", "follower", "api")
P0B_IDENTITY_ROLES = ("pressure_worker", "api", "mobile")
CONTINUITY_STAGES = (
    "submission",
    "worker_receipt",
    "inclusion",
    "reveal",
    "mobile_verification",
)

_PLACEHOLDERS = {
    "todo", "tbd", "unset", "unknown", "placeholder", "example",
    "changeme", "replace", "none", "null", "redacted", "pending",
    "dummy", "mock", "fake", "n/a",
}
_FORBIDDEN_KEY_FRAGMENTS = (
    "private_key", "privkey", "secret", "password", "passwd",
    "mnemonic", "api_key", "auth_header", "bearer", "cookie",
    "credential", "signer_key", "signing_key", "nws_station",
    "station_id", "wallet_seed", "hsm_pin", "seed_phrase",
)
_FORBIDDEN_EXACT_KEYS = {"token", "pin", "seed"}
_SELF_CERT_KEYS = {"claims_proof", "approved", "accepted", "production_ready"}
_SYNTHETIC_SOURCES = {"synthetic", "fixture", "mock", "dry-run", "dry_run", "stub"}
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


def _read_json_file(path):
    try:
        fd = os.open(os.fspath(path), _OPEN_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Refused("evidence-is-symlink")
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise Refused("evidence-missing")
        raise Refused("evidence-not-regular-file")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("evidence-not-regular-file")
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


def _is_nonempty_text(value):
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped or stripped != value:
        return False
    if any(ch in stripped for ch in "<>\r\n"):
        return False
    return stripped.lower() not in _PLACEHOLDERS


def _norm_hex64(value):
    if not isinstance(value, str):
        return None
    raw = value[2:] if value.startswith("0x") else value
    if not re.fullmatch(r"[0-9a-f]{64}", raw):
        return None
    if len(set(raw)) == 1:
        return None
    return raw


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value:
        return None
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = dt.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _is_forbidden_key(key):
    low = str(key).lower()
    if low in _FORBIDDEN_EXACT_KEYS:
        return True
    return any(frag in low for frag in _FORBIDDEN_KEY_FRAGMENTS)


def _norm_config_path(path):
    if not _is_nonempty_text(path):
        return None
    clean = os.path.normpath(path.replace("\\", "/")).lstrip("./")
    return clean


def _socket_mode_ok(mode):
    if not isinstance(mode, str) or not re.fullmatch(r"0?[0-7]{3}", mode):
        return False
    bits = int(mode, 8)
    # Exclude other/world access (r/w/x).
    return (bits & 0o007) == 0


class _Collector:
    def __init__(self, as_of_dt, max_age_seconds, expected_run_id):
        self.findings = []
        self.as_of = as_of_dt
        try:
            self.max_age = dt.timedelta(seconds=max_age_seconds)
            self.min_fresh = as_of_dt - self.max_age
        except OverflowError:
            raise Refused("invalid-max-age")
        self.expected_run_id = expected_run_id

    def add(self, gate, category, code, path, message):
        self.findings.append({
            "gate": gate,
            "category": category,
            "code": code,
            "path": path,
            "message": message,
        })

    def check_run_id(self, gate, path, obj):
        rid = obj.get("run_id")
        if not _is_nonempty_text(rid):
            self.add(gate, "MISSING", "missing-evidence", f"{path}.run_id", "missing or placeholder run_id")
        elif self.expected_run_id and rid != self.expected_run_id:
            self.add(
                gate,
                "MIXED",
                "mixed-record",
                f"{path}.run_id",
                "run_id does not match bundle run_id",
            )

    def check_fresh_ts(self, gate, path, value):
        parsed = _parse_iso_utc(value)
        if parsed is None:
            self.add(gate, "MISSING", "missing-evidence", path, "missing or invalid ISO-8601 UTC timestamp")
            return None
        if parsed > self.as_of:
            self.add(gate, "REVERSED", "future-timestamp", path, "timestamp is after as_of")
        elif parsed < self.min_fresh:
            self.add(gate, "STALE", "stale-evidence", path, "timestamp exceeds max_age_seconds")
        return parsed

    def check_event_ts(self, gate, path, value):
        parsed = _parse_iso_utc(value)
        if parsed is None:
            self.add(gate, "MISSING", "missing-evidence", path, "missing or invalid ISO-8601 UTC timestamp")
            return None
        if parsed > self.as_of:
            self.add(gate, "REVERSED", "future-timestamp", path, "timestamp is after as_of")
        elif parsed < self.min_fresh:
            self.add(gate, "STALE", "stale-evidence", path, "event timestamp exceeds max_age_seconds")
        return parsed

    def check_not_after(self, gate, path, earlier_dt, later_dt, message):
        if earlier_dt is not None and later_dt is not None and earlier_dt > later_dt:
            self.add(gate, "REVERSED", "timestamp-reversal", path, message)

    def check_digest(self, gate, path, value):
        norm = _norm_hex64(value)
        if norm is None:
            self.add(
                gate,
                "PLACEHOLDER",
                "placeholder-or-invalid-digest",
                path,
                "expected nonzero non-repeated lowercase 64-hex digest",
            )
        return norm

    def check_chain_network(self, gate, path, obj):
        chain_id = obj.get("chain_id")
        if type(chain_id) is not int or chain_id != MAINNET_CHAIN_ID:
            self.add(
                gate,
                "INCONSISTENT",
                "chain-id-invalid",
                f"{path}.chain_id",
                f"expected integer chain_id {MAINNET_CHAIN_ID}",
            )
        net_id = obj.get("network_id")
        if net_id != MAINNET_NETWORK_ID:
            self.add(
                gate,
                "INCONSISTENT",
                "network-id-invalid",
                f"{path}.network_id",
                f"expected network_id {MAINNET_NETWORK_ID!r}",
            )


def _scan_hygiene_and_markers(obj, path, col, evidence_kind, fixture_mode):
    if isinstance(obj, dict):
        for key, value in obj.items():
            child = f"{path}.{key}" if path else str(key)
            if _is_forbidden_key(key):
                col.add(
                    "GLOBAL",
                    "FORBIDDEN",
                    "forbidden-field",
                    child,
                    "credentials, signer material, and station identifiers are forbidden in preflight bundles",
                )
            if key in _SELF_CERT_KEYS and value:
                col.add(
                    "GLOBAL",
                    "SYNTHETIC",
                    "synthetic-evidence-as-proof",
                    child,
                    "self-certified proof/acceptance/approval fields are forbidden",
                )
            if key == "synthetic" and value is True:
                if not fixture_mode or evidence_kind != "synthetic":
                    col.add(
                        "GLOBAL",
                        "SYNTHETIC",
                        "synthetic-evidence-as-proof",
                        child,
                        "synthetic marker present outside pure --fixture-mode synthetic bundle",
                    )
            if key == "source" and isinstance(value, str) and value.lower() in _SYNTHETIC_SOURCES:
                if not fixture_mode or evidence_kind != "synthetic":
                    col.add(
                        "GLOBAL",
                        "SYNTHETIC",
                        "synthetic-evidence-as-proof",
                        child,
                        "synthetic source marker cannot be used as proof",
                    )
            _scan_hygiene_and_markers(value, child, col, evidence_kind, fixture_mode)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_hygiene_and_markers(item, f"{path}[{idx}]", col, evidence_kind, fixture_mode)


def _check_p0_a(p0a, col, bundle_collected_dt):
    gate = "P0_A"
    if not isinstance(p0a, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_a_release_identity", "P0 A section missing")
        return None
    col.check_run_id(gate, "p0_a_release_identity", p0a)
    p0a_collected_dt = col.check_fresh_ts(gate, "p0_a_release_identity.collected_at", p0a.get("collected_at"))
    col.check_not_after(
        gate,
        "p0_a_release_identity.collected_at",
        p0a_collected_dt,
        bundle_collected_dt,
        "gate collection time is after bundle collected_at",
    )

    config = p0a.get("config")
    cfg_sha = None
    if not isinstance(config, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_a_release_identity.config", "missing mainnet config record")
    else:
        norm_path = _norm_config_path(config.get("path"))
        if norm_path is None:
            col.add(gate, "MISSING", "missing-evidence", "p0_a_release_identity.config.path", "missing config path")
        elif norm_path == TESTNET_COMPOSE or norm_path.endswith("/" + TESTNET_COMPOSE):
            col.add(
                gate,
                "INCONSISTENT",
                "config-not-separate-from-testnet",
                "p0_a_release_identity.config.path",
                f"mainnet configuration must be separate from {TESTNET_COMPOSE}",
            )
        if not _is_nonempty_text(config.get("version")):
            col.add(gate, "MISSING", "missing-evidence", "p0_a_release_identity.config.version", "missing or placeholder config version")
        cfg_sha = col.check_digest(gate, "p0_a_release_identity.config.sha256", config.get("sha256"))

    services = p0a.get("services")
    genesis_seen = {}
    block_one_seen = {}
    activations_seen = {}
    if not isinstance(services, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_a_release_identity.services", "missing services map")
        services = {}

    for role in P0A_ALL_ROLES:
        path = f"p0_a_release_identity.services.{role}"
        svc = services.get(role)
        if not isinstance(svc, dict):
            col.add(gate, "MISSING", "missing-evidence", path, f"missing service evidence for {role}")
            continue
        if svc.get("role") != role:
            col.add(gate, "INCONSISTENT", "role-mismatch", f"{path}.role", f"expected role {role!r}")
        col.check_run_id(gate, path, svc)
        svc_collected_dt = col.check_fresh_ts(gate, f"{path}.collected_at", svc.get("collected_at"))
        col.check_not_after(
            gate,
            f"{path}.collected_at",
            svc_collected_dt,
            p0a_collected_dt,
            "service collection time is after gate collected_at",
        )
        col.check_chain_network(gate, path, svc)

        gen_key = "MAINNET_GENESIS_HASH" if role == "mobile" else "WRFCOIN_GENESIS_HASH"
        gen = col.check_digest(gate, f"{path}.{gen_key}", svc.get(gen_key))
        if gen is not None:
            genesis_seen[role] = gen

        if role in P0A_CONFIG_ROLES:
            b1 = col.check_digest(gate, f"{path}.block_one_hash", svc.get("block_one_hash"))
            if b1 is not None:
                block_one_seen[role] = b1
            svc_cfg_path = _norm_config_path(svc.get("config_path"))
            if svc_cfg_path is None:
                col.add(gate, "MISSING", "missing-evidence", f"{path}.config_path", "missing config_path")
            elif svc_cfg_path == TESTNET_COMPOSE or svc_cfg_path.endswith("/" + TESTNET_COMPOSE):
                col.add(
                    gate,
                    "INCONSISTENT",
                    "config-not-separate-from-testnet",
                    f"{path}.config_path",
                    f"service config_path must be separate from {TESTNET_COMPOSE}",
                )
            svc_cfg_sha = col.check_digest(gate, f"{path}.config_sha256", svc.get("config_sha256"))
            if cfg_sha is not None and svc_cfg_sha is not None and svc_cfg_sha != cfg_sha:
                col.add(
                    gate,
                    "INCONSISTENT",
                    "config-digest-mismatch",
                    f"{path}.config_sha256",
                    "service config_sha256 differs from p0_a_release_identity.config.sha256",
                )
            if not _is_nonempty_text(svc.get("config_version")):
                col.add(gate, "MISSING", "missing-evidence", f"{path}.config_version", "missing config_version")
            acts = svc.get("activations")
            if not isinstance(acts, dict) or not acts or not all(
                _is_nonempty_text(k) and type(v) is int and v >= 0 for k, v in acts.items()
            ):
                col.add(
                    gate,
                    "MISSING",
                    "missing-evidence",
                    f"{path}.activations",
                    "expected non-empty activation height map",
                )
            else:
                activations_seen[role] = acts
        else:
            col.check_digest(gate, f"{path}.release_record_sha256", svc.get("release_record_sha256"))

    extra_roles = sorted(set(services) - set(P0A_ALL_ROLES))
    if extra_roles:
        col.add(gate, "INCONSISTENT", "unexpected-role", "p0_a_release_identity.services", "unexpected service role present")

    if len(set(genesis_seen.values())) > 1:
        col.add(gate, "INCONSISTENT", "genesis-hash-mismatch", "p0_a_release_identity.services", "genesis hash differs across services/mobile")
    if len(set(block_one_seen.values())) > 1:
        col.add(gate, "INCONSISTENT", "block-one-hash-mismatch", "p0_a_release_identity.services", "block_one_hash differs across services")
    if len({json.dumps(v, sort_keys=True) for v in activations_seen.values()}) > 1:
        col.add(gate, "INCONSISTENT", "activations-mismatch", "p0_a_release_identity.services", "activation heights differ across services")

    canonical_genesis = next(iter(genesis_seen.values()), None)
    canonical_b1 = next(iter(block_one_seen.values()), None)

    restarts = p0a.get("clean_restarts")
    if not isinstance(restarts, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_a_release_identity.clean_restarts", "missing clean_restarts map")
        restarts = {}
    for role in P0A_RESTART_ROLES:
        path = f"p0_a_release_identity.clean_restarts.{role}"
        rec = restarts.get(role)
        if not isinstance(rec, dict):
            col.add(gate, "MISSING", "missing-evidence", path, f"missing clean restart evidence for {role}")
            continue
        if rec.get("role") != role:
            col.add(gate, "INCONSISTENT", "role-mismatch", f"{path}.role", f"expected role {role!r}")
        col.check_run_id(gate, path, rec)
        rec_collected_dt = col.check_fresh_ts(gate, f"{path}.collected_at", rec.get("collected_at"))
        col.check_not_after(
            gate,
            f"{path}.collected_at",
            rec_collected_dt,
            p0a_collected_dt,
            "restart collection time is after gate collected_at",
        )
        col.check_chain_network(gate, path, rec)
        before_dt = col.check_event_ts(gate, f"{path}.before_timestamp", rec.get("before_timestamp"))
        after_dt = col.check_event_ts(gate, f"{path}.after_timestamp", rec.get("after_timestamp"))
        if before_dt is not None and after_dt is not None and after_dt < before_dt:
            col.add(gate, "REVERSED", "timestamp-reversal", path, "after_timestamp precedes before_timestamp")
        col.check_not_after(
            gate,
            f"{path}.before_timestamp",
            before_dt,
            rec_collected_dt,
            "before_timestamp is after restart collected_at",
        )
        col.check_not_after(
            gate,
            f"{path}.after_timestamp",
            after_dt,
            rec_collected_dt,
            "after_timestamp is after restart collected_at",
        )
        r_gen = col.check_digest(gate, f"{path}.genesis_hash", rec.get("genesis_hash"))
        if canonical_genesis is not None and r_gen is not None and r_gen != canonical_genesis:
            col.add(gate, "INCONSISTENT", "genesis-hash-mismatch", f"{path}.genesis_hash", "restart genesis_hash differs from services")
        r_b1 = col.check_digest(gate, f"{path}.block_one_hash", rec.get("block_one_hash"))
        if canonical_b1 is not None and r_b1 is not None and r_b1 != canonical_b1:
            col.add(gate, "INCONSISTENT", "block-one-hash-mismatch", f"{path}.block_one_hash", "restart block_one_hash differs from services")
        r_cfg = col.check_digest(gate, f"{path}.config_sha256", rec.get("config_sha256"))
        if cfg_sha is not None and r_cfg is not None and r_cfg != cfg_sha:
            col.add(gate, "INCONSISTENT", "config-digest-mismatch", f"{path}.config_sha256", "restart config_sha256 differs from config")

    return canonical_genesis


def _check_p0_b(p0b, p0a_genesis, col, bundle_collected_dt):
    gate = "P0_B"
    if not isinstance(p0b, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_b_pressure_worker", "P0 B section missing")
        return
    col.check_run_id(gate, "p0_b_pressure_worker", p0b)
    p0b_collected_dt = col.check_fresh_ts(gate, "p0_b_pressure_worker.collected_at", p0b.get("collected_at"))
    col.check_not_after(
        gate,
        "p0_b_pressure_worker.collected_at",
        p0b_collected_dt,
        bundle_collected_dt,
        "gate collection time is after bundle collected_at",
    )

    worker = p0b.get("worker_service")
    worker_pubkey = None
    worker_genesis = None
    if not isinstance(worker, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_b_pressure_worker.worker_service", "missing worker_service evidence")
    else:
        path = "p0_b_pressure_worker.worker_service"
        col.check_run_id(gate, path, worker)
        ws_collected_dt = col.check_fresh_ts(gate, f"{path}.collected_at", worker.get("collected_at"))
        col.check_not_after(
            gate,
            f"{path}.collected_at",
            ws_collected_dt,
            p0b_collected_dt,
            "worker_service collection time is after gate collected_at",
        )
        col.check_chain_network(gate, path, worker)
        if worker.get("supervised") is not True:
            col.add(gate, "INVALID", "worker-not-supervised", f"{path}.supervised", "pressure worker must be supervised")
        sock = worker.get("socket_path")
        if not _is_nonempty_text(sock) or not sock.startswith("/"):
            col.add(gate, "INVALID", "socket-path-invalid", f"{path}.socket_path", "socket_path must be an absolute path")
        if not _socket_mode_ok(worker.get("socket_mode")):
            col.add(gate, "INVALID", "socket-mode-too-open", f"{path}.socket_mode", "socket_mode must be octal and exclude world access")
        if not _is_nonempty_text(worker.get("instance_id")):
            col.add(gate, "MISSING", "missing-evidence", f"{path}.instance_id", "missing worker instance_id")
        worker_genesis = col.check_digest(gate, f"{path}.genesis_hash", worker.get("genesis_hash"))
        worker_pubkey = col.check_digest(gate, f"{path}.WRFCOIN_PRESSURE_WORKER_PUBKEY", worker.get("WRFCOIN_PRESSURE_WORKER_PUBKEY"))
        if p0a_genesis is not None and worker_genesis is not None and worker_genesis != p0a_genesis:
            col.add(gate, "INCONSISTENT", "genesis-hash-mismatch", f"{path}.genesis_hash", "worker genesis_hash differs from P0 A")

    identities = p0b.get("identities")
    seen_pubkeys = {}
    if not isinstance(identities, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_b_pressure_worker.identities", "missing identities map")
        identities = {}
    for role in P0B_IDENTITY_ROLES:
        path = f"p0_b_pressure_worker.identities.{role}"
        ident = identities.get(role)
        if not isinstance(ident, dict):
            col.add(gate, "MISSING", "missing-evidence", path, f"missing public identity evidence for {role}")
            continue
        if ident.get("role") != role:
            col.add(gate, "INCONSISTENT", "role-mismatch", f"{path}.role", f"expected role {role!r}")
        col.check_run_id(gate, path, ident)
        id_collected_dt = col.check_fresh_ts(gate, f"{path}.collected_at", ident.get("collected_at"))
        col.check_not_after(
            gate,
            f"{path}.collected_at",
            id_collected_dt,
            p0b_collected_dt,
            "identity collection time is after gate collected_at",
        )
        col.check_chain_network(gate, path, ident)
        gen = col.check_digest(gate, f"{path}.genesis_hash", ident.get("genesis_hash"))
        if p0a_genesis is not None and gen is not None and gen != p0a_genesis:
            col.add(gate, "INCONSISTENT", "genesis-hash-mismatch", f"{path}.genesis_hash", f"{role} genesis_hash differs from P0 A")
        pk = col.check_digest(gate, f"{path}.WRFCOIN_PRESSURE_WORKER_PUBKEY", ident.get("WRFCOIN_PRESSURE_WORKER_PUBKEY"))
        if pk is not None:
            seen_pubkeys[role] = pk
    if worker_pubkey is not None:
        seen_pubkeys["_worker_service"] = worker_pubkey
    if len(set(seen_pubkeys.values())) > 1:
        col.add(gate, "INCONSISTENT", "worker-pubkey-mismatch", "p0_b_pressure_worker.identities", "WRFCOIN_PRESSURE_WORKER_PUBKEY differs across roles")
    canonical_pubkey = worker_pubkey or next(iter(seen_pubkeys.values()), None)
    canonical_genesis = p0a_genesis or worker_genesis

    cont = p0b.get("continuity")
    if not isinstance(cont, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_b_pressure_worker.continuity", "missing continuity section")
        return

    seen_event_ids = set()
    stage_data = {}
    prev_ts = None
    for stage in CONTINUITY_STAGES:
        path = f"p0_b_pressure_worker.continuity.{stage}"
        entry = cont.get(stage)
        if not isinstance(entry, dict):
            col.add(gate, "MISSING", "missing-evidence", path, f"missing continuity stage {stage}")
            continue
        col.check_run_id(gate, path, entry)
        col.check_chain_network(gate, path, entry)
        eid = entry.get("event_id")
        if not _is_nonempty_text(eid):
            col.add(gate, "MISSING", "missing-evidence", f"{path}.event_id", "missing event_id")
        elif eid in seen_event_ids:
            col.add(gate, "DUPLICATE", "duplicate-event", f"{path}.event_id", "duplicate event_id")
        else:
            seen_event_ids.add(eid)
        ts = col.check_event_ts(gate, f"{path}.timestamp", entry.get("timestamp"))
        col.check_not_after(
            gate,
            f"{path}.timestamp",
            ts,
            p0b_collected_dt,
            "continuity stage timestamp is after gate collected_at",
        )
        if ts is not None and prev_ts is not None and ts < prev_ts:
            col.add(gate, "REVERSED", "timestamp-reversal", f"{path}.timestamp", f"{stage} timestamp precedes previous stage")
        if ts is not None:
            prev_ts = ts
        gen = col.check_digest(gate, f"{path}.genesis_hash", entry.get("genesis_hash"))
        if canonical_genesis is not None and gen is not None and gen != canonical_genesis:
            col.add(gate, "INCONSISTENT", "genesis-hash-mismatch", f"{path}.genesis_hash", f"{stage} genesis_hash differs")
        stage_data[stage] = entry

    def bind(field, stages):
        vals = {}
        for st_name in stages:
            if st_name in stage_data:
                d = col.check_digest(gate, f"p0_b_pressure_worker.continuity.{st_name}.{field}", stage_data[st_name].get(field))
                if d is not None:
                    vals[st_name] = d
        if len(set(vals.values())) > 1:
            col.add(gate, "INCONSISTENT", "continuity-mismatch", f"p0_b_pressure_worker.continuity.{field}", f"{field} differs across {sorted(vals)}")
        return next(iter(vals.values()), None)

    initial_commit = bind("commit_id", CONTINUITY_STAGES)
    initial_work = bind("work_hash", ("worker_receipt", "inclusion", "reveal", "mobile_verification"))
    initial_receipt = bind("receipt_digest", ("worker_receipt", "inclusion", "reveal", "mobile_verification"))
    bind("reveal_digest", ("reveal", "mobile_verification"))

    if "submission" in stage_data:
        col.check_digest(gate, "p0_b_pressure_worker.continuity.submission.submission_digest", stage_data["submission"].get("submission_digest"))
    if "inclusion" in stage_data:
        inc = stage_data["inclusion"]
        if type(inc.get("block_height")) is not int or inc.get("block_height") < 1:
            col.add(gate, "INVALID", "invalid-block-height", "p0_b_pressure_worker.continuity.inclusion.block_height", "expected positive integer block_height")
        col.check_digest(gate, "p0_b_pressure_worker.continuity.inclusion.block_hash", inc.get("block_hash"))
    if "worker_receipt" in stage_data:
        wr = stage_data["worker_receipt"]
        pk = col.check_digest(gate, "p0_b_pressure_worker.continuity.worker_receipt.worker_pubkey", wr.get("worker_pubkey"))
        if canonical_pubkey is not None and pk is not None and pk != canonical_pubkey:
            col.add(gate, "INCONSISTENT", "worker-pubkey-mismatch", "p0_b_pressure_worker.continuity.worker_receipt.worker_pubkey", "receipt worker_pubkey differs from configured identity")
        if type(wr.get("work_factor")) is not int or wr.get("work_factor") < 1:
            col.add(gate, "INVALID", "invalid-work-factor", "p0_b_pressure_worker.continuity.worker_receipt.work_factor", "expected positive integer work_factor")
    if "mobile_verification" in stage_data:
        mv = stage_data["mobile_verification"]
        pk = col.check_digest(gate, "p0_b_pressure_worker.continuity.mobile_verification.worker_pubkey", mv.get("worker_pubkey"))
        if canonical_pubkey is not None and pk is not None and pk != canonical_pubkey:
            col.add(gate, "INCONSISTENT", "worker-pubkey-mismatch", "p0_b_pressure_worker.continuity.mobile_verification.worker_pubkey", "mobile verification worker_pubkey differs from configured identity")
        if mv.get("verified") is not True:
            col.add(gate, "INCONSISTENT", "mobile-verification-failed", "p0_b_pressure_worker.continuity.mobile_verification.verified", "mobile verification did not report verified=true")

    restart = cont.get("worker_restart")
    after_inst = None
    restart_after_dt = None
    if not isinstance(restart, dict):
        col.add(gate, "MISSING", "missing-evidence", "p0_b_pressure_worker.continuity.worker_restart", "missing worker_restart evidence")
    else:
        rpath = "p0_b_pressure_worker.continuity.worker_restart"
        col.check_run_id(gate, rpath, restart)
        b_dt = col.check_event_ts(gate, f"{rpath}.before_timestamp", restart.get("before_timestamp"))
        a_dt = col.check_event_ts(gate, f"{rpath}.after_timestamp", restart.get("after_timestamp"))
        if b_dt is not None and a_dt is not None and a_dt < b_dt:
            col.add(gate, "REVERSED", "timestamp-reversal", rpath, "worker_restart after_timestamp precedes before_timestamp")
        if prev_ts is not None and b_dt is not None and b_dt < prev_ts:
            col.add(gate, "REVERSED", "timestamp-reversal", f"{rpath}.before_timestamp", "worker_restart precedes mobile_verification")
        col.check_not_after(
            gate,
            f"{rpath}.before_timestamp",
            b_dt,
            p0b_collected_dt,
            "worker_restart before_timestamp is after gate collected_at",
        )
        col.check_not_after(
            gate,
            f"{rpath}.after_timestamp",
            a_dt,
            p0b_collected_dt,
            "worker_restart after_timestamp is after gate collected_at",
        )
        restart_after_dt = a_dt
        b_inst = restart.get("before_instance_id")
        a_inst = restart.get("after_instance_id")
        if not _is_nonempty_text(b_inst) or not _is_nonempty_text(a_inst):
            col.add(gate, "MISSING", "missing-evidence", rpath, "missing before_instance_id or after_instance_id")
        elif b_inst == a_inst:
            col.add(gate, "INVALID", "restart-instance-unchanged", rpath, "after_instance_id must differ from before_instance_id")
        else:
            after_inst = a_inst
            if isinstance(worker, dict) and _is_nonempty_text(worker.get("instance_id")) and b_inst != worker.get("instance_id"):
                col.add(gate, "INCONSISTENT", "retry-instance-mismatch", f"{rpath}.before_instance_id", "before_instance_id does not match worker_service.instance_id")
        rpk = col.check_digest(gate, f"{rpath}.worker_pubkey", restart.get("worker_pubkey"))
        if canonical_pubkey is not None and rpk is not None and rpk != canonical_pubkey:
            col.add(gate, "INCONSISTENT", "worker-pubkey-mismatch", f"{rpath}.worker_pubkey", "restart worker_pubkey differs from configured identity")

    retries = cont.get("retries")
    if not isinstance(retries, list) or not retries:
        col.add(gate, "MISSING", "missing-evidence", "p0_b_pressure_worker.continuity.retries", "at least one post-restart retry is required")
        return

    seen_attempts = set(seen_event_ids)
    seen_idem = set()
    seen_commits = {initial_commit} if initial_commit else set()
    seen_works = {initial_work} if initial_work else set()
    seen_receipts = {initial_receipt} if initial_receipt else set()
    last_retry_ts = restart_after_dt
    for idx, entry in enumerate(retries):
        rpath = f"p0_b_pressure_worker.continuity.retries[{idx}]"
        if not isinstance(entry, dict):
            col.add(gate, "MISSING", "missing-evidence", rpath, "retry entry must be an object")
            continue
        col.check_run_id(gate, rpath, entry)
        col.check_chain_network(gate, rpath, entry)
        aid = entry.get("attempt_id")
        if not _is_nonempty_text(aid):
            col.add(gate, "MISSING", "missing-evidence", f"{rpath}.attempt_id", "missing attempt_id")
        elif aid in seen_attempts:
            col.add(gate, "DUPLICATE", "duplicate-retry", f"{rpath}.attempt_id", "duplicate attempt_id")
        else:
            seen_attempts.add(aid)

        idem = entry.get("idempotency_key")
        if not _is_nonempty_text(idem):
            col.add(gate, "MISSING", "missing-evidence", f"{rpath}.idempotency_key", "missing idempotency_key")
        elif idem in seen_idem:
            col.add(gate, "DUPLICATE", "duplicate-retry", f"{rpath}.idempotency_key", "duplicate idempotency_key")
        else:
            seen_idem.add(idem)

        ts = col.check_event_ts(gate, f"{rpath}.timestamp", entry.get("timestamp"))
        col.check_not_after(
            gate,
            f"{rpath}.timestamp",
            ts,
            p0b_collected_dt,
            "retry timestamp is after gate collected_at",
        )
        if ts is not None and last_retry_ts is not None and ts < last_retry_ts:
            col.add(gate, "REVERSED", "timestamp-reversal", f"{rpath}.timestamp", "retry timestamp precedes restart or previous retry")
        if ts is not None:
            last_retry_ts = ts

        gen = col.check_digest(gate, f"{rpath}.genesis_hash", entry.get("genesis_hash"))
        if canonical_genesis is not None and gen is not None and gen != canonical_genesis:
            col.add(gate, "INCONSISTENT", "genesis-hash-mismatch", f"{rpath}.genesis_hash", "retry genesis_hash differs")
        pk = col.check_digest(gate, f"{rpath}.worker_pubkey", entry.get("worker_pubkey"))
        if canonical_pubkey is not None and pk is not None and pk != canonical_pubkey:
            col.add(gate, "INCONSISTENT", "worker-pubkey-mismatch", f"{rpath}.worker_pubkey", "retry worker_pubkey differs")
        inst = entry.get("worker_instance_id")
        if not _is_nonempty_text(inst):
            col.add(gate, "MISSING", "missing-evidence", f"{rpath}.worker_instance_id", "missing worker_instance_id")
        elif after_inst is not None and inst != after_inst:
            col.add(gate, "INCONSISTENT", "retry-instance-mismatch", f"{rpath}.worker_instance_id", "retry was not served by restarted worker instance")

        for field, seen_set in (
            ("commit_id", seen_commits),
            ("work_hash", seen_works),
            ("receipt_digest", seen_receipts),
        ):
            val = col.check_digest(gate, f"{rpath}.{field}", entry.get(field))
            if val is not None:
                if val in seen_set:
                    col.add(gate, "DUPLICATE", "duplicate-retry", f"{rpath}.{field}", f"retry reuses previous {field}")
                else:
                    seen_set.add(val)

        if entry.get("verified") is not True:
            col.add(gate, "INCONSISTENT", "retry-verification-failed", f"{rpath}.verified", "retry must report verified=true")


def evaluate(bundle, *, as_of, max_age_seconds, fixture_mode=False):
    as_of_dt = _parse_iso_utc(as_of)
    if as_of_dt is None:
        raise Refused("invalid-as-of")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise Refused("invalid-max-age")
    if not isinstance(bundle, dict):
        raise Refused("bad-shape")

    evidence_kind = bundle.get("evidence_kind")
    safe_kind = evidence_kind if evidence_kind in ("live_candidate", "synthetic") else None
    run_id = bundle.get("run_id") if _is_nonempty_text(bundle.get("run_id")) else None
    col = _Collector(as_of_dt, max_age_seconds, run_id)

    if bundle.get("schema") != SCHEMA:
        col.add("GLOBAL", "INVALID", "schema-mismatch", "schema", f"expected schema {SCHEMA!r}")
    if run_id is None:
        col.add("GLOBAL", "MISSING", "missing-evidence", "run_id", "missing or placeholder bundle run_id")
    bundle_collected_dt = col.check_fresh_ts("GLOBAL", "collected_at", bundle.get("collected_at"))

    if safe_kind is None:
        col.add("GLOBAL", "MISSING", "missing-evidence", "evidence_kind", "expected 'live_candidate' or 'synthetic'")
    elif safe_kind == "synthetic" and not fixture_mode:
        col.add(
            "GLOBAL",
            "SYNTHETIC",
            "synthetic-evidence-as-proof",
            "evidence_kind",
            "synthetic evidence cannot pass preflight (use --fixture-mode only for offline fixture checks)",
        )

    _scan_hygiene_and_markers(bundle, "", col, safe_kind, fixture_mode)
    p0a_genesis = _check_p0_a(bundle.get("p0_a_release_identity"), col, bundle_collected_dt)
    _check_p0_b(bundle.get("p0_b_pressure_worker"), p0a_genesis, col, bundle_collected_dt)

    if col.findings:
        verdict = "REFUSED"
    elif fixture_mode and safe_kind == "synthetic":
        verdict = "FIXTURE_COMPLETE"
    else:
        verdict = "READY_FOR_HUMAN_REVIEW"

    return {
        "schema": SCHEMA,
        "verdict": verdict,
        "evidence_kind": safe_kind,
        "run_id": run_id,
        "as_of": as_of,
        "max_age_seconds": max_age_seconds,
        "findings": col.findings,
        "boundaries": (
            "Offline JSON preflight only. Not acceptance, not launch approval, not signature "
            "verification, not HSM custody verification, not live RPC/socket inspection, and "
            "not physical disaster-recovery rehearsal. Mainnet v1 remains on HOLD until human "
            "and CI gates complete."
        ),
    }


def format_report(report):
    lines = [f"VERDICT: {report['verdict']}"]
    raw_rid = report.get("run_id")
    safe_rid = raw_rid if isinstance(raw_rid, str) and re.fullmatch(r"[A-Za-z0-9._:-]+", raw_rid) else "<missing>"
    raw_kind = report.get("evidence_kind")
    safe_kind = raw_kind if raw_kind in ("live_candidate", "synthetic") else "<missing>"
    lines.append(
        f"SUMMARY: findings={len(report['findings'])} "
        f"run_id={safe_rid} "
        f"evidence_kind={safe_kind}"
    )
    if report["verdict"] == "READY_FOR_HUMAN_REVIEW":
        lines.append("NOTE: Structurally complete for human review; this is not acceptance or launch approval.")
    elif report["verdict"] == "FIXTURE_COMPLETE":
        lines.append("NOTE: Synthetic fixture only; not proof, not ready for human review, not acceptance.")

    for gate, title in (
        ("GLOBAL", "Bundle / Hygiene / Provenance Markers"),
        ("P0_A", "P0 A — Release Identity Gate"),
        ("P0_B", "P0 B — Pressure-Worker Receipt Gate"),
    ):
        gate_items = [item for item in report["findings"] if item["gate"] == gate]
        if gate_items:
            lines.append(f"\n{title} ({len(gate_items)} finding(s)):")
            for item in gate_items:
                lines.append(f"  [{item['category']}] {item['code']} {item['path']}: {item['message']}")
        else:
            lines.append(f"\n{title}: no findings")

    lines.append(f"\nBOUNDARIES: {report['boundaries']}")
    return "\n".join(lines)


def _parse_args(argv):
    if not argv or argv[0].startswith("-"):
        raise Refused("usage")
    bundle_path = pathlib.Path(argv[0])
    as_of = None
    max_age = None
    fmt = "text"
    fixture_mode = False
    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--as-of":
            if as_of is not None or idx + 1 >= len(argv):
                raise Refused("usage")
            as_of = argv[idx + 1]
            idx += 2
        elif tok == "--max-age-seconds":
            if max_age is not None or idx + 1 >= len(argv):
                raise Refused("usage")
            if not re.fullmatch(r"[1-9][0-9]*", argv[idx + 1]):
                raise Refused("invalid-max-age")
            max_age = int(argv[idx + 1])
            idx += 2
        elif tok == "--format":
            if idx + 1 >= len(argv) or argv[idx + 1] not in ("text", "json"):
                raise Refused("usage")
            fmt = argv[idx + 1]
            idx += 2
        elif tok == "--fixture-mode":
            if fixture_mode:
                raise Refused("usage")
            fixture_mode = True
            idx += 1
        else:
            raise Refused("usage")
    if max_age is None:
        raise Refused("usage")
    if as_of is None:
        as_of = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return bundle_path, as_of, max_age, fmt, fixture_mode


def main(argv):
    try:
        bundle_path, as_of, max_age, fmt, fixture_mode = _parse_args(argv)
        bundle = _read_json_file(bundle_path)
        report = evaluate(bundle, as_of=as_of, max_age_seconds=max_age, fixture_mode=fixture_mode)
    except (Refused, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    if fmt == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0 if report["verdict"] in ("READY_FOR_HUMAN_REVIEW", "FIXTURE_COMPLETE") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
