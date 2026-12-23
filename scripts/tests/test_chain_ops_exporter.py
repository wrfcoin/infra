#!/usr/bin/env python3
"""Unit tests for testnet/services/chain-ops-exporter/chain_ops_exporter.py.

No node, backend or network: the HTTP boundary is a fake keyed by URL, shaped
like chain 888's real answers (2026-10-31: /blockchain, /node/bonds/<id>,
/chain/block/<h>, /node/settlement/<e>, /api/earnings/leaderboard).
"""
from __future__ import annotations

import importlib.util
import os
import re
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

PATH = Path(__file__).parents[2] / "testnet" / "services" / "chain-ops-exporter" / "chain_ops_exporter.py"
SPEC = importlib.util.spec_from_file_location("chain_ops_exporter", PATH)
assert SPEC is not None and SPEC.loader is not None
exp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exp)

N = exp.NODE_URL
B = exp.BACKEND_URL
WS, N5 = "6d" + "4e" * 31, "d5" + "83" * 31
OWNER_WS, OWNER_N5 = [0x42] * 20, [0x05] * 20


def bond(bid, owner, status="REGISTERED", jailed=False, epoch=20):
    return {"activation_height": "2", "deployment_id": bid, "epoch": str(epoch), "status": status, "jailed": jailed,
            "registration": {"binding": {"owner_account": owner}}}


def block(*txs):
    return {"ok": True, "data": {"transactions": [{"sender": "0x" + "00" * 20, "type": "Coinbase"}, *txs]}}


class Fake:
    def __init__(self, routes, default=(404, None)):
        self.routes, self.default, self.calls = routes, default, []

    def __call__(self, url, token=None):
        self.calls.append(url)
        return self.routes.get(url, self.default)


def base_routes(tip=10300, ws_owner=OWNER_WS):
    # Epoch 20 on 888 spans h10242..10753; scan all of it from block 10242.
    routes = {
        f"{N}/blockchain": (200, {"ok": True, "data": {"height": tip}}),
        f"{N}/node/bonds/{WS}": (200, bond(WS, ws_owner)),
        f"{N}/node/bonds/{N5}": (200, bond(N5, OWNER_N5)),
        f"{N}/node/settlement/19": (200, {"status": "PROVISIONAL", "provisional_base_units": {WS: "1", N5: "1"},
                                          "payouts_base_units": {}}),
    }
    for h in range(10242, tip + 1):
        routes[f"{N}/chain/block/{h}"] = (200, block())
    return routes


def values(text):
    out = {}
    for line in text.splitlines():
        key, _, val = line.rpartition(" ")
        out[key] = float(val)
    return out


class ParseTest(unittest.TestCase):
    def test_parses_aliases(self):
        self.assertEqual(exp.parse_house_bonds(f"ws={WS}, n5={N5.upper()}"), [("ws", WS), ("n5", N5)])

    def test_rejects_bad_ids(self):
        with self.assertRaises(ValueError):
            exp.parse_house_bonds("ws=abc")

    def test_account_hex(self):
        self.assertEqual(exp.account_hex(OWNER_N5), "0x" + "05" * 20)
        self.assertEqual(exp.account_hex("ABCD"), "0xabcd")


class NodePayTest(unittest.TestCase):
    def setUp(self):
        exp.MAX_BLOCK_READS = 1000
        self.bonds = [("ws", WS), ("n5", N5)]

    def collect(self, routes, e=None):
        e = e or exp.Exporter(self.bonds, get=Fake(routes))
        e.get = Fake(routes)
        return e, values("\n".join(e.collect_node_pay("t")))

    def test_batch_from_owner_counts_and_other_senders_do_not(self):
        routes = base_routes()
        routes[f"{N}/chain/block/10266"] = (200, block({"sender": "0x" + "05" * 20, "type": "NodeServiceBatch"}))
        # ws's owner sent a different tx type: not a receipt.
        routes[f"{N}/chain/block/10270"] = (200, block({"sender": "0x" + "42" * 20, "type": "ContributionCommit"}))
        _, v = self.collect(routes)
        self.assertEqual(v['wrfcoin_node_pay_receipt_batch_included{bond="n5",deployment_id="d583838383838383"}'], 1)
        self.assertEqual(v['wrfcoin_node_pay_receipt_batch_included{bond="ws",deployment_id="6d4e4e4e4e4e4e4e"}'], 0)
        self.assertEqual(v["wrfcoin_node_pay_epoch"], 20)
        self.assertEqual(v["wrfcoin_node_pay_epoch_close_height"], 10753)  # receipts.sh: 513 + 512*20
        self.assertEqual(v["wrfcoin_node_pay_blocks_to_epoch_close"], 453)
        self.assertEqual(v["wrfcoin_node_pay_scan_lag_blocks"], 0)

    def test_scan_is_incremental_and_resets_on_new_epoch(self):
        routes = base_routes(tip=10250)
        routes[f"{N}/chain/block/10245"] = (200, block({"sender": "0x" + "42" * 20, "type": "NodeServiceBatch"}))
        e, v = self.collect(routes)
        self.assertEqual(v['wrfcoin_node_pay_receipt_batch_included{bond="ws",deployment_id="6d4e4e4e4e4e4e4e"}'], 1)
        routes = base_routes(tip=10252)
        e, _ = self.collect(routes, e)
        self.assertEqual([u for u in e.get.calls if "/chain/block/" in u],
                         [f"{N}/chain/block/10251", f"{N}/chain/block/10252"])
        # New epoch 21: the ws batch from epoch 20 no longer counts.
        routes = {k: v for k, v in base_routes(tip=10760).items()}
        routes[f"{N}/node/bonds/{WS}"] = (200, bond(WS, OWNER_WS, epoch=21))
        routes[f"{N}/node/bonds/{N5}"] = (200, bond(N5, OWNER_N5, epoch=21))
        routes[f"{N}/node/settlement/20"] = (200, {"status": "PROVISIONAL", "provisional_base_units": {N5: "1"}})
        e, v = self.collect(routes, e)
        self.assertEqual(v['wrfcoin_node_pay_receipt_batch_included{bond="ws",deployment_id="6d4e4e4e4e4e4e4e"}'], 0)
        self.assertEqual(v["wrfcoin_node_pay_last_closed_epoch_eligible_house_bonds"], 1)
        self.assertEqual(v['wrfcoin_node_pay_last_closed_epoch_bond_eligible{bond="ws",deployment_id="6d4e4e4e4e4e4e4e"}'], 0)

    def test_read_budget_reports_scan_lag(self):
        exp.MAX_BLOCK_READS = 5
        _, v = self.collect(base_routes(tip=10300))
        self.assertEqual(v["wrfcoin_node_pay_scan_lag_blocks"], 10300 - 10246)

    def test_unissued_is_zero_eligible_and_unknown_is_not_reported(self):
        routes = base_routes()
        routes[f"{N}/node/settlement/19"] = (200, {"status": "UNISSUED"})
        _, v = self.collect(routes)
        self.assertEqual(v["wrfcoin_node_pay_last_closed_epoch_eligible_house_bonds"], 0)
        routes[f"{N}/node/settlement/19"] = (200, {"status": "UNKNOWN"})
        _, v = self.collect(routes)
        self.assertNotIn("wrfcoin_node_pay_last_closed_epoch_eligible_house_bonds", v)
        self.assertEqual(v['wrfcoin_node_pay_last_closed_epoch_status{status="UNKNOWN"}'], 1)

    def test_paid_uses_payouts(self):
        routes = base_routes()
        routes[f"{N}/node/settlement/19"] = (200, {"status": "PAID", "payouts_base_units": {WS: "1", N5: "1"}})
        _, v = self.collect(routes)
        self.assertEqual(v["wrfcoin_node_pay_last_closed_epoch_eligible_house_bonds"], 2)

    def test_node_error_raises_and_poll_drops_gauges(self):
        routes = base_routes()
        routes[f"{N}/node/bonds/{N5}"] = (401, None)
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("fixture-token\n")
        exp.TOKEN_FILE = fh.name
        try:
            e = exp.Exporter(self.bonds, get=Fake(routes), clock=lambda: 1000.0)
            e.poll_once()
            text = e.render()
        finally:
            os.unlink(fh.name)
        self.assertNotIn("wrfcoin_node_pay_epoch ", text)
        v = values(text)
        self.assertEqual(v['wrfcoin_chain_ops_exporter_errors_total{check="node_pay"}'], 1)
        self.assertEqual(v['wrfcoin_chain_ops_exporter_last_success_timestamp_seconds{check="node_pay"}'], 1000.0)

    def test_missing_token_file_counts_errors(self):
        exp.TOKEN_FILE = "/nonexistent/token"
        e = exp.Exporter(self.bonds, get=Fake({}))
        e.poll_once()
        v = values(e.render())
        self.assertEqual(v['wrfcoin_chain_ops_exporter_errors_total{check="index"}'], 1)


class IndexTest(unittest.TestCase):
    def test_available_reports_height_lag_and_checked(self):
        routes = {
            f"{N}/blockchain": (200, {"data": {"height": 10362}}),
            f"{B}/api/earnings/leaderboard?role=producer&period=all&limit=1":
                (200, {"status": "available", "asOf": {"height": "10359", "checkedAt": "2026-10-31T23:11:14.208Z"}}),
            f"{B}/api/forecasters?period=all&limit=1": (503, {"status": "unavailable", "error": {"code": "FORECASTERS_DISABLED"}}),
        }
        v = values("\n".join(exp.Exporter([], get=Fake(routes)).collect_index("t")))
        self.assertEqual(v['wrfcoin_chain_index_available{surface="earnings"}'], 1)
        self.assertEqual(v['wrfcoin_chain_index_lag_blocks{surface="earnings"}'], 3)
        self.assertAlmostEqual(v['wrfcoin_chain_index_checked_timestamp_seconds{surface="earnings"}'], 1793488274.208, places=2)
        self.assertEqual(v['wrfcoin_chain_index_enabled{surface="forecasters"}'], 0)
        self.assertEqual(v['wrfcoin_chain_index_available{surface="forecasters"}'], 0)

    def test_db_error_outage_is_enabled_but_unavailable(self):
        routes = {
            f"{N}/blockchain": (200, {"data": {"height": 10362}}),
            f"{B}/api/earnings/leaderboard?role=producer&period=all&limit=1": (503, {"error": {"code": "EARNINGS_UNAVAILABLE"}}),
            f"{B}/api/forecasters?period=all&limit=1": (0, None),
        }
        v = values("\n".join(exp.Exporter([], get=Fake(routes)).collect_index("t")))
        for surface in ("earnings", "forecasters"):
            self.assertEqual(v[f'wrfcoin_chain_index_enabled{{surface="{surface}"}}'], 1)
            self.assertEqual(v[f'wrfcoin_chain_index_available{{surface="{surface}"}}'], 0)
            self.assertNotIn(f'wrfcoin_chain_index_lag_blocks{{surface="{surface}"}}', v)


class StationsTest(unittest.TestCase):
    def setUp(self):
        exp.STATION_LOOKBACK_BLOCKS = 10
        exp.MAX_STATION_OBS_PAGES_PER_POLL = 4

    def test_parse_watched_stations_supports_alias_and_bare_ids(self):
        self.assertEqual(
            exp.parse_watched_stations("alpha=PWS-EXAMPLE-01, PWS-EXAMPLE-02"),
            [("alpha", "PWS-EXAMPLE-01"), ("PWS-EXAMPLE-02", "PWS-EXAMPLE-02")],
        )
        self.assertEqual(exp.parse_watched_stations(""), [])
        with self.assertRaises(ValueError):
            exp.parse_watched_stations("bad alias=PWS-1")
        with self.assertRaises(ValueError):
            exp.parse_watched_stations("dup=PWS-1,dup=PWS-2")

    def test_collect_stations_reads_chain_observations_incrementally(self):
        routes = {
            f"{N}/blockchain": (200, {"data": {"height": 200}}),
            f"{N}/transactions/station/registrations/PWS-EXAMPLE-01": (
                200,
                {"station_id": "PWS-EXAMPLE-01", "is_active": True},
            ),
            f"{N}/transactions/contributions/PWS-EXAMPLE-01/observations?after=190&limit=100": (
                200,
                {
                    "ok": True,
                    "data": {
                        "items": [
                            {"commit_id": "c1", "station_id": "PWS-EXAMPLE-01", "height": 195, "observed_at": 1700000100},
                            {"commit_id": "c2", "station_id": "PWS-EXAMPLE-01", "height": 199, "observed_at": 1700000400},
                        ],
                        "next_after": 200,
                        "has_more": False,
                    },
                },
            ),
            f"{N}/transactions/station/registrations/PWS-EXAMPLE-02": (404, {"error": {"code": "NOT_FOUND"}}),
            f"{N}/transactions/contributions/PWS-EXAMPLE-02/observations?after=190&limit=100": (
                200,
                {"ok": True, "data": {"items": [], "next_after": 200, "has_more": False}},
            ),
        }
        e = exp.Exporter([], get=Fake(routes), stations=[("alpha", "PWS-EXAMPLE-01"), ("beta", "PWS-EXAMPLE-02")])
        v = values("\n".join(e.collect_stations("t")))
        self.assertEqual(v["wrfcoin_chain_ops_exporter_watched_stations_total"], 2)
        self.assertEqual(v['wrfcoin_station_registered_active{station="alpha"}'], 1)
        self.assertEqual(v['wrfcoin_station_last_onchain_reading_timestamp_seconds{station="alpha"}'], 1700000400)
        self.assertEqual(v['wrfcoin_station_last_onchain_reading_height{station="alpha"}'], 199)
        self.assertEqual(v['wrfcoin_station_onchain_scan_lag_blocks{station="alpha"}'], 0)
        self.assertEqual(v['wrfcoin_station_registered_active{station="beta"}'], 0)
        self.assertEqual(v['wrfcoin_station_last_onchain_reading_timestamp_seconds{station="beta"}'], 0)

        # Next poll advances incrementally from 200 -> 203.
        routes2 = {
            f"{N}/blockchain": (200, {"data": {"height": 203}}),
            f"{N}/transactions/station/registrations/PWS-EXAMPLE-01": (
                200,
                {"station_id": "PWS-EXAMPLE-01", "is_active": True},
            ),
            f"{N}/transactions/contributions/PWS-EXAMPLE-01/observations?after=200&limit=100": (
                200,
                {
                    "ok": True,
                    "data": {
                        "items": [{"commit_id": "c3", "station_id": "PWS-EXAMPLE-01", "height": 202, "observed_at": 1700000700}],
                        "next_after": 203,
                        "has_more": False,
                    },
                },
            ),
            f"{N}/transactions/station/registrations/PWS-EXAMPLE-02": (404, {"error": {"code": "NOT_FOUND"}}),
            f"{N}/transactions/contributions/PWS-EXAMPLE-02/observations?after=200&limit=100": (
                200,
                {"ok": True, "data": {"items": [], "next_after": 203, "has_more": False}},
            ),
        }
        e.get = Fake(routes2)
        v2 = values("\n".join(e.collect_stations("t")))
        self.assertEqual(v2['wrfcoin_station_last_onchain_reading_timestamp_seconds{station="alpha"}'], 1700000700)
        self.assertEqual(v2['wrfcoin_station_last_onchain_reading_height{station="alpha"}'], 202)
        self.assertIn(f"{N}/transactions/contributions/PWS-EXAMPLE-01/observations?after=200&limit=100", e.get.calls)

    def test_collect_stations_reports_scan_lag_when_page_budget_hit(self):
        exp.MAX_STATION_OBS_PAGES_PER_POLL = 1
        routes = {
            f"{N}/blockchain": (200, {"data": {"height": 200}}),
            f"{N}/transactions/station/registrations/PWS-EXAMPLE-01": (
                200,
                {"station_id": "PWS-EXAMPLE-01", "is_active": True},
            ),
            f"{N}/transactions/contributions/PWS-EXAMPLE-01/observations?after=190&limit=100": (
                200,
                {"ok": True, "data": {"items": [], "next_after": 195, "has_more": True}},
            ),
        }
        e = exp.Exporter([], get=Fake(routes), stations=[("alpha", "PWS-EXAMPLE-01")])
        v = values("\n".join(e.collect_stations("t")))
        self.assertEqual(v['wrfcoin_station_onchain_scan_lag_blocks{station="alpha"}'], 5)

    def test_collect_stations_empty_is_healthy_zero(self):
        v = values("\n".join(exp.Exporter([], get=Fake({})).collect_stations("t")))
        self.assertEqual(v["wrfcoin_chain_ops_exporter_watched_stations_total"], 0)


PEER_WS, PEER_MANGO, PEER_OTHER = ("12D3KooW" + c * 44 for c in "ABC")


class ProducerReportsTest(unittest.TestCase):
    """Log lines in the node's recorded shape (made-up ids and hashes), as Loki returns them."""
    NOW = 1_000_000.0

    @staticmethod
    def h(height, chain="a"):
        return f"{ord(chain):02x}" + f"{height:062x}"

    def line(self, peer, height, ago, chain="a", root=None, ansi=False):
        root = self.h(height, "f") if root is None else root
        text = f"P2P peer {peer} chain status: height={height} tip={self.h(height, chain)} state_root={root}"
        head = "2026-12-22T21:00:00.000Z INFO launch_api::p2p_events: "
        if ansi:
            head = "\x1b[2m2026-12-22T21:00:00.000Z\x1b[0m \x1b[32m INFO\x1b[0m \x1b[2mlaunch_api\x1b[0m: "
            text = text.replace("height=", "\x1b[3mheight\x1b[0m=") + "\x1b[0m"
        return [str(int((self.NOW - ago) * 1e9)), head + text]

    def own_line(self, height, ago=30, chain="a", root=None):
        """What the node logs for a block it takes from a peer: the root it computed itself."""
        return [str(int((self.NOW - ago) * 1e9)), "2026-12-22T21:00:00.000Z INFO launch_api::p2p_events: Accepted P2P block "
                f"height={height} hash={self.h(height, chain)} txs=1 transitions=67 state_root={root or self.h(height, 'f')}"]

    def run_check(self, lines, tip=200, own=None, streams=None, status=200, body=None, own_lines=True):
        # Like a running node: its block answer has no state root, its log has one for each block it took from a peer.
        if lines is not None and own_lines:
            lines = lines + [self.own_line(h) for h in range(tip - 20, tip + 1)]
        body = body or {"status": "success", "data": {"resultType": "streams",
                        "result": streams or [{"stream": {}, "values": lines}]}}
        self.urls = []

        def get(url, token=None):
            self.urls.append((url, token))
            return status, body
        e = exp.Exporter([], get=get, clock=lambda: self.NOW, producer_peers=[("ws", PEER_WS), ("mango", PEER_MANGO)], producer_local="n5")
        for height in range(tip - 95, tip + 1):
            e.live_blocks[height] = (self.h(height), self.NOW, None, frozenset())
            e.live_roots[height] = None
        for height, (block_hash, root) in (own or {}).items():
            e.live_blocks[height] = (block_hash, self.NOW, None, frozenset()); e.live_roots[height] = root
        return values("\n".join(e.collect_producer_reports("")))

    def both(self, height=200, ago=20, **kw):
        return [self.line(PEER_WS, height, ago, **kw), self.line(PEER_MANGO, height, ago)]

    def pair(self, out, kind, a="n5", b="ws"):
        return out.get(f'wrfcoin_producer_report_{kind}_mismatch{{producer="{a}",other="{b}"}}')

    def test_agreement_with_and_without_colour_codes(self):
        for ansi in (False, True):
            out = self.run_check(self.both(ansi=ansi))
            for a, b in (("n5", "ws"), ("n5", "mango"), ("ws", "mango")):
                self.assertEqual((self.pair(out, "state", a, b), self.pair(out, "block", a, b)), (0, 0))
            self.assertEqual(out['wrfcoin_producer_report_comparable{producer="ws"}'], 1)
            self.assertEqual(out['wrfcoin_producer_report_behind_blocks{producer="ws"}'], 0)

    def test_same_block_with_another_state_root_names_the_producer(self):
        out = self.run_check(self.both(root="e" * 64))
        self.assertEqual(self.pair(out, "state"), 1)
        self.assertEqual(self.pair(out, "block"), 0)
        self.assertEqual(self.pair(out, "state", "n5", "mango"), 0)

    def test_fork_at_the_same_height(self):
        out = self.run_check(self.both(chain="b", root="e" * 64))
        self.assertEqual((self.pair(out, "block"), self.pair(out, "state")), (1, None))   # another block has another state: one verdict

    def test_two_other_producers_are_compared_at_a_height_this_node_lacks(self):
        out = self.run_check([self.line(PEER_WS, 202, 5, root="e" * 64), self.line(PEER_MANGO, 202, 5)])
        self.assertEqual(self.pair(out, "state", "ws", "mango"), 1)
        self.assertIsNone(self.pair(out, "state"))

    def test_a_one_block_race_is_settled_by_the_next_height(self):
        lines = [self.line(PEER_WS, 199, 100, chain="b", root="e" * 64), self.line(PEER_WS, 200, 10), self.line(PEER_MANGO, 200, 10)]
        self.assertEqual(self.pair(self.run_check(lines), "block"), 0)

    def test_a_producer_that_reorganised_is_judged_by_its_newest_report(self):
        lines = [self.line(PEER_WS, 200, 60, chain="b", root="e" * 64), self.line(PEER_WS, 200, 5), self.line(PEER_MANGO, 200, 5)]
        self.assertEqual(self.pair(self.run_check(lines), "state"), 0)

    def test_a_rollback_to_a_lower_height_replaces_the_dropped_block(self):
        lines = [self.line(PEER_WS, 200, 90, chain="b", root="e" * 64), self.line(PEER_WS, 180, 5), self.line(PEER_MANGO, 200, 5)]
        out = self.run_check(lines)
        self.assertEqual((self.pair(out, "state"), self.pair(out, "block")), (0, 0))
        self.assertIsNone(self.pair(out, "state", "ws", "mango"))   # they share no height any more

    def test_lag_is_not_a_disagreement(self):
        out = self.run_check([self.line(PEER_WS, 185, 10), self.line(PEER_MANGO, 200, 10)])
        self.assertEqual(self.pair(out, "state"), 0)
        self.assertEqual(out['wrfcoin_producer_report_behind_blocks{producer="ws"}'], 15)

    def test_an_old_report_is_silence_not_agreement(self):
        out = self.run_check([self.line(PEER_WS, 190, 1000, chain="b"), self.line(PEER_MANGO, 200, 10)])
        self.assertEqual(out['wrfcoin_producer_report_age_seconds{producer="ws"}'], 1000)
        self.assertEqual(out['wrfcoin_producer_report_comparable{producer="ws"}'], 0)
        self.assertIsNone(self.pair(out, "state"))

    def test_never_heard_and_empty_log_read_as_blind(self):
        out = self.run_check([], own_lines=False)
        for alias in ("ws", "mango"):
            self.assertEqual(out[f'wrfcoin_producer_report_age_seconds{{producer="{alias}"}}'], exp.REPORT_WINDOW_SECS)
            self.assertEqual(out[f'wrfcoin_producer_report_comparable{{producer="{alias}"}}'], 0)

    def test_missing_state_root_gives_no_verdict_and_is_not_comparable(self):
        out = self.run_check(self.both(root="0" * 64))
        self.assertIsNone(self.pair(out, "state"))
        self.assertEqual(self.pair(out, "block"), 0)
        self.assertEqual(out['wrfcoin_producer_report_comparable{producer="ws"}'], 0)

    def test_one_silent_producer_leaves_the_other_comparable(self):
        for own_lines in (True, False):      # also when this node has no root of its own
            out = self.run_check([self.line(PEER_MANGO, 200, 10)], own_lines=own_lines)
            self.assertEqual(out['wrfcoin_producer_report_comparable{producer="mango"}'], 1)
            self.assertEqual(out['wrfcoin_producer_report_comparable{producer="ws"}'], 0)
            self.assertEqual(self.pair(out, "block", "n5", "mango"), 0)

    def test_a_producer_that_stops_sending_roots_is_not_comparable_at_once(self):
        out = self.run_check([self.line(PEER_WS, 199, 90), self.line(PEER_WS, 200, 10, root="0" * 64), self.line(PEER_MANGO, 200, 10)])
        self.assertEqual(out['wrfcoin_producer_report_comparable{producer="ws"}'], 0)

    def test_without_an_own_root_only_the_others_get_a_state_verdict(self):
        out = self.run_check(self.both(root="e" * 64), own_lines=False)
        self.assertIsNone(self.pair(out, "state"))
        self.assertEqual((self.pair(out, "block"), self.pair(out, "state", "ws", "mango")), (0, 1))
        self.assertEqual(out["wrfcoin_producer_report_own_roots"], 0)

    def test_an_own_block_has_no_logged_root_so_the_state_is_compared_one_block_earlier(self):
        lines = [self.line(p, h, 10, root=r) for p in (PEER_WS, PEER_MANGO) for h, r in ((200, None), (199, "e" * 64 if p == PEER_WS else None))]
        out = self.run_check(lines + [self.own_line(199)], own_lines=False)
        self.assertEqual((self.pair(out, "state"), self.pair(out, "block"), self.pair(out, "state", "n5", "mango")), (1, 0, 0))
        self.assertEqual(out["wrfcoin_producer_report_own_roots"], 1)

    def test_a_logged_root_of_a_replaced_block_is_not_used(self):
        out = self.run_check(self.both() + [self.own_line(200, chain="b", root="e" * 64)], own_lines=False)
        self.assertIsNone(self.pair(out, "state"))

    def test_an_own_state_that_differs_from_both_is_named(self):
        out = self.run_check(self.both() + [self.own_line(200, root="e" * 64)], own_lines=False)
        self.assertEqual((self.pair(out, "state"), self.pair(out, "state", "n5", "mango"), self.pair(out, "state", "ws", "mango")), (1, 1, 0))

    def age(self, out, alias="ws"):
        return out[f'wrfcoin_producer_state_compared_age_seconds{{producer="{alias}"}}']

    def test_without_own_roots_agreeing_producers_show_a_growing_gap(self):
        out = self.run_check(self.both(), own_lines=False)
        for alias in ("ws", "mango"):
            self.assertEqual(out[f'wrfcoin_producer_report_comparable{{producer="{alias}"}}'], 1)
            self.assertEqual(self.age(out, alias), exp.REPORT_WINDOW_SECS)
        self.assertEqual(self.age(self.run_check(self.both())), 30)   # the older of the two lines counts

    def test_roots_at_heights_that_never_meet_are_a_gap_until_they_do(self):
        lines = [self.line(p, 200, 10) for p in (PEER_WS, PEER_MANGO)] + [self.own_line(199, ago=90)]
        self.assertEqual(self.age(self.run_check(lines, own_lines=False)), exp.REPORT_WINDOW_SECS)
        out = self.run_check(lines + [self.line(PEER_WS, 199, 88)], own_lines=False)
        self.assertEqual((self.age(out), self.age(out, "mango")), (90, exp.REPORT_WINDOW_SECS))

    def test_a_settled_fork_is_forgotten_even_if_the_next_own_root_is_unknown(self):
        # at 199 ws was on another block; at 200, which this node made itself, it agrees again
        lines = [self.line(PEER_WS, 199, 100, chain="b", root="e" * 64), self.line(PEER_WS, 200, 10),
                 self.line(PEER_MANGO, 199, 100), self.line(PEER_MANGO, 200, 10), self.own_line(199, ago=100)]
        for later in (0, 60, 120, 240):
            out = self.run_check([[str(int(stamp) - int(later * 1e9)), text] for stamp, text in lines], own_lines=False)
            self.assertEqual(self.pair(out, "block"), 0)
            self.assertNotEqual(self.pair(out, "state"), 1, f"{later} s later")
            self.assertEqual(self.pair(out, "state", "n5", "mango"), 0)

    def test_the_same_block_with_another_root_still_counts_when_the_next_root_is_unknown(self):
        lines = [self.line(PEER_WS, 199, 100, root="e" * 64), self.line(PEER_WS, 200, 10), self.own_line(199, ago=100)]
        out = self.run_check(lines, own_lines=False)
        self.assertEqual((self.pair(out, "block"), self.pair(out, "state")), (0, 1))
        self.assertEqual(out['wrfcoin_producer_report_state_height{producer="n5",other="ws"}'], 199)

    def test_an_old_root_is_no_verdict(self):
        old = exp.ROOT_FRESH_SECS + 5
        lines = [self.line(PEER_WS, 180, old, root="e" * 64), self.line(PEER_WS, 200, 10), self.own_line(180, ago=old)]
        out = self.run_check(lines, own_lines=False)
        self.assertIsNone(self.pair(out, "state"))
        self.assertEqual(self.age(out), old)

    def test_a_truncated_own_line_is_ignored(self):
        cut = self.own_line(200, root="e" * 64); cut[1] = cut[1][:-3]
        self.assertIsNone(self.pair(self.run_check(self.both() + [cut], own_lines=False), "state"))

    def test_reconnect_and_rotated_log_streams_are_merged(self):
        old = [self.line(PEER_WS, 198, 170), ["1", "P2P peer disconnected: " + PEER_WS]]
        new = [self.line(PEER_WS, 200, 9), self.line(PEER_MANGO, 200, 9), self.line(PEER_WS, 198, 170), self.own_line(200)]
        out = self.run_check(None, streams=[{"stream": {"filename": "a"}, "values": old}, {"stream": {"filename": "b"}, "values": new}])
        self.assertEqual(out['wrfcoin_producer_report_height{producer="ws"}'], 200)
        self.assertEqual(self.pair(out, "state"), 0)

    def test_other_peers_and_malformed_lines_are_ignored(self):
        good = self.both()
        bad = self.line(PEER_OTHER, 200, 1, chain="b", root="e" * 64)
        cut = self.line(PEER_WS, 200, 1, root="e" * 64); cut[1] = cut[1][:-10]
        tail = self.line(PEER_WS, 200, 1, root="e" * 64); tail[1] += " extra"
        out = self.run_check(good + [bad, cut, tail])
        self.assertEqual(self.pair(out, "state"), 0)
        self.assertFalse(any(PEER_OTHER in k or PEER_WS in k for k in out), "a peer id reached a label")

    def test_log_store_trouble_raises(self):
        for status, body in ((500, None), (200, {"data": {}}), (200, {"data": {"resultType": "matrix", "result": []}})):
            with self.assertRaises(exp.CollectError):
                self.run_check([], status=status, body=body or {"x": 1})

    def test_one_log_query_no_node_read_and_no_token(self):
        self.run_check(self.both())
        self.assertEqual(len(self.urls), 1)
        self.assertTrue(self.urls[0][0].startswith(exp.LOKI_URL + "/loki/api/v1/query_range?"))
        self.assertIsNone(self.urls[0][1])

    def test_the_log_query_asks_for_both_kinds_of_line(self):
        self.run_check(self.both())
        query = exp.urllib.parse.parse_qs(self.urls[0][0].split("?", 1)[1])["query"][0]
        wanted = re.compile(re.search(r'\|~ "(.*)"$', query)[1])
        for line, hit in ((self.line(PEER_WS, 200, 1), True), (self.own_line(200), True), (self.line(PEER_OTHER, 200, 1), False)):
            self.assertEqual(bool(wanted.search(line[1])), hit)

    def test_no_own_blocks_yet_raises(self):
        e = exp.Exporter([], get=lambda *_: (200, {}), clock=lambda: self.NOW, producer_peers=[("ws", PEER_WS)], producer_local="n5")
        with self.assertRaises(exp.CollectError):
            e.collect_producer_reports("")

    def test_a_state_root_in_the_block_answer_is_used_when_there_is_one(self):
        e = exp.Exporter([], get=lambda *_: (200, {"data": {"hash": "0x" + "1" * 64, "timestamp": 5, "metadata": {"state_root": "AB" * 32}}}))
        e._read_block(7, "")
        self.assertEqual(e.live_roots[7], "ab" * 32)


# -- chain liveness (tip age, producer turns, station readings) ------------------------------------
PK_A, PK_B, PK_C = "aa" * 32, "bb" * 32, "cc" * 32
ST_1, ST_2 = "0x" + "11" * 20, "0x" + "22" * 20
T0 = 1_767_000_000  # block 1's timestamp in these fixtures; 77 s per block like chain 888


def live_block(h, producer=PK_A, readers=(), ts=None, ts_form="iso"):
    ts = T0 + 77 * (h - 1) if ts is None else ts
    stamp = {"iso": datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z"),
             "secs": ts, "ms": ts * 1000}[ts_form]
    txs = [{"sender": "0x" + "00" * 20, "type": "Coinbase"}]
    txs += [{"sender": r.upper().replace("0X", "0x"), "type": "ContributionReveal"} for r in readers]
    txs += [{"sender": "0x" + "99" * 20, "type": "ContributionCommit"}]  # a commit is not a reading
    return 200, {"ok": True, "data": {"height": h, "hash": f"{h:064x}", "timestamp": stamp,
                                      "producer_pubkey": list(bytes.fromhex(producer)), "transactions": txs}}


def live_routes(tip, producer_of=lambda h: (PK_A, PK_B, PK_C)[h % 3], readers_of=lambda h: (), **kw):
    routes = {f"{N}/blockchain": (200, {"ok": True, "data": {"height": tip}})}
    for h in range(1, tip + 1):
        routes[f"{N}/chain/block/{h}"] = live_block(h, producer_of(h), readers_of(h), **kw)
    return routes


class LivenessTest(unittest.TestCase):
    roster = [("a", PK_A), ("b", PK_B), ("c", PK_C)]
    stations = [("one", ST_1), ("two", ST_2)]

    def setUp(self):
        self._saved = (exp.LOOKBACK, exp.MAX_LIVE_READS)
        exp.LOOKBACK, exp.MAX_LIVE_READS = 48, 100

    def tearDown(self):
        exp.LOOKBACK, exp.MAX_LIVE_READS = self._saved

    def run_live(self, routes, e=None):
        e = e or exp.Exporter([], get=Fake(routes), roster=self.roster, watch_accounts=self.stations)
        return e, values("\n".join(e.collect_liveness("t")))

    def chain(self, tip, forked_from=None, seen=None):
        """A linked chain; from `forked_from` on every block is another one."""
        block_id = lambda h: f"{h + (1 << 200 if forked_from and h >= forked_from else 0):064x}"

        def get(url, token=None):
            if url.endswith("/blockchain"):
                return 200, {"data": {"height": tip}}
            h = int(url.rsplit("/", 1)[1])
            if seen is not None:
                seen.append(h)
            return 200, {"data": {"hash": block_id(h), "prev_block_hash": block_id(h - 1), "timestamp": 1000 + h, "producer_pubkey": PK_A}}
        return get, block_id

    def test_replaced_blocks_below_the_tip_are_read_again(self):
        get, _ = self.chain(100)
        e = exp.Exporter([], get=get); e.collect_liveness("t")
        seen = []
        e.get, new_id = self.chain(101, forked_from=97, seen=seen)
        out = values("\n".join(e.collect_liveness("t")))
        self.assertEqual({h: e.live_blocks[h][0] for h in range(95, 102)}, {h: new_id(h) for h in range(95, 102)})
        self.assertEqual(sorted(seen), [97, 98, 99, 100, 101])
        self.assertEqual(out["wrfcoin_chain_liveness_window_complete"], 1)
        seen.clear(); e.collect_liveness("t")
        self.assertEqual(seen, [101])       # a linked chain costs no extra read

    def test_a_long_replacement_stays_inside_the_read_budget(self):
        get, _ = self.chain(100)
        e = exp.Exporter([], get=get); e.collect_liveness("t")
        exp.MAX_LIVE_READS = 10
        seen = []
        e.get, new_id = self.chain(100, forked_from=80, seen=seen)
        out = values("\n".join(e.collect_liveness("t")))
        self.assertEqual((len(seen), out["wrfcoin_chain_liveness_window_complete"]), (10, 0))
        for _ in range(3):
            out = values("\n".join(e.collect_liveness("t")))
        self.assertEqual(out["wrfcoin_chain_liveness_window_complete"], 1)
        self.assertTrue(all(v[0] == new_id(h) for h, v in e.live_blocks.items()))

    def test_tip_timestamp_and_window(self):
        for form in ("iso", "secs", "ms"):
            _, v = self.run_live(live_routes(100, ts_form=form))
            self.assertEqual(v["wrfcoin_chain_tip_height"], 100)
            self.assertEqual(v["wrfcoin_chain_tip_timestamp_seconds"], T0 + 77 * 99, form)
            self.assertEqual(v["wrfcoin_chain_liveness_window_blocks"], 48)
            self.assertEqual(v["wrfcoin_chain_liveness_window_complete"], 1)
            self.assertEqual(v["wrfcoin_chain_liveness_window_start_timestamp_seconds"], T0 + 77 * 52)

    def test_rotating_producers_have_missed_no_turns(self):
        _, v = self.run_live(live_routes(100))
        for alias in ("a", "b", "c"):
            self.assertEqual(v[f'wrfcoin_chain_producer_seen_in_window{{producer="{alias}"}}'], 1)
            self.assertEqual(v[f'wrfcoin_chain_producer_missed_turns{{producer="{alias}"}}'], 0)
        self.assertEqual(v["wrfcoin_chain_producer_roster_size"], 3)

    def test_producer_whose_signer_stopped_shows_missed_turns(self):
        # c (h % 3 == 2) last made h86; others cover its turns from then on.
        def producer(h):
            p = (PK_A, PK_B, PK_C)[h % 3]
            return PK_A if p == PK_C and h > 86 else p
        _, v = self.run_live(live_routes(100, producer_of=producer))
        self.assertEqual(v['wrfcoin_chain_producer_last_block_height{producer="c"}'], 86)
        self.assertEqual(v['wrfcoin_chain_producer_blocks_since_last{producer="c"}'], 14)
        self.assertEqual(v['wrfcoin_chain_producer_missed_turns{producer="c"}'], 4)
        self.assertEqual(v['wrfcoin_chain_producer_missed_turns{producer="a"}'], 0)

    def test_producer_absent_from_whole_window(self):
        _, v = self.run_live(live_routes(100, producer_of=lambda h: PK_A))
        self.assertEqual(v['wrfcoin_chain_producer_seen_in_window{producer="b"}'], 0)
        self.assertEqual(v['wrfcoin_chain_producer_blocks_since_last{producer="b"}'], 48)
        self.assertNotIn('wrfcoin_chain_producer_last_block_height{producer="b"}', v)

    def test_station_reading_age_is_chain_time(self):
        # station one revealed at h90, station two never; tip h100.
        _, v = self.run_live(live_routes(100, readers_of=lambda h: (ST_1,) if h == 90 else ()))
        self.assertEqual(v['wrfcoin_chain_station_reading_age_seconds{station="one"}'], 77 * 10)
        self.assertEqual(v['wrfcoin_chain_station_seen_in_window{station="one"}'], 1)
        # unseen: at least the whole window (tip ts - first window block ts)
        self.assertEqual(v['wrfcoin_chain_station_reading_age_seconds{station="two"}'], 77 * 47)
        self.assertEqual(v['wrfcoin_chain_station_seen_in_window{station="two"}'], 0)
        self.assertEqual(v["wrfcoin_chain_reading_age_seconds"], 77 * 10)
        self.assertEqual(v["wrfcoin_chain_reading_senders_in_window"], 1)

    def test_commit_alone_is_not_a_reading(self):
        _, v = self.run_live(live_routes(100))
        self.assertEqual(v["wrfcoin_chain_reading_seen_in_window"], 0)
        self.assertEqual(v["wrfcoin_chain_reading_senders_in_window"], 0)

    def test_incomplete_window_serves_no_verdicts(self):
        exp.MAX_LIVE_READS = 10
        e, v = self.run_live(live_routes(100))
        self.assertEqual(v["wrfcoin_chain_liveness_window_complete"], 0)
        self.assertEqual(v["wrfcoin_chain_liveness_window_blocks"], 10)
        self.assertFalse([k for k in v if "producer" in k or "station" in k or "reading" in k])
        # The window fills over later polls, newest first, and each block is read once.
        # Each later poll re-reads the tip (1) and fills 9 more: 10 + 9 * 4 = 46 < 48, then complete.
        for _ in range(4):
            e, v = self.run_live(None, e)
        self.assertEqual(v["wrfcoin_chain_liveness_window_complete"], 0)
        e, v = self.run_live(None, e)
        self.assertEqual(v["wrfcoin_chain_liveness_window_complete"], 1)
        reads = [u for u in e.get.calls if "/chain/block/" in u]
        self.assertEqual(len(reads), 48 + 5)  # every height once, plus the tip re-read on each later poll
        self.assertEqual(len(set(reads)), 48)

    def test_window_slides_and_drops_old_blocks(self):
        e, _ = self.run_live(live_routes(100))
        e.get = Fake(live_routes(101))
        _, v = self.run_live(None, e)
        self.assertEqual(min(e.live_blocks), 54)
        self.assertEqual(max(e.live_blocks), 101)
        self.assertEqual([u for u in e.get.calls if "/chain/block/" in u], [f"{N}/chain/block/101"])

    def test_bad_block_raises(self):
        routes = live_routes(100)
        routes[f"{N}/chain/block/100"] = (200, {"ok": True, "data": {"height": 100, "transactions": []}})
        with self.assertRaises(exp.CollectError):
            self.run_live(routes)

    def test_no_roster_no_stations_still_serves_tip_and_any_reading(self):
        e = exp.Exporter([], get=Fake(live_routes(100)))
        v = values("\n".join(e.collect_liveness("t")))
        self.assertIn("wrfcoin_chain_tip_timestamp_seconds", v)
        self.assertIn("wrfcoin_chain_reading_age_seconds", v)
        self.assertFalse([k for k in v if "producer" in k or "station" in k])

    def test_parsers(self):
        self.assertEqual(exp.parse_roster(f"a={PK_A.upper()}"), [("a", PK_A)])
        self.assertEqual(exp.parse_station_accounts(f"one={ST_1.upper().replace('0X', '0x')}"), [("one", ST_1)])
        for bad in ("a=xyz", f"a={PK_A},a={PK_B}", f"a={PK_A},b={PK_A}", f"bad alias={PK_A}"):
            with self.assertRaises(ValueError):
                exp.parse_roster(bad)
        with self.assertRaises(ValueError):
            exp.parse_station_accounts("one=0x1234")


class ChecksSelectionTest(unittest.TestCase):
    def test_liveness_only_instance_serves_only_liveness(self):
        os.environ["EXPORTER_CHECKS"] = "liveness"
        try:
            mod = importlib.util.module_from_spec(SPEC)
            SPEC.loader.exec_module(mod)
        finally:
            del os.environ["EXPORTER_CHECKS"]
        self.assertEqual(mod.CHECKS, ("liveness",))
        e = mod.Exporter([], get=Fake(live_routes(60)))
        e.poll_once()  # no token file: counts an error for liveness only
        text = e.render()
        self.assertIn('check="liveness"', text)
        self.assertNotIn('check="node_pay"', text)
        self.assertNotIn('check="index"', text)

    def test_default_has_no_liveness(self):
        os.environ.pop("EXPORTER_CHECKS", None)
        mod = importlib.util.module_from_spec(SPEC)
        SPEC.loader.exec_module(mod)
        self.assertEqual(mod.CHECKS, ("node_pay", "index", "stations"))
        e = mod.Exporter([], get=Fake(live_routes(60)))
        e.poll_once()
        self.assertNotIn('check="liveness"', e.render())
        self.assertNotIn("wrfcoin_chain_tip", e.render())


class CollectorPathEvidenceTest(unittest.TestCase):
    """Two synthetic committed observations, including a shared submitter."""
    CUT = 'af'*32
    WATCH = 'A=synthetic-left,B=synthetic-right'

    def routes(self, a=850,b=70):
        tip=100
        now=T0+77*99
        routes=live_routes(tip,readers_of=lambda h:(ST_1,) if h==99 else ())
        routes[N+'/network/info']=(200,{'chain_id':'111','network_id':'mainnet',
            'chain_height':tip,'genesis_hash':'0x'+self.CUT,'sync_status':'synced'})
        for name,lag in [('synthetic-left',a),('synthetic-right',b)]:
            url=f'{N}/transactions/contributions/{name}/observations?after=68&offset=0&limit=100'
            items=[] if lag is None else [{'observed_at':now-lag,'station_id':name,
                'commit_id':('01' if name.endswith('left') else '02')*32,
                'provenance_class':'real','height':tip-lag//77}]
            routes[url]=(200,{'ok':True,'data':{'chain_height':tip,'state_tip':f'{tip:064x}',
                'next_after':tip,'next_offset':0,'has_more':False,'items':items}})
        return routes

    def load(self,routes):
        return exp.Exporter([],get=Fake(routes),clock=lambda:T0+77*99,
            collector_paths=exp.parse_collector_paths(self.WATCH,self.CUT))

    def test_shared_sender_cannot_keep_a_silent_path_green(self):
        for a,b in [(850,70),(70,850),(1140,1200),(60,20)]:
            e=self.load(self.routes(a,b))
            text='\n'.join(e.collect_collector_paths('fixture'))
            self.assertNotIn('synthetic-',text)
            self.assertNotIn(ST_1,text)
            self.assertNotIn('fixture',text)
            v=values(text)
            self.assertEqual(v['wrfcoin_collector_reading_age_seconds{collector="A"}'],a)
            self.assertEqual(v['wrfcoin_collector_reading_age_seconds{collector="B"}'],b)
            self.assertEqual(v['wrfcoin_collector_coverage_ready'],1)
            self.assertLessEqual(len(e.get.calls),6)

    def test_path_without_a_reading_has_a_measured_lower_bound(self):
        v=values('\n'.join(self.load(self.routes(None,68)).collect_collector_paths('fixture')))
        self.assertEqual(v['wrfcoin_collector_reading_age_seconds{collector="A"}'],31*77)
        self.assertEqual(v['wrfcoin_collector_reading_seen{collector="A"}'],0)

    def test_both_explicit_bindings_and_the_cut_are_required(self):
        for spec in ['', 'A=synthetic-left','A=x,A=y','A=x,B=x','A=x,B=y,C=z','name=x,B=y',
                     'A=/,B=x','A=x,,B=y','A=x,B=y?','A=x,B=Y,X=other']:
            with self.assertRaises(ValueError) as err:
                exp.parse_collector_paths(spec,self.CUT)
            self.assertNotIn('synthetic-',str(err.exception))
        for bad in ['0'*64,'','invalid']:
            with self.assertRaises(ValueError):
                exp.parse_collector_paths(self.WATCH,bad)

    def test_no_tip_or_untrusted_projection_can_report_health(self):
        for change in [dict(chain_id='888'),dict(network_id='testnet'),dict(sync_status='syncing'),
                       dict(genesis_hash='0x'+'aa'*32),dict(chain_height=True)]:
            routes=self.routes()
            routes[N+'/network/info'][1].update(change)
            with self.assertRaises(exp.CollectError):
                self.load(routes).collect_collector_paths('fixture')
        for field,value in [('next_after',0),('has_more',True),('chain_height',101),('state_tip','aa'*32),
                ('items',None),('next_offset',1)]:
            routes=self.routes()
            url=next(k for k in routes if 'synthetic-left' in k)
            routes[url][1]['data'][field]=value
            with self.assertRaises(exp.CollectError):
                self.load(routes).collect_collector_paths('fixture')
        for field,value in [('station_id','synthetic-right'),('observed_at',T0+100000),
                ('height',-1),('height',101),('provenance_class','synthetic'),('commit_id',None)]:
            routes=self.routes()
            url=next(k for k in routes if 'synthetic-left' in k)
            routes[url][1]['data']['items'][0][field]=value
            with self.assertRaises(exp.CollectError):
                self.load(routes).collect_collector_paths('fixture')

    def test_no_url_or_station_id_in_error(self):
        e=self.load(self.routes())
        def fail(url,token):
            raise OSError('synthetic-left private fixture details '+url)
        e.get=fail
        with self.assertRaises(exp.CollectError) as exc:
            e.collect_collector_paths('fixture')
        self.assertNotIn('synthetic-',str(exc.exception))
        self.assertNotIn(N,str(exc.exception))

    def test_cursor_advances_across_a_busy_block_and_checks_complete_coverage(self):
        routes=self.routes()
        url=next(k for k in routes if 'synthetic-left' in k)
        original=routes[url]
        next_page=url.replace('after=68&offset=0', 'after=68&offset=20')
        routes[next_page]=original
        routes[url]=(200,{'ok':True,'data':{'chain_height':100,'state_tip':f'{100:064x}',
            'next_after':68,'next_offset':20,'has_more':True,'items':[]}})
        out=self.load(routes).collect_collector_paths('fixture')
        self.assertEqual(values('\n'.join(out))['wrfcoin_collector_reading_age_seconds{collector="A"}'],850)
        routes[next_page]=routes[url]
        with self.assertRaises(exp.CollectError):
            self.load(routes).collect_collector_paths('fixture')

    def test_prior_success_is_removed_on_inconsistent_or_missing_data(self):
        from unittest.mock import patch
        routes=self.routes()
        with patch.object(exp,'read_token',return_value='fixture'), patch.object(exp,'CHECKS',('collector_paths',)):
            e=self.load(routes)
            e.poll_once()
            self.assertIn('wrfcoin_collector_coverage_ready 1',e.render())
            routes[N+'/network/info'][1]['chain_id']='888'
            with patch.object(exp,'log') as send:
                e.poll_once()
                self.assertNotIn('synthetic-',str(send.call_args))
            self.assertNotIn('wrfcoin_collector_coverage_ready',e.render())
            self.assertNotIn('wrfcoin_collector_reading_age',e.render())
            self.assertIn('errors_total{check="collector_paths"} 1',e.render())


class ProducerPollBudgetTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.now = 1_000

    def budget(self):
        return exp.ProducerPollBudget(self.directory, lambda: self.now)

    def test_overlapping_polls_cannot_both_read(self):
        with self.budget().poll():
            with self.assertRaisesRegex(exp.CollectError, "already in progress"):
                with self.budget().poll():
                    self.fail("a second polling process acquired the budget")

    def test_completed_poll_budget_survives_restart_for_a_full_minute(self):
        with self.budget().poll():
            self.now += 10
        self.now = 1069.999
        with self.assertRaisesRegex(exp.CollectError, "cooling down"):
            with self.budget().poll():
                self.fail("restart spent a fresh read budget too early")
        self.now = 1070
        with self.budget().poll():
            pass

    def test_interrupted_poll_recovers_without_immediately_reading(self):
        budget = self.budget()
        with budget.poll():
            self.assertEqual(budget.state.read_text(), "running")
        budget.state.write_text("running")  # marker left after a killed poll
        with self.assertRaisesRegex(exp.CollectError, "after interruption"):
            with self.budget().poll():
                self.fail("an interrupted poll may have already sent all four reads")
        self.assertEqual(float(budget.state.read_text()), self.now)
        self.now += 60
        with self.budget().poll():
            pass

    def test_clock_reset_also_restarts_cooldown(self):
        with self.budget().poll():
            pass
        self.now = 10
        with self.assertRaisesRegex(exp.CollectError, "after clock reset"):
            with self.budget().poll():
                self.fail("a clock reset must not replenish the budget")
        self.now = 70
        with self.budget().poll():
            pass


class ProducerHealthTest(unittest.TestCase):
    nodes = [("alpha", "https://alpha.invalid"), ("beta", "https://beta.invalid"),
             ("gamma", "https://gamma.invalid")]
    roster = [("alpha", "aa" * 32), ("beta", "bb" * 32), ("gamma", "cc" * 32)]
    genesis = "dd" * 32

    def routes(self):
        routes = {}
        for (alias, origin), tip in zip(self.nodes, (104, 102, 103)):
            routes[origin + "/network/info"] = 200, {
                "chain_id": "888", "network_id": "testnet", "genesis_hash": "0x" + self.genesis,
                "chain_height": tip, "local_peer_id": f"fixture-peer-{alias}",
            }
            for height in (100, 101, 102):
                routes[origin + f"/chain/block/{height}"] = 200, {"data": {
                    "height": height, "hash": f"{height:064x}", "metadata": {"state_root": "ee" * 32},
                }}
            routes[origin + "/network/peers/sync"] = 200, {"peers": [
                {"banned": False, "advertised_height": 102, "advertisement_age_secs": 10},
                {"banned": False, "advertised_height": 101, "advertisement_age_secs": 25},
                {"banned": True, "advertised_height": 105, "advertisement_age_secs": 0},
            ]}
            routes[origin + "/chain/producers?limit=24"] = 200, {"data": {"blocks": [
                {"height": h, "hash": f"{h:064x}", "prev_block_hash": f"{h - 1:064x}",
                 "producer_pubkey": self.roster[h % len(self.roster)][1]}
                for h in range(tip - 23, tip + 1)
            ]}}
        return routes

    def exporter(self, routes, clock=lambda: 1_000, **kwargs):
        return exp.Exporter([], get=Fake(routes), clock=clock, roster=self.roster,
                            producer_nodes=self.nodes, producer_pin=self.genesis,
                            producer_budget=kwargs.pop("producer_budget", SimpleNamespace(poll=nullcontext)),
                            **kwargs)

    def collect(self, routes):
        return values("\n".join(self.exporter(routes).collect_producer_health("fixture")))

    def test_compares_a_shared_height_without_exporting_digests_or_peer_ids(self):
        exporter = self.exporter(self.routes())
        text = "\n".join(exporter.collect_producer_health("fixture"))
        result = values(text)
        self.assertEqual(result["wrfcoin_producer_monitor_compared_height"], 101)
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 0)
        self.assertEqual(result["wrfcoin_producer_monitor_root_mismatch"], 0)
        self.assertEqual(result['wrfcoin_producer_monitor_peer_data_age_seconds{producer="alpha"}'], 10)
        self.assertEqual(result['wrfcoin_producer_monitor_blocks_by_producer{producer="alpha"}'], 4)
        for alias, origin in self.nodes:
            self.assertLessEqual(sum(url.startswith(origin + "/") for url in exporter.get.calls), 4)
            self.assertNotIn(origin, text)
            self.assertNotIn(f"fixture-peer-{alias}", text)
        self.assertNotIn("ee" * 32, text)

    def test_disagreement_and_missing_root_are_distinct(self):
        for field, expected in [("hash", "hash_mismatch"), ("metadata", "root_mismatch")]:
            with self.subTest(field=field):
                routes = self.routes()
                block = routes[self.nodes[1][1] + "/chain/block/101"][1]["data"]
                block[field] = "ff" * 32 if field == "hash" else {"state_root": "ff" * 32}
                result = self.collect(routes)
                self.assertEqual(result["wrfcoin_producer_monitor_" + expected], 1)
                self.assertNotIn("wrfcoin_producer_monitor_window_blocks", result)
        routes = self.routes()
        del routes[self.nodes[1][1] + "/chain/block/101"][1]["data"]["metadata"]
        result = self.collect(routes)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="root"}'], 2)
        self.assertEqual(result["wrfcoin_producer_monitor_root_mismatch"], 0)
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 0)

    def test_bad_height_reduces_coverage_without_discarding_other_samples(self):
        from unittest.mock import patch

        routes = self.routes()
        with patch.object(exp, "read_token", return_value="fixture"), patch.object(exp, "CHECKS", ("producer_health",)):
            exporter = self.exporter(routes)
            exporter.poll_once()
            self.assertIn("wrfcoin_producer_monitor_compared_height 101", exporter.render())
            routes[self.nodes[1][1] + "/chain/block/101"][1]["data"]["height"] = 102
            exporter.poll_once()
            result = values(exporter.render())
            self.assertEqual(result["wrfcoin_producer_monitor_compared_height"], 101)
            self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="block_hash"}'], 2)

    def test_wrong_identity_does_not_count_toward_coverage(self):
        for field, invalid in (("genesis_hash", "ff" * 32), ("chain_id", "111")):
            with self.subTest(field=field):
                routes = self.routes()
                routes[self.nodes[1][1] + "/network/info"][1][field] = invalid
                result = self.collect(routes)
                self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="tip"}'], 2)
                self.assertNotIn('wrfcoin_producer_monitor_tip_height{producer="beta"}', result)

    def test_duplicate_peer_stops_discovery_and_does_not_count_as_independent(self):
        routes = self.routes()
        routes[self.nodes[1][1] + "/network/info"][1]["local_peer_id"] = "fixture-peer-alpha"
        exporter = self.exporter(routes)
        result = values("\n".join(exporter.collect_producer_health("fixture")))
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="tip"}'], 0)
        self.assertEqual(len(exporter.get.calls), 2)

    def test_one_unreachable_producer_does_not_mask_disagreement_or_peer_data(self):
        routes = self.routes()
        routes[self.nodes[1][1] + "/chain/block/100"][1]["data"]["hash"] = "ff" * 32
        exporter = self.exporter(routes)
        requests = exporter.get

        def get(url, token):
            if url.startswith(self.nodes[0][1] + "/"):
                raise TimeoutError("fixture reader timed out")
            return requests(url, token)

        exporter.get = get
        result = values("\n".join(exporter.collect_producer_health("fixture")))
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 1)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="block_hash"}'], 2)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="peer"}'], 2)
        self.assertEqual(result['wrfcoin_producer_monitor_peer_data_age_seconds{producer="gamma"}'], 10)

    def test_two_unreachable_producers_leave_a_single_reader_window(self):
        routes = self.routes()
        for _, origin in self.nodes[:2]:
            del routes[origin + "/network/info"]
        result = self.collect(routes)
        self.assertNotIn("wrfcoin_producer_monitor_hash_mismatch", result)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="window"}'], 1)
        self.assertEqual(result["wrfcoin_producer_monitor_window_blocks"], 12)

    def test_lagging_reader_cannot_hide_a_split_between_recent_views(self):
        routes = self.routes()
        (lagging, beta, gamma) = (origin for _, origin in self.nodes)
        routes[lagging + "/network/info"][1]["chain_height"] = 102
        for origin, digest in ((beta, "aa"), (gamma, "bb")):
            routes[origin + "/network/info"][1]["chain_height"] = 160
            routes[origin + "/chain/block/158"] = (200, {"data": {
                "height": 158, "hash": digest * 32, "metadata": {"state_root": digest * 32},
            }})

        exporter = self.exporter(routes)
        result = values("\n".join(exporter.collect_producer_health("fixture")))
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 1)
        self.assertEqual(result["wrfcoin_producer_monitor_root_mismatch"], 1)
        self.assertEqual(result["wrfcoin_producer_monitor_compared_height"], 158)
        self.assertEqual(result["wrfcoin_producer_monitor_lagging_producers"], 1)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="block_hash"}'], 2)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="root"}'], 2)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="peer"}'], 3)
        self.assertFalse(any(url.startswith(lagging + "/chain/") for url in exporter.get.calls))
        for _, origin in self.nodes:
            self.assertLessEqual(sum(url.startswith(origin + "/") for url in exporter.get.calls), 4)

    def lagging_window_probe(self, tip, *, forked=False):
        routes = self.routes()
        lagging, beta, gamma = (origin for _, origin in self.nodes)
        routes[lagging + "/network/info"][1]["chain_height"] = tip
        for origin in (beta, gamma):
            routes[origin + "/network/info"][1]["chain_height"] = 160
            routes[origin + "/chain/block/158"] = 200, {"data": {
                "height": 158, "hash": f"{158:064x}", "metadata": {"state_root": "ee" * 32},
            }}
            routes[origin + "/chain/producers?limit=24"] = 200, {"data": {"blocks": [
                {"height": h, "hash": f"{h:064x}", "prev_block_hash": f"{h - 1:064x}",
                 "producer_pubkey": self.roster[h % len(self.roster)][1]}
                for h in range(137, 161)
            ]}}
        sample = tip - 2
        routes[lagging + f"/chain/block/{sample}"] = 200, {"data": {
            "height": sample, "hash": "ff" * 32 if forked else f"{sample:064x}",
        }}
        exporter = self.exporter(routes)
        result = values("\n".join(exporter.collect_producer_health("fixture")))
        for origin in (beta, gamma):
            self.assertEqual(sum(url.startswith(origin + "/") for url in exporter.get.calls), 4)
        self.assertEqual(result["wrfcoin_producer_monitor_compared_height"], 158)
        return result, [url.removeprefix(lagging) for url in exporter.get.calls if url.startswith(lagging + "/")]

    def test_lagging_fork_raises_disagreement_within_leader_window(self):
        result, reads = self.lagging_window_probe(150, forked=True)
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 1)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="block_hash"}'], 3)
        self.assertEqual(reads, ["/network/info", "/network/peers/sync", "/chain/block/148"])

    def test_lagging_reader_on_same_chain_counts_as_covered(self):
        result, reads = self.lagging_window_probe(150)
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 0)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="block_hash"}'], 3)
        for signal in ("root", "window"):
            self.assertEqual(result[f'wrfcoin_producer_monitor_readable{{signal="{signal}"}}'], 2)
            self.assertEqual(result[f'wrfcoin_producer_monitor_lagging_hash_matches{{signal="{signal}"}}'], 1)
        self.assertLessEqual(len(reads), 4)

    def test_lagging_reader_outside_window_leaves_missing_coverage(self):
        result, reads = self.lagging_window_probe(130, forked=True)
        self.assertEqual(result["wrfcoin_producer_monitor_hash_mismatch"], 0)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="block_hash"}'], 2)
        self.assertEqual(result['wrfcoin_producer_monitor_lagging_hash_matches{signal="root"}'], 0)
        self.assertEqual(reads, ["/network/info", "/network/peers/sync"])

    def test_maintenance_expiry_fits_the_supported_retention_window(self):
        from unittest.mock import patch

        with patch.object(exp.time, "time", return_value=1_000):
            self.assertEqual(exp.parse_maintenance_until("87400"), 87_400)
            with self.assertRaisesRegex(ValueError, "24 hours"):
                exp.parse_maintenance_until("87401")

    def test_missing_auth_preserves_maintenance_and_zero_coverage(self):
        from unittest.mock import patch

        with patch.object(exp, "CHECKS", ("producer_health",)), patch.object(
                exp, "read_token", side_effect=exp.CollectError("fixture refusal")):
            exporter = self.exporter(self.routes(), producer_maintenance_until=1400)
            exporter.poll_once()
            result = values(exporter.render())
        self.assertEqual(result["wrfcoin_producer_monitor_maintenance_until_timestamp_seconds"], 1400)
        self.assertEqual(result["wrfcoin_producer_monitor_expected"], 3)
        self.assertEqual(result['wrfcoin_producer_monitor_readable{signal="peer"}'], 0)
        self.assertEqual(exporter.get.calls, [])

    def test_restarted_exporter_cannot_send_a_second_poll_in_same_minute(self):
        with tempfile.TemporaryDirectory() as directory:
            routes = self.routes()
            budget = exp.ProducerPollBudget(Path(directory), lambda: 1000)
            first = self.exporter(routes, producer_budget=budget)
            first.collect_producer_health("fixture")
            self.assertEqual(len(first.get.calls), 12)

            replacement = exp.ProducerPollBudget(Path(directory), lambda: 1059)
            second = self.exporter(routes, producer_budget=replacement)
            with self.assertRaisesRegex(exp.CollectError, "cooling down"):
                second.collect_producer_health("fixture")
            self.assertEqual(second.get.calls, [])

    def test_window_is_counted_only_when_linked_to_the_compared_anchor(self):
        routes = self.routes()
        for _, origin in self.nodes:
            blocks = routes[origin + "/chain/producers?limit=24"][1]["data"]["blocks"]
            for block in blocks:
                if block["height"] <= 101:
                    block["producer_pubkey"] = self.roster[0][1]
        result = self.collect(routes)
        self.assertEqual(result['wrfcoin_producer_monitor_blocks_by_producer{producer="alpha"}'], 12)
        for field in ("prev_block_hash", "producer_pubkey"):
            with self.subTest(field=field):
                routes = self.routes()
                for _, origin in self.nodes:
                    blocks = routes[origin + "/chain/producers?limit=24"][1]["data"]["blocks"]
                    next(block for block in blocks if block["height"] == 99)[field] = "ff" * 32
                self.assertNotIn("wrfcoin_producer_monitor_window_blocks", self.collect(routes))

    def test_stale_peer_snapshot_ages_and_a_lost_peer_read_stays_unknown(self):
        routes = self.routes()
        clock = [1_000]
        exporter = self.exporter(routes, clock=lambda: clock[0])
        collect = lambda: values("\n".join(exporter.collect_producer_health("fixture")))
        age = 'wrfcoin_producer_monitor_peer_data_age_seconds{producer="alpha"}'
        self.assertEqual(collect()[age], 10)
        clock[0] += 430
        self.assertEqual(collect()[age], 430)
        del routes[self.nodes[0][1] + "/network/peers/sync"]
        result = collect()
        self.assertNotIn(age, result)
        self.assertEqual(result["wrfcoin_producer_monitor_compared_height"], 101)

    def test_scope_requires_distinct_origins_and_the_full_roster(self):
        valid = ",".join(f"{alias}={origin}" for alias, origin in self.nodes)
        self.assertEqual(exp.parse_producer_nodes(valid, self.roster, self.genesis), self.nodes)
        for bad in (valid.split(",", 1)[1], valid.replace("gamma.invalid", "alpha.invalid:443"),
                    valid.replace("alpha.invalid", "reader@alpha.invalid")):
            with self.assertRaises(ValueError):
                exp.parse_producer_nodes(bad, self.roster, self.genesis)
        with self.assertRaises(ValueError):
            exp.parse_producer_nodes(valid, self.roster, "0" * 64)


if __name__ == "__main__":
    unittest.main()
