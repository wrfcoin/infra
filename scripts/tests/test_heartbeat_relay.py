#!/usr/bin/env python3
"""testnet/services/heartbeat-relay/heartbeat_relay.py: offline (fake sender, temp URL dir, one local HTTP round trip)."""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

PATH = Path(__file__).parents[2] / "testnet" / "services" / "heartbeat-relay" / "heartbeat_relay.py"
SPEC = importlib.util.spec_from_file_location("heartbeat_relay", PATH)
hr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hr)
URL = "https://hc-ping.invalid/0b7c1d2e-aaaa-bbbb"


class FakeSend:
    def __init__(self, status=200):
        self.status, self.urls = status, []

    def __call__(self, url):
        self.urls.append(url)
        return self.status


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.now = 1000.0

    def tearDown(self):
        self.dir.cleanup()

    def relay(self, send=None):
        return hr.Relay(self.dir.name, send or FakeSend(), clock=lambda: self.now, min_interval=60)

    def put(self, name, url=URL):
        Path(self.dir.name, f"{name}.url").write_text(url + "\n")

    def test_unconfigured_is_disabled_and_sends_nothing(self):
        send = FakeSend()
        self.assertEqual(self.relay(send).ping("watchdog"), (204, "disabled"))
        self.assertEqual(send.urls, [])

    def test_configured_sends_one_empty_ping_to_its_own_url(self):
        self.put("watchdog"); self.put("delivery", URL + "-d")
        send = FakeSend(); r = self.relay(send)
        self.assertEqual(r.ping("watchdog"), (200, "sent"))
        self.assertEqual(r.ping("delivery"), (200, "sent"))
        self.assertEqual(send.urls, [URL, URL + "-d"])  # two independent checks

    def test_dedup_within_min_interval_then_sends_again(self):
        self.put("watchdog"); send = FakeSend(); r = self.relay(send)
        r.ping("watchdog"); self.now += 30
        self.assertEqual(r.ping("watchdog"), (200, "deduplicated"))
        self.now += 31
        self.assertEqual(r.ping("watchdog"), (200, "sent"))
        self.assertEqual(len(send.urls), 2)

    def test_outside_failure_is_still_200_to_alertmanager(self):
        self.put("delivery")
        for status in (0, 500, 404):
            self.now += 100
            self.assertEqual(self.relay(FakeSend(status)).ping("delivery"), (200, "send_failed"))

    def test_malformed_url_file_is_not_sent(self):
        send = FakeSend()
        for bad in ("http://hc.invalid/x", "https://hc.invalid/x?y=1", "https://a b/c", "file:///etc/passwd"):
            self.put("watchdog", bad)
            self.assertEqual(self.relay(send).ping("watchdog"), (200, "misconfigured"))
        self.assertEqual(send.urls, [])

    def test_unknown_name_404(self):
        self.assertEqual(self.relay().ping("other")[0], 404)

    def test_http_round_trip_discards_payload_and_never_echoes_url(self):
        self.put("watchdog")
        send = FakeSend()
        relay = hr.Relay(self.dir.name, send, min_interval=0)
        srv = hr.serve(relay, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            payload = json.dumps({"alerts": [{"labels": {"alertname": "Watchdog", "instance": "internal:9093"}}]}).encode()
            req = urllib.request.Request(f"http://127.0.0.1:{port}/ping/watchdog", data=payload, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = resp.read().decode()
                self.assertEqual(resp.status, 200)
                self.assertEqual(body, "ok")  # what Alertmanager's Slack notifier expects
            self.assertEqual(send.urls, [URL])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                health = resp.read().decode()
            for text in (body, health):
                self.assertNotIn("hc-ping", text)
            self.assertIn('"watchdog"', health)
        finally:
            srv.shutdown()

    def test_default_send_carries_no_body(self):
        captured = {}

        class FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout):
            captured["data"], captured["method"] = req.data, req.get_method()
            return FakeResp()

        orig = hr.urllib.request.urlopen
        hr.urllib.request.urlopen = fake_urlopen
        try:
            self.assertEqual(hr.default_send(URL), 200)
        finally:
            hr.urllib.request.urlopen = orig
        self.assertIsNone(captured["data"])
        self.assertEqual(captured["method"], "GET")


if __name__ == "__main__":
    unittest.main()
