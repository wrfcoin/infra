#!/usr/bin/env python3
"""Prometheus gauges for two chain-ops facts that broke silently in Oct 2026.

1. Node-pay receipts. Every 512-block epoch, each house bond needs a bonded
   service receipt included before the epoch closes, or that epoch pays it
   nothing. Epochs 4-18 on chain 888 went unpaid and nobody noticed. The ws
   cron (receipts.sh cycle) submits them and alerts on its own failures; this
   exporter is the independent check, read from CT101's own node:
     - current epoch: has a NodeServiceBatch tx from each house bond's owner
       account been included in a block of this epoch? (block scan)
     - last closed epoch: which house bonds are in the settlement's eligible
       set (`provisional` while PROVISIONAL, `payouts` once PAID)? This is the
       consensus answer, so it also catches a batch that landed but did not
       count.
2. Chain-rewards index freshness. The backend's earnings/forecast index sat in
   `db_error` for days. Its public reads (/api/earnings/leaderboard and
   /api/forecasters) answer 200 + asOf.height only while the index is `ok` and
   was checked in the last 10 minutes, so probing them measures exactly what
   users see, with no backend change.

4. Chain liveness (opt-in: EXPORTER_CHECKS must include liveness), read from blocks (2026-12, after a collector lost its DNS
   and stopped submitting for six days while Docker called it healthy):
     - tip age: the newest block's own timestamp, so "no block for 10 min"
       does not depend on the node's /metrics;
     - producer turns: blocks since each seated producer's last block
       (PRODUCER_ROSTER), so a producer whose signer is gone is seen on chain;
     - station readings: chain time since each watched account's last
       reading transaction (STATION_WATCH), and since any reading at all.
   Ages are measured in chain time (tip timestamp minus the block holding the
   reading), so a chain stall does not also page as "every station silent";
   the stall pages once, as tip age. Liveness gauges are only served once the
   look-back window is complete, so a fresh start cannot page on half a scan.

Read-only: GETs only, with the node reader token (the same file Prometheus uses
as its bearer token). The token is never logged. Standard library only, so the
stock python image runs it with the script bind-mounted (no image build on a
host that runs a live node).

Environment:
  NODE_URL                 default http://wrfcoin-node:8556
  BACKEND_URL              default http://wrfcoin-backend:4001
  NODE_READER_TOKEN_FILE   default /run/secrets/node_reader_token
  NODE_PAY_HOUSE_BONDS     alias=<64-hex deployment id>,... (required for node-pay gauges)
  NODE_PAY_EPOCH_BLOCKS    default 512
  WATCHED_STATIONS         alias=station_id,... (optional; enables per-station on-chain reading age)
  STATION_LOOKBACK_BLOCKS  default 128 (~2.7 h at 77 s/block; initial lookback window per station)
  MAX_STATION_OBS_PAGES_PER_POLL default 4 (max observation pages per station per poll)
  POLL_INTERVAL_SECS       default 60
  MAX_BLOCK_READS_PER_POLL default 40 (node limiter is 100/min per IP)
  EXPORTER_PORT            default 9202
  LIVENESS_LOOKBACK_BLOCKS default 96 (about 2 h at 77 s/block; must cover 1 h)
  LIVENESS_MAX_READS_PER_POLL default 20 (added to the node-pay budget above)
  PRODUCER_ROSTER          alias=<64-hex producer pubkey>,... (optional; set it
                           only while turn-taking is on, or every non-producing
                           seat reads as missing its turns)
  STATION_WATCH            alias=<0x 40-hex account>,... (optional; the account
                           that signs the station's reading transactions;
                           WATCHED_STATIONS above watches by station id)
  READING_TX_TYPES         default ContributionReveal (comma list)
  COLLECTOR_STATIONS       private A=<id>,B=<id> mapping for collector_paths on 111
  WRFCOIN_GENESIS_HASH     pinned actual block one, required for collector_paths
  EXPORTER_CHECKS          default node_pay,index,stations (liveness is opt-in): which checks run
                           (a second chain's node with no backend or bonds yet
                           runs liveness only; a check left out is not served,
                           so it cannot trip ChainOpsExporterStale)
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NODE_URL = os.environ.get("NODE_URL", "http://wrfcoin-node:8556").rstrip("/")
BACKEND_URL = os.environ.get("BACKEND_URL", "http://wrfcoin-backend:4001").rstrip("/")
TOKEN_FILE = os.environ.get("NODE_READER_TOKEN_FILE", "/run/secrets/node_reader_token")
EPOCH_BLOCKS = int(os.environ.get("NODE_PAY_EPOCH_BLOCKS", "512"))
STATION_LOOKBACK_BLOCKS = int(os.environ.get("STATION_LOOKBACK_BLOCKS", "128"))
MAX_STATION_OBS_PAGES_PER_POLL = int(os.environ.get("MAX_STATION_OBS_PAGES_PER_POLL", "4"))
POLL_SECS = int(os.environ.get("POLL_INTERVAL_SECS", "60"))
MAX_BLOCK_READS = int(os.environ.get("MAX_BLOCK_READS_PER_POLL", "40"))
PORT = int(os.environ.get("EXPORTER_PORT", "9202"))
LOOKBACK = int(os.environ.get("LIVENESS_LOOKBACK_BLOCKS", "96"))
MAX_LIVE_READS = int(os.environ.get("LIVENESS_MAX_READS_PER_POLL", "20"))
READING_TX_TYPES = frozenset(t.strip() for t in os.environ.get("READING_TX_TYPES", "ContributionReveal").split(",")
                             if t.strip())
ALL_CHECKS = ("node_pay", "index", "stations", "liveness", "collector_paths")
DEFAULT_CHECKS = "node_pay,index,stations"   # liveness is opt-in: a deployment that does not ask for it never pages on it
CHECKS = tuple(c for c in ALL_CHECKS
               if c in {x.strip() for x in os.environ.get("EXPORTER_CHECKS", DEFAULT_CHECKS).split(",")})
_HEX64_LIVE = re.compile(r"^[0-9a-f]{64}$")
_ADDR = re.compile(r"^0x[0-9a-f]{40}$")

INDEX_SURFACES = (
    ("earnings", "/api/earnings/leaderboard?role=producer&period=all&limit=1"),
    ("forecasters", "/api/forecasters?period=all&limit=1"),
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_STATION_ALIAS = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_STATION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class CollectError(Exception):
    pass


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}", file=sys.stderr, flush=True)


def parse_house_bonds(spec: str) -> list[tuple[str, str]]:
    bonds = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        alias, sep, bond_id = part.partition("=")
        bond_id = bond_id.strip().lower()
        if not sep or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", alias.strip()) or not _HEX64.match(bond_id):
            raise ValueError(f"invalid NODE_PAY_HOUSE_BONDS entry: {part[:40]!r}")
        bonds.append((alias.strip(), bond_id))
    return bonds


def parse_watched_stations(spec: str) -> list[tuple[str, str]]:
    """Parse WATCHED_STATIONS (`alias=station_id,...` or `station_id,...`)."""
    stations: list[tuple[str, str]] = []
    seen_aliases: set[str] = set()
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            alias, _, station_id = part.partition("=")
            alias, station_id = alias.strip(), station_id.strip()
        else:
            station_id = part
            alias = re.sub(r"[^A-Za-z0-9_-]+", "_", station_id)[:32]
        if not _STATION_ALIAS.fullmatch(alias) or not _STATION_ID.fullmatch(station_id):
            raise ValueError(f"invalid WATCHED_STATIONS entry: {part[:40]!r}")
        if alias in seen_aliases:
            raise ValueError(f"duplicate WATCHED_STATIONS alias: {alias!r}")
        seen_aliases.add(alias)
        stations.append((alias, station_id))
    return stations


def parse_alias_list(spec: str, what: str, pattern: re.Pattern, normalise) -> list[tuple[str, str]]:
    """'alias=value,...' -> [(alias, normalised value)]; refuses anything malformed or duplicated."""
    out: list[tuple[str, str]] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        alias, sep, value = part.partition("=")
        alias, value = alias.strip(), normalise(value.strip())
        if not sep or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", alias) or not pattern.match(value):
            raise ValueError(f"invalid {what} entry: {part[:40]!r}")
        if any(a == alias or v == value for a, v in out):
            raise ValueError(f"duplicate {what} entry: {alias!r}")
        out.append((alias, value))
    return out


def parse_roster(spec: str) -> list[tuple[str, str]]:
    return parse_alias_list(spec, "PRODUCER_ROSTER", _HEX64_LIVE, lambda v: v.lower())


def parse_collector_paths(spec: str, genesis: str) -> tuple[str, str, str]:
    """The two path labels are fixed and do not disclose the station or its owner."""
    block_one = genesis.removeprefix("0x").lower()
    if not _HEX64_LIVE.fullmatch(block_one) or not block_one.strip("0"):
        raise ValueError("collector_paths requires the actual block-one pin")
    paths = {}
    for item in spec.split(","):
        label, sep, name = item.strip().partition("=")
        if (not sep or label not in ("A", "B") or label in paths or not _STATION_ID.fullmatch(name)
                or name in (".", "..") or name.casefold() in {v.casefold() for v in paths.values()}):
            raise ValueError("collector_paths requires two distinct private bindings")
        paths[label] = name
    if set(paths) != {"A", "B"}:
        raise ValueError("collector_paths requires both A and B")
    return paths["A"], paths["B"], block_one


def parse_station_accounts(spec: str) -> list[tuple[str, str]]:
    return parse_alias_list(spec, "STATION_WATCH", _ADDR, lambda v: account_hex(v))


def bytes32_hex(value: object) -> str | None:
    """A 32-byte value as the API writes it (byte list or 64-hex string) -> lowercase hex; else None."""
    if isinstance(value, list) and len(value) == 32 and all(isinstance(b, int) and 0 <= b < 256 for b in value):
        return bytes(value).hex()
    if isinstance(value, str) and _HEX64_LIVE.match(value.lower()):
        return value.lower()
    return None


def block_time(value: object) -> float | None:
    """Block timestamp: RFC 3339 string (chrono's serde form) or epoch seconds/milliseconds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def http_get(url: str, token: str | None = None, timeout: float = 10.0) -> tuple[int, object]:
    """GET url -> (status, parsed JSON or None). Status 0 = transport failure."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception:  # noqa: BLE001 - any transport failure is "no answer"
        return 0, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def read_token() -> str:
    try:
        with open(TOKEN_FILE, encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        raise CollectError("reader token file unreadable")
    if not token:
        raise CollectError("reader token file empty")
    return token


def account_hex(value: object) -> str:
    """Normalise a 20-byte account (byte list or hex string) to 0x-lowercase hex."""
    if isinstance(value, list) and all(isinstance(b, int) and 0 <= b < 256 for b in value):
        return "0x" + bytes(value).hex()
    if isinstance(value, str):
        v = value.lower()
        return v if v.startswith("0x") else "0x" + v
    return ""


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def metric(name: str, value: float, labels: dict[str, str] | None = None) -> str:
    if labels:
        inner = ",".join(f'{k}="{_esc(str(v))}"' for k, v in labels.items())
        return f"{name}{{{inner}}} {value}"
    return f"{name} {value}"


class Exporter:
    def __init__(
        self,
        bonds: list[tuple[str, str]],
        get=None,
        clock=time.time,
        stations: list[tuple[str, str]] | None = None,
        roster: list[tuple[str, str]] | None = None,
        watch_accounts: list[tuple[str, str]] | None = None,
        collector_paths: tuple[str, str, str] | None = None,
    ):
        self.bonds = bonds
        self.stations = list(stations or [])
        self.roster = list(roster or [])
        self.watch_accounts = list(watch_accounts or [])
        self.collector_paths = collector_paths
        # liveness: height -> (hash, timestamp, producer hex or None, reading senders), window heights only
        self.live_blocks: dict[int, tuple[str, float, str | None, frozenset[str]]] = {}
        self.get = get or http_get
        self.clock = clock
        self.scan_epoch: int | None = None
        self.scanned_to: int | None = None
        self.batch_senders: set[str] = set()
        self.station_state: dict[str, dict[str, float | int | None]] = {}
        started = clock()
        # Start the staleness clock at process start, so an exporter that never
        # succeeds still trips ChainOpsExporterStale instead of staying silent.
        self.last_success = {check: started for check in CHECKS}
        self.errors = {check: 0 for check in CHECKS}
        self.sections: dict[str, list[str]] = {check: [] for check in CHECKS}
        self.lock = threading.Lock()

    # -- node pay --------------------------------------------------------------------------------
    def collect_node_pay(self, token: str) -> list[str]:
        if not self.bonds:
            raise CollectError("NODE_PAY_HOUSE_BONDS is empty")
        status, body = self.get(f"{NODE_URL}/blockchain", token)
        try:
            tip = int(body["data"]["height"])  # type: ignore[index]
        except (TypeError, KeyError, ValueError):
            raise CollectError(f"node /blockchain answered {status}")
        views = {}
        for alias, bond_id in self.bonds:
            status, view = self.get(f"{NODE_URL}/node/bonds/{bond_id}", token)
            if status != 200 or not isinstance(view, dict):
                raise CollectError(f"node /node/bonds/<{alias}> answered {status}")
            views[alias] = view
        first = views[self.bonds[0][0]]
        try:
            epoch = int(first["epoch"])
            activation = int(first["activation_height"])
        except (TypeError, KeyError, ValueError):
            raise CollectError("bond view has no epoch (node-pay not active?)")
        start = activation + EPOCH_BLOCKS * epoch
        close = start + EPOCH_BLOCKS - 1  # last height of the epoch (receipts.sh: 513 + 512*E on 888)

        if self.scan_epoch != epoch or self.scanned_to is None:
            self.scan_epoch, self.scanned_to, self.batch_senders = epoch, start - 1, set()
        reads = 0
        while self.scanned_to < min(tip, close) and reads < MAX_BLOCK_READS:
            height = self.scanned_to + 1
            status, block = self.get(f"{NODE_URL}/chain/block/{height}", token)
            reads += 1
            if status != 200 or not isinstance(block, dict):
                raise CollectError(f"node /chain/block/{height} answered {status}")
            data = block.get("data", block) if isinstance(block.get("data"), dict) else block
            for tx in data.get("transactions") or []:
                if isinstance(tx, dict) and tx.get("type") == "NodeServiceBatch":
                    self.batch_senders.add(str(tx.get("sender", "")).lower())
            self.scanned_to = height

        last_closed = epoch - 1
        eligible: set[str] | None = None
        settle_status = "NONE"
        if last_closed >= 0:
            status, settle = self.get(f"{NODE_URL}/node/settlement/{last_closed}", token)
            if status != 200 or not isinstance(settle, dict):
                raise CollectError(f"node /node/settlement/{last_closed} answered {status}")
            settle_status = str(settle.get("status", "UNKNOWN"))
            if settle_status == "PROVISIONAL":
                eligible = set((settle.get("provisional_base_units") or {}).keys())
            elif settle_status == "PAID":
                eligible = set((settle.get("payouts_base_units") or {}).keys())
            elif settle_status == "UNISSUED":
                eligible = set()
            # OPEN/UNKNOWN: no consensus answer to report (UNKNOWN = pruned after payout).

        out = [
            metric("wrfcoin_node_pay_tip_height", tip),
            metric("wrfcoin_node_pay_epoch", epoch),
            metric("wrfcoin_node_pay_epoch_close_height", close),
            metric("wrfcoin_node_pay_blocks_to_epoch_close", close - tip),
            metric("wrfcoin_node_pay_scan_lag_blocks", min(tip, close) - self.scanned_to),
            metric("wrfcoin_node_pay_house_bonds_configured", len(self.bonds)),
            metric("wrfcoin_node_pay_house_bonds_registered",
                   sum(1 for v in views.values() if v.get("status") == "REGISTERED")),
            metric("wrfcoin_node_pay_last_closed_epoch", last_closed),
            metric("wrfcoin_node_pay_last_closed_epoch_status", 1, {"status": settle_status}),
        ]
        house_eligible = 0
        for alias, bond_id in self.bonds:
            view = views[alias]
            labels = {"bond": alias, "deployment_id": bond_id[:16]}
            binding = ((view.get("registration") or {}).get("binding") or {})
            owner = account_hex(binding.get("owner_account"))
            out.append(metric("wrfcoin_node_pay_bond_registered", int(view.get("status") == "REGISTERED"), labels))
            out.append(metric("wrfcoin_node_pay_bond_jailed", int(view.get("jailed") is True), labels))
            out.append(metric("wrfcoin_node_pay_receipt_batch_included",
                              int(bool(owner) and owner in self.batch_senders), labels))
            if eligible is not None:
                ok = bond_id in eligible
                house_eligible += ok
                out.append(metric("wrfcoin_node_pay_last_closed_epoch_bond_eligible", int(ok), labels))
        if eligible is not None:
            out.append(metric("wrfcoin_node_pay_last_closed_epoch_eligible_house_bonds", house_eligible))
        return out

    # -- chain-rewards index ---------------------------------------------------------------------
    def collect_index(self, token: str) -> list[str]:
        status, body = self.get(f"{NODE_URL}/blockchain", token)
        try:
            tip = int(body["data"]["height"])  # type: ignore[index]
        except (TypeError, KeyError, ValueError):
            raise CollectError(f"node /blockchain answered {status}")
        out = []
        for surface, path in INDEX_SURFACES:
            status, body = self.get(f"{BACKEND_URL}{path}", None)
            labels = {"surface": surface}
            body = body if isinstance(body, dict) else {}
            code = str(((body.get("error") or {}) if isinstance(body.get("error"), dict) else {}).get("code", ""))
            enabled = not (status == 503 and code.endswith("_DISABLED"))
            available = status == 200 and body.get("status") == "available"
            out.append(metric("wrfcoin_chain_index_http_status", status, labels))
            out.append(metric("wrfcoin_chain_index_enabled", int(enabled), labels))
            out.append(metric("wrfcoin_chain_index_available", int(available), labels))
            if available:
                as_of = body.get("asOf") or {}
                try:
                    height = int(as_of.get("height"))
                    out.append(metric("wrfcoin_chain_index_as_of_height", height, labels))
                    out.append(metric("wrfcoin_chain_index_lag_blocks", tip - height, labels))
                except (TypeError, ValueError):
                    pass
                checked = as_of.get("checkedAt")
                if isinstance(checked, str):
                    try:
                        ts = datetime.fromisoformat(checked.replace("Z", "+00:00")).timestamp()
                        out.append(metric("wrfcoin_chain_index_checked_timestamp_seconds", ts, labels))
                    except ValueError:
                        pass
        return out

    # -- per-station on-chain reading freshness --------------------------------------------------
    def collect_stations(self, token: str) -> list[str]:
        out = [metric("wrfcoin_chain_ops_exporter_watched_stations_total", len(self.stations))]
        if not self.stations:
            return out
        status, body = self.get(f"{NODE_URL}/blockchain", token)
        try:
            tip = int(body["data"]["height"])  # type: ignore[index]
        except (TypeError, KeyError, ValueError):
            raise CollectError(f"node /blockchain answered {status}")

        for alias, station_id in self.stations:
            quoted = urllib.parse.quote(station_id, safe="")
            reg_status, reg_body = self.get(
                f"{NODE_URL}/transactions/station/registrations/{quoted}", token
            )
            if reg_status == 200 and isinstance(reg_body, dict):
                reg_data = reg_body.get("data", reg_body) if isinstance(reg_body.get("data"), dict) else reg_body
                registered_active = int(bool(reg_data.get("is_active")))
            elif reg_status == 404:
                registered_active = 0
            else:
                raise CollectError(f"node registration for <{alias}> answered {reg_status}")

            st = self.station_state.setdefault(
                alias, {"cursor": None, "last_ts": 0.0, "last_height": 0}
            )
            if st["cursor"] is None or int(st["cursor"]) > tip:
                st["cursor"] = max(0, tip - STATION_LOOKBACK_BLOCKS)

            pages = 0
            while int(st["cursor"]) < tip and pages < MAX_STATION_OBS_PAGES_PER_POLL:
                after = int(st["cursor"])
                obs_status, obs_body = self.get(
                    f"{NODE_URL}/transactions/contributions/{quoted}/observations?after={after}&limit=100",
                    token,
                )
                pages += 1
                if obs_status != 200 or not isinstance(obs_body, dict):
                    raise CollectError(f"node observations for <{alias}> answered {obs_status}")
                obs_data = obs_body.get("data", obs_body) if isinstance(obs_body.get("data"), dict) else obs_body
                for item in obs_data.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    raw_ts = item.get("observed_at")
                    try:
                        ts = float(raw_ts)
                    except (TypeError, ValueError):
                        continue
                    if ts > 1e12:
                        ts /= 1000.0
                    if ts > float(st["last_ts"]):
                        st["last_ts"] = ts
                    raw_h = item.get("height")
                    try:
                        h = int(raw_h)
                        if h > int(st["last_height"]):
                            st["last_height"] = h
                    except (TypeError, ValueError):
                        pass
                next_after = obs_data.get("next_after")
                try:
                    next_cursor = int(next_after)
                except (TypeError, ValueError):
                    next_cursor = tip
                if next_cursor <= after:
                    if not obs_data.get("has_more"):
                        st["cursor"] = tip
                    break
                st["cursor"] = min(next_cursor, tip)
                if not obs_data.get("has_more"):
                    st["cursor"] = tip
                    break

            labels = {"station": alias}
            out.append(metric("wrfcoin_station_registered_active", registered_active, labels))
            out.append(metric("wrfcoin_station_last_onchain_reading_timestamp_seconds", float(st["last_ts"]), labels))
            out.append(metric("wrfcoin_station_last_onchain_reading_height", int(st["last_height"]), labels))
            out.append(metric("wrfcoin_station_onchain_scan_lag_blocks", max(0, tip - int(st["cursor"])), labels))
        return out

    def collect_collector_paths(self, token: str) -> list[str]:
        """Bounded, read-only watch of the two committed station streams.

        Do not infer collector health from the sender account. The operator
        may change that account or relay more than one station through it.
        Drop all output from a partial or inconsistent scan on either path.
        """
        def check(condition):
            if not condition:
                raise CollectError("collector path projection incomplete or inconsistent")

        def get(route):
            try:
                status, raw = self.get(NODE_URL + route, token)
            except Exception:
                # No exception text, URLs, account data or response material.
                raise CollectError("collector path read failed") from None
            check(status == 200 and type(raw) is dict and raw.get("ok") is not False
                  and raw.get("success") is not False)
            data = raw.get("data", raw)
            check(type(data) is dict)
            return data

        check(self.collector_paths is not None)
        path_a, path_b, pin = self.collector_paths
        info = get("/network/info")
        tip = info.get("chain_height")
        check(type(tip) is int and tip >= 1 and info.get("chain_id") == "111"
              and info.get("network_id") == "mainnet" and info.get("sync_status") == "synced"
              and str(info.get("genesis_hash")).removeprefix("0x").lower() == pin)
        current = get(f"/chain/block/{tip}")
        tip_hash = current.get("hash")
        now = self.clock()
        stamp = block_time(current.get("timestamp"))
        check(current.get("height") == tip and isinstance(tip_hash, str) and _HEX64_LIVE.fullmatch(tip_hash)
              and tip_hash.strip("0") and stamp is not None and 0 < stamp <= now + 120)
        start = max(0, tip - 32)
        out = []
        floor = None
        for label, station in (("A", path_a), ("B", path_b)):
            # Re-read a short tail each time to avoid persisting orphaned
            # headers or hanging on to an old sender. A cursor includes the
            # offset within its next block when a transaction limit was hit.
            newest = None
            after, offset = start, 0
            for _ in range(4):
                name = urllib.parse.quote(station, safe="")
                page = get(f"/transactions/contributions/{name}/observations?after={after}&offset={offset}&limit=100")
                items = page.get("items")
                end, pos = page.get("next_after"), page.get("next_offset")
                check(page.get("chain_height") == tip and page.get("state_tip") == tip_hash
                      and type(items) is list and len(items) <= 100 and type(end) is int and type(pos) is int
                      and (after, offset) < (end, pos) and 0 <= end <= tip and pos >= 0
                      and page.get("has_more") is (end < tip) and (end < tip or pos == 0))
                for item in items:
                    check(type(item) is dict and item.get("station_id") == station
                          and item.get("provenance_class") == "real")
                    cid, h, observed = item.get("commit_id"), item.get("height"), item.get("observed_at")
                    check(isinstance(cid, str) and _HEX64_LIVE.fullmatch(cid) and cid.strip("0")
                          and type(h) is int and after < h <= end + int(pos > 0) and h <= tip
                          and type(observed) is int and 0 < observed <= min(now, stamp) + 120)
                    newest = max(newest or 0, min(observed, stamp))
                after, offset = end, pos
                if after == tip:
                    break
            check(after == tip and offset == 0)
            if newest is None and floor is None:
                first = get(f"/chain/block/{start + 1}")
                floor = block_time(first.get("timestamp"))
                check(first.get("height") == start + 1 and floor is not None and 0 < floor <= stamp)
                # An empty, short scan cannot disprove activity in the
                # preceding ten minutes on an already-running network.
                check(start == 0 or now - floor > 600)
            age = max(0, now - (newest if newest is not None else floor))
            labels = {"collector": label}
            out.append(metric("wrfcoin_collector_reading_age_seconds", age, labels))
            out.append(metric("wrfcoin_collector_reading_seen", int(newest is not None), labels))
        out.append(metric("wrfcoin_collector_coverage_ready", 1))
        return out

    # -- loop ------------------------------------------------------------------------------------
    # -- chain liveness --------------------------------------------------------------------------
    def _read_block(self, height: int, token: str) -> tuple[str, float, str | None, frozenset[str]]:
        status, block = self.get(f"{NODE_URL}/chain/block/{height}", token)
        if status != 200 or not isinstance(block, dict):
            raise CollectError(f"node /chain/block/{height} answered {status}")
        data = block.get("data", block) if isinstance(block.get("data"), dict) else block
        ts = block_time(data.get("timestamp"))
        if ts is None:
            raise CollectError(f"block {height} has no readable timestamp")
        senders = frozenset(account_hex(tx.get("sender")) for tx in (data.get("transactions") or [])
                            if isinstance(tx, dict) and tx.get("type") in READING_TX_TYPES and tx.get("sender"))
        producer = bytes32_hex(data.get("producer_pubkey"))
        return str(data.get("hash", "")), ts, producer, senders

    def collect_liveness(self, token: str) -> list[str]:
        status, body = self.get(f"{NODE_URL}/blockchain", token)
        try:
            tip = int(body["data"]["height"])  # type: ignore[index]
        except (TypeError, KeyError, ValueError):
            raise CollectError(f"node /blockchain answered {status}")
        start = max(1, tip - LOOKBACK + 1)
        self.live_blocks = {h: v for h, v in self.live_blocks.items() if start <= h <= tip}
        # The tip is re-read every poll: it is the block most likely to be replaced by a peer's.
        self.live_blocks[tip] = self._read_block(tip, token)
        reads = 1
        for height in range(tip - 1, start - 1, -1):  # newest first: the freshest facts land first
            if reads >= MAX_LIVE_READS:
                break
            if height not in self.live_blocks:
                self.live_blocks[height] = self._read_block(height, token)
                reads += 1
        window = sorted(self.live_blocks)
        complete = len(window) == tip - start + 1
        tip_ts = self.live_blocks[tip][1]
        out = [
            metric("wrfcoin_chain_tip_height", tip),
            metric("wrfcoin_chain_tip_timestamp_seconds", tip_ts),
            metric("wrfcoin_chain_liveness_window_blocks", len(window)),
            metric("wrfcoin_chain_liveness_window_complete", int(complete)),
        ]
        if not complete:
            return out  # half a window would read as "producer missing" / "station silent"
        window_ts = self.live_blocks[window[0]][1]
        out.append(metric("wrfcoin_chain_liveness_window_start_timestamp_seconds", window_ts))

        if self.roster:
            out.append(metric("wrfcoin_chain_producer_roster_size", len(self.roster)))
            for alias, pubkey in self.roster:
                last = max((h for h in window if self.live_blocks[h][2] == pubkey), default=None)
                since = tip - last if last is not None else len(window)
                labels = {"producer": alias}
                out.append(metric("wrfcoin_chain_producer_seen_in_window", int(last is not None), labels))
                if last is not None:
                    out.append(metric("wrfcoin_chain_producer_last_block_height", last, labels))
                out.append(metric("wrfcoin_chain_producer_blocks_since_last", since, labels))
                out.append(metric("wrfcoin_chain_producer_missed_turns", since // len(self.roster), labels))

        def reading_age(account: str | None) -> tuple[float, bool]:
            """Chain-time age of the newest reading (by one account, or any); unseen = at least the window."""
            for h in reversed(window):
                senders = self.live_blocks[h][3]
                if (senders and account is None) or (account is not None and account in senders):
                    return tip_ts - self.live_blocks[h][1], True
            return tip_ts - window_ts, False

        age, seen = reading_age(None)
        out.append(metric("wrfcoin_chain_reading_age_seconds", age))
        out.append(metric("wrfcoin_chain_reading_seen_in_window", int(seen)))
        out.append(metric("wrfcoin_chain_reading_senders_in_window",
                          len(set().union(*(self.live_blocks[h][3] for h in window)))))
        for alias, account in self.watch_accounts:
            age, seen = reading_age(account)
            labels = {"station": alias}
            out.append(metric("wrfcoin_chain_station_reading_age_seconds", age, labels))
            out.append(metric("wrfcoin_chain_station_seen_in_window", int(seen), labels))
        return out

    def poll_once(self) -> None:
        try:
            token = read_token()
        except CollectError as e:
            for check in self.errors:
                self.errors[check] += 1
            with self.lock:
                self.sections = {check: [] for check in CHECKS}
            log(f"poll failed: {e}")
            return
        for check, fn in (
            ("node_pay", self.collect_node_pay),
            ("index", self.collect_index),
            ("stations", self.collect_stations),
            ("liveness", self.collect_liveness),
            ("collector_paths", self.collect_collector_paths),
        ):
            if check not in self.sections:
                continue
            try:
                lines = fn(token)
            except Exception as e:  # noqa: BLE001 - one failing check must not stop the other
                self.errors[check] += 1
                lines = []  # never serve stale gauges; staleness has its own alert
                if check == "collector_paths":
                    log("collector_paths unavailable or not on the expected chain")
                else:
                    log(f"{check} collection failed: {e}")
            else:
                self.last_success[check] = self.clock()
            with self.lock:
                self.sections[check] = lines

    def render(self) -> str:
        with self.lock:
            lines = [l for check in CHECKS for l in self.sections[check]]
            for check in CHECKS:
                lines.append(metric("wrfcoin_chain_ops_exporter_last_success_timestamp_seconds",
                                    self.last_success[check], {"check": check}))
                lines.append(metric("wrfcoin_chain_ops_exporter_errors_total", self.errors[check], {"check": check}))
        return "\n".join(lines) + "\n"


def serve(exporter: Exporter) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/metrics":
                body, ctype = exporter.render().encode(), "text/plain; version=0.0.4"
            elif self.path == "/health":
                body, ctype = b'{"ok":true}', "application/json"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence per-request logs
            pass

    return ThreadingHTTPServer(("0.0.0.0", PORT), Handler)


def main() -> int:
    try:
        bonds = parse_house_bonds(os.environ.get("NODE_PAY_HOUSE_BONDS", ""))
        stations = parse_watched_stations(os.environ.get("WATCHED_STATIONS", ""))
        roster = parse_roster(os.environ.get("PRODUCER_ROSTER", ""))
        accounts = parse_station_accounts(os.environ.get("STATION_WATCH", ""))
        paths = None
        if "collector_paths" in CHECKS:
            paths = parse_collector_paths(os.environ.get("COLLECTOR_STATIONS", ""),
                                          os.environ.get("WRFCOIN_GENESIS_HASH", ""))
    except ValueError as e:
        log(str(e))
        return 2
    unknown = {x.strip() for x in os.environ.get("EXPORTER_CHECKS", DEFAULT_CHECKS).split(",") if x.strip()} - set(ALL_CHECKS)
    if unknown or not CHECKS:
        log(f"invalid EXPORTER_CHECKS (known: {', '.join(ALL_CHECKS)})")
        return 2
    exporter = Exporter(bonds, stations=stations, roster=roster, watch_accounts=accounts, collector_paths=paths)
    server = serve(exporter)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(
        f"chain-ops exporter on :{PORT}, {len(bonds)} house bond(s), "
        f"{len(stations)} watched station(s), {len(roster)} producer(s), {len(accounts)} watched account(s), "
        f"checks {','.join(CHECKS)}, poll {POLL_SECS}s"
    )
    while True:
        exporter.poll_once()
        time.sleep(POLL_SECS)


if __name__ == "__main__":
    sys.exit(main())
