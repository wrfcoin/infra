#!/usr/bin/env python3
"""Local, outside-container proof for the public onboarding Caddy boundary.

Requires the deliberately local-only ``wrfcoin/edge-caddy:testnet-local`` image.
It binds ephemeral ports on 127.0.0.1, never contacts N5, and never pushes an image.

Two phases, one per public edge (both import public_onboarding.caddy):
  1. Caddyfile          — direct 443 edge, hostnames rewritten to local ports
  2. Caddyfile.funnel   — the loopback :8444 edge run EXACTLY as shipped
Each phase proves: non-allowlisted API path 404s, /ws 404s, an allowlisted
route is admitted past the edge (upstream 502, never the edge 404), and the
sixth faucet claim rate-limits. Phase 2b (infra#983) proves the Stage 1.5
station reads stay 404 unless the edge env is exactly PUBLIC_READONLY_API=on.
"""

from __future__ import annotations

import http.server
import json
import re
import threading
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
EDGE = ROOT / "testnet" / "edge"
IMAGE = "wrfcoin/edge-caddy:testnet-local"
NGINX_FRONTEND_CONF = ROOT / "testnet" / "nginx-frontend.conf"
PUBLIC_READS = (
    "/api/blockchain/transactions",
    f"/api/blockchain/transactions/{'a' * 64}",
    "/api/blockchain/validators",
    "/api/blockchain/stats",
    # infra#968: exact paths for the public build-freshness probe.
    "/api/build",
    "/api/capabilities",
)
DENIED_PUBLIC_READS = (
    "/api/blockchain/mempool",
    "/api/blockchain/blocks/1",
    "/api/weather/stations",
    # Siblings of the infra#968 exact matches: no prefix or suffix widening.
    "/api/builds",
    "/api/build/x",
    "/api/build/",
    "/api/capabilities/x",
    "/api/capabilitiesx",
    # infra#983: gated Stage 1.5 station reads are OFF in every default run.
    "/api/stations/abc/observations",
    "/api/stations/abc/quality",
    "/api/stations/abc/submissions",
    "/api/stations/abc/earnings",
    "/api/stations/st_0123456789ab/compare",
    "/api/stations/st_0123456789ab/reward-trail",
    "/api/stations/st_0123456789ab/uptime",
    "/api/public/supply/total",
    "/api/public/supply/circulating",
    "/api/public/supply/max",
    # Internal only: these return provider keys to the collector on the compose
    # network. The public edge must never admit them, whatever the caller sends.
    "/api/weather/stations/collector-roster",
    "/api/weather/stations/credentials",
)
# infra#983 — Stage 1.5 station reads behind PUBLIC_READONLY_API. Admitted
# (upstream 502) ONLY when the edge container's env is exactly `on`; 404 when
# unset or any other value. The siblings stay 404 even with the gate on.
READONLY_GATED_READS = (
    "/api/weather/stations",
    "/api/stations/abc/observations",
    "/api/stations/KMAWELLE-12_x/quality",
    f"/api/stations/{'s' * 64}/submissions",
    # The exact query the Stage 1.5 station page sends for its observations poll.
    "/api/stations/abc/observations?limit=1",
)
# Query lock (stage15 readiness): with the gate ON these still 404. `lat`/`lng`
# (and the `lat[]` form Express also reads) switch the station list to the
# outbound NOAA nearby lookup; `limit`/`after` page it; a detail read takes
# only an empty query or exactly `limit=1`.
READONLY_QUERY_DENIED = (
    "/api/weather/stations?lat=40&lng=-100",
    "/api/weather/stations?lat%5B%5D=40&lng%5B%5D=-100",
    "/api/weather/stations?lng=-100",
    "/api/weather/stations?limit=500",
    "/api/weather/stations?after=x",
    "/api/weather/stations?source=noaa",
    "/api/stations/abc/submissions?limit=100",
    "/api/stations/abc/submissions?limit=1&offset=5",
    "/api/stations/abc/observations?limit=100",
    "/api/stations/abc/observations?limit=1&after=1",
    "/api/stations/abc/observations?LIMIT=1",
    "/api/stations/abc/quality?x=1",
)
# backend#1232 / frontend#534 — the per-station earnings read, gated exactly like the reads
# above but proved in its OWN edge container: the public_read zone allows 30 requests/min per
# client for /api/stations/*, and the earnings proof added to the main one would exceed it.
READONLY_EARNINGS_READS = (
    "/api/stations/abc/earnings",
    "/api/stations/KMAWELLE-12_x/earnings",
    f"/api/stations/{'s' * 64}/earnings",
)
# The frontend calls it with NO query string; `?limit=` sizes the per-commit core4
# reward-evidence fan-out, so even the `limit=1` its siblings admit is refused.
READONLY_EARNINGS_QUERY_DENIED = (
    "/api/stations/abc/earnings?limit=1",
    "/api/stations/abc/earnings?limit=100",
    "/api/stations/abc/earnings?x=1",
    "/api/stations/abc/earnings?limit",
)
# Every method but GET must 404 on the earnings route (HEAD included: Caddy would
# otherwise answer HEAD from a GET matcher only if the matcher were widened).
READONLY_EARNINGS_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
READONLY_EARNINGS_SIBLINGS_DENIED = (
    "/api/stations/abc/earnings/x",
    "/api/stations/abc/earnings/",
    "/api/stations/abc/earningsx",
    "/api/stations/abc/Earnings",
    f"/api/stations/{'s' * 65}/earnings",
    "/api/stations/a.b/earnings",
)
# Public block page (owner 2026-11-08, backend#65): GET /api/blockchain/blocks/<height>, same gate,
# its own container. Digits only and NO query string.
READONLY_BLOCK_READS = (
    "/api/blockchain/blocks/1",
    "/api/blockchain/blocks/19077",
    "/api/blockchain/blocks/9999999999",
)
READONLY_BLOCK_QUERY_DENIED = (
    "/api/blockchain/blocks/1?x=1",
    "/api/blockchain/blocks/1?raw=true",
    "/api/blockchain/blocks/1?limit=1",
)
READONLY_BLOCK_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
READONLY_BLOCK_SIBLINGS_DENIED = (
    "/api/blockchain/blocks/abc",
    "/api/blockchain/blocks/-1",
    "/api/blockchain/blocks/1.5",
    "/api/blockchain/blocks/0x10",
    "/api/blockchain/blocks/12345678901",
    "/api/blockchain/blocks/1/",
    "/api/blockchain/blocks/1/transactions",
    "/api/blockchain/blocks/latest",
)
# Epic 8 ("How does my station compare?") — GET /api/stations/<alias>/compare, same gate,
# its own container (own rate-limit budget). ALIAS ONLY and NO query: the backend fans out to
# core4 and NWS, so the raw-id and query shapes its siblings admit are refused here.
READONLY_COMPARE_READS = (
    "/api/stations/st_0123456789ab/compare",
    "/api/stations/st_ffffffffffff/compare",
)
READONLY_COMPARE_QUERY_DENIED = (
    "/api/stations/st_0123456789ab/compare?limit=1",
    "/api/stations/st_0123456789ab/compare?x=1",
    "/api/stations/st_0123456789ab/compare?lat=40&lng=-100",
)
READONLY_COMPARE_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
READONLY_COMPARE_SIBLINGS_DENIED = (
    "/api/stations/abc/compare",
    "/api/stations/KMAWELLE-12_x/compare",
    "/api/stations/st_0123456789AB/compare",
    "/api/stations/st_0123456789a/compare",
    "/api/stations/st_0123456789abc/compare",
    "/api/stations/st_0123456789ab/compare/",
    "/api/stations/st_0123456789ab/compare/x",
    "/api/stations/st_0123456789ab/comparex",
)
# Reading trail — GET /api/stations/<alias>/reward-trail, same gate, its own container (own
# rate-limit budget). ALIAS ONLY and NO query: the backend reads core4 evidence per reading.
READONLY_REWARD_TRAIL_READS = (
    "/api/stations/st_0123456789ab/reward-trail",
    "/api/stations/st_ffffffffffff/reward-trail",
)
READONLY_REWARD_TRAIL_QUERY_DENIED = (
    "/api/stations/st_0123456789ab/reward-trail?limit=25",
    "/api/stations/st_0123456789ab/reward-trail?x=1",
)
READONLY_REWARD_TRAIL_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
READONLY_REWARD_TRAIL_SIBLINGS_DENIED = (
    "/api/stations/abc/reward-trail",
    "/api/stations/KMAWELLE-12_x/reward-trail",
    "/api/stations/st_0123456789AB/reward-trail",
    "/api/stations/st_0123456789a/reward-trail",
    "/api/stations/st_0123456789ab/reward-trail/",
    "/api/stations/st_0123456789ab/reward-trail/x",
    "/api/stations/st_0123456789ab/reward-trailx",
)
# Station uptime (Epic 21) — GET /api/stations/<alias>/uptime, same gate, its own container (own
# rate-limit budget). ALIAS ONLY and NO query: hour counts only.
READONLY_UPTIME_READS = (
    "/api/stations/st_0123456789ab/uptime",
    "/api/stations/st_ffffffffffff/uptime",
)
READONLY_UPTIME_QUERY_DENIED = (
    "/api/stations/st_0123456789ab/uptime?days=90",
    "/api/stations/st_0123456789ab/uptime?x=1",
)
READONLY_UPTIME_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
READONLY_UPTIME_SIBLINGS_DENIED = (
    "/api/stations/abc/uptime",
    "/api/stations/KMAWELLE-12_x/uptime",
    "/api/stations/st_0123456789AB/uptime",
    "/api/stations/st_0123456789a/uptime",
    "/api/stations/st_0123456789ab/uptime/",
    "/api/stations/st_0123456789ab/uptime/x",
    "/api/stations/st_0123456789ab/uptimex",
)
# backend#1456 / frontend#535 (owner ruling 2026-10-06) — the weather leaderboard, same gate, its own
# containers (public_read is 30 requests/min per client). The ONE admitted grammar, in this order:
#   metric=<earnings|submissions|quality_score|streak>&period=<7d|30d|all>&limit=<1..30>
LEADERBOARD = "/api/weather/leaderboard"
READONLY_LEADERBOARD_READS = (
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30",  # exactly what GlobalLeaderboard sends
    f"{LEADERBOARD}?metric=earnings&period=7d&limit=25",
    f"{LEADERBOARD}?metric=submissions&period=all&limit=1",
    f"{LEADERBOARD}?metric=quality_score&period=7d&limit=9",
    f"{LEADERBOARD}?metric=streak&period=30d&limit=10",
    f"{LEADERBOARD}?metric=streak&period=all&limit=29",
)
READONLY_LEADERBOARD_QUERY_DENIED = (
    LEADERBOARD,
    f"{LEADERBOARD}?",
    f"{LEADERBOARD}?metric=earnings",
    f"{LEADERBOARD}?metric=earnings&period=30d",
    # Geo params are refused outright, earnings or not (backend#1457 400s earnings+geo).
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30&country=US",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30&region=Europe",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30&near=40,-100",
    f"{LEADERBOARD}?metric=submissions&period=7d&limit=30&country=US",
    f"{LEADERBOARD}?metric=streak&period=7d&limit=30&near=40,-100&radius_km=500",
    f"{LEADERBOARD}?metric=bogus&period=7d&limit=30",
    f"{LEADERBOARD}?metric=earnings&period=1y&limit=30",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=31",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=100",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=0",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=030",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=3a",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=-1",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=",
    f"{LEADERBOARD}?period=30d&metric=earnings&limit=30",  # reordered
    f"{LEADERBOARD}?metric=earnings&limit=30&period=30d",  # reordered
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30&x=1",
    f"{LEADERBOARD}?metric=earnings&metric=streak&period=30d&limit=30",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30&",
    f"{LEADERBOARD}?METRIC=earnings&period=30d&limit=30",
    f"{LEADERBOARD}?metric=%65arnings&period=30d&limit=30",
    f"{LEADERBOARD}?x=1&metric=earnings&period=30d&limit=30",  # prefix junk (unanchored regex)
)
# One representative per refusal class, for the RED controls (each mutant must fail on at least one).
READONLY_LEADERBOARD_RED_PROBES = (
    LEADERBOARD,
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=30&country=US",
    f"{LEADERBOARD}?metric=earnings&period=30d&limit=100",
    f"{LEADERBOARD}?x=1&metric=earnings&period=30d&limit=30",
)
READONLY_LEADERBOARD_SIBLINGS_DENIED = (
    f"{LEADERBOARD}/?metric=earnings&period=30d&limit=30",
    f"{LEADERBOARD}/x?metric=earnings&period=30d&limit=30",
    f"{LEADERBOARD}x?metric=earnings&period=30d&limit=30",
    "/api/weather/Leaderboard?metric=earnings&period=30d&limit=30",
    "/api/weather/leaderboards?metric=earnings&period=30d&limit=30",
)
READONLY_LEADERBOARD_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
# infra#1095 — station theft protection. Two exact alias-only routes (st_ + 12 lowercase hex):
#   POST /api/stations/<alias>/owner-actions   the signed owner-tx relay (UNGATED, 8 KiB body cap, own rate zone)
#   GET  /api/stations/<alias>/ownership       the ownership state read (gated by PUBLIC_READONLY_API=on)
OWNER_ALIAS = "st_0123456789ab"
OWNER_RELAY = f"/api/stations/{OWNER_ALIAS}/owner-actions"
OWNERSHIP_READ = f"/api/stations/{OWNER_ALIAS}/ownership"
OWNER_RELAY_BODY_CAP = 8192
# Paths that must NOT reach the backend for any method on the relay (404).
OWNER_RELAY_DENIED_PATHS = (
    "/api/stations/abc/owner-actions",                    # raw station id, not an alias
    "/api/stations/PWS-DULUTH-X/owner-actions",
    "/api/stations/ST_0123456789AB/owner-actions",         # alias must be lowercase hex
    "/api/stations/st_0123456789a/owner-actions",          # 11 hex
    "/api/stations/st_0123456789abc/owner-actions",        # 13 hex
    "/api/stations/st_0123456789ab/owner-actions/",
    "/api/stations/st_0123456789ab/owner-actions/x",
    "/api/stations/st_0123456789ab/owner-actionsx",
    f"{OWNER_RELAY}?x=1",                                  # NO query string (a bare `?` is an empty query and is admitted, as for every other locked read)
)
OWNER_RELAY_NON_POST_METHODS = ("GET", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
OWNERSHIP_DENIED_PATHS = (
    "/api/stations/abc/ownership",
    "/api/stations/ST_0123456789AB/ownership",
    "/api/stations/st_0123456789a/ownership",
    "/api/stations/st_0123456789abc/ownership",
    "/api/stations/st_0123456789ab/ownership/",
    "/api/stations/st_0123456789ab/ownership/x",
    "/api/stations/st_0123456789ab/ownershipx",
    f"{OWNERSHIP_READ}?x=1",
    f"{OWNERSHIP_READ}?limit=1",
)
OWNERSHIP_NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH")
OWNER_RELAY_RATE_EVENTS = 10  # zone station_owner_actions: events 10 per 10m per client
READONLY_GATE_OFF_VALUES = (None, "off", "ON", "true", "1", " on")
READONLY_SIBLINGS_DENIED = (
    "/api/stations/abc/observations/x",
    "/api/stations/abc/observationsx",
    "/api/stations/abc",
    "/api/stations/",
    f"/api/stations/{'s' * 65}/quality",
    "/api/stations/a.b/quality",
    "/api/weather/stations/abc",
    "/api/weather/stationsx",
    # Still refused with the read-only gate ON: the collector's internal reads.
    "/api/weather/stations/collector-roster",
    "/api/weather/stations/credentials",
)
# infra#1051: Caddy matches a CLEANED path but reverse_proxy forwards the RAW
# URI, and Express 4 resolves neither dot segments nor encoded separators. Each
# of these CLEANS to an allowlisted read (or other edge route) while its raw
# form routes somewhere else in the backend, so each must be refused at the
# edge with the guard's 400 — never admitted (502 here), never a quiet 404
# from some later handler that a future edit could turn into an admit.
# Sent with curl --path-as-is so curl itself does not normalize them away.
NONCANONICAL_PATHS = (
    "/api/node-control/x/../../weather/coverage-zones",
    "/api/node-control/x/../../blockchain/stats",
    "/api/node-os/x/../../blockchain/status",
    "/api/node-control/../weather/coverage-zones",
    "/api/node-control/%2e%2e/weather/coverage-zones",
    "/api/node-control/x/%2E%2E/%2e%2E/weather/coverage-zones",
    "/api/node-control/x/..%2f..%2fweather/coverage-zones",
    "/api/node-control/x/..%2F..%2Fweather/coverage-zones",
    "/api/node-control/x/%2e%2e%2f%2e%2e%2fweather/coverage-zones",
    "/api/node-control/x/%252e%252e/%252e%252e/weather/coverage-zones",
    "/api/node-control/x/%25252e%25252e/weather/coverage-zones",
    "/api/node-control/x/..%5c..%5cweather/coverage-zones",
    "/api/node-control/x/..%5C..%5Cweather/coverage-zones",
    "/api/node-control/x/..\\..\\weather/coverage-zones",
    "/api/./weather/coverage-zones",
    "/api/weather/./coverage-zones",
    "/api/weather/coverage-zones/.",
    "/api/weather/coverage-zones/..",
    "/api//weather/coverage-zones",
    "//api/weather/coverage-zones",
    "/api/weather/coverage-zones%00",
    "/api/node-control/x/../../auth/nonce/0x0000000000000000000000000000000000000000",
    "/earn/../api/weather/coverage-zones",
    "/x/../status.json",
    "/x/../join/manifest.json",
)
# Raw request targets sent verbatim with curl --request-target. Absolute-form
# targets are not origin-form and are refused outright; `#` targets follow.
NONCANONICAL_TARGETS = (
    "http://wrfcoin.invalid/api/node-control/x/../../weather/coverage-zones",
    "http://wrfcoin.invalid/api/weather/coverage-zones",
    # Literal `#` in the raw target (review of #1052 at 9084b02). curl strips
    # fragments from URLs, so these must go through --request-target. Go keeps
    # `#` as a path character; Caddy cleans past it and forwards `%23` with the
    # dot segments raw, which Express then dispatches by the raw prefix.
    "/api/node-control/foo#/../../weather/coverage-zones",
    "/api/node-control/foo/x#/../../../weather/coverage-zones",
    "/api/wallet-auth/x#/../../weather/coverage-zones",
    "/api/x#/../weather/coverage-zones",
    "/api/weather/coverage-zones#/../../node-control",
    "/api/weather/coverage-zones#",
    "/api/governance/proposals/x#%2F..",
)
# Canonical controls: the guard must not over-reach. Dots inside a segment and
# dot-segments in the QUERY string are canonical and keep their old outcome.
CANONICAL_ADMITTED = (
    "/api/weather/coverage-zones?next=../../x",
    "/api/blockchain/stats?q=%2e%2e%2f",
)


def run(*args: str, check: bool = True) -> str:
    return subprocess.run(args, check=check, text=True, capture_output=True).stdout.strip()


def status(
    port: str,
    path: str,
    method: str = "GET",
    headers: tuple[str, ...] = (),
    request_target: str | None = None,
) -> int:
    # `-X HEAD` makes curl wait for a body that never comes; HEAD must use -I.
    method_args = ["-I"] if method == "HEAD" else ["-X", method]
    header_args = [arg for header in headers for arg in ("-H", header)]
    target_args = ["--request-target", request_target] if request_target is not None else []
    # --path-as-is: without it curl collapses ../ and ./ before sending, and
    # the infra#1051 cases would silently test the canonical path instead.
    return int(run(
        "curl", "--path-as-is", "--max-time", "3", *method_args, "-sS", "-o", "/dev/null",
        "-w", "%{http_code}", *header_args, *target_args, f"http://{port}{path}",
    ))


def prove_edge(label: str, config_text: str, container_port: str, snippet_text: str | None = None) -> None:
    name = f"wrf-edge-proof-{uuid.uuid4().hex[:10]}"
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        # The Caddyfile imports the shared allowlist — an unmounted import is
        # a boot failure, which is exactly what this phase would catch.
        if snippet_text is None:
            shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        else:
            (caddy_dir / "public_onboarding.caddy").write_text(snippet_text, encoding="utf-8")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                logs = run("docker", "logs", name, check=False)
                raise AssertionError(f"[{label}] edge did not return the terminal 404: {logs}")

            if status(mapped, "/api/not-allowed") != 404:
                raise AssertionError(f"[{label}] unsupported API path was not rejected at the edge")
            if status(mapped, "/ws") != 404:
                raise AssertionError(f"[{label}] /ws was not rejected at the edge")
            # Allowlist admission control: upstreams intentionally do not
            # exist, so an admitted route surfaces as a 502 from the proxy —
            # the edge 404 here would mean the allowlist is dead.
            nonce = status(mapped, "/api/auth/nonce/0x0000000000000000000000000000000000000000")
            if nonce == 404:
                raise AssertionError(f"[{label}] allowlisted nonce route was rejected — allowlist not wired")
            for path in PUBLIC_READS:
                if status(mapped, path) == 404:
                    raise AssertionError(f"[{label}] approved public read was rejected: {path}")
                if status(mapped, path, "POST") != 404:
                    raise AssertionError(f"[{label}] non-GET public read was admitted: {path}")
            for path in DENIED_PUBLIC_READS:
                if status(mapped, path) != 404:
                    raise AssertionError(f"[{label}] excluded public read was admitted: {path}")
            # infra#1051 over-reach control, run BEFORE the traversal cases so a
            # public_read 429 cannot masquerade as an admit: canonical reads
            # with dots only in the query string are admitted (upstream 502).
            for path in CANONICAL_ADMITTED:
                code = status(mapped, path)
                if code != 502:
                    raise AssertionError(f"[{label}] canonical read was not admitted (got {code}): {path}")
            claims = [status(mapped, "/api/onboarding/faucet/claim", "POST") for _ in range(6)]
            if claims[-1] != 429:
                raise AssertionError(f"[{label}] sixth faucet claim was not rate-limited: {claims}")
            print(
                f"PASS [{label}] denied API=404; /ws=404; nonce admitted ({nonce}); "
                f"faucet claims={claims}"
            )
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)


NONCANONICAL_CHUNK = 20


def prove_noncanonical_refused(label: str, config_text: str, container_port: str, snippet_text: str | None = None) -> None:
    """infra#1051: every non-canonical raw request is refused with the guard's 400.

    The guard runs AFTER rate_limit (unchanged by #1051), and most cases clean
    to a public_read path, so one container would exhaust that zone's 30/min
    and a 429 would hide whether the guard fired. Each chunk therefore runs in
    a fresh edge with fresh buckets, and the check still demands exactly 400:
    a 429, a 502 (admitted) and a 404 (a later handler) are all failures.
    """
    cases = [(path, None) for path in NONCANONICAL_PATHS] + [("/", target) for target in NONCANONICAL_TARGETS]
    for start in range(0, len(cases), NONCANONICAL_CHUNK):
        chunk = cases[start : start + NONCANONICAL_CHUNK]
        name = f"wrf-edge-dots-{uuid.uuid4().hex[:10]}"
        with tempfile.TemporaryDirectory() as directory:
            caddy_dir = Path(directory)
            shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
            shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
            (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
            if snippet_text is None:
                shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
            else:
                (caddy_dir / "public_onboarding.caddy").write_text(snippet_text, encoding="utf-8")
            try:
                run(
                    "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                    "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                    "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                    "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                    "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                    "caddy", "run", "--config", "/etc/caddy/Caddyfile",
                )
                for _ in range(30):
                    mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                    if mapped:
                        try:
                            if status(mapped, "/api/not-allowed") == 404:
                                break
                        except (subprocess.CalledProcessError, ValueError):
                            pass
                    time.sleep(0.2)
                else:
                    logs = run("docker", "logs", name, check=False)
                    raise AssertionError(f"[{label}] edge did not come up: {logs}")
                for path, target in chunk:
                    code = status(mapped, path, request_target=target)
                    if code != 400:
                        shown = target if target is not None else path
                        raise AssertionError(
                            f"[{label}] non-canonical request was not refused with 400 (got {code}): {shown}"
                        )
            finally:
                subprocess.run(("docker", "rm", "-f", name), capture_output=True)
    print(f"PASS [{label}] {len(cases)} non-canonical requests (dot segments, encoded, `#`, absolute-form) = 400")


def prove_xff_cannot_reset_the_limit(
    label: str, config_text: str, container_port: str, header_for=None
) -> None:
    """infra#657: the faucet_claim limit must key on something the CLIENT cannot choose.

    `trusted_proxies static private_ranges` alone takes the LEFTMOST
    X-Forwarded-For entry, so a client that sends a different value on every
    request lands in a different rate-limit bucket every time and the limit
    never engages. Measured on this image: rotating the header returned 8x200
    where a fixed header returned 5x200 then 429.

    WHAT THIS MODELS, and its one limitation, stated so nobody over-reads a
    green run: each request carries a rotating spoofed entry FOLLOWED BY a
    fixed public address, which is the header shape produced when the hop in
    front APPENDS the real client IP. Under strict the bucket follows the
    appended value, so the limit engages; under `private_ranges` alone it
    follows the rotating spoof and never does.

    It does NOT cover the case where the hop passes the client's header through
    untouched. Measured on this image, `trusted_proxies_strict` does NOT close
    that case: a rotating spoof with nothing appended defeats the limit with or
    without it. Whether tailscale funnel appends or passes through is an open
    question tracked separately; if it passes through, this edge must stop
    honoring client X-Forwarded-For altogether and this phase changes with it.

    FAILS on `private_ranges` alone, PASSES with `trusted_proxies_strict`.
    Do not "fix" a failure here by relaxing the assertion.

    Scope: only Caddyfile.funnel sets trusted_proxies, so only that edge honors
    X-Forwarded-For and only that edge can be spoofed this way.
    """
    name = f"wrf-edge-xff-{uuid.uuid4().hex[:10]}"
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                logs = run("docker", "logs", name, check=False)
                raise AssertionError(f"[{label}] edge did not come up: {logs}")

            # Each request carries a DIFFERENT spoofed entry, then a FIXED
            # address standing in for the one an appending hop would add. If
            # the key follows the client-chosen leftmost entry, every request
            # is a fresh bucket and none is ever refused; if it follows the
            # appended value, all eight share one bucket and the sixth is.
            # `header_for` decides which world the attacker is assumed to be
            # in. Default models an APPENDING hop: a rotating spoofed entry
            # followed by a fixed address. infra#884 also runs the
            # PASS-THROUGH shape -- a rotating spoof with nothing appended --
            # which is the case trusted_proxies_strict did NOT close.
            if header_for is None:
                header_for = lambda n: f"X-Forwarded-For: 203.0.113.{n}, 198.51.100.7"
            rotated = [
                status(mapped, "/api/onboarding/faucet/claim", "POST", (header_for(n),))
                for n in range(1, 9)
            ]
            if 429 not in rotated:
                raise AssertionError(
                    f"[{label}] rotating X-Forwarded-For defeated the faucet_claim limit: {rotated}. "
                    "The rate-limit key follows a client-controlled header. "
                    "Add `trusted_proxies_strict` to the funnel edge's global options."
                )
            print(f"PASS [{label}] rotating X-Forwarded-For did NOT reset the faucet limit: {rotated}")
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)


def prove_inbound_xff_is_logged_and_client_ip_is_the_peer(config_text: str, container_port: str) -> None:
    """infra#884: the instrumentation works, and the cost of the hardening is real.

    Two facts, measured together because they come from the same log line:

    1. The INBOUND X-Forwarded-For is recorded as received. That is what makes
       #884 answerable from the deployed edge's own logs without anyone
       probing it: two or more entries ending in a public address means the
       funnel APPENDS; exactly what a client sent means PASS-THROUGH.

    2. From a peer that is NOT the tunnel container (here the
       harness's default-bridge gateway), {client_ip} is the connection peer
       even when the header carries a plausible appended client address: only
       the one trusted hop can set it (see phase 7 for that hop).
    """
    label = "funnel-edge-xff-logging"
    name = f"wrf-edge-log-{uuid.uuid4().hex[:10]}"
    appended_chain = "203.0.113.44, 198.51.100.9"
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                raise AssertionError(f"[{label}] edge did not come up")

            status(mapped, "/api/not-allowed", "GET", (f"X-Forwarded-For: {appended_chain}",))
            time.sleep(0.5)
            # Caddy writes the access log to STDERR, and run() returns stdout
            # only -- reading it with run() silently yields nothing and the
            # phase fails as though the instrumentation were missing.
            log_streams = subprocess.run(
                ("docker", "logs", name), capture_output=True, text=True
            )
            logged = None
            for line in (log_streams.stdout + log_streams.stderr).splitlines():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("inbound_x_forwarded_for") == appended_chain:
                    logged = entry
                    break
            if logged is None:
                raise AssertionError(
                    f"[{label}] the inbound X-Forwarded-For was not recorded. The #884 "
                    "instrumentation is the only way that question gets answered from "
                    "the deployed edge; without it this change is half-done."
                )

            resolved = logged.get("request", {}).get("client_ip")
            if resolved in (None, ""):
                raise AssertionError(f"[{label}] access log carried no client_ip to check")
            if resolved in appended_chain.split(", "):
                raise AssertionError(
                    f"[{label}] {{client_ip}} resolved to {resolved}, an address the CLIENT "
                    "supplied. The hardening is not in effect."
                )
            if "headers" in logged.get("request", {}):
                raise AssertionError(
                    f"[{label}] request headers are being logged; the #884 log was meant to "
                    "be narrow and this is a public edge."
                )
            print(
                f"PASS [{label}] inbound XFF recorded as {appended_chain!r}; "
                f"{{client_ip}} = {resolved} (the peer, NOT a client-supplied value) — "
                "an untrusted peer cannot choose its bucket"
            )
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)


def prove_readonly_gate(
    label: str,
    config_text: str,
    container_port: str,
    gate_value: str | None,
    snippet_text: str | None = None,
    reads: tuple[str, ...] | None = None,
    siblings: tuple[str, ...] | None = None,
    query_denied: tuple[str, ...] = (),
    non_get_from: int = 1,
    non_get_methods: tuple[str, ...] = ("POST", "PUT", "DELETE"),
    non_get_paths: int | None = None,
) -> None:
    """infra#983: the Stage 1.5 station reads obey PUBLIC_READONLY_API exactly.

    gate_value None runs the container with the variable UNSET. Only `on`
    admits; every other value must leave the edge exactly as it is today
    (404). With the gate on, the admitted reads are GET-only and anchored:
    the siblings and non-GET methods still 404. (POST /api/weather/stations is
    the separately approved station_register route, so it is not a sibling.)
    """
    reads = READONLY_GATED_READS if reads is None else reads
    siblings = READONLY_SIBLINGS_DENIED if siblings is None else siblings
    name = f"wrf-edge-ro-{uuid.uuid4().hex[:10]}"
    env_args = [] if gate_value is None else ["-e", f"PUBLIC_READONLY_API={gate_value}"]
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        if snippet_text is None:
            shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        else:
            (caddy_dir / "public_onboarding.caddy").write_text(snippet_text, encoding="utf-8")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                *env_args,
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                logs = run("docker", "logs", name, check=False)
                raise AssertionError(f"[{label}] edge did not come up: {logs}")
            shown = "unset" if gate_value is None else repr(gate_value)
            if gate_value != "on":
                for path in reads:
                    code = status(mapped, path)
                    if code != 404:
                        raise AssertionError(
                            f"[{label}] PUBLIC_READONLY_API={shown} admitted a gated read (got {code}): {path}"
                        )
                print(f"PASS [{label}] PUBLIC_READONLY_API={shown}: {len(reads)} gated reads = 404")
                return
            for path in reads:
                code = status(mapped, path)
                if code != 502:
                    raise AssertionError(f"[{label}] PUBLIC_READONLY_API=on did not admit (got {code}): {path}")
            # non_get_paths caps how many paths get every method: the public_read zone is
            # 30 requests/min per client, so the earnings proof tries all six methods on its
            # first path only (the matcher is one `method GET` line shared by every id).
            for path in reads[non_get_from:][:non_get_paths]:
                for method in non_get_methods:
                    if status(mapped, path, method) != 404:
                        raise AssertionError(f"[{label}] gated read admitted {method}: {path}")
            for method in ("PUT", "DELETE", "PATCH"):
                if status(mapped, "/api/weather/stations", method) != 404:
                    raise AssertionError(f"[{label}] gated station list admitted {method}")
            for path in siblings:
                code = status(mapped, path)
                if code != 404:
                    raise AssertionError(f"[{label}] sibling of a gated read was admitted (got {code}): {path}")
            for path in query_denied:
                code = status(mapped, path)
                if code != 404:
                    raise AssertionError(f"[{label}] query-locked read was admitted (got {code}): {path}")
            # #1051 still runs first with the gate on.
            for path in ("/api/stations/abc/../abc/quality", "/api/stations/abc/%2e%2e/x/quality"):
                code = status(mapped, path)
                if code != 400:
                    raise AssertionError(f"[{label}] non-canonical gated path was not refused with 400 (got {code}): {path}")
            print(
                f"PASS [{label}] PUBLIC_READONLY_API='on': {len(reads)} gated reads admitted (502), "
                f"non-GET and {len(siblings)} siblings = 404, dot segments = 400"
            )
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)


def prove_readonly_query_lock(
    label: str, config_text: str, container_port: str, snippet_text: str | None = None
) -> None:
    """stage15 readiness: with PUBLIC_READONLY_API=on the gated reads admit
    only the exact query strings the Stage 1.5 build sends.

    Own container, so these requests never share a rate-limit window with
    prove_readonly_gate's (both zones allow 30/min per client).
    """
    name = f"wrf-edge-rq-{uuid.uuid4().hex[:10]}"
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        if snippet_text is None:
            shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        else:
            (caddy_dir / "public_onboarding.caddy").write_text(snippet_text, encoding="utf-8")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                "-e", "PUBLIC_READONLY_API=on",
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                logs = run("docker", "logs", name, check=False)
                raise AssertionError(f"[{label}] edge did not come up: {logs}")
            for path in READONLY_QUERY_DENIED:
                code = status(mapped, path)
                if code != 404:
                    raise AssertionError(f"[{label}] gated read admitted an unlocked query (got {code}): {path}")
            for path in ("/api/weather/stations", "/api/weather/stations?", "/api/stations/abc/observations?limit=1"):
                code = status(mapped, path)
                if code != 502:
                    raise AssertionError(f"[{label}] exact Stage 1.5 query was not admitted (got {code}): {path}")
            print(
                f"PASS [{label}] PUBLIC_READONLY_API='on': {len(READONLY_QUERY_DENIED)} unlocked queries = 404, "
                "the Stage 1.5 build's exact queries admitted (502)"
            )
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)


class _ReadingUpstream:
    """A throwaway backend that READS the request body and answers 200.

    Caddy's request_body cap is enforced as the proxy reads the body, so a missing upstream (502) can never
    show a 413. This one lets the proof see the cap. It binds ONLY the docker bridge gateway address (reachable from
    the edge container, not from the LAN or the loopback), on an ephemeral port, and is torn down after use.
    """

    def __init__(self) -> None:
        self.host = run("docker", "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                try:
                    remaining = int(self.headers.get("Content-Length") or 0)
                    while remaining > 0:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except OSError:
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer((self.host, 0), Handler)
        self.server.handle_error = lambda *_args: None  # a refused oversize body breaks the pipe by design
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def post_status(port: str, path: str, body_bytes: int = 2) -> int:
    """POST a JSON-looking body of exactly `body_bytes` bytes and return the HTTP status."""
    payload = "{" + "x" * max(0, body_bytes - 2) + "}" if body_bytes >= 2 else ""
    result = subprocess.run(
        ["curl", "--path-as-is", "--max-time", "8", "-X", "POST", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
         "-H", "Content-Type: application/json", "--data-binary", "@-", f"http://{port}{path}"],
        input=payload, check=True, text=True, capture_output=True,
    )
    return int(result.stdout.strip())


def prove_station_owner_routes(
    label: str,
    config_text: str,
    container_port: str,
    gate_value: str | None,
    phase: str,
    snippet_text: str | None = None,
) -> None:
    """infra#1095: the owner-action relay and the ownership read, exactly as approved.

    phases "read" and "relay" (gate on, separate containers): the route is admitted (upstream 502), every
    raw-id/odd-alias/query/sibling/method variant is 404, and the relay's 8 KiB cap answers 413
    just above the cap and admits exactly at it. phase "gate": with the gate unset/off the
    READ is 404 while the relay (UNGATED) is still admitted. phase "rate": the relay's own
    zone answers 429 after OWNER_RELAY_RATE_EVENTS requests (own container, own budget).
    Upstreams do not exist, so "admitted" surfaces as the proxy's 502.
    """
    name = f"wrf-edge-so-{uuid.uuid4().hex[:10]}"
    env_args = [] if gate_value is None else ["-e", f"PUBLIC_READONLY_API={gate_value}"]
    upstream_server = _ReadingUpstream() if phase == "relay" else None
    admitted = 200 if upstream_server else 502  # "admitted" = the proxy reached an upstream (200) or tried (502)
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        snippet = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8") if snippet_text is None else snippet_text
        if upstream_server:
            snippet = snippet.replace("wrfcoin-testnet-backend:4001", f"wrfcoin-testnet-backend:{upstream_server.port}")
        (caddy_dir / "public_onboarding.caddy").write_text(snippet, encoding="utf-8")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:" + (upstream_server.host if upstream_server else "127.0.0.1"),
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                *env_args,
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                raise AssertionError(f"[{label}] edge did not come up: {run('docker', 'logs', name, check=False)}")

            if phase == "rate":
                codes = [post_status(mapped, OWNER_RELAY) for _ in range(OWNER_RELAY_RATE_EVENTS + 1)]
                if codes[:OWNER_RELAY_RATE_EVENTS] != [502] * OWNER_RELAY_RATE_EVENTS or codes[-1] != 429:
                    raise AssertionError(
                        f"[{label}] relay rate zone must admit {OWNER_RELAY_RATE_EVENTS} then 429, got {codes}"
                    )
                print(f"PASS [{label}] relay admits {OWNER_RELAY_RATE_EVENTS} POSTs then 429s: {codes}")
                return
            if phase == "gate":
                shown = "unset" if gate_value is None else repr(gate_value)
                code = status(mapped, OWNERSHIP_READ)
                if code != 404:
                    raise AssertionError(f"[{label}] PUBLIC_READONLY_API={shown} admitted the ownership read (got {code})")
                code = post_status(mapped, OWNER_RELAY)
                if code != 502:
                    raise AssertionError(f"[{label}] the UNGATED relay must be admitted regardless of the gate (got {code})")
                print(f"PASS [{label}] PUBLIC_READONLY_API={shown}: ownership read = 404, relay still admitted (502)")
                return

            # The onboarding zone counts /api/weather/stations* at 30/min per client, so the read and the relay
            # are proven in separate containers.
            if phase == "read":
                code = status(mapped, OWNERSHIP_READ)
                if code != 502:
                    raise AssertionError(f"[{label}] PUBLIC_READONLY_API=on did not admit the ownership read (got {code})")
                for method in OWNERSHIP_NON_GET_METHODS:
                    if status(mapped, OWNERSHIP_READ, method) != 404:
                        raise AssertionError(f"[{label}] the ownership read admitted {method}")
                for path in OWNERSHIP_DENIED_PATHS:
                    code = status(mapped, path)
                    if code != 404:
                        raise AssertionError(f"[{label}] ownership read variant was admitted (got {code}): {path}")
                # #1051 still runs first.
                for path in (f"/api/stations/{OWNER_ALIAS}/../abc/ownership", f"/api/stations/{OWNER_ALIAS}/%2e%2e/x/ownership"):
                    code = status(mapped, path)
                    if code != 400:
                        raise AssertionError(f"[{label}] non-canonical path was not refused with 400 (got {code}): {path}")
                print(
                    f"PASS [{label}] ownership read admitted (502); {len(OWNERSHIP_DENIED_PATHS)} variants and "
                    f"{len(OWNERSHIP_NON_GET_METHODS)} wrong methods = 404; dot segments = 400"
                )
                return
            if phase != "relay":
                raise AssertionError(f"unknown phase {phase}")
            code = post_status(mapped, OWNER_RELAY)
            if code != admitted:
                raise AssertionError(f"[{label}] the owner-action relay was not admitted (got {code})")
            for method in OWNER_RELAY_NON_POST_METHODS:
                if status(mapped, OWNER_RELAY, method) != 404:
                    raise AssertionError(f"[{label}] the owner-action relay admitted {method}")
            for path in OWNER_RELAY_DENIED_PATHS:
                code = post_status(mapped, path)
                if code != 404:
                    raise AssertionError(f"[{label}] owner-action relay variant was admitted (got {code}): {path}")
            code = post_status(mapped, OWNER_RELAY, OWNER_RELAY_BODY_CAP)
            if code != admitted:
                raise AssertionError(f"[{label}] a body of exactly the cap must be admitted (got {code})")
            code = post_status(mapped, OWNER_RELAY, OWNER_RELAY_BODY_CAP + 1)
            if code != 413:
                raise AssertionError(f"[{label}] a body one byte over the 8 KiB cap must be 413 at the edge (got {code})")
            code = post_status(mapped, OWNER_RELAY, 1_000_000)
            if code != 413:
                raise AssertionError(f"[{label}] a 1 MB body must be 413 at the edge (got {code})")
            print(
                f"PASS [{label}] relay admitted ({admitted}); {len(OWNER_RELAY_DENIED_PATHS)} variants and "
                f"{len(OWNER_RELAY_NON_POST_METHODS)} wrong methods = 404; body cap {OWNER_RELAY_BODY_CAP}: "
                "at cap admitted, +1 and 1 MB = 413"
            )
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)
            if upstream_server:
                upstream_server.close()


def frontend_nginx_image() -> str:
    """The serve-stage base of testnet/Dockerfile.frontend, digest-pinned."""
    text = (ROOT / "testnet" / "Dockerfile.frontend").read_text(encoding="utf-8")
    match = re.search(r"(?m)^FROM (nginx:[^\s]+@sha256:[0-9a-f]{64})\s*$", text)
    if match is None:
        raise AssertionError("Dockerfile.frontend has no digest-pinned nginx serve stage")
    return match.group(1)


def prove_frontend_csp_served(label: str, conf_text: str) -> None:
    """Owner ruling 2026-09-27: the SPA is SERVED with exactly the approved CSP
    (img-src adds only https://tile.openstreetmap.org) on BOTH the document and
    a static asset (the add_header copy in the asset location), one header each.

    Runs the Dockerfile's own pinned nginx with the real config; the backend
    upstream only has to resolve at startup, never answer.
    """
    from verify_public_exposure_boundary import FRONTEND_CSP

    name = f"wrf-fe-csp-{uuid.uuid4().hex[:10]}"
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "html" / "assets").mkdir(parents=True)
        (root / "html" / "index.html").write_text("<!doctype html><title>csp</title>\n", encoding="utf-8")
        (root / "html" / "assets" / "app.js").write_text("void 0;\n", encoding="utf-8")
        (root / "default.conf").write_text(conf_text, encoding="utf-8")
        for path in (root, root / "html", root / "html" / "assets"):
            path.chmod(0o755)
        for path in (root / "default.conf", root / "html" / "index.html", root / "html" / "assets" / "app.js"):
            path.chmod(0o644)
        try:
            run("docker", "pull", "--quiet", frontend_nginx_image())  # public, digest-pinned
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-backend:127.0.0.1",
                "-p", "127.0.0.1::5000",
                "-v", f"{root / 'default.conf'}:/etc/nginx/conf.d/default.conf:ro",
                "-v", f"{root / 'html'}:/usr/share/nginx/html:ro",
                frontend_nginx_image(),
            )
            for _ in range(50):
                mapped = run("docker", "port", name, "5000/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/") == 200:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                logs = run("docker", "logs", name, check=False)
                raise AssertionError(f"[{label}] frontend nginx did not come up: {logs}")
            for path in ("/", "/assets/app.js", "/map"):
                headers = run("curl", "-sS", "-D", "-", "-o", "/dev/null", "--max-time", "3", f"http://{mapped}{path}")
                values = [line.split(":", 1)[1].strip() for line in headers.splitlines()
                          if line.lower().startswith("content-security-policy:")]
                if values != [FRONTEND_CSP]:
                    raise AssertionError(f"[{label}] {path} served CSP {values!r}, want exactly one approved header")
            print(f"PASS [{label}] frontend nginx serves exactly the approved CSP on /, /map and a static asset")
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)


def prove_tunnel_address_gives_per_visitor_buckets(config_text: str, container_port: str) -> None:
    """Use the visitor's address behind the tunnel, from that one peer only.

    Runs the edge on a scratch network pinned to the production wrfcoin-ingress
    subnet, at its production address, with a stub upstream that echoes the
    headers it received. Requests come from real containers, so the connection
    peer is what production would see:

      10.251.0.13  the tunnel container: Cf-Connecting-IP keys the buckets;
                   X-Forwarded-For does not; upstream gets "<visitor>, <tunnel>"
      10.251.0.14  any other container: both headers ignored, one shared bucket
      10.251.0.1   the gateway, via the published port (the Funnel route): the same

    The tunnel peer is trusted to carry Cloudflare's header, so what a visitor
    can do through it is limited to X-Forwarded-For and X-Real-IP, which
    Cloudflare forwards as sent; that is what the rotation below sends.
    """
    label = "funnel-edge-tunnel"
    tunnel_ip, other_ip, edge_ip, stub_ip = "10.251.0.13", "10.251.0.14", "10.251.0.12", "10.251.0.20"
    suffix = uuid.uuid4().hex[:10]
    edge, stub = f"wrf-edge-tun-{suffix}", f"wrf-stub-tun-{suffix}"
    tunnel, other = f"wrf-peer-tun-{suffix}", f"wrf-peer-other-{suffix}"
    network = f"wrf-ingress-{suffix}"
    claim_path = "/api/onboarding/faucet/claim"

    def from_peer(peer: str, path: str, method: str = "GET", headers: tuple[str, ...] = ()) -> tuple[int, str]:
        """One request from inside `peer`, with busybox wget from the edge image."""
        header_args = [arg for header in headers for arg in ("--header", header)]
        post_args = ["--post-data="] if method == "POST" else []
        done = subprocess.run(
            ("docker", "exec", peer, "wget", "-S", "-O", "-", "-T", "3", *post_args, *header_args,
             f"http://{edge_ip}:{container_port}{path}"),
            capture_output=True, text=True,
        )
        code = re.search(r"HTTP/1\.\d (\d{3})", done.stderr)
        if code is None:
            raise AssertionError(f"[{label}] no HTTP status from {peer}: {done.stderr.strip()}")
        return int(code.group(1)), done.stdout

    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        stub_dir = caddy_dir / "stub"
        stub_dir.mkdir()
        (stub_dir / "Caddyfile").write_text(
            "{\n\tauto_https off\n\tadmin off\n}\n:4001 {\n\trespond \""
            "xff={http.request.header.X-Forwarded-For}|real={http.request.header.X-Real-IP}"
            "|cf={http.request.header.Cf-Connecting-IP}\" 200\n}\n",
            encoding="utf-8",
        )
        try:
            created = subprocess.run(
                ("docker", "network", "create", "--driver", "bridge",
                 "--subnet", "10.251.0.0/24", "--gateway", "10.251.0.1", network),
                capture_output=True, text=True,
            )
            if created.returncode:
                raise AssertionError(
                    f"[{label}] could not create the pinned 10.251.0.0/24 scratch network "
                    f"(is a wrfcoin-ingress network already up on this host?): {created.stderr.strip()}"
                )
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", stub, "--network", network, "--ip", stub_ip,
                "-v", f"{stub_dir}:/etc/caddy:ro", IMAGE, "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", edge, "--network", network, "--ip", edge_ip,
                "--add-host", f"wrfcoin-testnet-backend:{stub_ip}",
                "--add-host", f"wrfcoin-testnet-frontend:{stub_ip}",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for peer, ip in ((tunnel, tunnel_ip), (other, other_ip)):
                run("docker", "run", "--pull", "never", "--rm", "-d", "--name", peer, "--network", network, "--ip", ip,
                    IMAGE, "sleep", "300")
            for _ in range(30):
                mapped = run("docker", "port", edge, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                logs = run("docker", "logs", edge, check=False)
                raise AssertionError(f"[{label}] edge did not come up: {logs}")

            cf = lambda visitor: f"Cf-Connecting-IP: {visitor}"
            claim = lambda peer, *headers: from_peer(peer, claim_path, "POST", headers)[0]

            # 1. Through the tunnel, two visitors do not share a bucket.
            visitor_a = [claim(tunnel, cf("203.0.113.5")) for _ in range(8)]
            if 429 not in visitor_a or 429 in visitor_a[:5]:
                raise AssertionError(f"[{label}] visitor A should get 5 admitted then 429: {visitor_a}")
            visitor_b = claim(tunnel, cf("198.51.100.9"))
            if visitor_b == 429:
                raise AssertionError(f"[{label}] visitor B shares visitor A's bucket (A: {visitor_a})")
            print(f"PASS [{label}] visitor A {visitor_a} is limited while visitor B gets {visitor_b}")

            # 2. Through the tunnel, a rotating X-Forwarded-For does not move the key.
            rotated = [
                claim(tunnel, cf("203.0.113.6"), f"X-Forwarded-For: 192.0.2.{n}, 203.0.113.6",
                      f"X-Real-IP: 192.0.2.{n}")
                for n in range(1, 9)
            ]
            if 429 not in rotated:
                raise AssertionError(f"[{label}] X-Forwarded-For moved the key through the tunnel: {rotated}")
            print(f"PASS [{label}] rotating X-Forwarded-For/X-Real-IP through the tunnel changed nothing: {rotated}")

            # 3. Any other container is ignored, in either header.
            other_rotated = [
                claim(other, cf(f"192.0.2.{n}"), f"X-Forwarded-For: 192.0.2.{n}") for n in range(1, 9)
            ]
            if 429 not in other_rotated:
                raise AssertionError(f"[{label}] a non-tunnel container chose its own bucket: {other_rotated}")
            print(f"PASS [{label}] a spoofed header from another container is ignored: {other_rotated}")

            # 4. So is the gateway: the route Funnel traffic and CT101 itself use.
            gateway_rotated = [
                status(mapped, claim_path, "POST", (cf(f"192.0.2.{n}"), f"X-Forwarded-For: 192.0.2.{n}"))
                for n in range(1, 9)
            ]
            if 429 not in gateway_rotated:
                raise AssertionError(f"[{label}] the gateway route chose its own bucket: {gateway_rotated}")
            print(f"PASS [{label}] a spoofed header through the published port is ignored: {gateway_rotated}")

            # 5. What upstream receives, on each route. /api/build is proxied to the
            # backend and allowlisted without a gate.
            spoof = ("X-Forwarded-For: 192.0.2.7, 203.0.113.77", "X-Real-IP: 192.0.2.8")
            expected = {
                "tunnel": (tunnel, (cf("203.0.113.77"), *spoof), f"xff=203.0.113.77, {tunnel_ip}|real=|cf="),
                "other": (other, (cf("203.0.113.77"), *spoof), f"xff={other_ip}|real=|cf="),
                # Fails closed: no usable header means the shared peer key.
                "tunnel-no-header": (tunnel, spoof, f"xff={tunnel_ip}, {tunnel_ip}|real=|cf="),
                "tunnel-bad-header": (tunnel, (cf("not-an-address"), *spoof), f"xff={tunnel_ip}, {tunnel_ip}|real=|cf="),
            }
            for route, (peer, headers, want) in expected.items():
                code, body = from_peer(peer, "/api/build", "GET", headers)
                if code != 200 or body.strip() != want:
                    raise AssertionError(f"[{label}] upstream view on {route}: {code} {body!r}, want {want!r}")
            print(f"PASS [{label}] upstream receives only the address the edge resolved, on every route")

            # 6. The access log agrees, and still records the header as it arrived.
            time.sleep(0.5)
            log_streams = subprocess.run(("docker", "logs", edge), capture_output=True, text=True)
            entries = []
            for line in (log_streams.stdout + log_streams.stderr).splitlines():
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            matching = [e for e in entries if e.get("inbound_x_forwarded_for") == "192.0.2.7, 203.0.113.77"]
            resolved = {e.get("request", {}).get("client_ip") for e in matching}
            if resolved != {"203.0.113.77", other_ip, tunnel_ip}:
                raise AssertionError(f"[{label}] access log client_ip values: {resolved}")
            print(f"PASS [{label}] access log client_ip matches each route; inbound X-Forwarded-For kept as sent")
        finally:
            for container in (edge, stub, tunnel, other):
                subprocess.run(("docker", "rm", "-f", container), capture_output=True)
            subprocess.run(("docker", "network", "rm", network), capture_output=True)


# S1 + S2 website-parity reads (own wallet with Bearer, governance, weather). Each case is
# (method, path, extra curl headers, expected status): 502 = admitted past the edge (no upstream here),
# 404 = the edge allowlist refused it, 400 = the #1051 non-canonical guard.
PARITY_ADDR = "0x" + "a1" * 20
PARITY_BEARER = ("Authorization: Bearer test-session",)
_W = f"/api/wallet/{PARITY_ADDR}"
_T = f"{_W}/transactions"
_C = "f662f1e6a3e3c2cf" * 4  # a commit ID: 64 lowercase hex
PARITY_WALLET_CASES = (
    ("GET", _W, PARITY_BEARER, 502),
    ("GET", f"/api/wallet/0x{'A1' * 20}", PARITY_BEARER, 502),
    ("GET", f"{_T}?limit=20&offset=0", PARITY_BEARER, 502),  # exactly what the mobile app sends
    ("GET", f"{_T}?limit=1&offset=0", PARITY_BEARER, 502),
    ("GET", f"{_T}?limit=50&offset=999999", PARITY_BEARER, 502),
    # Reward paging, in the order the backend forwards it.
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=1", PARITY_BEARER, 502),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=100", PARITY_BEARER, 502),
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C}", PARITY_BEARER, 502),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=100&creditAfter={_C}", PARITY_BEARER, 502),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=100&creditAfter={_C}", (), 404),
    # Missing / wrong credential: never proxied.
    ("GET", _W, (), 404),
    ("GET", _T + "?limit=20&offset=0", (), 404),
    ("GET", _W, ("Authorization: Basic dGVzdDp0ZXN0",), 404),
    ("GET", _W, ("Authorization: bearer lower",), 404),
    ("GET", _W, ("Authorization: Bearer",), 404),
    # Query lock.
    ("GET", _W + "?x=1", PARITY_BEARER, 404),
    ("GET", _T, PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=51&offset=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=100&offset=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=0&offset=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=020&offset=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=1234567", PARITY_BEARER, 404),
    ("GET", f"{_T}?offset=0&limit=20", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=101", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditAfter=", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C[:-1]}", PARITY_BEARER, 404),  # 63 hex
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C}a", PARITY_BEARER, 404),  # 65 hex
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C.upper()}", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C[:-3]}%26", PARITY_BEARER, 404),  # encoded
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C}&creditLimit=1", PARITY_BEARER, 404),  # reordered
    ("GET", f"{_T}?limit=20&creditLimit=1&offset=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?creditLimit=1&limit=20&offset=0", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=1&creditLimit=2", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditAfter={_C}&creditAfter={_C}", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&creditLimit=1&page=2", PARITY_BEARER, 404),
    ("GET", f"{_T}?limit=20&offset=0&page=2", PARITY_BEARER, 404),
    ("GET", f"{_T}?x=1&limit=20&offset=0", PARITY_BEARER, 404),
    # Address shape, siblings, methods.
    ("GET", f"/api/wallet/0x{'a1' * 19}a", PARITY_BEARER, 404),  # 39 hex
    ("GET", f"/api/wallet/0x{'a1' * 20}b", PARITY_BEARER, 404),  # 41 hex
    ("GET", f"/api/wallet/{'a1' * 20}", PARITY_BEARER, 404),  # no 0x
    ("GET", _W + "/", PARITY_BEARER, 404),
    ("GET", _T + "/", PARITY_BEARER, 404),
    ("GET", _T + "x?limit=20&offset=0", PARITY_BEARER, 404),
    ("GET", _W + "/nonce", PARITY_BEARER, 502),
    ("GET", _W + "/nfts", PARITY_BEARER, 404),
    ("GET", _W + "/data", PARITY_BEARER, 404),
    ("GET", "/api/wallet/send", PARITY_BEARER, 404),
    ("GET", "/api/wallet/mnemonic/generate", PARITY_BEARER, 404),
    ("POST", "/api/wallet/send", PARITY_BEARER, 404),
    ("POST", "/api/wallet/send-private", PARITY_BEARER, 404),
    ("POST", "/api/wallet/estimate-gas", PARITY_BEARER, 404),
    ("POST", "/api/wallet/mnemonic/generate", PARITY_BEARER, 404),
    ("POST", _W, PARITY_BEARER, 404),
    ("POST", _T + "?limit=20&offset=0", PARITY_BEARER, 404),
    ("PUT", _W, PARITY_BEARER, 404),
    ("DELETE", _W, PARITY_BEARER, 404),
    ("GET", f"/api/wallet/x/../{PARITY_ADDR[2:]}", PARITY_BEARER, 400),
    ("GET", f"{_W}/%2e%2e/{PARITY_ADDR}", PARITY_BEARER, 400),
)
_P = "/api/governance/proposals"
PARITY_GOVERNANCE_CASES = (
    ("GET", _P, (), 502),
    ("GET", _P + "?limit=100&offset=0", (), 502),
    ("GET", _P + "?limit=1&offset=999999", (), 502),
    ("GET", _P + "/prop-002", (), 502),
    ("GET", _P + "/Abc_DEF-123", (), 502),
    ("GET", _P + "/" + "a" * 128, (), 502),
    ("GET", "/api/governance/treasury", (), 502),
    ("GET", _P + "?limit=101&offset=0", (), 404),
    ("GET", _P + "?limit=0&offset=0", (), 404),
    ("GET", _P + "?limit=100", (), 404),
    ("GET", _P + "?offset=0&limit=10", (), 404),
    ("GET", _P + "?page=2", (), 404),
    ("GET", _P + "?limit=10&offset=0&x=1", (), 404),
    ("GET", _P + "?x=1", (), 404),
    ("GET", _P + "/", (), 404),
    ("GET", _P + "x", (), 404),
    ("GET", _P + "/" + "a" * 129, (), 404),
    ("GET", _P + "/a.b", (), 404),
    ("GET", _P + "/prop-002?x=1", (), 404),
    ("GET", _P + "/prop-002/votes", (), 404),
    ("GET", _P + "/prop-002/vote", (), 404),
    ("GET", _P + "/prop-002/activate", (), 404),
    ("GET", "/api/governance/treasury?x=1", (), 404),
    ("GET", "/api/governance/treasury/", (), 404),
    ("GET", "/api/governance/treasury/transactions", (), 404),
    ("GET", "/api/governance/delegations", (), 404),
    ("GET", "/api/governance/delegate", (), 404),
    ("GET", "/api/governance/status", (), 404),
    ("GET", "/api/governance/analytics", (), 404),
    ("POST", _P, (), 404),
    ("POST", _P + "/prop-002", (), 404),
    ("POST", _P + "/prop-002/vote", (), 404),
    ("PUT", _P + "/prop-002/activate", (), 404),
    ("POST", "/api/governance/treasury", (), 404),
    ("DELETE", _P + "/prop-002", (), 404),
    ("GET", "/api/governance/x/../proposals", (), 400),
)
_C = "/api/weather/current"
_F = "/api/weather/forecast"
_WORLD = "/api/weather/world"
PARITY_WEATHER_CASES = (
    ("GET", f"{_C}/47.6,-122.3", (), 502),
    ("GET", f"{_C}/-33.9,151.2", (), 502),
    ("GET", f"{_C}/0.0,-0.0", (), 502),
    ("GET", f"{_C}/47.6%2C-122.3", (), 502),  # encoded comma decodes to the same cell
    ("GET", f"{_F}/47.6,-122.3?type=hourly&days=1", (), 502),
    ("GET", f"{_F}/47.6,-122.3?days=14", (), 502),
    ("GET", f"{_WORLD}/35.7,139.7", (), 502),
    ("GET", f"{_WORLD}/-33.9,-0.0", (), 502),
    ("GET", f"{_WORLD}/35.71,139.7", (), 404),  # two decimals
    ("GET", f"{_WORLD}/35.7,139.71", (), 404),
    ("GET", f"{_WORLD}/35,139", (), 404),
    ("GET", f"{_WORLD}/35.7,139.7?days=5", (), 404),
    ("GET", f"{_WORLD}/35.7,139.7?lat=1.0&lng=2.0", (), 404),
    ("GET", f"{_WORLD}/35.7,139.7/", (), 404),
    ("GET", f"{_WORLD}/35.7,139.7/x", (), 404),
    ("GET", _WORLD, (), 404),
    ("POST", f"{_WORLD}/35.7,139.7", (), 404),
    ("PUT", f"{_WORLD}/35.7,139.7", (), 404),
    ("HEAD", f"{_WORLD}/35.7,139.7", (), 404),
    ("GET", f"{_C}/47.65,-122.3", (), 404),  # two decimals
    ("GET", f"{_C}/47.6,-122.35", (), 404),
    ("GET", f"{_C}/47,-122.3", (), 404),  # no decimal
    ("GET", f"{_C}/47.6,-122", (), 404),
    ("GET", f"{_C}/147.6,-122.3", (), 404),  # 3-digit latitude
    ("GET", f"{_C}/47.6,-1222.3", (), 404),
    ("GET", f"{_C}/+47.6,-122.3", (), 404),
    ("GET", f"{_C}/47.6e0,-122.3", (), 404),
    ("GET", f"{_C}/47.6,-122.3/", (), 404),
    ("GET", f"{_C}/47.6,-122.3/x", (), 404),
    ("GET", f"{_C}/abc", (), 404),
    ("GET", _C, (), 404),
    ("GET", f"{_C}/47.6,-122.3?lat=1.0&lng=2.0", (), 404),  # query coordinates would override the path
    ("GET", f"{_C}/47.6,-122.3?x=1", (), 404),
    ("GET", f"{_F}/47.6,-122.3", (), 404),
    ("GET", f"{_F}/47.6,-122.3?days=7", (), 404),
    ("GET", f"{_F}/47.6,-122.3?days=014", (), 404),
    ("GET", f"{_F}/47.6,-122.3?type=hourly&days=2", (), 404),
    ("GET", f"{_F}/47.6,-122.3?days=14&type=hourly", (), 404),
    ("GET", f"{_F}/47.6,-122.3?days=14&unit=days", (), 404),
    ("GET", f"{_F}/47.6,-122.3?type=daily&days=14", (), 404),
    ("GET", f"{_F}/47.65,-122.3?days=14", (), 404),
    ("GET", f"{_F}/47.6,-122.3?lat=1.0&lng=2.0&days=14", (), 404),
    ("POST", f"{_C}/47.6,-122.3", (), 404),
    ("POST", f"{_F}/47.6,-122.3?days=14", (), 404),
    ("GET", "/api/weather/data/47.6,-122.3", (), 404),
    ("GET", "/api/weather/historical/47.6,-122.3", (), 404),
    ("GET", "/api/weather/providers", (), 404),
    ("GET", "/api/weather/alerts/47.6,-122.3", (), 404),
    ("GET", "/api/weather/x/../current/47.6,-122.3", (), 400),
)

# Public forecaster pages (frontend forecastersPath/forecasterPath) and the mobile explorer summary.
_FC = "/api/forecasters"
_FK = "c_0123456789abcdef01234567"
_XS = "/api/explorer/summary"
FORECASTER_EXPLORER_CASES = (
    ("GET", _FC + "?period=7d&limit=25", (), 502),  # exactly what PublicForecastersPage sends
    ("GET", _FC + "?period=30d&limit=100", (), 502),
    ("GET", _FC + "?period=all&limit=1", (), 502),
    ("GET", f"{_FC}/{_FK}", (), 502),
    ("GET", _XS, (), 502),  # exactly what the mobile explorer sends
    ("GET", _FC, (), 404),
    ("GET", _FC + "?period=7d", (), 404),
    ("GET", _FC + "?limit=25&period=7d", (), 404),
    ("GET", _FC + "?period=7d&limit=0", (), 404),
    ("GET", _FC + "?period=7d&limit=101", (), 404),
    ("GET", _FC + "?period=7d&limit=025", (), 404),
    ("GET", _FC + "?period=1y&limit=25", (), 404),
    ("GET", _FC + "?period=7d&limit=25&x=1", (), 404),
    ("GET", _FC + "/", (), 404),
    ("GET", f"{_FC}/0x{'a' * 40}", (), 404),  # raw address lookups never reach the backend
    ("GET", f"{_FC}/c_{'A' * 24}", (), 404),
    ("GET", f"{_FC}/c_{'a' * 23}", (), 404),
    ("GET", f"{_FC}/{_FK}?x=1", (), 404),
    ("GET", f"{_FC}/{_FK}/x", (), 404),
    ("GET", _XS + "?x=1", (), 404),
    ("GET", _XS + "/", (), 404),
    ("GET", "/api/explorer", (), 404),
    ("GET", "/api/explorer/blocks", (), 404),
    ("POST", _FC + "?period=7d&limit=25", (), 404),
    ("POST", _XS, (), 404),
    ("DELETE", f"{_FC}/{_FK}", (), 404),
    ("GET", f"{_FC}/x/../{_FK}", (), 400),
)

# Proof card for one station reading (backend#229; frontend proofCardPath).
_PC = "/api/proofs"
_PK = "c0" * 32
PROOF_CARD_CASES = (
    ("GET", f"{_PC}/{_PK}", (), 502),  # what the station page link sends without a height
    ("GET", f"{_PC}/{_PK}?h=4890", (), 502),  # what a share link sends
    ("GET", f"{_PC}/{_PK}?h=1", (), 502),
    ("GET", f"{_PC}/{_PK}?h=999999999999", (), 502),
    ("GET", f"{_PC}/{_PK}?h=0", (), 404),
    ("GET", f"{_PC}/{_PK}?h=04890", (), 404),
    ("GET", f"{_PC}/{_PK}?h=1234567890123", (), 404),
    ("GET", f"{_PC}/{_PK}?h=", (), 404),
    ("GET", f"{_PC}/{_PK}?h=1&x=1", (), 404),
    ("GET", f"{_PC}/{_PK}?x=1", (), 404),
    ("GET", f"{_PC}/{_PK.upper()}", (), 404),
    ("GET", f"{_PC}/0x{_PK}", (), 404),
    ("GET", f"{_PC}/{_PK[:-1]}", (), 404),
    ("GET", f"{_PC}/{_PK}/badge.svg", (), 404),
    ("GET", f"{_PC}/{_PK}/", (), 404),
    ("GET", _PC, (), 404),
    ("GET", _PC + "/", (), 404),
    ("POST", f"{_PC}/{_PK}", (), 404),
    ("DELETE", f"{_PC}/{_PK}", (), 404),
    ("GET", f"{_PC}/x/../{_PK}", (), 400),
)

# Producers and bonded nodes page (frontend NETWORK_NODES_PATH).
_NN = "/api/network/nodes"
NETWORK_NODES_CASES = (
    ("GET", _NN, (), 502),  # exactly what the /nodes page sends
    ("GET", _NN + "?x=1", (), 404),
    ("GET", _NN + "/", (), 404),
    ("GET", _NN + "/extra", (), 404),
    ("GET", "/api/network", (), 404),
    ("GET", "/api/network/info", (), 404),
    ("GET", "/api/network/peers", (), 404),
    ("POST", _NN, (), 404),
    ("DELETE", _NN, (), 404),
    ("GET", "/api/network/x/../nodes", (), 400),
)

# Network status page (owner decision 2026-11-01; frontend NETWORK_STATUS_PATH).
_NS = "/api/public/network-status"
NETWORK_STATUS_CASES = (
    ("GET", _NS, (), 502),  # exactly what the /status page sends
    ("GET", _NS + "?window=2048", (), 404),
    ("GET", _NS + "/", (), 404),
    ("GET", _NS + "/extra", (), 404),
    ("GET", "/api/public", (), 404),
    ("GET", "/api/public/network-statusx", (), 404),
    ("GET", "/api/public/x", (), 404),
    ("POST", _NS, (), 404),
    ("DELETE", _NS, (), 404),
    ("GET", "/api/public/x/../network-status", (), 400),
)

# Public supply reads for listing sites (backend#143): exact anchored regex, GET only, no query.
_SUP_T = "/api/public/supply/total"
_SUP_C = "/api/public/supply/circulating"
_SUP_M = "/api/public/supply/max"
PUBLIC_SUPPLY_CASES = (
    ("GET", _SUP_T, (), 502),
    ("GET", _SUP_C, (), 502),
    ("GET", _SUP_M, (), 502),
    ("GET", _SUP_T + "?format=json", (), 404),
    ("GET", _SUP_C + "?x=1", (), 404),
    ("GET", _SUP_M + "?x=1", (), 404),
    ("GET", "/api/public/supply", (), 404),
    ("GET", "/api/public/supply/", (), 404),
    ("GET", "/api/public/supply/burned", (), 404),
    ("GET", _SUP_T + "/", (), 404),
    ("GET", _SUP_T + "x", (), 404),
    ("GET", "/api/public/supply/Total", (), 404),
    ("GET", "/api/public/supply/Circulating", (), 404),
    ("GET", "/api/public/supply/Max", (), 404),
    ("POST", _SUP_T, (), 404),
    ("HEAD", _SUP_C, (), 404),
    ("DELETE", _SUP_M, (), 404),
    ("GET", "/api/public/supply/x/../total", (), 400),
)

# Owner ruling 2026-11-01: bring-your-own-key Wolfram reading check. POST + application/json only,
# exact path, no query (the caller's AppID rides in the body, never in a logged URL).
_WR = "/api/integrations/wolfram/reading-check"
_JSON = ("Content-Type: application/json",)
WOLFRAM_READING_CHECK_CASES = (
    ("POST", _WR, _JSON, 502),  # exactly what the station page sends
    ("POST", _WR, (), 404),
    ("POST", _WR, ("Content-Type: text/plain",), 404),
    ("POST", _WR + "?appid=x", _JSON, 404),
    ("POST", _WR + "/", _JSON, 404),
    ("POST", "/api/integrations/wolfram/query", _JSON, 404),
    ("POST", "/api/integrations/wolfram/execute", _JSON, 404),
    ("GET", "/api/integrations/wolfram/settings", (), 404),
    ("GET", _WR, (), 404),
    ("PUT", _WR, _JSON, 404),
    ("POST", "/api/integrations/x/../wolfram/reading-check", _JSON, 400),
)
# Station calibration certificate status (core4#388/#435; frontend CalibrationService). Alias only,
# no query; the signed submit/revoke POSTs never pass the edge.
_CC = "/api/calibration-certificates"
_CA = "st_7d29a4c1e0b8"
CALIBRATION_CASES = (
    ("GET", f"{_CC}/station/{_CA}", (), 502),  # what the station page sends
    ("GET", f"{_CC}/station/st_000000000000", (), 502),
    ("GET", f"{_CC}/station/{_CA}?x=1", (), 404),
    ("GET", f"{_CC}/station/{_CA.upper()}", (), 404),
    ("GET", f"{_CC}/station/{_CA}0", (), 404),
    ("GET", f"{_CC}/station/{_CA[:-1]}", (), 404),
    ("GET", f"{_CC}/station/PWS-DULUTH-JANEDOE-01", (), 404),  # a raw station id never matches
    ("GET", f"{_CC}/station/{_CA}/", (), 404),
    ("GET", f"{_CC}/station/{_CA}/history", (), 404),
    ("GET", f"{_CC}/station", (), 404),
    ("GET", _CC, (), 404),
    ("POST", _CC, (), 404),  # submit stays on the operator network
    ("POST", f"{_CC}/revocations", (), 404),
    ("POST", f"{_CC}/station/{_CA}", (), 404),
    ("DELETE", f"{_CC}/station/{_CA}", (), 404),
    ("GET", f"{_CC}/x/../station/{_CA}", (), 400),
)
# The same for the moment one reading was taken: 10 digits of Unix seconds.
CALIBRATION_AT_CASES = (
    ("GET", f"{_CC}/station/{_CA}/at/1791000000", (), 502),
    ("GET", f"{_CC}/station/{_CA}/at/1791000000?x=1", (), 404),
    ("GET", f"{_CC}/station/{_CA}/at/1791000000/", (), 404),
    ("GET", f"{_CC}/station/{_CA}/at/179100000", (), 404),
    ("GET", f"{_CC}/station/{_CA}/at/1791000000000", (), 404),
    ("GET", f"{_CC}/station/{_CA}/at/now", (), 404),
    ("GET", f"{_CC}/station/{_CA}/at/", (), 404),
    ("GET", f"{_CC}/station/{_CA}/at", (), 404),
    ("GET", f"{_CC}/station/{_CA.upper()}/at/1791000000", (), 404),
    ("GET", f"{_CC}/station/PWS-DULUTH-JANEDOE-01/at/1791000000", (), 404),
    ("POST", f"{_CC}/station/{_CA}/at/1791000000", (), 404),
    ("DELETE", f"{_CC}/station/{_CA}/at/1791000000", (), 404),
    ("GET", f"{_CC}/station/{_CA}/x/../at/1791000000", (), 400),
)


# Weekly forecast competition (backend#251; frontend COMPETITIONS_PATH / competitionWeekPath).
_CP = "/api/competitions"
COMPETITION_CASES = (
    ("GET", _CP, (), 502),
    ("GET", f"{_CP}/current", (), 502),
    ("GET", f"{_CP}/2026-W45", (), 502),
    ("GET", f"{_CP}/2026-W01", (), 502),
    ("GET", f"{_CP}/2026-W53", (), 502),
    ("GET", f"{_CP}/2026-W54", (), 404),
    ("GET", f"{_CP}/2026-W00", (), 404),
    ("GET", f"{_CP}/2026-w45", (), 404),
    ("GET", f"{_CP}/2026-W5", (), 404),
    ("GET", f"{_CP}/", (), 404),
    ("GET", f"{_CP}/current/", (), 404),
    ("GET", f"{_CP}/abc/leaderboard", (), 404),
    ("GET", f"{_CP}?limit=5", (), 404),
    ("GET", f"{_CP}/current?limit=5", (), 404),
    ("POST", _CP, (), 404),
    ("DELETE", f"{_CP}/2026-W45", (), 404),
    ("GET", f"{_CP}/x/../current", (), 400),
)

# Payout notifications (backend#389): config public; Bearer for subscription routes; JSON for bodies.
_N = "/api/notifications"
_NID = "0b0b0b0b-1c1c-4d4d-8e8e-9f9f9f9f9f9f"
_NADDR = "0x" + "a1" * 20
_BJ = PARITY_BEARER + _JSON
NOTIFICATION_CASES = (
    ("GET", f"{_N}/config", (), 502),
    ("POST", f"{_N}/subscriptions", _BJ, 502),
    ("GET", f"{_N}/subscriptions/{_NADDR}", PARITY_BEARER, 502),
    ("DELETE", f"{_N}/subscriptions/{_NID}", PARITY_BEARER, 502),
    ("POST", f"{_N}/subscriptions/{_NID}/test", PARITY_BEARER, 502),
    ("POST", f"{_N}/unsubscribe", _JSON, 502),
    # Bearer missing: never proxied.
    ("POST", f"{_N}/subscriptions", _JSON, 404),
    ("GET", f"{_N}/subscriptions/{_NADDR}", (), 404),
    ("DELETE", f"{_N}/subscriptions/{_NID}", (), 404),
    ("POST", f"{_N}/subscriptions/{_NID}/test", (), 404),
    # Wrong content type, method, shape or query.
    ("POST", f"{_N}/subscriptions", PARITY_BEARER + ("Content-Type: text/plain",), 404),
    ("POST", f"{_N}/unsubscribe", (), 404),
    ("GET", f"{_N}/config?x=1", (), 404),
    ("POST", f"{_N}/config", _JSON, 404),
    ("GET", f"{_N}/subscriptions", PARITY_BEARER, 404),
    ("GET", f"{_N}/subscriptions/{_NADDR[:-1]}", PARITY_BEARER, 404),
    ("DELETE", f"{_N}/subscriptions/{_NID.upper()}", PARITY_BEARER, 404),
    ("DELETE", f"{_N}/subscriptions/{_NADDR}", PARITY_BEARER, 404),
    ("GET", f"{_N}/subscriptions/{_NID}/test", PARITY_BEARER, 404),
    ("POST", f"{_N}/subscriptions?x=1", _BJ, 404),
    ("POST", f"{_N}/webhooks", _BJ, 404),
    ("GET", f"{_N}/x/../config", (), 400),
)

# Demo items 7, 8 and 10 (forecast check, friend challenges, free-play duels): exactly what the
# frontend publicReadonlyApi.ts / walletApi.ts and the phone's ApiConstants send.
_FV = "/api/forecast-verification"
_CK = "c0" * 32
FORECAST_CHECK_CASES = (
    ("GET", f"{_FV}/summary", (), 502),
    ("GET", f"{_FV}/forecasts/{_CK}", (), 502),
    ("POST", f"{_FV}/forecasts", _JSON, 502),  # no bearer: the record proves itself
    ("GET", f"{_FV}/summary?x=1", (), 404),
    ("GET", f"{_FV}/forecasts/{_CK.upper()}", (), 404),
    ("GET", f"{_FV}/forecasts/{_CK[:-1]}", (), 404),
    ("GET", f"{_FV}/forecasts", (), 404),
    ("POST", f"{_FV}/forecasts", (), 404),  # JSON only
    ("POST", f"{_FV}/forecasts?x=1", _JSON, 404),
    ("POST", f"{_FV}/forecasts/{_CK}", _JSON, 404),
    ("POST", f"{_FV}/compute/forecast/verify", _JSON, 404),  # the gridded bearer POST stays off the edge
    ("PUT", f"{_FV}/forecasts", _JSON, 404),
    ("GET", f"{_FV}/x/../summary", (), 400),
)
_CH = "/api/challenges"
CHALLENGE_CASES = (
    ("GET", f"{_CH}/code/RAIN-7K2Q", (), 502),
    ("GET", _CH, PARITY_BEARER, 502),
    ("POST", _CH, _BJ, 502),
    ("POST", f"{_CH}/join", _BJ, 502),
    ("POST", f"{_CH}/sync", _BJ, 502),
    ("GET", _CH, (), 404),  # the caller's list needs the wallet bearer
    ("POST", _CH, _JSON, 404),
    ("POST", f"{_CH}/join", PARITY_BEARER, 404),  # JSON only
    ("GET", f"{_CH}/code/rain-7k2q", (), 404),
    ("GET", f"{_CH}/code/RAIN7K2Q", (), 404),
    ("GET", f"{_CH}/code/RAIN-7K2Q?x=1", (), 404),
    ("GET", f"{_CH}/active", (), 404),  # the 2026-04 routes stay unreachable
    ("POST", f"{_CH}/x/claim", _BJ, 404),
    ("POST", f"{_CH}/leave", _BJ, 404),
    ("DELETE", _CH, PARITY_BEARER, 404),
    ("GET", f"{_CH}/x/../code/RAIN-7K2Q", (), 400),
)
_DU = "/api/duels"
_DID = "6f1d2c4e-8a8b-4c1e-9d6a-1f2e3d4c5b6a"
DUEL_CASES = (
    ("GET", _DU, (), 502),
    ("GET", f"{_DU}/{_DID}", (), 502),
    ("GET", f"{_DU}/mine", PARITY_BEARER, 502),
    ("POST", _DU, _BJ, 502),
    ("POST", f"{_DU}/{_DID}/accept", _BJ, 502),
    ("POST", f"{_DU}/{_DID}/forecast", _BJ, 502),
    ("POST", f"{_DU}/{_DID}/record", _JSON, 502),  # no bearer: the record proves itself
    ("GET", f"{_DU}/mine", (), 404),
    ("POST", f"{_DU}/{_DID}/accept", _JSON, 404),
    ("POST", _DU, PARITY_BEARER, 404),
    ("GET", f"{_DU}/{_DID.upper()}", (), 404),
    ("GET", f"{_DU}/not-a-uuid", (), 404),
    ("GET", f"{_DU}?x=1", (), 404),
    ("POST", f"{_DU}/create", _BJ, 404),  # the 2026-04 stake routes stay unreachable
    ("POST", f"{_DU}/{_DID}/join", _BJ, 404),
    ("GET", f"{_DU}/{_DID}/result", (), 404),
    ("POST", f"{_DU}/{_DID}/resolve", _BJ, 404),
    ("GET", f"{_DU}/x/../{_DID}", (), 400),
)

# Epic 7 website forecasts (backend#58 website-forecast-routes.ts, frontend /forecast/new): public status;
# own list, draft and signed submit with a wallet Bearer; JSON writes; exact paths, no query.
_WF = "/api/forecasts"
WEBSITE_FORECAST_CASES = (
    ("GET", f"{_WF}/status", (), 502),
    ("GET", f"{_WF}/mine", PARITY_BEARER, 502),
    ("POST", f"{_WF}/draft", _BJ, 502),
    ("POST", f"{_WF}/submit", _BJ, 502),
    ("GET", f"{_WF}/mine", (), 404),  # the own list needs the wallet bearer
    ("POST", f"{_WF}/draft", _JSON, 404),
    ("POST", f"{_WF}/submit", _JSON, 404),
    ("POST", f"{_WF}/submit", PARITY_BEARER, 404),  # JSON only
    ("GET", f"{_WF}/status?x=1", (), 404),
    ("GET", f"{_WF}/mine?limit=5", PARITY_BEARER, 404),
    ("POST", f"{_WF}/submit?x=1", _BJ, 404),
    ("GET", _WF, (), 404),
    ("POST", f"{_WF}/reveal", _BJ, 404),  # the reveal is the backend worker's, never a public route
    ("PUT", f"{_WF}/submit", _BJ, 404),
    ("GET", f"{_WF}/x/../status", (), 400),
)

# Epic 14 bucket forecasts (backend#133 bucket-forecast-routes.ts, frontend /forecast/daily-high): public
# status, questions and leaderboard (only window=7 or window=30); own list and the forecast write with a wallet
# Bearer; JSON write; exact paths, no other query. Points only.
_BF = "/api/bucket-forecasts"
BUCKET_FORECAST_CASES = (
    ("GET", f"{_BF}/status", (), 502),
    ("GET", f"{_BF}/questions", (), 502),
    ("GET", f"{_BF}/leaderboard?window=7", (), 502),
    ("GET", f"{_BF}/leaderboard?window=30", (), 502),
    ("GET", f"{_BF}/mine", PARITY_BEARER, 502),
    ("POST", f"{_BF}/forecast", _BJ, 502),
    ("GET", f"{_BF}/mine", (), 404),  # the own list needs the wallet bearer
    ("POST", f"{_BF}/forecast", _JSON, 404),  # the write needs the wallet bearer
    ("POST", f"{_BF}/forecast", PARITY_BEARER, 404),  # JSON only
    ("GET", f"{_BF}/leaderboard", (), 404),  # the frontend always names the window
    ("GET", f"{_BF}/leaderboard?window=9", (), 404),
    ("GET", f"{_BF}/leaderboard?window=7&x=1", (), 404),
    ("GET", f"{_BF}/questions?day=2026-12-11", (), 404),
    ("GET", f"{_BF}/status?x=1", (), 404),
    ("GET", f"{_BF}/mine?limit=5", PARITY_BEARER, 404),
    ("POST", f"{_BF}/forecast?x=1", _BJ, 404),
    ("GET", _BF, (), 404),
    ("GET", f"{_BF}/forecast", (), 404),
    ("PUT", f"{_BF}/forecast", _BJ, 404),
    ("POST", f"{_BF}/settle", _BJ, 404),  # settling is the backend job's, never a public route
    ("GET", f"{_BF}/x/../status", (), 400),
)

# Epic 8 station owner reads (backend station-owner-insights-routes.ts): the 30-day comparison, the
# private "has this station moved?" hint and the private reading advice. Wallet Bearer, alias only, exact path, GET only, no query.
_SO = "/api/stations/st_0123456789ab"
STATION_OWNER_INSIGHT_CASES = (
    ("GET", f"{_SO}/compare/history", PARITY_BEARER, 502),
    ("GET", f"{_SO}/site-check", PARITY_BEARER, 502),
    ("GET", "/api/stations/st_ffffffffffff/compare/history", PARITY_BEARER, 502),
    ("GET", "/api/stations/st_ffffffffffff/site-check", PARITY_BEARER, 502),
    ("GET", f"{_SO}/reading-check", PARITY_BEARER, 502),
    ("GET", "/api/stations/st_ffffffffffff/reading-check", PARITY_BEARER, 502),
    ("GET", f"{_SO}/compare/history", (), 404),  # a visitor's request stops at the edge
    ("GET", f"{_SO}/site-check", (), 404),
    ("GET", f"{_SO}/compare/history", ("Authorization: bearer lower",), 404),
    ("GET", f"{_SO}/site-check", ("Authorization: Bearer",), 404),
    ("GET", f"{_SO}/compare/history?days=90", PARITY_BEARER, 404),
    ("GET", f"{_SO}/site-check?x=1", PARITY_BEARER, 404),
    ("GET", "/api/stations/abc/compare/history", PARITY_BEARER, 404),  # raw station ids are never admitted
    ("GET", "/api/stations/KMAWELLE-12_x/site-check", PARITY_BEARER, 404),
    ("GET", "/api/stations/st_0123456789AB/compare/history", PARITY_BEARER, 404),
    ("GET", "/api/stations/st_0123456789a/site-check", PARITY_BEARER, 404),
    ("GET", f"{_SO}/compare/history/", PARITY_BEARER, 404),
    ("GET", f"{_SO}/compare/history/x", PARITY_BEARER, 404),
    ("GET", f"{_SO}/site-checks", PARITY_BEARER, 404),
    ("GET", f"{_SO}/site-check/x", PARITY_BEARER, 404),
    ("POST", f"{_SO}/compare/history", PARITY_BEARER, 404),
    ("POST", f"{_SO}/site-check", PARITY_BEARER, 404),
    ("PUT", f"{_SO}/site-check", PARITY_BEARER, 404),
    ("DELETE", f"{_SO}/compare/history", PARITY_BEARER, 404),
    ("GET", f"{_SO}/reading-check", (), 404),
    ("GET", f"{_SO}/reading-check", ("Authorization: Bearer",), 404),
    ("GET", f"{_SO}/reading-check?x=1", PARITY_BEARER, 404),
    ("GET", "/api/stations/KMAWELLE-12_x/reading-check", PARITY_BEARER, 404),
    ("GET", "/api/stations/st_0123456789a/reading-check", PARITY_BEARER, 404),
    ("GET", f"{_SO}/reading-checks", PARITY_BEARER, 404),
    ("GET", f"{_SO}/reading-check/x", PARITY_BEARER, 404),
    ("POST", f"{_SO}/reading-check", PARITY_BEARER, 404),
    ("PUT", f"{_SO}/reading-check", PARITY_BEARER, 404),
)

# The station owner's archive answer (backend station-archive-consent-routes.ts), behind its own switch.
_AC = "/api/station-archive-consent/st_0123456789ab"
ARCHIVE_CONSENT_CASES = (
    ("GET", _AC, PARITY_BEARER, 502),
    ("POST", _AC, _JSON, 502),  # no bearer: the owner's signature is the authorization
    ("GET", _AC, (), 404),  # a visitor's request stops at the edge
    ("GET", _AC, ("Authorization: Bearer",), 404),
    ("POST", _AC, (), 404),  # JSON only
    ("POST", _AC, ("Content-Type: text/plain",), 404),
    ("GET", f"{_AC}?x=1", PARITY_BEARER, 404),
    ("POST", f"{_AC}?x=1", _JSON, 404),
    ("GET", "/api/station-archive-consent/pws-0123456789abcdef", PARITY_BEARER, 404),  # raw ids are never admitted
    ("POST", "/api/station-archive-consent/pws-0123456789abcdef", _JSON, 404),
    ("GET", "/api/station-archive-consent/st_0123456789AB", PARITY_BEARER, 404),
    ("GET", f"{_AC}/", PARITY_BEARER, 404),
    ("GET", f"{_AC}/x", PARITY_BEARER, 404),
    ("GET", "/api/station-archive-consent", PARITY_BEARER, 404),
    ("PUT", _AC, _JSON, 404),
    ("DELETE", _AC, PARITY_BEARER, 404),
    ("GET", "/api/station-archive-consent/x/../st_0123456789ab", PARITY_BEARER, 400),
)
# One client's 11th request in a minute, reads and answers counted together.
ARCHIVE_CONSENT_RATE_CASES = (("GET", _AC, PARITY_BEARER, 502), ("POST", _AC, _JSON, 502)) * 5 + (("POST", _AC, _JSON, 429),)

# Epic 6 self-serve bonding (backend bond-admission-routes.ts): JSON packet POST with no bearer; the
# recent list is a public read. Exact paths, no query.
_BA = "/api/bond-admission"
BOND_ADMISSION_CASES = (
    ("POST", _BA, _JSON, 502),
    ("GET", f"{_BA}/recent", (), 502),
    ("POST", _BA, (), 404),  # JSON only
    ("POST", f"{_BA}?x=1", _JSON, 404),
    ("GET", f"{_BA}/recent?limit=5", (), 404),
    ("GET", _BA, (), 404),
    ("POST", f"{_BA}/recent", _JSON, 404),
    ("PUT", _BA, _JSON, 404),
    ("POST", f"{_BA}/", _JSON, 404),
    ("POST", f"{_BA}/sign", _JSON, 404),  # the co-sign is the service's, never a public route
    ("GET", "/api/bond-admissions", (), 404),  # the service's own path is not admitted
    ("GET", f"{_BA}/x/../recent", (), 400),
)

# Phone station registration (backend station-registrar-routes.ts, core4 station_registrar_key): JSON row
# POST with no bearer; the status of one request by its phone station id is a public read. Exact paths, no
# query. Every POST case counts against station_registrar_write (3/min), so the proofs run 3 per edge.
_SR = "/api/station-registrar/requests"
_SR_ID = "mob-" + "3c" * 16
STATION_REGISTRAR_CASES = (
    ("POST", _SR, _JSON, 502),
    ("GET", f"{_SR}/{_SR_ID}", (), 502),
    ("POST", _SR, (), 404),  # JSON only
    ("POST", f"{_SR}?x=1", _JSON, 404),
    ("GET", f"{_SR}/{_SR_ID}?x=1", (), 404),
    ("GET", _SR, (), 404),  # no list of requests
    ("GET", f"{_SR}/", (), 404),
    ("GET", f"{_SR}/mob-" + "3C" * 16, (), 404),  # lowercase hex only
    ("GET", f"{_SR}/mob-" + "3c" * 15, (), 404),
    ("GET", f"{_SR}/ws-1", (), 404),
    ("PUT", _SR, _JSON, 404),
    ("POST", f"{_SR}/{_SR_ID}", _JSON, 404),
    ("POST", "/api/station-registrar/sign", _JSON, 404),  # signing is the service's, never a public route
    ("GET", "/api/station-registrar/health", (), 404),  # nothing else under the prefix is admitted
    ("GET", f"{_SR}/x/../{_SR_ID}", (), 400),
)

# Passkey-wallet payout notifications (backend feat/passkey-payout-subscribe): no JWT, so no Bearer; the
# body carries a WebAuthn assertion over a single-use nonce. JSON only, exact paths, no query.
_NP = f"{_N}/passkey"
PASSKEY_NOTIFICATION_CASES = (
    ("POST", f"{_NP}/challenge", _JSON, 502),
    ("POST", f"{_NP}/subscriptions", _JSON, 502),
    ("POST", f"{_NP}/unsubscribe", _JSON, 502),
    # A stray Bearer header neither helps nor hurts.
    ("POST", f"{_NP}/subscriptions", _BJ, 502),
    # Content-Type missing or wrong: never proxied.
    ("POST", f"{_NP}/challenge", (), 404),
    ("POST", f"{_NP}/subscriptions", (), 404),
    ("POST", f"{_NP}/unsubscribe", ("Content-Type: text/plain",), 404),
    # Wrong method, shape or query.
    ("GET", f"{_NP}/challenge", (), 404),
    ("GET", f"{_NP}/subscriptions", (), 404),
    ("DELETE", f"{_NP}/subscriptions", _JSON, 404),
    ("POST", f"{_NP}/challenge?address=0x00", _JSON, 404),
    ("POST", f"{_NP}/subscriptions?x=1", _JSON, 404),
    ("POST", f"{_NP}/subscriptions/{_NID}", _JSON, 404),
    ("POST", f"{_NP}/challenge/", _JSON, 404),
    ("POST", f"{_NP}", _JSON, 404),
    ("POST", f"{_NP}/test", _JSON, 404),
    ("POST", f"{_NP}/x/../challenge", _JSON, 400),
)

# Official weather warnings: one decimal per coordinate and nothing finer, JSON writes, no login, no query.
_AW = "/api/area-warnings"
AREA_WARNING_CASES = (
    ("GET", f"{_AW}/10.0,-140.1", (), 502),
    ("POST", f"{_AW}/subscriptions", _JSON, 502),
    ("POST", f"{_AW}/unsubscribe", _JSON, 502),
    ("GET", f"{_AW}/10.04,-140.1", (), 404),
    ("GET", f"{_AW}/10,-140", (), 404),
    ("GET", f"{_AW}/10.0,-140.1?x=1", (), 404),
    ("GET", f"{_AW}/subscriptions", (), 404),
    ("POST", f"{_AW}/10.0,-140.1", _JSON, 404),
    ("POST", f"{_AW}/subscriptions", (), 404),
    ("POST", f"{_AW}/unsubscribe?x=1", _JSON, 404),
    ("DELETE", f"{_AW}/subscriptions", _JSON, 404),
    ("GET", f"{_AW}", (), 404),
)

# Private page counts: one word as plain text, no login, no query. A listed page name in the address is refused.
_TEXT = ("Content-Type: text/plain;charset=UTF-8",)
PAGE_COUNT_CASES = (
    ("POST", "/api/page-counts", _TEXT, 502),
    ("POST", "/api/page-counts", _JSON, 404),
    ("POST", "/api/page-counts", (), 404),
    ("POST", "/api/page-counts?page=map", _TEXT, 404),
    ("POST", "/api/page-counts/map", _TEXT, 404),
    ("GET", "/api/page-counts", (), 404),
)

# Account protections (core4 security_key_spend + send_allowlist; frontend#55): own-wallet reads and
# owner-signed actions, wallet Bearer, lowercase address, exact paths, no query, JSON writes. The two
# action POSTs are also counted by wallet_protection_actions (5/min), so these run 5 to an edge.
_SK = f"{_W}/security-key"
_SA = f"{_W}/send-allowlist"
_SKA = "/api/wallet/security-key/actions"
_SAA = "/api/wallet/send-allowlist/actions"
WALLET_PROTECTION_CASES = (
    ("GET", _SK, PARITY_BEARER, 502),
    ("GET", _SA, PARITY_BEARER, 502),
    ("POST", _SKA, _BJ, 502),
    ("POST", _SAA, _BJ, 502),
    # No or wrong credential: never proxied.
    ("GET", _SK, (), 404),
    ("GET", _SA, ("Authorization: Basic dGVzdDp0ZXN0",), 404),
    ("POST", _SKA, _JSON, 404),
    ("POST", _SAA, _JSON, 404),
    # Content-Type missing or wrong on the writes.
    ("POST", _SKA, PARITY_BEARER, 404),
    ("POST", _SAA, PARITY_BEARER + ("Content-Type: text/plain",), 404),
    # Query lock.
    ("GET", _SK + "?x=1", PARITY_BEARER, 404),
    ("GET", _SA + "?at=1", PARITY_BEARER, 404),
    ("POST", _SKA + "?x=1", _BJ, 404),
    ("POST", _SAA + "?x=1", _BJ, 404),
    # Address shape (lowercase 40 hex only), siblings, methods.
    ("GET", f"/api/wallet/0x{'A1' * 20}/security-key", PARITY_BEARER, 404),
    ("GET", f"/api/wallet/0x{'a1' * 19}a/send-allowlist", PARITY_BEARER, 404),
    ("GET", f"/api/wallet/{'a1' * 20}/security-key", PARITY_BEARER, 404),
    ("GET", _SK + "/", PARITY_BEARER, 404),
    ("GET", _SA + "/x", PARITY_BEARER, 404),
    ("GET", _SKA, PARITY_BEARER, 404),
    ("GET", _SAA, PARITY_BEARER, 404),
    ("POST", _SK, _BJ, 404),
    ("POST", _SA, _BJ, 404),
    ("PUT", _SKA, _BJ, 404),
    ("POST", "/api/wallet/send-allowlist/submit", _BJ, 404),
    ("POST", "/api/wallet/security-key", _BJ, 404),
    ("POST", _SAA + "/", _BJ, 404),
    ("GET", f"{_W}/x/../security-key", PARITY_BEARER, 400),
    ("POST", "/api/wallet/x/../send-allowlist/actions", _BJ, 400),
)


def prove_parity_reads(
    label: str, config_text: str, container_port: str, gate_value: str | None, cases: tuple, budget: int,
    snippet_text: str | None = None, switch: str = "PUBLIC_READONLY_API", extra_env: tuple[str, ...] = (),
) -> None:
    """S1 + S2: every case answers exactly its expected status, in as many throwaway edges as the
    per-client rate budget needs (rate-limit matching counts refused requests too). With the gate
    unset or not exactly `on`, every admitted case must be a 404 instead."""
    chunks = [cases[i:i + budget] for i in range(0, len(cases), budget)]
    for index, chunk in enumerate(chunks):
        name = f"wrf-edge-parity-{uuid.uuid4().hex[:10]}"
        env_args = [] if gate_value is None else ["-e", f"{switch}={gate_value}"]
        env_args += [arg for setting in extra_env for arg in ("-e", setting)]
        with tempfile.TemporaryDirectory() as directory:
            caddy_dir = Path(directory)
            shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
            shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
            (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
            if snippet_text is None:
                shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
            else:
                (caddy_dir / "public_onboarding.caddy").write_text(snippet_text, encoding="utf-8")
            try:
                run(
                    "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                    "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                    "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                    "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                    *env_args,
                    "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                    "caddy", "run", "--config", "/etc/caddy/Caddyfile",
                )
                for _ in range(30):
                    mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                    if mapped:
                        try:
                            # /api/not-allowed is in no rate zone, so probing does not spend the budget.
                            if status(mapped, "/api/not-allowed") == 404:
                                break
                        except (subprocess.CalledProcessError, ValueError):
                            pass
                    time.sleep(0.2)
                else:
                    raise AssertionError(f"[{label}] edge did not come up: {run('docker', 'logs', name, check=False)}")
                for method, path, headers, expected in chunk:
                    want = expected if gate_value == "on" or expected != 502 else 404
                    got = status(mapped, path, method, headers)
                    if got != want:
                        raise AssertionError(
                            f"[{label}] {switch}={gate_value!r}: {method} {path} "
                            f"headers={list(headers)} expected {want}, got {got}"
                        )
            finally:
                subprocess.run(("docker", "rm", "-f", name), capture_output=True)
    print(f"PASS [{label}] {switch}={gate_value!r}: {len(cases)} cases in {len(chunks)} edge(s)")


def prove_read_zone(label: str, config_text: str, container_port: str, zone: str, path: str, same: str, others: tuple[tuple[str, str, tuple[str, ...]], ...]) -> None:
    """`zone` admits 10 reads of `path` per client per minute and then 429s, counts `same` with them, and
    spends no other zone's budget: every request in `others` is still proxied afterwards."""
    name = f"wrf-edge-wz-{uuid.uuid4().hex[:10]}"
    with tempfile.TemporaryDirectory() as directory:
        caddy_dir = Path(directory)
        shutil.copy(EDGE / "downloads.caddy", caddy_dir / "downloads.caddy")
        shutil.copy(EDGE / "archive.caddy", caddy_dir / "archive.caddy")
        (caddy_dir / "Caddyfile").write_text(config_text, encoding="utf-8")
        shutil.copy(EDGE / "public_onboarding.caddy", caddy_dir / "public_onboarding.caddy")
        try:
            run(
                "docker", "run", "--pull", "never", "--rm", "-d", "--name", name, "--network", "bridge",
                "--add-host", "wrfcoin-testnet-backend:127.0.0.1",
                "--add-host", "wrfcoin-testnet-frontend:127.0.0.1",
                "-p", f"127.0.0.1::{container_port}", "-e", "ACME_EMAIL=local@example.invalid",
                "-e", "PUBLIC_READONLY_API=on",
                "-v", f"{caddy_dir}:/etc/caddy:ro", IMAGE,
                "caddy", "run", "--config", "/etc/caddy/Caddyfile",
            )
            for _ in range(30):
                mapped = run("docker", "port", name, f"{container_port}/tcp", check=False)
                if mapped:
                    try:
                        if status(mapped, "/api/not-allowed") == 404:
                            break
                    except (subprocess.CalledProcessError, ValueError):
                        pass
                time.sleep(0.2)
            else:
                raise AssertionError(f"[{label}] edge did not come up")
            codes = [status(mapped, path) for _ in range(11)]
            if codes[:10] != [502] * 10 or codes[10] != 429:
                raise AssertionError(f"[{label}] {zone} must admit 10 then 429, got {codes}")
            shared = status(mapped, same)
            if shared != 429:
                raise AssertionError(f"[{label}] {same} must share the {zone} budget, got {shared}")
            for method, other, headers in others:
                got = status(mapped, other, method, headers)
                if got != 502:
                    raise AssertionError(f"[{label}] {zone} must not spend the budget of {method} {other}, got {got}")
            print(f"PASS [{label}] {zone} admits 10 per minute then 429s: {codes}")
        finally:
            subprocess.run(("docker", "rm", "-f", name), capture_output=True)



def main() -> None:
    if subprocess.run(("docker", "image", "inspect", IMAGE), capture_output=True).returncode:
        raise SystemExit(f"missing {IMAGE}; build it locally first (never push it)")

    # backend#1481: run the new exact earnings/profile admission proof in the
    # existing CI consumer, including real validate/request/limiter RED controls.
    from verify_earnings_edge_runtime import main as prove_earnings
    prove_earnings()

    # Phase 1: the direct edge, with both public hostnames turned into
    # unencrypted local-only listeners.
    config = (EDGE / "Caddyfile").read_text(encoding="utf-8")
    config = re.sub(r"(?m)^\{\$WRFCOIN_PUBLIC_DOMAIN\}\s*\{", ":8080 {", config)
    config = re.sub(r"(?m)^api\.\{\$WRFCOIN_PUBLIC_DOMAIN\}\s*\{", ":8081 {", config)
    prove_edge("direct-edge", config, "8080")
    prove_noncanonical_refused("direct-edge", config, "8080")

    # Phase 2: the funnel edge, byte-identical to what ships — it already
    # listens on plain :8444 with auto_https off.
    prove_edge("funnel-edge", (EDGE / "Caddyfile.funnel").read_text(encoding="utf-8"), "8444")
    prove_noncanonical_refused("funnel-edge", (EDGE / "Caddyfile.funnel").read_text(encoding="utf-8"), "8444")

    # Phase 2b (infra#983): the Stage 1.5 station reads are inert unless the
    # edge env is exactly `on` — on both edges, the funnel one as shipped.
    funnel_text = (EDGE / "Caddyfile.funnel").read_text(encoding="utf-8")
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-readonly", funnel_text, "8444", value)
    prove_readonly_gate("funnel-edge-readonly", funnel_text, "8444", "on")
    prove_readonly_gate("direct-edge-readonly", config, "8080", None)
    prove_readonly_gate("direct-edge-readonly", config, "8080", "on")
    # backend#1232: the earnings read, same gate, in its own container (own rate-limit budget).
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-earnings", funnel_text, "8444", value, reads=READONLY_EARNINGS_READS)
    for label, text, port in (("funnel-edge-earnings", funnel_text, "8444"), ("direct-edge-earnings", config, "8080")):
        prove_readonly_gate(
            label, text, port, "on", reads=READONLY_EARNINGS_READS,
            siblings=READONLY_EARNINGS_SIBLINGS_DENIED, query_denied=READONLY_EARNINGS_QUERY_DENIED, non_get_from=0,
            non_get_methods=READONLY_EARNINGS_NON_GET_METHODS, non_get_paths=1,
        )
    prove_readonly_gate("direct-edge-earnings", config, "8080", None, reads=READONLY_EARNINGS_READS)
    # Public block page: the block-by-height read, same gate, in its own container.
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-block", funnel_text, "8444", value, reads=READONLY_BLOCK_READS)
    for label, text, port in (("funnel-edge-block", funnel_text, "8444"), ("direct-edge-block", config, "8080")):
        prove_readonly_gate(
            label, text, port, "on", reads=READONLY_BLOCK_READS,
            siblings=READONLY_BLOCK_SIBLINGS_DENIED, query_denied=READONLY_BLOCK_QUERY_DENIED, non_get_from=0,
            non_get_methods=READONLY_BLOCK_NON_GET_METHODS, non_get_paths=1,
        )
    prove_readonly_gate("direct-edge-block", config, "8080", None, reads=READONLY_BLOCK_READS)
    # Epic 8: the station compare read, same gate, in its own container (own rate-limit budget).
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-compare", funnel_text, "8444", value, reads=READONLY_COMPARE_READS)
    for label, text, port in (("funnel-edge-compare", funnel_text, "8444"), ("direct-edge-compare", config, "8080")):
        prove_readonly_gate(
            label, text, port, "on", reads=READONLY_COMPARE_READS,
            siblings=READONLY_COMPARE_SIBLINGS_DENIED, query_denied=READONLY_COMPARE_QUERY_DENIED, non_get_from=0,
            non_get_methods=READONLY_COMPARE_NON_GET_METHODS, non_get_paths=1,
        )
    prove_readonly_gate("direct-edge-compare", config, "8080", None, reads=READONLY_COMPARE_READS)
    # Reading trail: same gate, in its own container (own rate-limit budget).
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-reward-trail", funnel_text, "8444", value, reads=READONLY_REWARD_TRAIL_READS)
    for label, text, port in (
        ("funnel-edge-reward-trail", funnel_text, "8444"), ("direct-edge-reward-trail", config, "8080"),
    ):
        prove_readonly_gate(
            label, text, port, "on", reads=READONLY_REWARD_TRAIL_READS,
            siblings=READONLY_REWARD_TRAIL_SIBLINGS_DENIED, query_denied=READONLY_REWARD_TRAIL_QUERY_DENIED,
            non_get_from=0, non_get_methods=READONLY_REWARD_TRAIL_NON_GET_METHODS, non_get_paths=1,
        )
    prove_readonly_gate("direct-edge-reward-trail", config, "8080", None, reads=READONLY_REWARD_TRAIL_READS)
    # Station uptime: same gate, in its own container (own rate-limit budget).
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-uptime", funnel_text, "8444", value, reads=READONLY_UPTIME_READS)
    for label, text, port in (
        ("funnel-edge-uptime", funnel_text, "8444"), ("direct-edge-uptime", config, "8080"),
    ):
        prove_readonly_gate(
            label, text, port, "on", reads=READONLY_UPTIME_READS,
            siblings=READONLY_UPTIME_SIBLINGS_DENIED, query_denied=READONLY_UPTIME_QUERY_DENIED,
            non_get_from=0, non_get_methods=READONLY_UPTIME_NON_GET_METHODS, non_get_paths=1,
        )
    prove_readonly_gate("direct-edge-uptime", config, "8080", None, reads=READONLY_UPTIME_READS)
    # backend#1456: the leaderboard. Container 1 proves toggle-off, admitted shapes, non-GET and siblings;
    # container 2 (own rate-limit budget) proves the query lock refuses every denied shape.
    for value in READONLY_GATE_OFF_VALUES:
        prove_readonly_gate("funnel-edge-leaderboard", funnel_text, "8444", value, reads=READONLY_LEADERBOARD_READS)
    for label, text, port in (("funnel-edge-leaderboard", funnel_text, "8444"), ("direct-edge-leaderboard", config, "8080")):
        prove_readonly_gate(
            label, text, port, "on", reads=READONLY_LEADERBOARD_READS,
            siblings=READONLY_LEADERBOARD_SIBLINGS_DENIED, non_get_from=0,
            non_get_methods=READONLY_LEADERBOARD_NON_GET_METHODS, non_get_paths=1,
        )
        half = len(READONLY_LEADERBOARD_QUERY_DENIED) // 2  # 30/min/client budget: two containers
        for part, denied in enumerate((READONLY_LEADERBOARD_QUERY_DENIED[:half], READONLY_LEADERBOARD_QUERY_DENIED[half:])):
            prove_readonly_gate(
                f"{label}-query-lock-{part}", text, port, "on", reads=READONLY_LEADERBOARD_READS[:1],
                query_denied=denied, non_get_from=0, non_get_methods=(), non_get_paths=0,
            )
    prove_readonly_gate("direct-edge-leaderboard", config, "8080", None, reads=READONLY_LEADERBOARD_READS)
    prove_readonly_query_lock("funnel-edge-query-lock", funnel_text, "8444")
    prove_readonly_query_lock("direct-edge-query-lock", config, "8080")

    # S1 + S2 (website parity): own-wallet (Bearer) + governance + weather reads. Gate-off proof on both
    # edges, then the full positive/negative matrix with the gate on.
    for label, text, port in (("funnel-edge-parity", funnel_text, "8444"), ("direct-edge-parity", config, "8080")):
        for value in (None, "off", "ON", "true"):
            prove_parity_reads(
                f"{label}-wallet-gate", text, port, value, PARITY_WALLET_CASES[:5] + PARITY_GOVERNANCE_CASES[:7], 24
            )
        prove_parity_reads(f"{label}-wallet", text, port, "on", PARITY_WALLET_CASES, 24)
        prove_parity_reads(f"{label}-governance", text, port, "on", PARITY_GOVERNANCE_CASES, 24)
        prove_parity_reads(f"{label}-weather-gate", text, port, None, PARITY_WEATHER_CASES[:8], 8)
        prove_parity_reads(f"{label}-weather", text, port, "on", PARITY_WEATHER_CASES, 8)
        prove_read_zone(
            f"{label}-weather-zone", text, port, "weather_noaa", f"{_C}/47.6,-122.3", f"{_F}/47.6,-122.3?days=14",
            (("GET", "/api/governance/treasury", ()),),
        )
        prove_read_zone(
            f"{label}-weather-world-zone", text, port, "weather_noaa", f"{_WORLD}/35.7,139.7", f"{_C}/47.6,-122.3",
            (("GET", "/api/governance/treasury", ()),),
        )
        prove_read_zone(
            f"{label}-area-warnings-zone", text, port, "area_warnings_read", f"{_AW}/10.0,-140.1", f"{_AW}/11.0,-140.1",
            (("POST", "/api/notifications/unsubscribe", _JSON), ("POST", f"{_AW}/unsubscribe", _JSON), ("GET", f"{_C}/47.6,-122.3", ())),
        )
        prove_parity_reads(f"{label}-forecasters-gate", text, port, None, FORECASTER_EXPLORER_CASES[:5], 24)
        prove_parity_reads(f"{label}-forecasters", text, port, "on", FORECASTER_EXPLORER_CASES, 24)
        prove_parity_reads(f"{label}-proof-card-gate", text, port, None, PROOF_CARD_CASES[:4], 16)
        prove_parity_reads(f"{label}-proof-card", text, port, "on", PROOF_CARD_CASES, 16)
        prove_parity_reads(f"{label}-network-nodes-gate", text, port, None, NETWORK_NODES_CASES[:1], 12)
        prove_parity_reads(f"{label}-network-nodes", text, port, "on", NETWORK_NODES_CASES, 12)
        prove_parity_reads(f"{label}-network-status-gate", text, port, None, NETWORK_STATUS_CASES[:1], 12)
        prove_parity_reads(f"{label}-network-status", text, port, "on", NETWORK_STATUS_CASES, 12)
        prove_parity_reads(f"{label}-supply-gate", text, port, None, PUBLIC_SUPPLY_CASES[:3], 12)
        prove_parity_reads(f"{label}-supply", text, port, "on", PUBLIC_SUPPLY_CASES, 20)
        prove_parity_reads(f"{label}-wolfram-gate", text, port, None, WOLFRAM_READING_CHECK_CASES[:1], 6)
        prove_parity_reads(f"{label}-wolfram", text, port, "on", WOLFRAM_READING_CHECK_CASES, 6)
        prove_parity_reads(f"{label}-competitions-gate", text, port, None, COMPETITION_CASES[:5], 16)
        prove_parity_reads(f"{label}-competitions", text, port, "on", COMPETITION_CASES, 16)
        # notify_write counts every request on the subscription paths (10/min): small chunks.
        prove_parity_reads(f"{label}-notifications-gate", text, port, None, NOTIFICATION_CASES[:6], 8)
        prove_parity_reads(f"{label}-notifications", text, port, "on", NOTIFICATION_CASES, 8)
        prove_parity_reads(f"{label}-passkey-notifications-gate", text, port, None, PASSKEY_NOTIFICATION_CASES[:4], 8)
        prove_parity_reads(f"{label}-passkey-notifications", text, port, "on", PASSKEY_NOTIFICATION_CASES, 8)
        prove_parity_reads(f"{label}-area-warnings-gate", text, port, None, AREA_WARNING_CASES[:3], 8)
        prove_parity_reads(f"{label}-area-warnings", text, port, "on", AREA_WARNING_CASES, 8)
        prove_parity_reads(f"{label}-page-counts-gate", text, port, None, PAGE_COUNT_CASES[:1], 8)
        prove_parity_reads(f"{label}-page-counts", text, port, "on", PAGE_COUNT_CASES, 8)
        prove_parity_reads(f"{label}-wallet-protections-gate", text, port, None, WALLET_PROTECTION_CASES[:4], 5)
        prove_parity_reads(f"{label}-wallet-protections", text, port, "on", WALLET_PROTECTION_CASES, 5)
        prove_parity_reads(f"{label}-calibration-gate", text, port, None, CALIBRATION_CASES[:2], 16)
        prove_parity_reads(f"{label}-calibration", text, port, "on", CALIBRATION_CASES, 16)
        prove_parity_reads(f"{label}-calibration-at-gate", text, port, None, CALIBRATION_AT_CASES[:1], 16)
        prove_parity_reads(f"{label}-calibration-at", text, port, "on", CALIBRATION_AT_CASES, 16)
        prove_parity_reads(f"{label}-forecast-check-gate", text, port, None, FORECAST_CHECK_CASES[:3], 12)
        prove_parity_reads(f"{label}-forecast-check", text, port, "on", FORECAST_CHECK_CASES, 16)
        prove_parity_reads(f"{label}-challenges-gate", text, port, None, CHALLENGE_CASES[:5], 12)
        prove_parity_reads(f"{label}-challenges", text, port, "on", CHALLENGE_CASES, 16)
        prove_parity_reads(f"{label}-duels-gate", text, port, None, DUEL_CASES[:7], 12)
        prove_parity_reads(f"{label}-duels", text, port, "on", DUEL_CASES, 16)
        prove_parity_reads(f"{label}-website-forecasts-gate", text, port, None, WEBSITE_FORECAST_CASES[:4], 12)
        prove_parity_reads(f"{label}-website-forecasts", text, port, "on", WEBSITE_FORECAST_CASES, 8)
        prove_parity_reads(f"{label}-bucket-forecasts-gate", text, port, None, BUCKET_FORECAST_CASES[:6], 12)
        prove_parity_reads(f"{label}-bucket-forecasts", text, port, "on", BUCKET_FORECAST_CASES, 8)
        prove_parity_reads(f"{label}-bond-admission-gate", text, port, None, BOND_ADMISSION_CASES[:2], 12)
        prove_parity_reads(f"{label}-bond-admission", text, port, "on", BOND_ADMISSION_CASES, 6)
        prove_parity_reads(f"{label}-station-registrar-gate", text, port, None, STATION_REGISTRAR_CASES[:2], 3)
        prove_parity_reads(f"{label}-station-registrar", text, port, "on", STATION_REGISTRAR_CASES, 3)
        prove_parity_reads(f"{label}-station-owner-insights-gate", text, port, None, STATION_OWNER_INSIGHT_CASES[:6], 12)
        prove_parity_reads(f"{label}-station-owner-insights", text, port, "on", STATION_OWNER_INSIGHT_CASES, 13)
        for off in (None, "off", "ON", "true"):
            prove_parity_reads(f"{label}-archive-consent-gate", text, port, off, ARCHIVE_CONSENT_CASES[:2], 10,
                               switch="ARCHIVE_CONSENT_PUBLIC", extra_env=("PUBLIC_READONLY_API=on",))
        prove_parity_reads(f"{label}-archive-consent", text, port, "on", ARCHIVE_CONSENT_CASES, 9, switch="ARCHIVE_CONSENT_PUBLIC")
        prove_parity_reads(f"{label}-archive-consent-rate", text, port, "on", ARCHIVE_CONSENT_RATE_CASES, 11, switch="ARCHIVE_CONSENT_PUBLIC")

    # S1 + S2 RED controls: each loosening MUST fail the parity proof; if it passes, the cases are vacuous.
    caddy_src = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8")
    parity_mutants = {
        "bearer requirement removed": (
            caddy_src.replace('\t\theader Authorization "Bearer *"\n', ""), PARITY_WALLET_CASES,
        ),
        "wallet transactions query lock removed": (
            re.sub(r"(?m)^\t\texpression `\{query\}\.matches\('\^limit=\(\[1-9\]\|\[1-4\]\[0-9\]\|50\)[^\n]*`\n", "", caddy_src),
            PARITY_WALLET_CASES,
        ),
        "forecast query lock removed": (
            caddy_src.replace(' || {query} == "days=14"`', ' || {query} == "days=14" || {query} != "zz"`'),
            PARITY_WEATHER_CASES,
        ),
        "weather coordinates widened to two decimals": (
            caddy_src.replace("current/-?[0-9]{1,2}\\.[0-9],", "current/-?[0-9]{1,2}\\.[0-9]+,"), PARITY_WEATHER_CASES,
        ),
        "wolfram reading check widened to the integrations prefix": (
            caddy_src.replace("path /api/integrations/wolfram/reading-check\n\t\tvars", "path /api/integrations/*\n\t\tvars"),
            WOLFRAM_READING_CHECK_CASES,
        ),
        "forecaster profile widened to any segment": (
            caddy_src.replace("^/api/forecasters/c_[0-9a-f]{24}$", "^/api/forecasters/[^/]+$"), FORECASTER_EXPLORER_CASES,
        ),
        "network nodes widened to the network prefix": (
            caddy_src.replace("path /api/network/nodes\n", "path /api/network/*\n"), NETWORK_NODES_CASES,
        ),
        "network status widened to the public prefix": (
            caddy_src.replace("path /api/public/network-status\n", "path /api/public/*\n"), NETWORK_STATUS_CASES,
        ),
        "public supply widened to any leaf": (
            caddy_src.replace("^/api/public/supply/(total|circulating|max)$", "^/api/public/supply/[a-z]+$"),
            PUBLIC_SUPPLY_CASES,
        ),
        "public supply query lock removed": (
            caddy_src.replace(
                "path_regexp ^/api/public/supply/(total|circulating|max)$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "path_regexp ^/api/public/supply/(total|circulating|max)$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
            PUBLIC_SUPPLY_CASES,
        ),
        "challenge board widened to any segment": (
            caddy_src.replace("^/api/challenges/code/[A-Z0-9]{4}-[A-Z0-9]{4}$", "^/api/challenges/code/[^/]+$"), CHALLENGE_CASES,
        ),
        "duel writes widened to any action": (
            caddy_src.replace("/(accept|forecast))?$", "/[a-z]+)?$"), DUEL_CASES,
        ),
        "forecast check hand-in admitted without JSON": (
            caddy_src.replace("path /api/forecast-verification/forecasts\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Content-Type application/json\n",
                              "path /api/forecast-verification/forecasts\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n"),
            FORECAST_CHECK_CASES,
        ),
        "website forecast submit without a wallet bearer": (
            caddy_src.replace("path /api/forecasts/submit\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                              "path /api/forecasts/submit\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n"),
            WEBSITE_FORECAST_CASES,
        ),
        "bucket forecast write without a wallet bearer": (
            caddy_src.replace("path /api/bucket-forecasts/forecast\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                              "path /api/bucket-forecasts/forecast\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n"),
            BUCKET_FORECAST_CASES,
        ),
        "bucket leaderboard query lock widened": (
            caddy_src.replace("expression `{query} == \"window=7\" || {query} == \"window=30\"`", "expression `{query} != \"x\"`"),
            BUCKET_FORECAST_CASES,
        ),
        "bond admission query lock removed": (
            caddy_src.replace("path /api/bond-admission\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                              "path /api/bond-admission\n\t\tvars {env.PUBLIC_READONLY_API} on\n"),
            BOND_ADMISSION_CASES,
        ),
        "station registrar request admitted without JSON": (
            caddy_src.replace("path /api/station-registrar/requests\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Content-Type application/json\n",
                              "path /api/station-registrar/requests\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n"),
            STATION_REGISTRAR_CASES, 3,
        ),
        "station registrar status widened to any segment": (
            caddy_src.replace("^/api/station-registrar/requests/mob-[0-9a-f]{32}$", "^/api/station-registrar/requests/[^/]+$"),
            STATION_REGISTRAR_CASES, 3,
        ),
        "proof card widened to any segment": (
            caddy_src.replace("^/api/proofs/[0-9a-f]{64}$", "^/api/proofs/[^/]+$"), PROOF_CARD_CASES,
        ),
        "competition week widened to any segment": (
            caddy_src.replace("(current|[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3]))", "[^/]+"), COMPETITION_CASES,
        ),
        "notification subscribe Bearer removed": (
            caddy_src.replace(
                'path /api/notifications/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Authorization "Bearer *"\n',
                'path /api/notifications/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n',
            ), NOTIFICATION_CASES,
        ),
        "passkey notification challenge content type removed": (
            caddy_src.replace(
                'path /api/notifications/passkey/challenge\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Content-Type application/json\n',
                'path /api/notifications/passkey/challenge\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n',
            ), PASSKEY_NOTIFICATION_CASES,
        ),
        "passkey notification routes widened to the passkey prefix": (
            caddy_src.replace("path /api/notifications/passkey/subscriptions\n", "path /api/notifications/passkey/*\n"),
            PASSKEY_NOTIFICATION_CASES,
        ),
        "wallet send-allowlist actions content type removed": (
            caddy_src.replace(
                'path /api/wallet/send-allowlist/actions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Authorization "Bearer *"\n\t\theader Content-Type application/json\n',
                'path /api/wallet/send-allowlist/actions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Authorization "Bearer *"\n',
            ), WALLET_PROTECTION_CASES, 5,
        ),
        "wallet security-key read Bearer removed": (
            caddy_src.replace(
                'path_regexp ^/api/wallet/0x[0-9a-f]{40}/security-key$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Authorization "Bearer *"\n',
                'path_regexp ^/api/wallet/0x[0-9a-f]{40}/security-key$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n',
            ), WALLET_PROTECTION_CASES, 5,
        ),
        "calibration certificate widened to any segment": (
            caddy_src.replace("^/api/calibration-certificates/station/st_[0-9a-f]{12}$", "^/api/calibration-certificates/station/[^/]+$"),
            CALIBRATION_CASES,
        ),
        "calibration certificate query unlocked": (
            caddy_src.replace(
                "station/st_[0-9a-f]{12}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`",
                "station/st_[0-9a-f]{12}$\n\t\tvars {env.PUBLIC_READONLY_API} on",
            ),
            CALIBRATION_CASES,
        ),
        "calibration at a moment widened to any segment": (
            caddy_src.replace("/at/[0-9]{10}$", "/at/[^/]+$"), CALIBRATION_AT_CASES,
        ),
        "calibration at a moment query unlocked": (
            caddy_src.replace(
                "/at/[0-9]{10}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`",
                "/at/[0-9]{10}$\n\t\tvars {env.PUBLIC_READONLY_API} on",
            ),
            CALIBRATION_AT_CASES,
        ),
        "proof card height hint loosened": (
            caddy_src.replace("'^h=[1-9][0-9]{0,11}$'", "'^h=[0-9]+'"), PROOF_CARD_CASES,
        ),
        "forecasters list query lock loosened": (
            caddy_src.replace("&limit=([1-9]|[1-9][0-9]|100)$')`", "&limit=[0-9]+$')`"), FORECASTER_EXPLORER_CASES,
        ),
        "governance proposal id widened to any segment": (
            caddy_src.replace("proposals/[A-Za-z0-9_-]{1,128}$", "proposals/[^/]+$"), PARITY_GOVERNANCE_CASES,
        ),
    }
    for mutant, (mutated, cases, *budget) in parity_mutants.items():
        if mutated == caddy_src:
            raise AssertionError(f"RED control could not be built: parity mutant {mutant!r} changed nothing")
        try:
            # A mutant's budget stays inside its routes' tightest zone, so a 429 never fakes a failure.
            prove_parity_reads(f"RED-parity-{mutant}", funnel_text, "8444", "on", cases, budget[0] if budget else 8, snippet_text=mutated)
        except AssertionError as error:
            print(f"PASS [RED control] parity mutant {mutant!r} correctly FAILS its proof: {error}")
        else:
            raise AssertionError(f"RED control failed: parity mutant {mutant!r} passed its proof")

    # Phase 2c (infra#983 RED control): with the gate line removed the reads
    # are admitted with the variable unset, so the default-off proof MUST fail.
    # If it passes, phase 2b's off cases are vacuous.
    ungated = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8").replace(
        "\t\tvars {env.PUBLIC_READONLY_API} on\n", ""
    )
    if "PUBLIC_READONLY_API} on" in ungated or ungated == (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8"):
        raise AssertionError("RED control could not be built: no PUBLIC_READONLY_API gate to remove")
    try:
        prove_readonly_gate("RED-ungated-readonly", funnel_text, "8444", None, snippet_text=ungated)
    except AssertionError as error:
        print(f"PASS [RED control] ungated Stage 1.5 reads correctly FAIL the default-off proof: {error}")
    else:
        raise AssertionError("RED control failed: ungated Stage 1.5 reads passed the default-off proof")

    # Phase 2d (stage15 query-lock RED control): with both query locks removed
    # the query-lock proof MUST fail on the NOAA-branch query. If it passes, the
    # READONLY_QUERY_DENIED cases above are vacuous.
    unlocked = re.sub(r"(?m)^\t\texpression `\{query\}.*`\n", "", (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8"))
    if "expression `{query}" in unlocked:
        raise AssertionError("RED control could not be built: query lock still present")
    if unlocked == (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8"):
        raise AssertionError("RED control could not be built: no query lock to remove")
    try:
        prove_readonly_query_lock("RED-unlocked-query", funnel_text, "8444", snippet_text=unlocked)
    except AssertionError as error:
        print(f"PASS [RED control] query-unlocked Stage 1.5 reads correctly FAIL the query-lock proof: {error}")
    else:
        raise AssertionError("RED control failed: query-unlocked Stage 1.5 reads passed the query-lock proof")

    # Phase 2d' (backend#1232 RED control): with the EARNINGS query lock removed the
    # earnings proof MUST fail on `?limit=100`. If it passes, READONLY_EARNINGS_QUERY_DENIED
    # is vacuous.
    earnings_unlocked = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8").replace(
        "earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
        "earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
    )
    if earnings_unlocked == (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8"):
        raise AssertionError("RED control could not be built: no earnings query lock to remove")
    try:
        prove_readonly_gate(
            "RED-unlocked-earnings", funnel_text, "8444", "on", snippet_text=earnings_unlocked,
            reads=READONLY_EARNINGS_READS, siblings=READONLY_EARNINGS_SIBLINGS_DENIED,
            query_denied=READONLY_EARNINGS_QUERY_DENIED, non_get_from=0,
        )
    except AssertionError as error:
        print(f"PASS [RED control] query-unlocked earnings correctly FAIL the earnings proof: {error}")
    else:
        raise AssertionError("RED control failed: query-unlocked earnings passed the earnings proof")

    # Phase 2d-lb (backend#1456 RED controls): each loosening of the leaderboard matcher MUST fail its proof.
    caddy_text = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8")
    lb_lock = re.search(r"(?m)^\t\texpression `\{query\}\.matches\('[^\n]*\)`\n", caddy_text)
    if lb_lock is None:
        raise AssertionError("RED control could not be built: no leaderboard query lock to remove")
    lb_mutants = {
        "unlocked": caddy_text.replace(lb_lock.group(0), ""),
        "limit-100": caddy_text.replace("[12][0-9]|30)$", "[12][0-9]|30|100)$"),
        "geo-country": caddy_text.replace("|30)$", "|30)(&country=[A-Z]{2})?$"),
        "unanchored": caddy_text.replace("'^metric=", "'metric="),
        "post": caddy_text.replace(
            "@public_readonly_weather_leaderboard {\n\t\tmethod GET\n",
            "@public_readonly_weather_leaderboard {\n\t\tmethod GET POST\n",
        ),
        "ungated": caddy_text.replace(
            "path_regexp ^/api/weather/leaderboard$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path_regexp ^/api/weather/leaderboard$\n"
        ),
    }
    for mutant, mutated in lb_mutants.items():
        if mutated == caddy_text:
            raise AssertionError(f"RED control could not be built: leaderboard mutant {mutant} changed nothing")
        try:
            if mutant == "ungated":
                prove_readonly_gate(
                    f"RED-leaderboard-{mutant}", funnel_text, "8444", None, snippet_text=mutated,
                    reads=READONLY_LEADERBOARD_READS,
                )
            else:
                prove_readonly_gate(
                    f"RED-leaderboard-{mutant}", funnel_text, "8444", "on", snippet_text=mutated,
                    reads=READONLY_LEADERBOARD_READS[:1], query_denied=READONLY_LEADERBOARD_RED_PROBES,
                    siblings=READONLY_LEADERBOARD_SIBLINGS_DENIED, non_get_from=0,
                    non_get_methods=READONLY_LEADERBOARD_NON_GET_METHODS, non_get_paths=1,
                )
        except AssertionError as error:
            print(f"PASS [RED control] leaderboard mutant {mutant} correctly FAILS its proof: {error}")
        else:
            raise AssertionError(f"RED control failed: leaderboard mutant {mutant} passed its proof")

    # Phase 2d'' (backend#1232 RED control): with the earnings matcher widened to HEAD/OPTIONS/
    # PATCH the earnings proof MUST fail. If it passes, READONLY_EARNINGS_NON_GET_METHODS is vacuous.
    for extra in ("HEAD", "OPTIONS", "PATCH"):
        widened_methods = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8").replace(
            "@public_readonly_station_earnings {\n\t\tmethod GET\n",
            f"@public_readonly_station_earnings {{\n\t\tmethod GET {extra}\n",
        )
        if widened_methods == (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8"):
            raise AssertionError("RED control could not be built: no earnings method line to widen")
        try:
            prove_readonly_gate(
                f"RED-earnings-{extra}", funnel_text, "8444", "on", snippet_text=widened_methods,
                reads=READONLY_EARNINGS_READS, siblings=READONLY_EARNINGS_SIBLINGS_DENIED,
                query_denied=READONLY_EARNINGS_QUERY_DENIED, non_get_from=0,
                non_get_methods=READONLY_EARNINGS_NON_GET_METHODS, non_get_paths=1,
            )
        except AssertionError as error:
            print(f"PASS [RED control] earnings widened to {extra} correctly FAILS the earnings proof: {error}")
        else:
            raise AssertionError(f"RED control failed: earnings widened to {extra} passed the earnings proof")

    # Phase 2d-so (infra#1095): the station owner-action relay and the ownership read.
    for value in READONLY_GATE_OFF_VALUES:
        prove_station_owner_routes("funnel-edge-owner-gate", funnel_text, "8444", value, "gate")
    prove_station_owner_routes("direct-edge-owner-gate", config, "8080", None, "gate")
    for label, text, port in (("funnel-edge-owner", funnel_text, "8444"), ("direct-edge-owner", config, "8080")):
        prove_station_owner_routes(f"{label}-read", text, port, "on", "read")
        prove_station_owner_routes(f"{label}-relay", text, port, "on", "relay")
        prove_station_owner_routes(f"{label}-rate", text, port, "on", "rate")

    # Phase 2d-so RED controls: each loosening of the relay or the read MUST fail its proof.
    so_text = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8")
    so_mutants = {
        "cap-removed": ("relay", "on", so_text.replace("\t\trequest_body {\n\t\t\tmax_size 8KiB\n\t\t}\n", "")),
        "cap-widened": ("relay", "on", so_text.replace("max_size 8KiB", "max_size 2MB")),
        "relay-get": ("relay", "on", so_text.replace("@station_owner_actions {\n\t\tmethod POST", "@station_owner_actions {\n\t\tmethod POST GET")),
        "relay-raw-ids": ("relay", "on", so_text.replace("st_[0-9a-f]{12}/owner-actions$\n\t\texpression", "[A-Za-z0-9_-]{1,64}/owner-actions$\n\t\texpression")),
        "relay-query": ("relay", "on", re.sub(r"(owner-actions\$\n)\t\texpression `\{query\} == \"\"`\n", r"\1", so_text, count=1)),
        "zone-loosened": ("rate", "on", so_text.replace("events 10\n\t\t\twindow 10m", "events 1000\n\t\t\twindow 10m")),
        "read-ungated": ("gate", None, so_text.replace("/ownership$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "/ownership$\n")),
        "read-query": ("read", "on", so_text.replace("/ownership$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n", "/ownership$\n\t\tvars {env.PUBLIC_READONLY_API} on\n")),
        "read-post": ("read", "on", so_text.replace("@public_readonly_station_ownership {\n\t\tmethod GET", "@public_readonly_station_ownership {\n\t\tmethod GET POST")),
    }
    for mutant, (so_phase, so_gate, mutated) in so_mutants.items():
        if mutated == so_text:
            raise AssertionError(f"RED control could not be built: station-owner mutant {mutant} changed nothing")
        try:
            prove_station_owner_routes(f"RED-owner-{mutant}", funnel_text, "8444", so_gate, so_phase, snippet_text=mutated)
        except AssertionError as error:
            print(f"PASS [RED control] station-owner mutant {mutant} correctly FAILS its proof: {error}")
        else:
            raise AssertionError(f"RED control failed: station-owner mutant {mutant} passed its proof")

    # Phase 2e (owner ruling 2026-09-27): the frontend CSP as actually served,
    # plus a RED control — a config whose asset-location copy is widened must
    # fail, or the static-asset check above is vacuous.
    conf = NGINX_FRONTEND_CONF.read_text(encoding="utf-8")
    prove_frontend_csp_served("frontend-csp", conf)
    last = conf.rindex("add_header Content-Security-Policy")
    widened = conf[:last] + conf[last:].replace("https://tile.openstreetmap.org;", "https:;", 1)
    if widened == conf:
        raise AssertionError("RED control could not be built: no tile origin in the asset-location CSP")
    try:
        prove_frontend_csp_served("RED-widened-asset-csp", widened)
    except AssertionError as error:
        print(f"PASS [RED control] a widened asset-location CSP correctly FAILS the served-CSP proof: {error}")
    else:
        raise AssertionError("RED control failed: a widened asset-location CSP passed the served-CSP proof")

    # Phase 3 (RED control): the raw-frontend funnel shape — exactly what the
    # pre-revision runbook would have published — must FAIL this proof. If it
    # ever passes, the proof itself has gone vacuous.
    raw_frontend = "{\n\tauto_https off\n}\n:8444 {\n\treverse_proxy wrfcoin-testnet-frontend:5000\n}\n"
    try:
        prove_edge("RED-raw-frontend", raw_frontend, "8444")
    except AssertionError:
        print("PASS [RED control] raw-frontend funnel shape correctly FAILS the boundary proof")
    else:
        raise AssertionError("RED control failed: a raw-frontend funnel passed the boundary proof")

    # Phase 3b (infra#1051 RED control): the shipped funnel edge with the
    # non-canonical-path guard removed — the exact pre-fix shape on main
    # 410228b — must FAIL. If it passes, the traversal cases above are vacuous.
    snippet = (EDGE / "public_onboarding.caddy").read_text(encoding="utf-8")
    unguarded = re.sub(
        r"\t@noncanonical_uri \{.*?\n\t\}\n\thandle @noncanonical_uri \{.*?\n\t\}\n",
        "",
        snippet,
        count=1,
        flags=re.S,
    )
    if unguarded == snippet:
        raise AssertionError("RED control could not be built: no @noncanonical_uri guard to remove")
    try:
        prove_noncanonical_refused(
            "RED-unguarded-dot-segments",
            (EDGE / "Caddyfile.funnel").read_text(encoding="utf-8"),
            "8444",
            snippet_text=unguarded,
        )
    except AssertionError as error:
        print(f"PASS [RED control] pre-#1051 edge correctly FAILS the traversal proof: {error}")
    else:
        raise AssertionError("RED control failed: an edge without the #1051 guard passed the traversal proof")

    # Phase 3c (RED control, review of #1052 at 9084b02): the guard as first
    # shipped scanned `[^?#]*`, so a literal `#` ended the inspection while
    # Caddy cleaned past it and forwarded `%23/../..` raw. That exact regex must
    # FAIL the proof; if it passes, the `#` targets have gone vacuous.
    hash_blind = snippet.replace(
        "[^?]*(?:#|/\\.\\.?(?:[/?]|$)", "[^?#]*(?:/\\.\\.?(?:[/?#]|$)"
    )
    if hash_blind == snippet:
        raise AssertionError("RED control could not be built: guard regex not in its expected form")
    try:
        prove_noncanonical_refused(
            "RED-hash-blind-guard",
            (EDGE / "Caddyfile.funnel").read_text(encoding="utf-8"),
            "8444",
            snippet_text=hash_blind,
        )
    except AssertionError as error:
        print(f"PASS [RED control] 9084b02 `[^?#]` guard correctly FAILS the `#` proof: {error}")
    else:
        raise AssertionError("RED control failed: a guard blind to literal `#` passed the traversal proof")

    # Phase 4 (infra#657, #884): from any peer other than the tunnel container
    # -- here the harness's default-bridge gateway -- the shipped funnel edge
    # must not let a client choose its own rate-limit bucket, in any header
    # shape. The pass-through shape below -- a rotating spoof with nothing
    # appended -- is the one #885's `private_ranges` + strict did not close.
    funnel_config = (EDGE / "Caddyfile.funnel").read_text(encoding="utf-8")
    prove_xff_cannot_reset_the_limit(
        "funnel-edge-xff-appended", funnel_config, "8444"
    )
    prove_xff_cannot_reset_the_limit(
        "funnel-edge-xff-passthrough",
        funnel_config,
        "8444",
        header_for=lambda n: f"X-Forwarded-For: 203.0.113.{n}",
    )
    prove_xff_cannot_reset_the_limit(
        "funnel-edge-cf-connecting-ip",
        funnel_config,
        "8444",
        header_for=lambda n: f"Cf-Connecting-IP: 203.0.113.{n}",
    )

    # Phase 5 (RED control for phase 4): widen the shipped single-hop trust to
    # `private_ranges` and the Cf-Connecting-IP bypass MUST succeed (the
    # harness peer is a private address). Without this control phase 4 could
    # pass for an unrelated reason -- a limiter that refused everything, say --
    # and would keep passing if someone widened the trusted set.
    # Comments in Caddyfile.funnel discuss trusted_proxies at length, so this
    # must look for ACTIVE directives -- non-comment lines -- not mentions.
    active_trust = [
        line.strip() for line in funnel_config.splitlines()
        if line.strip().startswith("trusted_proxies") and not line.strip().startswith("trusted_proxies_strict")
    ]
    if active_trust != ["trusted_proxies static 10.251.0.13/32"]:
        raise AssertionError(
            "RED control could not be built: Caddyfile.funnel must trust exactly "
            f"`trusted_proxies static 10.251.0.13/32`, found {active_trust}; "
            "phase 4 would be testing a different configuration than it claims."
        )
    retrusted = funnel_config.replace(
        "trusted_proxies static 10.251.0.13/32", "trusted_proxies static private_ranges", 1
    )
    try:
        prove_xff_cannot_reset_the_limit(
            "RED-retrusted",
            retrusted,
            "8444",
            header_for=lambda n: f"Cf-Connecting-IP: 203.0.113.{n}",
        )
    except AssertionError:
        print("PASS [RED control] widening trust to private_ranges lets a client choose its bucket, as measured")
    else:
        raise AssertionError(
            "RED control failed: the spoofed header was refused even WITH "
            "private_ranges trusted, so phase 4 is not testing what it claims"
        )

    # Phase 6 (infra#884): from an UNTRUSTED peer, {client_ip} is the peer even
    # when the header carries a plausible chain. This reads {client_ip} out of
    # the edge's own access log, which also proves the #884 instrumentation
    # records the inbound header as received.
    prove_inbound_xff_is_logged_and_client_ip_is_the_peer(funnel_config, "8444")

    # Phase 7: from the tunnel container, and only from it, Cloudflare's header
    # is honoured, so two visitors get independent buckets and the backend
    # receives "<visitor>, <tunnel>".
    prove_tunnel_address_gives_per_visitor_buckets(funnel_config, "8444")

    # Phase 7b (RED control for phase 7): trust the whole subnet instead of the
    # one address and another container's header MUST start choosing its bucket.
    try:
        prove_tunnel_address_gives_per_visitor_buckets(
            funnel_config.replace("trusted_proxies static 10.251.0.13/32", "trusted_proxies static 10.251.0.0/24", 1),
            "8444",
        )
    except AssertionError as error:
        print(f"PASS [RED control] trusting the subnet fails the tunnel proof: {error}")
    else:
        raise AssertionError("RED control failed: subnet-wide trust passed the tunnel proof")


if __name__ == "__main__":
    main()
