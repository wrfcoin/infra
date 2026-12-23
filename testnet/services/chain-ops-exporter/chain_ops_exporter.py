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
  PRODUCER_NODES           alias=http(s)://reader-origin,... (producer_health only)
  PRODUCER_MONITOR_STATE_DIR durable shared local directory for the producer poll budget
  PRODUCER_MAINTENANCE_UNTIL Unix timestamp for planned producer maintenance (default 0)
  producer_health          exclusive 888 check; see producer-health.md
  PRODUCER_PEERS           alias=<libp2p peer id>,... the other producers, for producer_reports
  PRODUCER_LOCAL           alias of the producer behind NODE_URL (producer_reports)
  LOKI_URL                 default http://loki:3100 (producer_reports)
  producer_reports         compares the chain status each producer sends this node over
                           P2P (height, block hash, state root), read from the node's own
                           log in Loki, with this node's blocks. This node's own state
                           root comes from its "Accepted P2P block" log lines, so it is
                           unknown at the heights this node produced itself. Needs
                           liveness, whose block reads it shares: no extra node read. It
                           shows what a producer says about itself, as this node received it.
  EXPORTER_CHECKS          default node_pay,index,stations (liveness is opt-in): which checks run
                           (a second chain's node with no backend or bonds yet
                           runs liveness only; a check left out is not served,
                           so it cannot trip ChainOpsExporterStale)
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
ALL_CHECKS = ("node_pay", "index", "stations", "liveness", "producer_reports", "collector_paths", "producer_health")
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
_PEER_ID = re.compile(r"^12D3KooW[1-9A-HJ-NP-Za-km-z]{44}$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_PEER_STATUS = re.compile(r"P2P peer (12D3KooW[1-9A-HJ-NP-Za-km-z]{44}) chain status: "
                          r"height=([0-9]{1,18}) tip=([0-9a-f]{64}) state_root=([0-9a-f]{64})\s*$")
_OWN_BLOCK = re.compile(r"Accepted P2P block height=([0-9]{1,18}) hash=(?:0x)?([0-9a-f]{64}) txs=[0-9]+ transitions=[0-9]+ "
                        r"state_root=([0-9a-f]{64})\s*$")
LOKI_URL = os.environ.get("LOKI_URL", "http://loki:3100").rstrip("/")
REPORT_WINDOW_SECS = 1800   # log read per poll; a producer unheard for this long reads as "at least" this old
REPORT_MAX_LINES = 1000
REPORT_FRESH_SECS = 360     # a status is sent on every block and at least every 300 s
ROOT_FRESH_SECS = 900       # a state comparison older than this is no verdict (this node logs no root for its own blocks)
_STATION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class CollectError(Exception):
    pass


class ProducerPollBudget:
    """Serialize polls and persist a full idle minute after any possible reads."""

    def __init__(self, directory: Path, clock=time.monotonic):
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError("producer budget requires an existing absolute state directory")
        self.directory = directory
        self.clock = clock
        self.state = directory / "producer-poll.state"

    def record(self, value: str) -> None:
        with tempfile.NamedTemporaryFile(dir=self.directory, mode="w", delete=False) as output:
            staged = Path(output.name)
            try:
                output.write(value)
                output.flush()
                os.fsync(output.fileno())
                os.replace(staged, self.state)
                directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                staged.unlink(missing_ok=True)

    @contextmanager
    def poll(self):
        import fcntl

        with (self.directory / "producer-poll.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise CollectError("producer poll is already in progress") from e
            now = self.clock()
            try:
                last = self.state.read_text()
            except FileNotFoundError:
                last = None
            if last == "running":
                # An abandoned marker charges a minute from recovery.
                self.record(str(now))
                raise CollectError("producer poll cooling down after interruption")
            if last is not None:
                finished = float(last)
                if not math.isfinite(finished) or finished < 0:
                    raise CollectError("invalid producer poll budget state")
                if now < finished:
                    self.record(str(now))
                    raise CollectError("producer poll cooling down after clock reset")
                if now - finished < 60:
                    raise CollectError("producer poll budget is cooling down")
            self.record("running")
            try:
                yield
            finally:
                self.record(str(self.clock()))


def parse_maintenance_until(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,11}", value):
        raise ValueError("producer maintenance ends at Unix epoch seconds")
    until = int(value)
    if until > time.time() + 24 * 60 * 60:
        raise ValueError("producer maintenance cannot extend more than 24 hours")
    return until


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


def parse_producer_nodes(spec: str, roster: list[tuple[str, str]], pin: str) -> list[tuple[str, str]]:
    nodes: list[tuple[str, str]] = []
    origins: set[tuple[str, str, int]] = set()
    for part in spec.split(","):
        alias, sep, url = part.strip().partition("=")
        parsed = urllib.parse.urlsplit(url)
        if (not sep or not _STATION_ALIAS.fullmatch(alias) or parsed.scheme not in {"http", "https"}
                or not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)):
            raise ValueError("invalid producer reader origin")
        port = parsed.port
        origin = (parsed.scheme, parsed.hostname.rstrip(".").lower(),
                  port if port is not None else (443 if parsed.scheme == "https" else 80))
        if origin in origins:
            raise ValueError("duplicate producer reader origin")
        origins.add(origin)
        nodes.append((alias, url.rstrip("/")))
    if (not 2 <= len(nodes) <= 8 or len(nodes) != len(roster)
            or {a for a, _ in nodes} != {a for a, _ in roster}
            or not nonzero_block_id(pin)):
        raise ValueError("producer_health needs a complete producer roster and a block-one pin")
    return nodes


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


def nonzero_block_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.lower().removeprefix("0x")
    return normalized if _HEX64_LIVE.fullmatch(normalized) and normalized.strip("0") else None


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


def http_get(url: str, token: str | None = None, timeout: float = 10.0, *, opener=None,
             max_bytes: int | None = None) -> tuple[int, object]:
    """GET url -> (status, parsed JSON or None). Status 0 = transport failure."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        open_response = urllib.request.urlopen if opener is None else opener.open
        with open_response(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        if max_bytes is not None:
            e.close()
            return e.code, None
        status, raw = e.code, e.read()
    except Exception:  # noqa: BLE001 - any transport failure is "no answer"
        return 0, None
    if max_bytes is not None and len(raw) > max_bytes:
        return status, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def producer_http_get(url: str, token: str) -> tuple[int, object]:
    # Use only the configured Reader origins, without proxy or redirect forwarding.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    return http_get(url, token, opener=opener, max_bytes=8 * 1024 * 1024)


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
        producer_nodes: list[tuple[str, str]] | None = None,
        producer_pin: str | None = None,
        producer_budget: ProducerPollBudget | None = None,
        producer_maintenance_until: int = 0,
        producer_peers: list[tuple[str, str]] | None = None,
        producer_local: str = "",
    ):
        self.bonds = bonds
        self.stations = list(stations or [])
        self.roster = list(roster or [])
        self.watch_accounts = list(watch_accounts or [])
        self.collector_paths = collector_paths
        self.producer_nodes = list(producer_nodes or [])
        self.producer_pin = producer_pin
        self.producer_budget = producer_budget
        self.producer_maintenance_until = producer_maintenance_until
        self.peer_views: dict[str, tuple[tuple[tuple[int, int], ...], float]] = {}
        # liveness: height -> (hash, timestamp, producer hex or None, reading senders), window heights only
        self.live_blocks: dict[int, tuple[str, float, str | None, frozenset[str]]] = {}
        # producer_reports: height -> state root committed by this node's block, None if it has none
        self.live_roots: dict[int, str | None] = {}
        self.live_prev: dict[int, str | None] = {}   # height -> the parent hash that block names
        self.producer_peers = list(producer_peers or [])
        self.producer_local = producer_local
        self.get = get or (producer_http_get if self.producer_nodes else http_get)
        self.clock = clock
        self.scan_epoch: int | None = None
        self.scanned_to: int | None = None
        self.batch_senders: set[str] = set()
        self.station_state: dict[str, dict[str, float | int | None]] = {}
        started = clock()
        self.started = started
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
        metadata = data.get("metadata")
        self.live_roots[height] = nonzero_block_id(metadata.get("state_root")) if isinstance(metadata, dict) else None
        self.live_prev[height] = nonzero_block_id(data.get("prev_block_hash"))
        return str(data.get("hash", "")), ts, producer, senders

    def collect_liveness(self, token: str) -> list[str]:
        status, body = self.get(f"{NODE_URL}/blockchain", token)
        try:
            tip = int(body["data"]["height"])  # type: ignore[index]
        except (TypeError, KeyError, ValueError):
            raise CollectError(f"node /blockchain answered {status}")
        start = max(1, tip - LOOKBACK + 1)
        self.live_blocks = {h: v for h, v in self.live_blocks.items() if start <= h <= tip}
        self.live_roots = {h: v for h, v in self.live_roots.items() if start <= h <= tip}
        self.live_prev = {h: v for h, v in self.live_prev.items() if start <= h <= tip}
        # The tip is re-read every poll: it is the block most likely to be replaced by a peer's.
        self.live_blocks[tip] = self._read_block(tip, token)
        reads = 1
        for height in range(tip - 1, start - 1, -1):  # newest first: the freshest facts land first
            # A kept block that the block above it does not name as its parent was replaced: read it again.
            parent = self.live_prev.get(height + 1)
            if parent and height in self.live_blocks and nonzero_block_id(self.live_blocks[height][0]) != parent:
                del self.live_blocks[height]
            if height not in self.live_blocks:
                if reads >= MAX_LIVE_READS:
                    break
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

    # -- what the other producers report about themselves ----------------------------------------------
    def read_producer_reports(self) -> tuple[dict[str, dict[int, tuple[float, str, str]]], dict[int, tuple[float, str, str]]]:
        """(alias -> height -> (time, block hash, state root), and the same for this node's own blocks), newest line per height.

        No node route returns the state root of a past block. The node logs the root it computed itself for every
        block it takes from a peer. It logs none for the blocks it makes, so those heights have no own root.
        """
        aliases = {peer: alias for alias, peer in self.producer_peers}
        now = self.clock()
        query = '{compose_service="wrfcoin-node"} |~ "P2P peer (%s) chain status: height=|Accepted P2P block height="' % "|".join(aliases)
        params = urllib.parse.urlencode({"query": query, "start": int((now - REPORT_WINDOW_SECS) * 1e9), "end": int(now * 1e9),
                                         "limit": REPORT_MAX_LINES, "direction": "backward"})
        try:
            status, body = self.get(f"{LOKI_URL}/loki/api/v1/query_range?{params}", None)
        except OSError as e:
            raise CollectError("log store unavailable") from e
        data = body.get("data") if status == 200 and isinstance(body, dict) else None
        if not isinstance(data, dict) or data.get("resultType") != "streams" or not isinstance(data.get("result"), list):
            raise CollectError(f"log store answered {status}")
        reports: dict[str, dict[int, tuple[float, str, str]]] = {alias: {} for alias, _ in self.producer_peers}
        own: dict[int, tuple[float, str, str]] = {}
        for stream in data["result"]:
            for stamp, line in stream.get("values") or []:
                text = _ANSI.sub("", str(line))
                found = _PEER_STATUS.search(text)
                if found:
                    into, (height, block_hash, root) = reports.get(aliases.get(found[1], "")), found.groups()[1:]
                else:
                    found = _OWN_BLOCK.search(text)
                    if not found:
                        continue
                    into, (height, block_hash, root) = own, found.groups()
                at, height = int(stamp) / 1e9, int(height)
                if into is not None and (height not in into or at > into[height][0]):
                    into[height] = (at, block_hash, root)
        return reports, own

    def collect_producer_reports(self, _token: str) -> list[str]:
        if not self.producer_peers or not self.live_blocks:
            raise CollectError("producer list or this node's own blocks missing")
        now, tip = self.clock(), max(self.live_blocks)
        reports, own_log = self.read_producer_reports()
        out = [metric("wrfcoin_producer_report_expected", len(self.producer_peers))]
        fresh = {}
        for alias, _ in self.producer_peers:
            seen = reports[alias]
            newest = max(seen.values(), default=None)
            age = max(0.0, now - newest[0]) if newest else REPORT_WINDOW_SECS
            labels = {"producer": alias}
            out.append(metric("wrfcoin_producer_report_age_seconds", age, labels))
            if newest and age <= REPORT_FRESH_SECS:
                height = next(h for h, report in seen.items() if report == newest)
                # A later, lower report means it rolled back: what it said above that is void.
                fresh[alias] = {h: report for h, report in seen.items() if h <= height}
                out.append(metric("wrfcoin_producer_report_height", height, labels))
                out.append(metric("wrfcoin_producer_report_behind_blocks", max(0, tip - height), labels))
        # This node's own view, at the heights the liveness check already read. Its root comes from its log line for
        # exactly that block (or from the block, should a later node put it there), else it is unknown.
        own = {}
        for h, block in self.live_blocks.items():
            block_hash = block[0].removeprefix("0x").lower()
            logged = own_log.get(h)
            root = self.live_roots.get(h) or (logged[2] if logged and logged[1] == block_hash else "0" * 64)
            own[h] = (logged[0] if logged and not self.live_roots.get(h) else now, block_hash, root)
        known = lambda view, h: int(view[h][2], 16) != 0
        views = {self.producer_local: own, **fresh}
        names = list(views)
        compared_at: dict[str, float] = {}
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                common = [h for h in views[a] if h in views[b]]
                if not common:
                    continue
                # Only the newest shared height counts: a one-block race is settled at the next
                # one, a real split is not. Being behind is never a disagreement.
                pair = {"producer": a, "other": b}
                newest = max(common)
                out.append(metric("wrfcoin_producer_report_block_mismatch", int(views[a][newest][1] != views[b][newest][1]), pair))
                # The state is compared on the same block only: another block has another state, and that is the block
                # verdict above, which a later agreement settles. Newest such height with both roots, if fresh enough.
                rooted = max((h for h in common if known(views[a], h) and known(views[b], h) and views[a][h][1] == views[b][h][1]), default=None)
                if rooted is None:
                    continue
                at = min(views[a][rooted][0], views[b][rooted][0])
                if a == self.producer_local:
                    compared_at[b] = at
                if now - at <= ROOT_FRESH_SECS:
                    out.append(metric("wrfcoin_producer_report_state_mismatch", int(views[a][rooted][2] != views[b][rooted][2]), pair))
                    out.append(metric("wrfcoin_producer_report_state_height", rooted, pair))
        # Comparable depends on that producer and this node alone, never on another producer being up: at the newest
        # height whose block this node also has, it sent a state root.
        compared = {}
        for alias, _ in self.producer_peers:
            shared = max((h for h in fresh.get(alias, {}) if h in own), default=None)
            compared[alias] = int(shared is not None and known(fresh[alias], shared))
        # How long ago this node's own state was last compared with each producer; the log window when never in it.
        for alias, _ in self.producer_peers:
            age = now - compared_at.get(alias, 0.0)
            out.append(metric("wrfcoin_producer_state_compared_age_seconds", min(max(0.0, age), REPORT_WINDOW_SECS), {"producer": alias}))
        out.append(metric("wrfcoin_producer_report_own_roots", sum(known(own, h) for h in own)))
        out.extend(metric("wrfcoin_producer_report_comparable", ok, {"producer": alias}) for alias, ok in compared.items())
        return out

    def collect_producer_health(self, token: str) -> list[str]:
        """Collect one roster observation without overlapping another poll."""
        if not self.producer_nodes or not self.producer_pin or self.producer_budget is None:
            raise CollectError("producer reader scope or budget missing")
        with self.producer_budget.poll():
            return self._probe_producers(token)

    def _probe_producers(self, token: str) -> list[str]:
        reads: dict[str, int] = {}

        def get(origin: str, route: str) -> dict:
            count = reads.get(origin, 0)
            if count >= 4:
                raise CollectError("producer read limit reached for this poll")
            reads[origin] = count + 1
            try:
                status, raw = self.get(origin + route, token)
            except OSError as e:
                raise CollectError("producer read unavailable") from e
            if status != 200 or not isinstance(raw, dict) or raw.get("success") is False or raw.get("ok") is False:
                raise CollectError("producer read unavailable")
            data = raw.get("data", raw)
            if not isinstance(data, dict):
                raise CollectError("producer response invalid")
            return data

        now = self.clock()
        tips, peer_aliases = {}, {}
        origins = dict(self.producer_nodes)
        for alias, origin in self.producer_nodes:
            try:
                info = get(origin, "/network/info")
            except CollectError:
                continue
            tip, peer = info.get("chain_height"), info.get("local_peer_id")
            if (info.get("chain_id") != "888" or info.get("network_id") != "testnet"
                    or nonzero_block_id(info.get("genesis_hash")) != self.producer_pin
                    or type(tip) is not int or tip <= 2 or not isinstance(peer, str) or not peer):
                continue
            if peer in peer_aliases:
                # Stop discovering readers when two configured origins lead
                # to the same peer. Neither is an independent observation.
                tips.pop(peer_aliases[peer])
                break
            tips[alias] = tip
            peer_aliases[peer] = alias

        recent_tips = sorted(tips.values(), reverse=True)
        # Keep the propagation margin below the newest tip shared by two views.
        # A sole reader can still supply a local history window.
        height = min(recent_tips[:2]) - 2 if recent_tips else None
        hashes, roots, views = {}, {}, {}
        lines = []
        lagging = {}
        for alias, tip in tips.items():
            origin = origins[alias]
            labels = {"producer": alias}
            lines.append(metric("wrfcoin_producer_monitor_tip_height", tip, labels))
            if tip < height:
                lagging[alias] = tip
            else:
                try:
                    block = get(origin, f"/chain/block/{height}")
                except CollectError:
                    block = {}
                block_hash = nonzero_block_id(block.get("hash"))
                if type(block.get("height")) is int and block["height"] == height and block_hash:
                    hashes[alias] = block_hash
                    metadata = block.get("metadata")
                    root = nonzero_block_id(metadata.get("state_root")) if isinstance(metadata, dict) else None
                    if root is not None:
                        roots[alias] = root

            try:
                peers = get(origin, "/network/peers/sync").get("peers")
            except CollectError:
                continue
            if not isinstance(peers, list) or not all(isinstance(p, dict) for p in peers):
                continue
            adverts = tuple(sorted((p["advertised_height"], p["advertisement_age_secs"])
                                   for p in peers if p.get("banned") is False
                                   and type(p.get("advertised_height")) is int and p["advertised_height"] > 0
                                   and type(p.get("advertisement_age_secs")) is int
                                   and p["advertisement_age_secs"] >= 0))
            if adverts:
                previous, changed = self.peer_views.get(alias, ((), now))
                changed = changed if previous == adverts else now
                views[alias] = (adverts, changed)
                age = max(min(age for _, age in adverts), now - changed)
                lines.append(metric("wrfcoin_producer_monitor_peer_data_age_seconds", age, labels))
        self.peer_views = views

        hash_mismatch = len(set(hashes.values())) > 1
        root_mismatch = len(set(roots.values())) > 1
        if hashes:
            lines.append(metric("wrfcoin_producer_monitor_compared_height", height))
        if len(roots) >= 2:
            lines.append(metric("wrfcoin_producer_monitor_root_mismatch", int(root_mismatch)))

        windows, reference_hashes = {}, {}
        for alias, anchor in hashes.items():
            if height < 12 or tips[alias] - height > 12:
                continue  # a 24-entry tail cannot cover this 12-block window
            try:
                window = get(origins[alias], "/chain/producers?limit=24").get("blocks")
            except CollectError:
                continue
            linked = self.linked_producer_window(window, height, anchor)
            if not hash_mismatch and not root_mismatch and len(linked) > len(reference_hashes):
                reference_hashes = {h: block_hash for h, block_hash, _ in linked}
            evidence = self.producer_window_metrics(linked)
            if evidence:
                windows[alias] = evidence

        compared_lagging = agreed_lagging = 0
        for alias, tip in lagging.items():
            sample = tip - 2
            reference = reference_hashes.get(sample)
            if reference is None:
                continue  # no linked leader evidence at this exact height
            try:
                block = get(origins[alias], f"/chain/block/{sample}")
            except CollectError:
                continue
            block_hash = nonzero_block_id(block.get("hash"))
            if type(block.get("height")) is not int or block["height"] != sample or not block_hash:
                continue
            compared_lagging += 1
            if block_hash == reference:
                agreed_lagging += 1
            else:
                hash_mismatch = True
        if len(hashes) >= 2 or compared_lagging:
            lines.append(metric("wrfcoin_producer_monitor_hash_mismatch", int(hash_mismatch)))
        if windows and not hash_mismatch and not root_mismatch:
            # A single reader can establish a linked local window. The hash
            # coverage remains separate and can still be below quorum.
            alias = min(windows, key=tips.__getitem__)
            lines.extend(windows[alias])

        lines.append(metric("wrfcoin_producer_monitor_lagging_producers", len(lagging)))
        # Same-chain laggers have no root or producer window at the recent
        # comparison height. Keep the readable counts honest and expose the
        # verified exceptions separately for the coverage alert.
        lines.extend(metric("wrfcoin_producer_monitor_lagging_hash_matches", agreed_lagging,
                            {"signal": signal}) for signal in ("root", "window"))
        lines.extend(self.producer_coverage(tip=len(tips), block_hash=len(hashes) + compared_lagging,
                                            root=len(roots), peer=len(views), window=len(windows)))
        return lines

    @staticmethod
    def producer_coverage(**counts: int) -> list[str]:
        return [metric("wrfcoin_producer_monitor_readable", counts.get(signal, 0), {"signal": signal})
                for signal in ("tip", "block_hash", "root", "peer", "window")]

    @staticmethod
    def linked_producer_window(window, height: int, anchor: str) -> list[tuple[int, str, dict]]:
        """Return the contiguous part of a window linked to the compared block."""
        if not isinstance(window, list) or len(window) > 24:
            return []
        by_height, duplicates = {}, set()
        for block in window:
            h = block.get("height") if isinstance(block, dict) else None
            if type(h) is int and max(1, height - 23) <= h <= height:
                if h in by_height:
                    duplicates.add(h)
                by_height[h] = block
        linked = []
        for h in range(height, max(0, height - 24), -1):
            block = by_height.get(h)
            if h in duplicates or not block or not anchor or nonzero_block_id(block.get("hash")) != anchor:
                break
            linked.append((h, anchor, block))
            anchor = nonzero_block_id(block.get("prev_block_hash"))
        return linked

    def producer_window_metrics(self, linked: list[tuple[int, str, dict]]) -> list[str]:
        if len(linked) < 12:
            return []
        aliases = {pubkey: alias for alias, pubkey in self.roster}
        counts = {alias: 0 for alias, _ in self.roster}
        for _, _, block in linked[:12]:
            producer = aliases.get(nonzero_block_id(block.get("producer_pubkey")))
            if producer is None:
                return []
            counts[producer] += 1
        return [metric("wrfcoin_producer_monitor_window_blocks", 12)] + [
            metric("wrfcoin_producer_monitor_blocks_by_producer", count, {"producer": alias})
            for alias, count in counts.items()
        ]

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
            ("producer_reports", self.collect_producer_reports),   # after liveness: it uses the same blocks
            ("collector_paths", self.collect_collector_paths),
            ("producer_health", self.collect_producer_health),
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
            if "producer_health" in CHECKS:
                lines.extend((
                    metric("wrfcoin_producer_monitor_started_timestamp_seconds", self.started),
                    metric("wrfcoin_producer_monitor_expected", len(self.producer_nodes)),
                    metric("wrfcoin_producer_monitor_maintenance_until_timestamp_seconds",
                           self.producer_maintenance_until),
                ))
                if not self.sections["producer_health"]:
                    lines.extend(self.producer_coverage())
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
        producer_nodes = None
        producer_pin = None
        producer_budget = None
        producer_maintenance_until = 0
        if "producer_health" in CHECKS:
            if CHECKS != ("producer_health",) or POLL_SECS < 60:
                raise ValueError("producer_health requires a separate exporter polling at least 60s apart")
            producer_pin = os.environ.get("WRFCOIN_GENESIS_HASH", "")
            producer_nodes = parse_producer_nodes(os.environ.get("PRODUCER_NODES", ""), roster, producer_pin)
            producer_pin = nonzero_block_id(producer_pin)
            producer_budget = ProducerPollBudget(Path(os.environ.get("PRODUCER_MONITOR_STATE_DIR", "")))
            producer_maintenance_until = parse_maintenance_until(os.environ.get("PRODUCER_MAINTENANCE_UNTIL", "0"))
        peers = parse_alias_list(os.environ.get("PRODUCER_PEERS", ""), "PRODUCER_PEERS", _PEER_ID, lambda v: v)
        local = os.environ.get("PRODUCER_LOCAL", "").strip()
        if "producer_reports" in CHECKS and ("liveness" not in CHECKS or not peers or not _STATION_ALIAS.match(local)
                                             or local in {alias for alias, _ in peers}):
            raise ValueError("producer_reports needs liveness, PRODUCER_PEERS and a PRODUCER_LOCAL alias not in it")
        if "collector_paths" in CHECKS:
            paths = parse_collector_paths(os.environ.get("COLLECTOR_STATIONS", ""),
                                          os.environ.get("WRFCOIN_GENESIS_HASH", ""))
    except ValueError as e:
        log("invalid producer_health configuration" if "producer_health" in CHECKS else str(e))
        return 2
    unknown = {x.strip() for x in os.environ.get("EXPORTER_CHECKS", DEFAULT_CHECKS).split(",") if x.strip()} - set(ALL_CHECKS)
    if unknown or not CHECKS:
        log(f"invalid EXPORTER_CHECKS (known: {', '.join(ALL_CHECKS)})")
        return 2
    exporter = Exporter(bonds, stations=stations, roster=roster, watch_accounts=accounts,
                        collector_paths=paths, producer_nodes=producer_nodes, producer_pin=producer_pin,
                        producer_budget=producer_budget, producer_maintenance_until=producer_maintenance_until,
                        producer_peers=peers, producer_local=local)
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
