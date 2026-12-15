#!/usr/bin/env python3
"""testnet/alertmanager.yml: the outside heartbeats and stall inhibitions (2026-12).

- Watchdog and AlertDeliveryHealthy go ONLY to heartbeat-relay (two independent routes and receivers),
  never continue to the page receiver, and Alertmanager's config holds no outside URL or secret.
- One stall per chain: station and producer alerts are inhibited while ChainStalled/ChainTipStale fires
  for the same `chain` label.
- The renderer still produces the same critical webhook (it renders no heartbeat secret any more).
Offline: renders into a temp dir and parses the YAML.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
RENDER = ROOT / "testnet" / "render-alertmanager-config.sh"
TEMPLATE = ROOT / "testnet" / "alertmanager.yml"


def render(env_text: str = "") -> dict:
    with tempfile.TemporaryDirectory() as d:
        env, out = Path(d) / "env", Path(d) / "out.yml"
        env.write_text(env_text)
        subprocess.run(["bash", str(RENDER), "--env-file", str(env), "--template", str(TEMPLATE), "--output", str(out)],
                       check=True, capture_output=True, text=True, timeout=60)
        return yaml.safe_load(out.read_text())


def receiver(cfg: dict, name: str) -> dict:
    return next(r for r in cfg["receivers"] if r["name"] == name)


class HeartbeatRoutesTest(unittest.TestCase):
    def setUp(self):
        self.cfg = render()
        self.routes = self.cfg["route"]["routes"]

    def test_two_independent_heartbeat_routes_first_and_exclusive(self):
        first_two = self.routes[:2]
        self.assertEqual([r["matchers"] for r in first_two], [['alertname="Watchdog"'], ['alertname="AlertDeliveryHealthy"']])
        self.assertEqual([r["receiver"] for r in first_two], ["heartbeat-watchdog", "heartbeat-delivery"])
        for r in first_two:
            self.assertFalse(r.get("continue", False))  # never reach the page receiver
            self.assertEqual(r["repeat_interval"], "5m")

    def test_heartbeat_receivers_point_only_at_the_relay_via_slack(self):
        # Slack integration on purpose: page delivery must stay the ONLY `webhook` integration, so the
        # webhook counters (no receiver label in Alertmanager 0.28) measure page delivery alone.
        for name, path in (("heartbeat-watchdog", "/ping/watchdog"), ("heartbeat-delivery", "/ping/delivery")):
            r = receiver(self.cfg, name)
            self.assertNotIn("webhook_configs", r)
            self.assertEqual([h["api_url"] for h in r["slack_configs"]], [f"http://heartbeat-relay:9204{path}"])
            self.assertIs(r["slack_configs"][0]["send_resolved"], False)

    def test_page_receiver_is_the_only_webhook_integration(self):
        with_webhooks = [r["name"] for r in self.cfg["receivers"] if r.get("webhook_configs")]
        self.assertEqual(with_webhooks, ["critical-notifications"])

    def test_no_outside_url_or_secret_in_the_template(self):
        text = TEMPLATE.read_text()
        urls = re.findall(r"(?:api_)?url:\s*'([^']+)'", text)
        self.assertTrue(urls)
        for url in urls:
            self.assertRegex(url, r"^http://(wrfcoin-alert-receiver|heartbeat-relay):\d+/")
        self.assertNotIn("DEADMAN", text)

    def test_delivery_failure_route_no_longer_pings_fail(self):
        names = {r["name"] for r in self.cfg["receivers"]}
        self.assertNotIn("deadman-fail", names)
        self.assertFalse(any('alertname="AlertDeliveryFailing"' in (r.get("matchers") or []) for r in self.routes))

    def test_stall_inhibits_station_and_producer_per_chain(self):
        rules = [r for r in self.cfg["inhibit_rules"] if 'alertname=~"ChainStalled|ChainTipStale"' in r.get("source_matchers", [])]
        self.assertEqual(len(rules), 1)
        self.assertEqual(
            rules[0]["target_matchers"],
            ['alertname=~"StationReadingsStale|StationOnChainReadingStale|NoStationReadings|ProducerMissedTurns|RegistrarHealthProbeFailed"'],
        )
        self.assertEqual(rules[0]["equal"], ["chain"])

    def test_node_down_inhibits_registrar_health_per_chain(self):
        rules = [
            r for r in self.cfg["inhibit_rules"]
            if 'alertname="ServiceDown"' in r.get("source_matchers", [])
            and 'job=~"wrfcoin-node.*"' in r.get("source_matchers", [])
        ]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["target_matchers"], ['alertname="RegistrarHealthProbeFailed"'])
        self.assertEqual(rules[0]["equal"], ["chain"])

    def test_critical_webhook_default_unchanged(self):
        urls = [w["url"] for w in receiver(self.cfg, "critical-notifications")["webhook_configs"]]
        self.assertEqual(urls, ["http://wrfcoin-alert-receiver:19093/alerts"])


if __name__ == "__main__":
    unittest.main()
