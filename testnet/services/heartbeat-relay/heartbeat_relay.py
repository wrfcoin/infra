#!/usr/bin/env python3
"""Heartbeat relay: turns Alertmanager webhooks into empty pings to outside heartbeat checks.

Alertmanager (Slack integration, so heartbeats are counted apart from page delivery) posts the
always-firing Watchdog to /ping/watchdog and AlertDeliveryHealthy (firing only
while page delivery works) to /ping/delivery, every 5 minutes. For each, this relay sends ONE empty
GET to the URL in <RELAY_URL_DIR>/<name>.url (for example a Healthchecks.io ping URL). The outside
check notifies the owner when pings stop, on its own channel.

Why a relay instead of pointing Alertmanager at the outside URL:
- the ping URL is a credential; here it stays in a 0400 file only this process reads, never in
  Alertmanager's (world-readable) rendered config;
- Alertmanager's webhook body carries alert labels and internal URLs; the relay sends nothing but
  the request line, so no internal metadata leaves the host;
- the relay always answers Alertmanager 200, so a heartbeat problem never counts in
  alertmanager_notifications_failed_total, which then measures page delivery only.

No <name>.url file: that heartbeat is disabled (the relay answers 204 and sends nothing). The URL is
never logged. Standard library only (stock python image, script bind-mounted).

Environment: RELAY_PORT (9204), RELAY_URL_DIR (/run/heartbeat), RELAY_MIN_INTERVAL_SECS (60),
RELAY_TIMEOUT_SECS (10).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAMES = ("watchdog", "delivery")
PORT = int(os.environ.get("RELAY_PORT", "9204"))
URL_DIR = os.environ.get("RELAY_URL_DIR", "/run/heartbeat")
MIN_INTERVAL = float(os.environ.get("RELAY_MIN_INTERVAL_SECS", "60"))
TIMEOUT = float(os.environ.get("RELAY_TIMEOUT_SECS", "10"))
_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?/[A-Za-z0-9._~/-]*$")


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}", file=sys.stderr, flush=True)


def default_send(url: str) -> int:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "wrfcoin-heartbeat-relay/1"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001 - any transport failure (DNS, TLS, timeout) is "no answer"
        return 0


class Relay:
    def __init__(self, url_dir: str = URL_DIR, send=default_send, clock=time.time, min_interval: float = MIN_INTERVAL):
        self.url_dir, self.send, self.clock, self.min_interval = url_dir, send, clock, min_interval
        self.last_sent: dict[str, float] = {}
        self.last_status: dict[str, int] = {}
        self.lock = threading.Lock()

    def url_for(self, name: str) -> str | None:
        """The ping URL for a heartbeat, or None if not configured. A malformed file is an error."""
        path = os.path.join(self.url_dir, f"{name}.url")
        try:
            with open(path, encoding="utf-8") as fh:
                url = fh.read().strip()
        except FileNotFoundError:
            return None
        except OSError:
            raise ValueError("url file unreadable")
        if not _URL_RE.match(url):
            raise ValueError("url file is not a plain https URL")
        return url

    def ping(self, name: str) -> tuple[int, str]:
        """Handle one Alertmanager post. Returns (HTTP status for Alertmanager, short state word)."""
        if name not in NAMES:
            return 404, "unknown"
        try:
            url = self.url_for(name)
        except ValueError as e:
            log(f"{name}: {e}")
            return 200, "misconfigured"
        if url is None:
            return 204, "disabled"
        with self.lock:
            now = self.clock()
            if now - self.last_sent.get(name, float("-inf")) < self.min_interval:
                return 200, "deduplicated"
            self.last_sent[name] = now
        status = self.send(url)
        self.last_status[name] = status
        if 200 <= status < 300:
            return 200, "sent"
        log(f"{name}: outside ping failed ({'no answer' if status == 0 else f'HTTP {status}'})")
        return 200, "send_failed"   # never a delivery failure in Alertmanager's counters

    def health(self) -> dict:
        configured = []
        for name in NAMES:
            try:
                if self.url_for(name):
                    configured.append(name)
            except ValueError:
                configured.append(f"{name}:misconfigured")
        return {"ok": True, "configured": configured,
                "last_status": {k: v for k, v in self.last_status.items()}}


def serve(relay: Relay, port: int = PORT) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict | None = None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            if data:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def do_POST(self):  # noqa: N802
            length = min(int(self.headers.get("Content-Length") or 0), 1 << 20)
            if length:
                self.rfile.read(length)  # the alert payload is read and discarded, never forwarded
            m = re.fullmatch(r"/ping/([a-z]+)", self.path)
            if not m:
                return self._send(404, {"ok": False})
            code, _state = relay.ping(m.group(1))
            if code == 404:
                return self._send(404, {"ok": False})
            # Alertmanager posts here with its Slack integration (so heartbeats are counted apart from
            # page delivery, which is the only `webhook` integration). That notifier wants 2xx and the
            # body "ok"; it gets both whether the heartbeat was sent, deduplicated or disabled.
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                return self._send(200, relay.health())
            return self._send(404, {"ok": False})

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("0.0.0.0", port), Handler)


def main() -> int:
    relay = Relay()
    log(f"heartbeat relay on :{PORT}, configured: {', '.join(relay.health()['configured']) or 'none'}")
    serve(relay).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
