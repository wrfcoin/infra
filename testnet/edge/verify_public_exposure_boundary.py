#!/usr/bin/env python3
"""Fail-closed checks for infra#658's public onboarding edge.

The allowlist lives in public_onboarding.caddy (infra#657), shared by BOTH
public edges: Caddyfile (direct 443) and Caddyfile.funnel (loopback :8444
behind Tailscale Funnel). This verifier pins the snippet contents AND that
every edge actually imports it — a boundary nobody imports protects nothing.
"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

# Files verify() reads, relative to a tree root (parametrized for --self-test).
RELATIVE_FILES = (
    "testnet/edge/Caddyfile",
    "testnet/edge/Caddyfile.funnel",
    "testnet/edge/public_onboarding.caddy",
    "testnet/edge/route-ledger.yml",
    "testnet/nginx-frontend.conf",
    "testnet/docker-compose.edge.yml",
    "testnet/docker-compose.funnel-edge.yml",
)

# Every approved route pins THREE things: the method, the matcher directive, and
# the exact handler directives. The handler is part of the approval, not an
# implementation detail — a route approved to reach the backend and a route
# approved to serve files are different exposures, and swapping one for the
# other must fail this gate.
BACKEND = ("reverse_proxy wrfcoin-testnet-backend:4001",)
# Station owner-action relay (infra#1095): the same backend proxy, behind an 8 KiB edge body cap.
BACKEND_CAPPED_8KIB = ("request_body {", "max_size 8KiB", "}") + BACKEND

EXPECTED = {
    "wallet_nonce": ("GET", "path_regexp ^/api/auth/nonce/0x[0-9A-Fa-f]{40}$", BACKEND),
    "wallet_login": ("POST", "path /api/auth/wallet-login", BACKEND),
    "wallet_refresh": ("POST", "path /api/auth/refresh", BACKEND),
    "faucet_challenge": ("POST", "path /api/onboarding/faucet/challenge", BACKEND),
    "faucet_claim": ("POST", "path /api/onboarding/faucet/claim", BACKEND),
    # Self-serve bond grant (spec 2026-10-23, section 2): a ~1 KiB signed request, capped at 8 KiB at the edge.
    "faucet_bond_grant": ("POST", "path /api/faucet/bond-grant", BACKEND_CAPPED_8KIB),
    "faucet_bond_grants": ("GET", "path /api/faucet/bond-grants", BACKEND),
    "station_verify": ("POST", "path /api/weather/stations/verify-key", BACKEND),
    "station_register": ("POST", "path /api/weather/stations", BACKEND),
    "station_reward_progress": (
        "GET",
        "path_regexp ^/api/weather/stations/[A-Za-z0-9_-]{1,64}/reward-progress$",
        BACKEND,
    ),
    # A website station owner's ownership proof for the on-chain registration batch (backend
    # weather-routes.js POST /stations/:id/ownership-proof): wallet session required, own station only,
    # 404 while the backend switch is off. POST only, no query (QUERY_LOCK), proxied only with an
    # `Authorization: Bearer` header (BEARER_LOCK), body capped at 8 KiB, `onboarding` rate zone.
    "station_ownership_proof": (
        "POST",
        "path_regexp ^/api/weather/stations/[A-Za-z0-9_-]{1,64}/ownership-proof$",
        BACKEND_CAPPED_8KIB,
    ),
    # Owner ruling 2026-10-02 (frontend#463, W28): the signed-in wallet's OWN phone-station status.
    # weather-routes.js GET /stations/mobile -> getMobileStationStatus(req.user.address): 401 without a
    # wallet session, 404 NOT_REGISTERED, else only the caller's row (station id, status, 0.1-degree cell,
    # timestamps). Exact path, GET only, no query (QUERY_LOCK). Phone registration (POST /stations/mobile)
    # and its challenge are their own Bearer-locked POST matchers below. Counted by the `onboarding` rate zone.
    "station_mobile_status": ("GET", "path /api/weather/stations/mobile", BACKEND),
    # Owner decision 2026-11-10 ("Your stations"): the signed-in wallet's OWN stations from any browser.
    # weather-routes.js GET /stations/mine reads only rows owned by the JWT address; 404 while the backend's
    # MY_STATIONS_ENABLED is off; per-wallet limit at the backend. Exact path, GET only, no query
    # (QUERY_LOCK), Bearer header only (BEARER_LOCK). Counted by the `onboarding` rate zone.
    "station_mine": ("GET", "path /api/weather/stations/mine", BACKEND),
    # Owner ruling 2026-10-24: the phone app's four POSTs (mobile api_constants.dart mobileStationChallenge,
    # mobileStationRegister, oracleSubmitDataPrepare, oracleSubmitData). Each is POST only, EXACT path, no
    # query (QUERY_LOCK), and proxied only with an `Authorization: Bearer` header (BEARER_LOCK); the backend
    # authenticates the wallet JWT and rate-limits per wallet. UNGATED. All four sit under the site-wide
    # 2MB sane_limits cap except the multipart upload, which sane_limits exempts (SANE_LIMITS) and whose
    # own handler caps at 10MB. The multipart matcher must precede the plain one (first match wins).
    "station_mobile_challenge": ("POST", "path /api/weather/stations/mobile/challenge", BACKEND),
    "station_mobile_register": ("POST", "path /api/weather/stations/mobile", BACKEND),
    "oracle_submit_prepare": ("POST", "path /api/oracle/submit-data/prepare", BACKEND),
    "oracle_submit_data_multipart": (
        "POST", "path /api/oracle/submit-data", ("request_body {", "max_size 10MB", "}", *BACKEND),
    ),
    "oracle_submit_data": ("POST", "path /api/oracle/submit-data", BACKEND),
    # infra#886 — APPROVED PUBLIC EXPOSURE, owner ruling 2026-08-31.
    #
    # The snapshot-join path (infra#843, feat(#587)) exists so a NEW node can
    # fetch the join manifest and snapshot WITHOUT credentials. Unauthenticated
    # public reachability is the feature, not a leak. It shipped 2026-08-16 and
    # was simply never added to this pin, which is why this file has been RED on
    # main ever since — the route was correct and the approval record was not.
    #
    # This and public_status are the file-serving entries; all other handlers
    # reach the backend. Join artifacts come from /srv/join, populated by
    # testnet/publish-join-snapshot.sh into the volume the funnel edge mounts.
    # The handler is pinned here exactly, so widening it (directory listing, a
    # different root, dropping strip_prefix) fails this gate rather than
    # passing as "already approved".
    #
    # Scope of the approval: the MATCHER is two exact paths, so only those two
    # reach the file_server. `root * /srv/join` is the file-serving root, not
    # the exposed surface — an unrelated file dropped into /srv/join is not
    # reachable unless a matcher change also lands, which this gate would catch.
    "join_artifacts": (
        "GET",
        "path /join/manifest.json /join/snapshot.tar.gz",
        ("root * /srv/join", "uri strip_prefix /join", "file_server"),
    ),
    # infra#976 — APPROVED PUBLIC EXPOSURE, owner ruling 2026-09-21, recorded
    # at https://github.com/wrfcoin/infra/pull/998#issuecomment-5769368355
    # (four redacted fields: status, checked_at, consecutive_failures,
    # chain_id; closed schema testnet/edge/status.schema.json). This publishes
    # only the redacted uptime artifact produced by probe_public_uptime.sh.
    # The MATCHER is one exact GET path, so only /status.json reaches the file
    # server; an unrelated file dropped into /srv/status remains unreachable
    # unless a matcher change also lands, which this gate would catch.
    "public_status": (
        "GET",
        "path /status.json",
        ("root * /srv/status", "file_server"),
    ),
    # Attester rung v2: the public, versioned house attester settings (testnet/attester/README.md).
    # One exact GET path, rewritten to the one file, so nothing else in /srv/attester is reachable.
    # Gated by its OWN switch (OWN_GATE below), not PUBLIC_READONLY_API.
    "public_attester_settings": (
        "GET",
        "path /api/attester/settings",
        ("root * /srv/attester", "rewrite * /attester-888.conf", 'header Content-Type "text/plain; charset=utf-8"', "file_server"),
    ),
    # sonnet-r1 (docs/plans/2026-09-09-sonnet-r1.md) — read-only public viewer
    # surface. GET-only, safety-audited: no per-address balances/positions, no
    # PII. Explicitly excluded from this expansion (see the route ledger doc):
    # GET /api/weather/stations remains excluded even after backend#1113 stripped
    # owner/reward fields: the anonymous projection still serializes exact
    # coordinates. Browser-side rounding cannot protect the edge response.
    #
    # GET /api/blockchain/blocks/{height} is NOT in this ungated list: it is the gated
    # @public_readonly_block_detail matcher (backend#65 allowlist projection, owner 2026-11-08).
    "chain_status": ("GET", "path /api/blockchain/status", BACKEND),
    "chain_blocks": ("GET", "path /api/blockchain/blocks", BACKEND),
    "chain_transactions": ("GET", "path /api/blockchain/transactions", BACKEND),
    "chain_transaction_detail": (
        "GET",
        "path_regexp ^/api/blockchain/transactions/(0x)?[0-9A-Fa-f]{64}$",
        BACKEND,
    ),
    "chain_validators": ("GET", "path /api/blockchain/validators", BACKEND),
    "chain_stats": ("GET", "path /api/blockchain/stats", BACKEND),
    "weather_coverage_zones": ("GET", "path /api/weather/coverage-zones", BACKEND),
    # infra#968 / infra#992 — public build-freshness probe. Two EXACT paths,
    # GET only (HEAD and every other method fall through to the /api/* 404),
    # no prefix: /api/builds and /api/build/x stay refused. Backend source
    # (server/routes/capabilities-routes.ts @ backend 256a56cf) audited before
    # admission: /api/build returns only {available, revision (40-hex git SHA),
    # created (ISO time), source} or a fixed 503 error; /api/capabilities
    # returns the static feature inventory (fixed reason strings, env var
    # NAMES but never values), readiness classes, version and build profile.
    # The mounted router uses the default empty evidence provider, so no
    # observation source/detail or provider error text (which could carry an
    # internal URL) is ever serialized. No tokens, hostnames, IPs or env dumps.
    # Re-audit before widening either handler or wiring an evidence provider.
    "public_build": ("GET", "path /api/build", BACKEND),
    "public_capabilities": ("GET", "path /api/capabilities", BACKEND),
    # infra#983 — Stage 1.5 read-only station reads, owner ruling 2026-09-26:
    # build them fully, ship them OFF. Both are GATED (see GATED below): the
    # matcher also requires PUBLIC_READONLY_API=on in the edge container, and
    # both compose overlays default it to `off`, so the deployed edge keeps
    # 404ing them. They stay off until the backend's anonymous 0.01-degree
    # coordinate projection (backend#1222/#1220) is deployed; GET
    # /api/weather/stations serializes exact home coordinates before that, and
    # these handlers proxy the backend response unchanged. The detail regex is
    # anchored to exactly three leaves (station-detail-routes.ts, mounted at
    # enhanced_unified_api_optimized.ts:262). `earnings` (backend#1232) is its OWN
    # gated matcher below because it admits no query string; every other sibling
    # stays 404 even with the gate on.
    "public_readonly_stations": ("GET", "path /api/weather/stations", BACKEND),
    "public_readonly_station_detail": (
        "GET",
        "path_regexp ^/api/stations/[A-Za-z0-9_-]{1,64}/(observations|quality|submissions)$",
        BACKEND,
    ),
    "public_readonly_station_earnings": (
        "GET",
        "path_regexp ^/api/stations/[A-Za-z0-9_-]{1,64}/earnings$",
        BACKEND,
    ),
    # Epic 8: station compare, alias only, no query (backend fans out to core4 + NWS).
    # Public block page: one block by height, digits only, no query (backend#65 projection).
    "public_readonly_block_detail": (
        "GET",
        "path_regexp ^/api/blockchain/blocks/[0-9]{1,10}$",
        BACKEND,
    ),
    "public_readonly_station_compare": (
        "GET",
        "path_regexp ^/api/stations/st_[0-9a-f]{12}/compare$",
        BACKEND,
    ),
    # Reading trail: stages only, alias only, no query (backend reads core4 evidence per reading).
    "public_readonly_station_reward_trail": (
        "GET",
        "path_regexp ^/api/stations/st_[0-9a-f]{12}/reward-trail$",
        BACKEND,
    ),
    # Station uptime (Epic 21): hour counts only, alias only, no query.
    "public_readonly_station_uptime": (
        "GET",
        "path_regexp ^/api/stations/st_[0-9a-f]{12}/uptime$",
        BACKEND,
    ),
    # Epic 8, station owner only: wallet Bearer, alias only, exact path, no query.
    "station_owner_compare_history": (
        "GET",
        "path_regexp ^/api/stations/st_[0-9a-f]{12}/compare/history$",
        BACKEND,
    ),
    "station_owner_site_check": (
        "GET",
        "path_regexp ^/api/stations/st_[0-9a-f]{12}/site-check$",
        BACKEND,
    ),
    "station_owner_reading_check": (
        "GET",
        "path_regexp ^/api/stations/st_[0-9a-f]{12}/reading-check$",
        BACKEND,
    ),
    # The station owner's archive answer. Its OWN switch (OWN_GATE below). GET: wallet Bearer. POST: the owner's
    # signature is the authorization, so no Bearer; JSON, 2 KiB.
    "station_owner_archive_consent": (
        "GET",
        "path_regexp ^/api/station-archive-consent/st_[0-9a-f]{12}$",
        BACKEND,
    ),
    "station_owner_archive_consent_answer": (
        "POST",
        "path_regexp ^/api/station-archive-consent/st_[0-9a-f]{12}$",
        ("request_body {", "max_size 2048", "}", *BACKEND),
    ),
    # Owner ruling 2026-10-06 (backend#1456, frontend#535): the weather leaderboard is
    # public read-only, behind the same gate and with an exact-grammar query lock.
    "public_readonly_weather_leaderboard": ("GET", "path_regexp ^/api/weather/leaderboard$", BACKEND),
    # backend#1481 merged contract: public role amounts, opaque profiles only.
    "public_readonly_earnings_leaderboard": ("GET", "path_regexp ^/api/earnings/leaderboard$", BACKEND),
    "public_readonly_operator_profile": ("GET", "path_regexp ^/api/operators/c_[0-9a-f]{24}/profile$", BACKEND),
    # Public forecaster pages (frontend publicReadonlyApi.ts, backend forecasters-routes.ts):
    # the list with the frontend's exact period/limit grammar, the detail by opaque c_ key only.
    "public_readonly_forecasters": ("GET", "path_regexp ^/api/forecasters$", BACKEND),
    "public_readonly_forecaster_profile": ("GET", "path_regexp ^/api/forecasters/c_[0-9a-f]{24}$", BACKEND),
    # Mobile explorer summary (explorer-routes.js): one cached aggregate, exact path, no query.
    "public_readonly_explorer_summary": ("GET", "path /api/explorer/summary", BACKEND),
    # Producers and bonded nodes page (network-nodes-routes.ts): one cached snapshot, exact path, no query.
    "public_readonly_network_nodes": ("GET", "path /api/network/nodes", BACKEND),
    # Owner decision 2026-11-01: public network status (aggregate numbers only), exact path, no query.
    "public_readonly_network_status": ("GET", "path /api/public/network-status", BACKEND),
    # Listing-site supply reads (backend#143): bare JSON numbers in whole WRF, exact anchored regex, no query.
    "public_readonly_supply": ("GET", "path_regexp ^/api/public/supply/(total|circulating|max)$", BACKEND),
    # Proof card for one station reading (backend#229): commit id only, optional height hint.
    "public_readonly_proof_card": ("GET", "path_regexp ^/api/proofs/[0-9a-f]{64}$", BACKEND),
    # Station calibration certificate status (core4#388/#435): public alias only, no query; the
    # signed submit/revoke POSTs stay off the edge.
    "public_readonly_calibration_certificate": (
        "GET", "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}$", BACKEND,
    ),
    # The same for the moment one reading was taken: alias and 10 digits of Unix seconds, no query.
    "public_readonly_calibration_at": (
        "GET", "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}/at/[0-9]{10}$", BACKEND,
    ),
    # Demo item 7 forecast check: two reads and the self-proving record hand-in (no bearer, 8 KiB, JSON).
    "public_readonly_forecast_check_summary": ("GET", "path /api/forecast-verification/summary", BACKEND),
    "public_readonly_forecast_check_record": ("GET", "path_regexp ^/api/forecast-verification/forecasts/[0-9a-f]{64}$", BACKEND),
    "public_forecast_check_submit": (
        "POST", "path /api/forecast-verification/forecasts", ("request_body {", "max_size 8192", "}", *BACKEND),
    ),
    # Demo item 8 friend challenges: public board by invite code; list and writes need a wallet Bearer.
    "public_readonly_challenge_board": ("GET", "path_regexp ^/api/challenges/code/[A-Z0-9]{4}-[A-Z0-9]{4}$", BACKEND),
    "public_challenges_mine": ("GET", "path /api/challenges", BACKEND),
    "public_challenges_write": (
        "POST", "path_regexp ^/api/challenges(/join|/sync)?$", ("request_body {", "max_size 4096", "}", *BACKEND),
    ),
    # Demo item 10 free-play duels (no stakes): public board and duel; Bearer writes; self-proving record.
    "public_readonly_duels": ("GET", "path /api/duels", BACKEND),
    "public_readonly_duel": ("GET", "path_regexp ^/api/duels/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", BACKEND),
    "public_duels_mine": ("GET", "path /api/duels/mine", BACKEND),
    "public_duels_write": (
        "POST", "path_regexp ^/api/duels(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/(accept|forecast))?$", ("request_body {", "max_size 4096", "}", *BACKEND),
    ),
    "public_duel_record": (
        "POST", "path_regexp ^/api/duels/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/record$", ("request_body {", "max_size 8192", "}", *BACKEND),
    ),
    # Epic 7 website forecasts (backend#58): public status; own list, draft and signed submit need a wallet
    # Bearer; JSON writes capped at the backend's own body limits (draft 2 KiB, submit 8 KiB).
    "public_readonly_forecasts_status": ("GET", "path /api/forecasts/status", BACKEND),
    # Epic 6 self-serve bonding (backend bond-admission-routes.ts): JSON packet + peer proof, no bearer,
    # 48 KiB (the backend's cap); the recent list is a public read.
    "public_bond_admission": ("POST", "path /api/bond-admission", ("request_body {", "max_size 49152", "}", *BACKEND)),
    "public_readonly_bond_admission_recent": ("GET", "path /api/bond-admission/recent", BACKEND),
    # node-address-routes.ts (epic 6, option B): a node's own signed address record, 4 KiB.
    "public_node_address_publish": ("POST", "path /api/node-addresses", ("request_body {", "max_size 4096", "}", *BACKEND)),
    # station-registrar-routes.ts (core4 station_registrar_key): one owner-signed phone row, 8 KiB; the
    # status of one request by its phone station id is a public read.
    "public_station_registrar_request": ("POST", "path /api/station-registrar/requests", ("request_body {", "max_size 8192", "}", *BACKEND)),
    "public_readonly_station_registrar_status": ("GET", "path_regexp ^/api/station-registrar/requests/mob-[0-9a-f]{32}$", BACKEND),
    "public_forecasts_mine": ("GET", "path /api/forecasts/mine", BACKEND),
    "public_forecasts_draft": ("POST", "path /api/forecasts/draft", ("request_body {", "max_size 2048", "}", *BACKEND)),
    "public_forecasts_submit": ("POST", "path /api/forecasts/submit", ("request_body {", "max_size 8192", "}", *BACKEND)),
    # Epic 14 bucket forecasts (backend#133, points only): public status, questions and leaderboard; own list
    # and the forecast write need a wallet Bearer; the write is JSON capped at the backend's own 2 KiB.
    "public_readonly_bucket_status": ("GET", "path /api/bucket-forecasts/status", BACKEND),
    "public_readonly_bucket_questions": ("GET", "path /api/bucket-forecasts/questions", BACKEND),
    "public_readonly_bucket_leaderboard": ("GET", "path /api/bucket-forecasts/leaderboard", BACKEND),
    "public_bucket_mine": ("GET", "path /api/bucket-forecasts/mine", BACKEND),
    "public_bucket_forecast": ("POST", "path /api/bucket-forecasts/forecast", ("request_body {", "max_size 2048", "}", *BACKEND)),
    # Station theft protection (core4#3345/#3347, infra#1095). Both address a station by its public
    # ALIAS only (st_ + 12 lowercase hex), with no query string. The relay is a POST (the backend
    # authenticates per kind and never signs or alters the tx) behind an 8 KiB body cap and its own
    # tight rate zone; the ownership read is GET, gated like the other station reads.
    "station_owner_actions": ("POST", "path_regexp ^/api/stations/st_[0-9a-f]{12}/owner-actions$", BACKEND_CAPPED_8KIB),
    "public_readonly_station_ownership": ("GET", "path_regexp ^/api/stations/st_[0-9a-f]{12}/ownership$", BACKEND),
    # S1 + S2 website-parity reads (all gated by PUBLIC_READONLY_API, GET only, exact paths, locked query).
    # Own-wallet reads: wallet-routes.js requireAuth (l.29) + requireOwnAddress; the edge also demands a Bearer header.
    "public_wallet_send": ("POST", "path /api/wallet/send", ("request_body {", "max_size 32768", "}", *BACKEND)),
    "public_wallet_send_nonce": ("GET", "path_regexp ^/api/wallet/0x[0-9a-f]{40}/nonce$", BACKEND),
    # backend#21 self-proving passkey transfer: NO bearer (the assertion is the authorization), exact paths, 32 KiB cap.
    "public_wallet_send_passkey": (
        "POST",
        "path_regexp ^/api/wallet/send-passkey$",
        ("request_body {", "max_size 32768", "}", *BACKEND),
    ),
    "public_wallet_send_passkey_nonce": ("GET", "path_regexp ^/api/wallet/send-passkey/nonce/0x[0-9a-f]{40}$", BACKEND),
    # backend#30 public balance read for the passkey wallet: no bearer, GET, exact path, no query.
    "public_balance_read": ("GET", "path_regexp ^/api/public/balance/0x[0-9a-fA-F]{40}$", BACKEND),
    # public-station-history-routes.ts: alias only (STATION_ALIAS_RE in station-alias.js).
    "public_station_history_read": ("GET", "path_regexp ^/api/public/station-history/st_[0-9a-f]{12}$", BACKEND),
    # claim-mailbox-routes.ts: one bond id and epoch, read only (epic 6 receipts).
    "public_claim_mailbox_read": ("GET", "path_regexp ^/api/claim-mailbox/claims/[0-9a-f]{64}/(0|[1-9][0-9]{0,8})$", BACKEND),
    # Owner ruling 2026-11-01: bring-your-own-key Wolfram reading check. POST, exact path, JSON only,
    # no query, 2 KiB body cap, its own rate zone; the caller's AppID rides in the body.
    "wolfram_reading_check": (
        "POST",
        "path /api/integrations/wolfram/reading-check",
        ("request_body {", "max_size 2KiB", "}", *BACKEND),
    ),
    "public_readonly_wallet_info": ("GET", "path_regexp ^/api/wallet/0x[0-9A-Fa-f]{40}$", BACKEND),
    "public_readonly_wallet_transactions": ("GET", "path_regexp ^/api/wallet/0x[0-9A-Fa-f]{40}/transactions$", BACKEND),
    # governance-routes.ts l.231 / l.275 (PROPOSAL_ID_RE l.273) / l.564.
    "public_readonly_governance_proposals": ("GET", "path /api/governance/proposals", BACKEND),
    "public_readonly_governance_proposal": ("GET", "path_regexp ^/api/governance/proposals/[A-Za-z0-9_-]{1,128}$", BACKEND),
    "public_readonly_governance_advisory_proposals": ("GET", "path /api/governance/advisory/proposals", BACKEND),
    "public_readonly_governance_advisory_proposal": ("GET", "path_regexp ^/api/governance/advisory/proposals/adv-[0-9a-f]{16}$", BACKEND),
    "public_readonly_governance_treasury": ("GET", "path /api/governance/treasury", BACKEND),
    # Owner decision 2026-11-09: website advisory propose/vote relay. NO bearer (the signed action is the
    # authorization; a passkey wallet holds no JWT), exact paths, 16 KiB cap, own write zone.
    "public_governance_advisory_actions": (
        "POST",
        "path_regexp ^/api/governance/advisory/actions$",
        ("request_body {", "max_size 16384", "}", *BACKEND),
    ),
    "public_governance_advisory_nonce": ("GET", "path_regexp ^/api/governance/advisory/accounts/0x[0-9a-f]{40}/nonce$", BACKEND),
    "public_governance_advisory_eligibility": ("GET", "path_regexp ^/api/governance/advisory/proposals/adv-[0-9a-f]{16}/eligibility$", BACKEND),
    # weather-routes.js l.188 / l.193: coordinates at exactly one decimal (the app's 0.1-degree cell).
    "public_readonly_weather_current": (
        "GET",
        r"path_regexp ^/api/weather/current/-?[0-9]{1,2}\.[0-9],-?[0-9]{1,3}\.[0-9]$",
        BACKEND,
    ),
    "public_readonly_weather_forecast": (
        "GET",
        r"path_regexp ^/api/weather/forecast/-?[0-9]{1,2}\.[0-9],-?[0-9]{1,3}\.[0-9]$",
        BACKEND,
    ),
    # world-forecast-routes.ts: the world forecast (NOAA GFS) for the same 0.1-degree cell; no query.
    "public_readonly_weather_world": (
        "GET",
        r"path_regexp ^/api/weather/world/-?[0-9]{1,2}\.[0-9],-?[0-9]{1,3}\.[0-9]$",
        BACKEND,
    ),
    # Weekly forecast competition (backend#251): the list, this week, or one ISO week; no query.
    "public_readonly_competitions": (
        "GET", "path_regexp ^/api/competitions(/(current|[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3])))?$", BACKEND,
    ),
    # Payout notifications (backend#389): no email, no user URL. Config is public; subscription writes and
    # reads need the wallet-login Bearer; unsubscribe is by possession of the endpoint or topic.
    "public_notifications_config": ("GET", "path /api/notifications/config", BACKEND),
    "public_notifications_subscribe": ("POST", "path /api/notifications/subscriptions", ("request_body {", "max_size 4096", "}", *BACKEND)),
    "public_notifications_list": ("GET", "path_regexp ^/api/notifications/subscriptions/0x[0-9a-fA-F]{40}$", BACKEND),
    "public_notifications_delete": ("DELETE", "path_regexp ^/api/notifications/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", BACKEND),
    "public_notifications_test": (
        "POST", "path_regexp ^/api/notifications/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/test$", ("request_body {", "max_size 1024", "}", *BACKEND),
    ),
    "public_notifications_unsubscribe": ("POST", "path /api/notifications/unsubscribe", ("request_body {", "max_size 4096", "}", *BACKEND)),
    # Passkey-wallet payout notifications (backend feat/passkey-payout-subscribe): no JWT, so NO Bearer;
    # the body carries a WebAuthn assertion over a single-use nonce from the challenge, verified by the
    # backend. JSON only, no query, notify_write zone. Kept LAST so existing mutation names still hold.
    "public_notifications_passkey_challenge": ("POST", "path /api/notifications/passkey/challenge", ("request_body {", "max_size 1024", "}", *BACKEND)),
    "public_notifications_passkey_subscribe": ("POST", "path /api/notifications/passkey/subscriptions", ("request_body {", "max_size 4096", "}", *BACKEND)),
    "public_notifications_passkey_unsubscribe": ("POST", "path /api/notifications/passkey/unsubscribe", ("request_body {", "max_size 4096", "}", *BACKEND)),
    # Official weather warnings: a 0.1 degree square and nothing finer, no login, off in the backend by default.
    "public_area_warnings": ("GET", r"path_regexp ^/api/area-warnings/-?[0-9]{1,2}\.[0-9],-?[0-9]{1,3}\.[0-9]$", BACKEND),
    "public_area_warnings_subscribe": ("POST", "path /api/area-warnings/subscriptions", ("request_body {", "max_size 4096", "}", *BACKEND)),
    "public_area_warnings_unsubscribe": ("POST", "path /api/area-warnings/unsubscribe", ("request_body {", "max_size 4096", "}", *BACKEND)),
    # Private page counts: one word as plain text, 64 bytes, no login, off in the backend by default.
    "public_page_counts": ("POST", "path /api/page-counts", ("request_body {", "max_size 64", "}", *BACKEND)),
    # Account protections (core4 security_key_spend + send_allowlist; frontend#55): own-wallet reads and
    # owner-signed actions, wallet Bearer, lowercase address, no query, JSON writes (32 KiB for up to two
    # WebAuthn assertions, 16 KiB for an allowlist action), wallet_protection_actions zone. Kept LAST.
    "public_wallet_security_key": ("GET", "path_regexp ^/api/wallet/0x[0-9a-f]{40}/security-key$", BACKEND),
    "public_wallet_send_allowlist": ("GET", "path_regexp ^/api/wallet/0x[0-9a-f]{40}/send-allowlist$", BACKEND),
    "public_wallet_security_key_actions": ("POST", "path /api/wallet/security-key/actions", ("request_body {", "max_size 32768", "}", *BACKEND)),
    "public_wallet_send_allowlist_actions": ("POST", "path /api/wallet/send-allowlist/actions", ("request_body {", "max_size 16384", "}", *BACKEND)),
    # Post-quantum hybrid account status & upgrade (core4 pq_hybrid_sig_v1, Stage 2D; backend#129):
    # own-wallet read + dual-authorized upgrade POST (32 KiB), wallet Bearer, no query, wallet_protection_actions zone.
    "public_wallet_tagged_key": ("GET", "path_regexp ^/api/wallet/0x[0-9a-f]{40}/tagged-key$", BACKEND),
    "public_wallet_tagged_key_upgrade": ("POST", "path /api/wallet/tagged-key/upgrade", ("request_body {", "max_size 32768", "}", *BACKEND)),
}

# infra#983: routes admitted ONLY while the edge container's environment
# carries PUBLIC_READONLY_API=on exactly (Caddy's vars matcher compares the
# resolved placeholder byte-for-byte: unset, `ON`, `true` and ` on` do not
# match — measured on the pinned image). Every gated route carries the same
# third matcher directive, and no ungated route may carry it.
READONLY_GATE = "vars {env.PUBLIC_READONLY_API} on"
# Routes OFF behind a switch of their own (so PUBLIC_READONLY_API=on does not open them): the exact
# gate line and query lock, and the compose line that must ship it off on the funnel edge.
OWN_GATE = {
    "public_attester_settings": ("vars {env.ATTESTER_SETTINGS_PUBLIC} on", 'expression `{query} == ""`'),
    "station_owner_archive_consent": ("vars {env.ARCHIVE_CONSENT_PUBLIC} on", 'expression `{query} == ""`'),
    "station_owner_archive_consent_answer": ("vars {env.ARCHIVE_CONSENT_PUBLIC} on", 'expression `{query} == ""`'),
}
OWN_GATE_COMPOSE_LINES = {
    "ATTESTER_SETTINGS_PUBLIC": "ATTESTER_SETTINGS_PUBLIC: ${ATTESTER_SETTINGS_PUBLIC:-off}",
    "ARCHIVE_CONSENT_PUBLIC": "ARCHIVE_CONSENT_PUBLIC: ${ARCHIVE_CONSENT_PUBLIC:-off}",
}
GATED = frozenset({
    "public_wallet_send",
    "public_wallet_send_nonce",
    "public_wallet_security_key",
    "public_wallet_send_allowlist",
    "public_wallet_security_key_actions",
    "public_wallet_send_allowlist_actions",
    "public_wallet_tagged_key",
    "public_wallet_tagged_key_upgrade",
    "public_wallet_send_passkey",
    "public_wallet_send_passkey_nonce",
    "public_balance_read",
    "public_station_history_read",
    "public_claim_mailbox_read",
    "wolfram_reading_check",
    "public_readonly_stations",
    "public_readonly_station_detail",
    "public_readonly_station_earnings",
    "public_readonly_station_compare",
    "public_readonly_station_reward_trail",
    "public_readonly_station_uptime",
    "station_owner_compare_history",
    "station_owner_site_check",
    "station_owner_reading_check",
    "public_readonly_block_detail",
    "public_readonly_weather_leaderboard",
    "public_readonly_earnings_leaderboard",
    "public_readonly_operator_profile",
    "public_readonly_forecasters",
    "public_readonly_forecaster_profile",
    "public_readonly_explorer_summary",
    "public_readonly_proof_card",
    "public_readonly_forecast_check_summary",
    "public_readonly_forecast_check_record",
    "public_forecast_check_submit",
    "public_readonly_challenge_board",
    "public_challenges_mine",
    "public_challenges_write",
    "public_readonly_duels",
    "public_readonly_duel",
    "public_duels_mine",
    "public_duels_write",
    "public_duel_record",
    "public_readonly_forecasts_status",
    "public_bond_admission",
    "public_readonly_bond_admission_recent",
    "public_node_address_publish",
    "public_station_registrar_request",
    "public_readonly_station_registrar_status",
    "public_forecasts_mine",
    "public_forecasts_draft",
    "public_forecasts_submit",
    "public_readonly_bucket_status",
    "public_readonly_bucket_questions",
    "public_readonly_bucket_leaderboard",
    "public_bucket_mine",
    "public_bucket_forecast",
    "public_readonly_network_nodes",
    "public_readonly_network_status",
    "public_readonly_supply",
    "public_readonly_competitions",
    "public_notifications_config",
    "public_notifications_subscribe",
    "public_notifications_list",
    "public_notifications_delete",
    "public_notifications_test",
    "public_notifications_unsubscribe",
    "public_notifications_passkey_challenge",
    "public_notifications_passkey_subscribe",
    "public_notifications_passkey_unsubscribe",
    "public_area_warnings",
    "public_area_warnings_subscribe",
    "public_area_warnings_unsubscribe",
    "public_page_counts",
    "public_readonly_calibration_certificate",
    "public_readonly_calibration_at",
    "public_readonly_station_ownership",
    "public_readonly_wallet_info",
    "public_readonly_wallet_transactions",
    "public_readonly_governance_proposals",
    "public_readonly_governance_proposal",
    "public_readonly_governance_advisory_proposals",
    "public_readonly_governance_advisory_proposal",
    "public_governance_advisory_actions",
    "public_governance_advisory_nonce",
    "public_governance_advisory_eligibility",
    "public_readonly_governance_treasury",
    "public_readonly_weather_current",
    "public_readonly_weather_forecast",
    "public_readonly_weather_world",
})
# The own-wallet reads are only proxied when the request carries a Bearer credential
# (authMiddleware.js:40 accepts only the `Bearer ` prefix). Directive is last in the matcher.
BEARER_LOCK = {
    "station_ownership_proof": 'header Authorization "Bearer *"',
    "station_mine": 'header Authorization "Bearer *"',
    "public_wallet_send": 'header Authorization "Bearer *"',
    "public_wallet_send_nonce": 'header Authorization "Bearer *"',
    "public_wallet_security_key": 'header Authorization "Bearer *"',
    "public_wallet_send_allowlist": 'header Authorization "Bearer *"',
    "public_wallet_security_key_actions": 'header Authorization "Bearer *"',
    "public_wallet_send_allowlist_actions": 'header Authorization "Bearer *"',
    "public_wallet_tagged_key": 'header Authorization "Bearer *"',
    "public_wallet_tagged_key_upgrade": 'header Authorization "Bearer *"',
    "public_readonly_wallet_info": 'header Authorization "Bearer *"',
    "public_readonly_wallet_transactions": 'header Authorization "Bearer *"',
    "public_notifications_subscribe": 'header Authorization "Bearer *"',
    "public_notifications_list": 'header Authorization "Bearer *"',
    "public_notifications_delete": 'header Authorization "Bearer *"',
    "public_notifications_test": 'header Authorization "Bearer *"',
    "public_challenges_mine": 'header Authorization "Bearer *"',
    "public_challenges_write": 'header Authorization "Bearer *"',
    "public_duels_mine": 'header Authorization "Bearer *"',
    "public_duels_write": 'header Authorization "Bearer *"',
    # The phone app's four POSTs (owner ruling 2026-10-24).
    "station_mobile_challenge": 'header Authorization "Bearer *"',
    "station_mobile_register": 'header Authorization "Bearer *"',
    "oracle_submit_prepare": 'header Authorization "Bearer *"',
    "oracle_submit_data_multipart": 'header Authorization "Bearer *"',
    "oracle_submit_data": 'header Authorization "Bearer *"',
    "public_forecasts_mine": 'header Authorization "Bearer *"',
    # Epic 8: the backend answers these only to the station's owner wallet.
    "station_owner_compare_history": 'header Authorization "Bearer *"',
    "station_owner_site_check": 'header Authorization "Bearer *"',
    "station_owner_reading_check": 'header Authorization "Bearer *"',
    "station_owner_archive_consent": 'header Authorization "Bearer *"',
    "public_forecasts_draft": 'header Authorization "Bearer *"',
    "public_forecasts_submit": 'header Authorization "Bearer *"',
    "public_bucket_mine": 'header Authorization "Bearer *"',
    "public_bucket_forecast": 'header Authorization "Bearer *"',
}
# JSON-body writes: the matcher also pins Content-Type (last directive).
JSON_BODY = frozenset({"public_wallet_send", "public_wallet_send_passkey", "wolfram_reading_check", "public_notifications_subscribe", "public_forecast_check_submit", "public_challenges_write", "public_duels_write", "public_duel_record", "public_forecasts_draft", "public_forecasts_submit", "public_bucket_forecast", "public_bond_admission", "public_node_address_publish", "public_station_registrar_request", "public_notifications_unsubscribe",
    "public_notifications_passkey_challenge", "public_notifications_passkey_subscribe", "public_notifications_passkey_unsubscribe",
    "public_area_warnings_subscribe", "public_area_warnings_unsubscribe",
    "public_wallet_security_key_actions", "public_wallet_send_allowlist_actions", "public_wallet_tagged_key_upgrade",
    "public_governance_advisory_actions", "station_owner_archive_consent_answer",
})
# The ONLY query the frontend sends (useWeatherLeaderboard / GlobalLeaderboard): metric, period, limit,
# in that order, no geo (the backend 400s earnings+geo and anonymous geo is never admitted), limit 1..30.
LEADERBOARD_QUERY_LOCK = (
    "expression `{query}.matches('^metric=(earnings|submissions|quality_score|streak)"
    "&period=(7d|30d|all)&limit=([1-9]|[12][0-9]|30)$')`"
)
EARNINGS_QUERY_LOCK = (
    "expression `{query}.matches('^role=(contribution|attester|producer|node|forecast)"
    "&period=(all|7d|30d)&limit=([1-9]|[12][0-9]|30)$')`"
)
FORECASTERS_QUERY_LOCK = (
    "expression `{query}.matches('^period=(7d|30d|all)&limit=([1-9]|[1-9][0-9]|100)$')`"
)
PROOF_CARD_QUERY_LOCK = "expression `{query} == \"\" || {query}.matches('^h=[1-9][0-9]{0,11}$')`"
# Query lock (stage15 readiness): every gated read also admits only the exact
# query string the Stage 1.5 build sends. The station list takes none, because
# `?lat=&lng=` (or `lat[]=`) switches weather-routes.js to the outbound NOAA
# nearby-station lookup; the detail reads take none or exactly `limit=1`, so
# `/submissions?limit=100` cannot fan out to 100 core4 reads per request.
READONLY_QUERY_LOCK = {
    "public_wallet_send": 'expression `{query} == ""`',
    "public_wallet_send_nonce": 'expression `{query} == ""`',
    "public_wallet_security_key": 'expression `{query} == ""`',
    "public_wallet_send_allowlist": 'expression `{query} == ""`',
    "public_wallet_security_key_actions": 'expression `{query} == ""`',
    "public_wallet_send_allowlist_actions": 'expression `{query} == ""`',
    "public_wallet_tagged_key": 'expression `{query} == ""`',
    "public_wallet_tagged_key_upgrade": 'expression `{query} == ""`',
    "public_wallet_send_passkey": 'expression `{query} == ""`',
    "public_wallet_send_passkey_nonce": 'expression `{query} == ""`',
    "public_balance_read": 'expression `{query} == ""`',
    # fromHeight[&toHeight][&after&offset][&limit], digits only, limit at most 500 (backend HISTORY_MAX_LIMIT).
    "public_station_history_read": (
        "expression `{query}.matches('^fromHeight=[1-9][0-9]{0,11}(&toHeight=[1-9][0-9]{0,11})?(&after=(0|[1-9][0-9]{0,11})&offset=(0|[1-9][0-9]{0,5}))?(&limit=([1-9]|[1-9][0-9]|[1-4][0-9]{2}|500))?$')`"
    ),
    "public_claim_mailbox_read": 'expression `{query} == ""`',
    "wolfram_reading_check": 'expression `{query} == ""`',
    "public_readonly_stations": 'expression `{query} == ""`',
    "public_readonly_station_detail": 'expression `{query} == "" || {query} == "limit=1"`',
    # earnings takes NO query (the frontend sends none; `limit` sizes a core4 read fan-out).
    "public_readonly_station_earnings": 'expression `{query} == ""`',
    # compare takes NO query (the frontend sends none; it fans out to core4 + NWS).
    "public_readonly_station_compare": 'expression `{query} == ""`',
    # reward-trail takes NO query (the frontend sends none; it reads core4 evidence per reading).
    "public_readonly_station_reward_trail": 'expression `{query} == ""`',
    # uptime takes NO query (the frontend sends none).
    "public_readonly_station_uptime": 'expression `{query} == ""`',
    # the owner reads take NO query (the frontend sends none).
    "station_owner_compare_history": 'expression `{query} == ""`',
    "station_owner_site_check": 'expression `{query} == ""`',
    "station_owner_reading_check": 'expression `{query} == ""`',
    "public_readonly_block_detail": 'expression `{query} == ""`',
    "public_readonly_weather_leaderboard": LEADERBOARD_QUERY_LOCK,
    "public_readonly_earnings_leaderboard": EARNINGS_QUERY_LOCK,
    "public_readonly_operator_profile": 'expression `{query} == ""`',
    # frontend forecastersPath(): period then limit, limit clamped to 1..100 (backend MAX_LIMIT).
    "public_readonly_forecasters": FORECASTERS_QUERY_LOCK,
    "public_readonly_forecaster_profile": 'expression `{query} == ""`',
    "public_readonly_explorer_summary": 'expression `{query} == ""`',
    # frontend proofCardPath(): no query, or exactly the share link's block height hint.
    "public_readonly_proof_card": PROOF_CARD_QUERY_LOCK,
    "public_readonly_forecast_check_summary": 'expression `{query} == ""`',
    "public_readonly_forecast_check_record": 'expression `{query} == ""`',
    "public_forecast_check_submit": 'expression `{query} == ""`',
    "public_readonly_challenge_board": 'expression `{query} == ""`',
    "public_challenges_mine": 'expression `{query} == ""`',
    "public_challenges_write": 'expression `{query} == ""`',
    "public_readonly_duels": 'expression `{query} == ""`',
    "public_readonly_duel": 'expression `{query} == ""`',
    "public_duels_mine": 'expression `{query} == ""`',
    "public_duels_write": 'expression `{query} == ""`',
    "public_duel_record": 'expression `{query} == ""`',
    "public_readonly_forecasts_status": 'expression `{query} == ""`',
    "public_bond_admission": 'expression `{query} == ""`',
    "public_readonly_bond_admission_recent": 'expression `{query} == ""`',
    "public_node_address_publish": 'expression `{query} == ""`',
    "public_station_registrar_request": 'expression `{query} == ""`',
    "public_readonly_station_registrar_status": 'expression `{query} == ""`',
    "public_forecasts_mine": 'expression `{query} == ""`',
    "public_forecasts_draft": 'expression `{query} == ""`',
    "public_forecasts_submit": 'expression `{query} == ""`',
    "public_readonly_bucket_status": 'expression `{query} == ""`',
    "public_readonly_bucket_questions": 'expression `{query} == ""`',
    # frontend bucketLeaderboardPath(): exactly window=7 or window=30, never anything else.
    "public_readonly_bucket_leaderboard": 'expression `{query} == "window=7" || {query} == "window=30"`',
    "public_bucket_mine": 'expression `{query} == ""`',
    "public_bucket_forecast": 'expression `{query} == ""`',
    "public_readonly_network_nodes": 'expression `{query} == ""`',
    "public_readonly_network_status": 'expression `{query} == ""`',
    "public_readonly_supply": 'expression `{query} == ""`',
    # frontend COMPETITIONS_PATH / COMPETITION_CURRENT_PATH / competitionWeekPath(): never a query.
    "public_readonly_competitions": 'expression `{query} == ""`',
    "public_notifications_config": 'expression `{query} == ""`',
    "public_notifications_subscribe": 'expression `{query} == ""`',
    "public_notifications_list": 'expression `{query} == ""`',
    "public_notifications_delete": 'expression `{query} == ""`',
    "public_notifications_test": 'expression `{query} == ""`',
    "public_notifications_unsubscribe": 'expression `{query} == ""`',
    "public_notifications_passkey_challenge": 'expression `{query} == ""`',
    "public_notifications_passkey_subscribe": 'expression `{query} == ""`',
    "public_notifications_passkey_unsubscribe": 'expression `{query} == ""`',
    "public_area_warnings": 'expression `{query} == ""`',
    "public_area_warnings_subscribe": 'expression `{query} == ""`',
    "public_area_warnings_unsubscribe": 'expression `{query} == ""`',
    "public_page_counts": 'expression `{query} == ""`',
    "public_readonly_calibration_certificate": 'expression `{query} == ""`',
    "public_readonly_calibration_at": 'expression `{query} == ""`',
    "public_readonly_station_ownership": 'expression `{query} == ""`',
    "public_readonly_wallet_info": 'expression `{query} == ""`',
    # mobile walletTransactions shape: limit then offset (edge admits 1..50; backend clamps 1..100), then
    # optional reward paging: creditLimit 1..100, then creditAfter = a 64-hex commit ID.
    "public_readonly_wallet_transactions": (
        "expression `{query}.matches('^limit=([1-9]|[1-4][0-9]|50)&offset=[0-9]{1,6}(&creditLimit=([1-9]|[1-9][0-9]|100))?(&creditAfter=[0-9a-f]{64})?$')`"
    ),
    "public_readonly_governance_proposals": (
        "expression `{query} == \"\" || {query}.matches('^limit=([1-9]|[1-9][0-9]|100)&offset=[0-9]{1,6}$')`"
    ),
    "public_readonly_governance_proposal": 'expression `{query} == ""`',
    "public_readonly_governance_advisory_proposals": (
        "expression `{query} == \"\" || {query}.matches('^limit=([1-9]|[1-9][0-9]|100)&offset=[0-9]{1,6}$')`"
    ),
    "public_readonly_governance_advisory_proposal": 'expression `{query} == ""`',
    "public_governance_advisory_actions": 'expression `{query} == ""`',
    "public_governance_advisory_nonce": 'expression `{query} == ""`',
    "public_governance_advisory_eligibility": "expression `{query}.matches('^address=0x[0-9a-f]{40}$')`",
    "public_readonly_governance_treasury": 'expression `{query} == ""`',
    "public_readonly_weather_current": 'expression `{query} == ""`',
    "public_readonly_weather_world": 'expression `{query} == ""`',
    # mobile weatherForecastHourlyQuery / weatherForecastDailyQuery, exactly.
    "public_readonly_weather_forecast": 'expression `{query} == "type=hourly&days=1" || {query} == "days=14"`',
}
# Ungated routes that are approved with no query string at all (owner ruling 2026-10-02, frontend#463).
QUERY_LOCK = {
    "station_mobile_status": 'expression `{query} == ""`',
    "station_mine": 'expression `{query} == ""`',
    "station_ownership_proof": 'expression `{query} == ""`',
    "station_owner_actions": 'expression `{query} == ""`',
    "station_mobile_challenge": 'expression `{query} == ""`',
    "station_mobile_register": 'expression `{query} == ""`',
    "oracle_submit_prepare": 'expression `{query} == ""`',
    "oracle_submit_data_multipart": 'expression `{query} == ""`',
    "oracle_submit_data": 'expression `{query} == ""`',
}
# The phone's file upload: the only matcher that pins a multipart Content-Type (last directive), and
# the only request the site-wide 2MB body cap exempts. The exemption must name exactly the same request.
MULTIPART_BODY = {"oracle_submit_data_multipart": "header Content-Type multipart/form-data*"}
SANE_LIMITS = [
    "@sane_limits_capped {",
    "not {",
    "method POST",
    "path /api/oracle/submit-data",
    'header Authorization "Bearer *"',
    "header Content-Type multipart/form-data*",
    "}",
    "}",
    "request_body @sane_limits_capped {",
    "max_size 2MB",
    "}",
]
# The two archive-answer matchers, as the loosening checks in the self-test edit them.
_ARCHIVE = (
    "\t\tpath_regexp ^/api/station-archive-consent/st_[0-9a-f]{12}$\n"
    "\t\tvars {env.ARCHIVE_CONSENT_PUBLIC} on\n\t\texpression `{query} == \"\"`\n"
)
ARCHIVE_GET = "\t\tmethod GET\n" + _ARCHIVE + '\t\theader Authorization "Bearer *"\n'
ARCHIVE_POST = "\t\tmethod POST\n" + _ARCHIVE + "\t\theader Content-Type application/json\n"
# Both edge overlays must pass the toggle with an `off` default; a missing
# line would also be off (unset), but a default of `on` would turn the reads
# on at the next recreate without anyone choosing to.
READONLY_COMPOSE_LINE = "PUBLIC_READONLY_API: ${PUBLIC_READONLY_API:-off}"


# infra#1051 — the non-canonical-path guard. Caddy matches a CLEANED path but
# reverse_proxy forwards the RAW URI and Express does not resolve dot segments,
# so without this guard `/api/node-control/x/../../weather/coverage-zones`
# matches an allowlisted read and lands in an unlisted backend router. It is
# pinned byte-exact AND positionally: it must be the first matcher/handler in
# (public_onboarding_api), ahead of every allowlisted route.
NONCANONICAL_MATCHER = (
    "vars_regexp {http.request.orig_uri} "
    r"`^(?:[^/]|[^?]*(?:#|/\.\.?(?:[/?]|$)|(?i:%(?:2e|2f|5c|25|00))|\\|//))`"
)
NONCANONICAL_HANDLER = ('respond "Bad request" 400',)

# Frontend CSP (infra#548; owner ruling 2026-09-27 for the Stage 1.5 map). The
# SPA's nginx sends it on the server block AND on the static-asset location
# (add_header does not inherit there), so there are exactly two lines, and they
# must be byte-identical and equal to this. The one third-party origin anywhere
# in it is the /map basemap tile host, in img-src only; https only, no wildcard.
FRONTEND_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; img-src 'self' data: blob: https://tile.openstreetmap.org; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
    "object-src 'none'"
)
FRONTEND_CSP_LINE = f'add_header Content-Security-Policy "{FRONTEND_CSP}" always;'


def block(source: str, marker: str) -> str:
    match = re.search(rf"(?m)^(?!\s*#)\s*{re.escape(marker)}\s*(?=\{{)", source)
    if match is None:
        raise AssertionError(f"missing block marker: {marker}")
    start = match.start()
    opening = source.find("{", start)
    if opening < 0:
        raise AssertionError(f"missing opening brace: {marker}")
    depth = 0
    for index in range(opening, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[opening + 1 : index]
    raise AssertionError(f"unterminated block: {marker}")


def directives(source: str) -> list[str]:
    return [line.strip() for line in source.splitlines() if line.strip() and not line.lstrip().startswith("#")]


# Backend reads that return provider keys to the collector. They are reached
# on the compose network only. No matcher in the public policy may admit them,
# with any method: not by name, not by a wildcard, not by a regular expression.
INTERNAL_ONLY_PATHS = (
    "/api/weather/stations/collector-roster",
    "/api/weather/stations/credentials",
)


def matchers_admitting(policy: str, path: str) -> list[str]:
    """Every `path` / `path_regexp` matcher line in `policy` that matches `path`.

    Only named matcher blocks (`@name { ... }`) are read: the terminal
    `handle /api/*` is the 404 and is checked separately. A pattern this cannot
    read counts as admitting, so an unreadable matcher fails the gate.
    """
    admitting = []
    for name, body in re.findall(r"(?ms)^\t@([a-z_]+)\s*\{\n(.*?)^\t\}", policy):
        for line in body.splitlines():
            parts = line.strip().split()
            if not parts or parts[0] not in ("path", "path_regexp"):
                continue
            if parts[0] == "path":
                for pattern in parts[1:]:
                    glob = "".join(".*" if ch == "*" else re.escape(ch) for ch in pattern)
                    if re.fullmatch(glob, path, re.IGNORECASE):
                        admitting.append(f"@{name}: {line.strip()}")
            else:
                try:
                    hit = re.search(parts[-1], path) is not None
                except re.error:
                    hit = True
                if hit:
                    admitting.append(f"@{name}: {line.strip()}")
    return admitting


def verify(root: Path = ROOT) -> None:
    caddy = (root / "testnet" / "edge" / "Caddyfile").read_text(encoding="utf-8")
    funnel = (root / "testnet" / "edge" / "Caddyfile.funnel").read_text(encoding="utf-8")
    snippets = (root / "testnet" / "edge" / "public_onboarding.caddy").read_text(encoding="utf-8")
    ledger = (root / "testnet" / "edge" / "route-ledger.yml").read_text(encoding="utf-8")
    nginx = (root / "testnet" / "nginx-frontend.conf").read_text(encoding="utf-8")
    edge_compose = (root / "testnet" / "docker-compose.edge.yml").read_text(encoding="utf-8")
    funnel_compose = (root / "testnet" / "docker-compose.funnel-edge.yml").read_text(encoding="utf-8")
    policy = block(snippets, "(public_onboarding_api)")

    names = set(re.findall(r"(?m)^\s+@([a-z_]+)\s*\{", policy))
    if names != set(EXPECTED) | {"noncanonical_uri"}:
        raise AssertionError(f"public matcher set drifted: {sorted(names)}")

    # infra#1051: non-canonical raw paths are refused before any route matches.
    if directives(block(policy, "@noncanonical_uri")) != [NONCANONICAL_MATCHER]:
        raise AssertionError("@noncanonical_uri is not the exact approved raw-path guard")
    if directives(block(policy, "handle @noncanonical_uri")) != list(NONCANONICAL_HANDLER):
        raise AssertionError("@noncanonical_uri must terminate with a 400")
    policy_lines = directives(policy)
    if policy_lines[:1] != ["@noncanonical_uri {"] or policy_lines[2:4] != ["}", "handle @noncanonical_uri {"]:
        raise AssertionError("@noncanonical_uri guard must be the FIRST matcher and handler in the allowlist")
    for name, expected in EXPECTED.items():
        approved = [f"method {expected[0]}", expected[1]] + (
            [READONLY_GATE, READONLY_QUERY_LOCK[name]] if name in GATED else []
        ) + (list(OWN_GATE[name]) if name in OWN_GATE else []) + ([QUERY_LOCK[name]] if name in QUERY_LOCK else []) + ([BEARER_LOCK[name]] if name in BEARER_LOCK else [])
        if name in JSON_BODY:
            approved += ['header Content-Type application/json']
        if name == "public_page_counts":
            approved += ['header Content-Type text/plain*']
        if name in MULTIPART_BODY:
            approved += [MULTIPART_BODY[name]]
        if directives(block(policy, f"@{name}")) != approved:
            raise AssertionError(
                f"@{name} is not the exact approved method/path"
                + (" + PUBLIC_READONLY_API gate + query lock" if name in GATED else "")
            )
        if directives(block(policy, f"handle @{name}")) != list(expected[2]):
            raise AssertionError(f"@{name} has a handler other than its approved one")

    # First match wins among sibling handle blocks: the multipart upload must be routed (and capped at
    # 10MB) before the plain submit-data handler, or a multipart body would take the plain route.
    handle_order = re.findall(r"(?m)^\thandle @([a-z_]+) \{", policy)
    if handle_order.index("oracle_submit_data_multipart") > handle_order.index("oracle_submit_data"):
        raise AssertionError("@oracle_submit_data_multipart must be handled before @oracle_submit_data")

    # The site-wide body cap: 2MB for every request except exactly the authenticated multipart upload.
    if directives(block(snippets, "(sane_limits)")) != SANE_LIMITS:
        raise AssertionError("(sane_limits) is not the exact 2MB cap with the one multipart-upload exemption")

    for denied in ("handle /api/*", "handle /ws*"):
        if directives(block(policy, denied)) != ['respond "Not found" 404']:
            raise AssertionError(f"{denied} must terminate with 404")

    for internal in INTERNAL_ONLY_PATHS:
        admitting = matchers_admitting(policy, internal)
        if admitting:
            raise AssertionError(f"internal-only path {internal} is admitted at the public edge by {admitting[0]}")
    for edge_file, text in (("public_onboarding.caddy", snippets), ("Caddyfile", caddy), ("Caddyfile.funnel", funnel)):
        for word in ("collector-roster", "stations/credentials"):
            if any(word in line for line in text.splitlines() if not line.lstrip().startswith("#")):
                raise AssertionError(f"{edge_file} names the internal-only path {word}")

    for ledger_entry in (
        "transaction list/detail",
        "validator list",
        "blockchain stats",
        "GET /api/weather/stations stays OFF",
        "build stamp and capability inventory",
        "PUBLIC_READONLY_API",
        "station owner-action relay",
        "phone station registration and reading upload",
        "Bucket forecasts (epic 14, backend#133",
    ):
        if ledger_entry not in ledger:
            raise AssertionError(f"route ledger is missing: {ledger_entry}")

    for label, text in (("Caddyfile", caddy), ("Caddyfile.funnel", funnel), ("snippets", snippets)):
        if "explorer.{$WRFCOIN_PUBLIC_DOMAIN}" in text or "faucet.{$WRFCOIN_PUBLIC_DOMAIN}" in text:
            raise AssertionError(f"explorer or faucet service has a public host ({label})")
        if "reverse_proxy wrfcoin-testnet-explorer:8081" in text or "reverse_proxy wrfcoin-testnet-faucet:8080" in text:
            raise AssertionError(f"a non-frontend service is reachable at the edge ({label})")

    # Every backend proxy must sit inside the shared allowlist — the per-edge
    # files may only proxy the frontend fallback. The expected count is derived
    # from the approved handlers, not from len(EXPECTED): infra#886 added
    # join_artifacts, which serves files instead of proxying, so an entry count
    # would now overcount by one and this check would fail on a correct tree.
    approved_backend_routes = sum(1 for entry in EXPECTED.values() if tuple(entry[2][-1:]) == BACKEND)
    if snippets.count("reverse_proxy wrfcoin-testnet-backend:4001") != approved_backend_routes:
        raise AssertionError("unexpected generic backend proxy in the shared allowlist")
    for label, text in (("Caddyfile", caddy), ("Caddyfile.funnel", funnel)):
        if "reverse_proxy wrfcoin-testnet-backend:4001" in text:
            raise AssertionError(f"{label} proxies the backend outside the shared allowlist")

    # The boundary protects nothing unless every edge imports it.
    for label, text, hosts in (("Caddyfile", caddy, 2), ("Caddyfile.funnel", funnel, 1)):
        if not re.search(r"(?m)^\s*import public_onboarding\.caddy\s*$", text):
            raise AssertionError(f"{label} does not import the shared public_onboarding.caddy")
        if len(re.findall(r"(?m)^\s*import public_onboarding_api\s*$", text)) != hosts:
            raise AssertionError(f"allowlist must protect every public host in {label}")
        if len(re.findall(r"(?m)^\s*import public_onboarding_limits\s*$", text)) != hosts:
            raise AssertionError(f"rate limits must protect every public host in {label}")

    limits = block(snippets, "(public_onboarding_limits)")
    rate_limit = block(limits, "rate_limit")
    zone_names = set(re.findall(r"(?m)^\s*zone\s+([a-z_]+)\s*\{", rate_limit))
    # infra#886: join_snapshot arrived with the same snapshot-join change
    # (infra#843) that added the join_artifacts route and was likewise never
    # pinned. It is the LIMITER on that approved exposure — `path /join/*`,
    # key {client_ip}, 10 per minute — so recording it is recording a
    # protection, not widening one. Note this pin fixes only the zone NAME set;
    # zone bodies are unpinned, so a change to those events/window/key values
    # would not fail this gate.
    if zone_names != {"onboarding", "faucet_claim", "join_snapshot", "public_read", "station_owner_actions", "weather_noaa", "wallet_send", "wolfram_reading_check", "notify_write", "area_warnings_read", "page_counts", "wallet_protection_actions", "forecast_write", "bond_admission", "node_address_write", "station_registrar_write", "governance_advisory_write", "station_archive_consent"}:
        raise AssertionError(f"rate-limit zone set drifted: {sorted(zone_names)}")
    expected_zones = {
        "wallet_send": ["match {", "method POST", "path /api/wallet/send", "}", "key {client_ip}", "events 5", "window 1m"],
        # Account-protection actions (frontend#55): owner-signed writes, same 5/min per IP as wallet_send.
        "wallet_protection_actions": [
            "match {", "method POST", "path /api/wallet/security-key/actions /api/wallet/send-allowlist/actions /api/wallet/tagged-key/upgrade", "}",
            "key {client_ip}", "events 5", "window 1m",
        ],
        "onboarding": [
            "match {",
            "path /api/auth/* /api/onboarding/* /api/weather/stations*",
            "}",
            "key {client_ip}",
            "events 30",
            "window 1m",
        ],
        "faucet_claim": [
            "match {",
            "path /api/onboarding/faucet/claim /api/faucet/bond-grant",
            "}",
            "key {client_ip}",
            "events 5",
            "window 1m",
        ],
        "public_read": [
            "match {",
            "path /api/faucet/bond-grants /api/blockchain/* /api/weather/coverage-zones /api/build /api/capabilities /api/stations/* /api/weather/leaderboard /api/earnings/leaderboard /api/operators/c_*/profile /api/wallet/* /api/governance/* /api/public/balance/* /api/public/station-history/* /api/forecasters /api/forecasters/c_* /api/explorer/summary /api/proofs/* /api/network/nodes /api/competitions /api/competitions/* /api/notifications/config /api/calibration-certificates/station/* /api/forecast-verification/* /api/challenges /api/challenges/* /api/duels /api/duels/* /api/forecasts/* /api/bucket-forecasts/* /api/bond-admission/recent /api/claim-mailbox/claims/* /api/public/network-status /api/public/supply/total /api/public/supply/circulating /api/public/supply/max /api/station-registrar/requests/*",
            "}",
            "key {client_ip}",
            "events 30",
            "window 1m",
        ],
        # S2b: the NOAA-fanout weather reads, tight and separate from public_read.
        "weather_noaa": [
            "match {",
            "path /api/weather/current/* /api/weather/forecast/* /api/weather/world/*",
            "}",
            "key {client_ip}",
            "events 10",
            "window 1m",
        ],
        # backend#389: payout-notification writes, 10/min per client; plus the passkey-wallet routes.
        "notify_write": [
            "match {",
            "path /api/notifications/subscriptions /api/notifications/subscriptions/* /api/notifications/unsubscribe /api/notifications/passkey/* /api/area-warnings/subscriptions /api/area-warnings/unsubscribe",
            "}",
            "key {client_ip}",
            "events 10",
            "window 1m",
        ],
        # Official warnings for a forecast look-up: its own budget, never notify_write's.
        # Private page counts: one small write per page opened, its own budget.
        "page_counts": [
            "match {",
            "path /api/page-counts",
            "}",
            "key {client_ip}",
            "events 20",
            "window 1m",
        ],
        "area_warnings_read": [
            "match {",
            "method GET",
            "path /api/area-warnings/*",
            "}",
            "key {client_ip}",
            "events 10",
            "window 1m",
        ],
        # Owner ruling 2026-11-01: the Wolfram reading check's own tight per-IP zone.
        "wolfram_reading_check": [
            "match {",
            "method POST",
            "path /api/integrations/wolfram/reading-check",
            "}",
            "key {client_ip}",
            "events 6",
            "window 1m",
        ],
        # Epic 6: bond admission writes (each may cost the service a P2P dial and two CLI runs).
        "bond_admission": [
            "match {",
            "method POST",
            "path /api/bond-admission",
            "}",
            "key {client_ip}",
            "events 3",
            "window 1m",
        ],
        # Epic 6 option B: node address record writes (each may cost the mailbox one node read).
        "node_address_write": [
            "match {",
            "method POST",
            "path /api/node-addresses",
            "}",
            "key {client_ip}",
            "events 4",
            "window 1m",
        ],
        # core4 station_registrar_key: phone station registration requests (each costs a CLI check).
        "station_registrar_write": [
            "match {",
            "method POST",
            "path /api/station-registrar/requests",
            "}",
            "key {client_ip}",
            "events 3",
            "window 1m",
        ],
        # backend#58: website forecast writes (each may relay to the node under the site's one credential).
        "forecast_write": [
            "match {",
            "method POST",
            "path /api/forecasts/draft /api/forecasts/submit",
            "}",
            "key {client_ip}",
            "events 10",
            "window 1m",
        ],
        # Owner decision 2026-11-09: website advisory propose/vote relay writes.
        "governance_advisory_write": [
            "match {",
            "method POST",
            "path /api/governance/advisory/actions",
            "}",
            "key {client_ip}",
            "events 5",
            "window 1m",
        ],
        # Station owners' archive answers, GET and POST together.
        "station_archive_consent": [
            "match {",
            "path /api/station-archive-consent/*",
            "}",
            "key {client_ip}",
            "events 10",
            "window 1m",
        ],
        # infra#1095: the owner-action relay's own tight per-IP zone.
        "station_owner_actions": [
            "match {",
            "method POST",
            "path_regexp ^/api/stations/st_[0-9a-f]{12}/owner-actions$",
            "}",
            "key {client_ip}",
            "events 10",
            "window 10m",
        ],
    }
    for zone, expected in expected_zones.items():
        if directives(block(rate_limit, f"zone {zone}")) != expected:
            raise AssertionError(f"rate-limit zone {zone} is not exact")

    # Funnel edge posture: loopback-only host bind, funnel-origin CORS, and
    # both Caddy files actually mounted (an unmounted import fails at boot).
    if not re.search(r'"127\.0\.0\.1:8444:8444"', funnel_compose):
        raise AssertionError("funnel-edge must bind 127.0.0.1 only")
    if "CORS_ORIGIN: ${WRFCOIN_FUNNEL_ORIGIN:" not in funnel_compose:
        raise AssertionError("funnel edge must set the exact funnel-origin backend CORS origin")
    for compose_label, compose_text, config in (
        ("docker-compose.edge.yml", edge_compose, "Caddyfile"),
        ("docker-compose.funnel-edge.yml", funnel_compose, "Caddyfile.funnel"),
    ):
        if f"./edge/{config}:/etc/caddy/Caddyfile:ro" not in compose_text:
            raise AssertionError(f"{compose_label} does not mount {config}")
        if "./edge/public_onboarding.caddy:/etc/caddy/public_onboarding.caddy:ro" not in compose_text:
            raise AssertionError(f"{compose_label} does not mount the shared allowlist file")
        # infra#983: the Stage 1.5 toggle ships OFF on both edges.
        toggles = [line.strip() for line in compose_text.splitlines() if "PUBLIC_READONLY_API" in line and not line.lstrip().startswith("#")]
        if toggles != [READONLY_COMPOSE_LINE]:
            raise AssertionError(f"{compose_label} must pass exactly `{READONLY_COMPOSE_LINE}` (default OFF), got {toggles}")
        # Own-switch routes ship OFF: the funnel edge passes exactly the default-off line; the direct edge
        # may pass nothing or that same line.
        for var, line in OWN_GATE_COMPOSE_LINES.items():
            own = [x.strip() for x in compose_text.splitlines() if var in x and not x.lstrip().startswith("#")]
            allowed = ([[line]] if config == "Caddyfile.funnel" else [[], [line]])
            if own not in allowed:
                raise AssertionError(f"{compose_label} must pass exactly `{line}` (default OFF), got {own}")

    csp_lines = [line.strip() for line in nginx.splitlines()
                 if "Content-Security-Policy" in line and not line.lstrip().startswith("#")]
    if csp_lines != [FRONTEND_CSP_LINE, FRONTEND_CSP_LINE]:
        raise AssertionError(
            "frontend CSP drifted: need exactly 2 byte-identical add_header lines equal to the approved policy "
            f"(img-src adds only https://tile.openstreetmap.org); got {len(csp_lines)} line(s)"
        )

    if "location /api/" not in nginx or "location /ws" not in nginx:
        raise AssertionError("frontend proxy topology changed; re-audit edge denials")
    if "CORS_ORIGIN: https://${WRFCOIN_PUBLIC_DOMAIN:" not in edge_compose:
        raise AssertionError("public edge must set an exact non-localhost backend CORS origin")

    print(
        "PASS public exposure boundary: exact API allowlist shared by both edges, "
        "denied backend bypasses, no public faucet/explorer, rate limits, and "
        "funnel edge pinned to loopback with both configs mounted"
    )


def self_test() -> None:
    """RED controls: verify() must reject each boundary-weakening mutation."""

    # The internal-only check on its own, so it is not proven only by the other pins: each of these
    # matchers would hand the collector's roster (provider keys) to the public, and each must be seen.
    def policy_with(matcher: str) -> str:
        return "(public_onboarding_api) {\n\t@evil {\n\t\tmethod GET\n\t\t" + matcher + "\n\t}\n}"

    for matcher in (
        "path /api/weather/stations/collector-roster",
        "path /api/weather/stations/*",
        "path /api/build /api/weather/*",
        "path /API/Weather/Stations/Collector-Roster",
        "path_regexp ^/api/weather/stations/[a-z-]+$",
        "path_regexp roster ^/api/weather/stations/[A-Za-z0-9_-]{1,64}$",
        "path_regexp ^/api/weather/stations/(?P<bad",
    ):
        if not matchers_admitting(policy_with(matcher), INTERNAL_ONLY_PATHS[0]):
            raise AssertionError(f"internal-only check missed: {matcher}")
    for matcher in (
        "path /api/weather/stations",
        "path_regexp ^/api/weather/stations/[A-Za-z0-9_-]{1,64}/reward-progress$",
        "path_regexp ^/api/weather/stations/[A-Za-z0-9_-]{1,64}/ownership-proof$",
    ):
        for internal in INTERNAL_ONLY_PATHS:
            if matchers_admitting(policy_with(matcher), internal):
                raise AssertionError(f"internal-only check wrongly flagged: {matcher}")

    def build_tree(mutate: str | None = None, apply=None) -> Path:
        tree = Path(tempfile.mkdtemp(prefix="boundary-selftest-"))
        for rel in RELATIVE_FILES:
            src = ROOT / rel
            dst = tree / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)
        if mutate is not None:
            target = tree / mutate
            target.write_text(apply(target.read_text(encoding="utf-8")), encoding="utf-8")
        return tree

    mutations = {
        "bond grant method widened": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("method POST\n\t\tpath /api/faucet/bond-grant", "method GET POST\n\t\tpath /api/faucet/bond-grant")),
        "bond audit path widened": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("path /api/faucet/bond-grants\n", "path /api/faucet/bond-grants*\n")),
        "bond grant dropped from limiter": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("path /api/onboarding/faucet/claim /api/faucet/bond-grant", "path /api/onboarding/faucet/claim")),
        "bond audit dropped from limiter": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("path /api/faucet/bond-grants /api/blockchain/*", "path /api/blockchain/*")),
        "S9 submit method widened": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("method POST\n\t\tpath /api/wallet/send", "method GET\n\t\tpath /api/wallet/send")),
        "S9 submit Bearer removed": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace('header Authorization "Bearer *"\n\t\theader Content-Type application/json', 'header Content-Type application/json')),
        "S9 submit query lock removed": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace('expression `{query} == ""`\n\t\theader Authorization "Bearer *"\n\t\theader Content-Type application/json', 'header Authorization "Bearer *"\n\t\theader Content-Type application/json')),
        "S9 submit body cap widened": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("handle @public_wallet_send {\n\t\trequest_body {\n\t\t\tmax_size 32768", "handle @public_wallet_send {\n\t\trequest_body {\n\t\t\tmax_size 2MB")),
        "S9 submit content type removed": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("\t\theader Content-Type application/json\n", "")),
        "S9 submit gate removed": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("path /api/wallet/send\n\t\tvars {env.PUBLIC_READONLY_API} on", "path /api/wallet/send")),
        "S9 nonce path widened": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("^/api/wallet/0x[0-9a-f]{40}/nonce$", "^/api/wallet/.*/nonce$")),
        "S9 submit rate loosened": ("testnet/edge/public_onboarding.caddy", lambda s: s.replace("zone wallet_send {", "zone wallet_send_removed {")),
        "widened API route (new matcher outside the approved set)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "(public_onboarding_api) {",
                "(public_onboarding_api) {\n\t@evil {\n\t\tmethod GET\n\t\tpath /api/*\n\t}\n\thandle @evil {\n\t\treverse_proxy wrfcoin-testnet-backend:4001\n\t}",
            ),
        ),
        "terminal /api/* 404 removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('\thandle /api/* {\n\t\trespond "Not found" 404\n\t}\n', ""),
        ),
        "new public read widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@chain_transactions {\n\t\tmethod GET",
                "@chain_transactions {\n\t\tmethod GET POST",
            ),
        ),
        "build read widened to a prefix (path /api/build*)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\tpath /api/build\n", "\t\tpath /api/build*\n"),
        ),
        "capabilities read widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_capabilities {\n\t\tmethod GET",
                "@public_capabilities {\n\t\tmethod GET POST",
            ),
        ),
        "build/capabilities dropped from the public-read rate limit": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" /api/build /api/capabilities ", " "),
        ),
        "backend#1456 leaderboard dropped from the public-read limiter": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" /api/weather/leaderboard ", " "),
        ),
        "public-read ledger row deleted": (
            "testnet/edge/route-ledger.yml",
            lambda s: s.replace("transaction list/detail", "transaction routes"),
        ),
        "funnel edge drops the shared import (raw-frontend shape)": (
            "testnet/edge/Caddyfile.funnel",
            lambda s: s.replace("import public_onboarding.caddy", "")
            .replace("import public_onboarding_api", "")
            .replace("import public_onboarding_limits", ""),
        ),
        "rate-limit key widened back to remote_host": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("{client_ip}", "{remote_host}"),
        ),
        "infra#1051 dot-segment guard removed (pre-fix shape)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: re.sub(
                r"\t@noncanonical_uri \{.*?\n\t\}\n\thandle @noncanonical_uri \{.*?\n\t\}\n",
                "",
                s,
                count=1,
                flags=re.S,
            ),
        ),
        "infra#1051 guard stops rejecting double-encoding (%25 dropped)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("2e|2f|5c|25|00", "2e|2f|5c|00"),
        ),
        "infra#1051 guard stops scanning at a literal # (9084b02 shape)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("[^?]*(?:#|/\\.\\.?(?:[/?]|$)", "[^?#]*(?:/\\.\\.?(?:[/?#]|$)"),
        ),
        "infra#1051 guard no longer rejects a literal #": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("[^?]*(?:#|/", "[^?]*(?:/"),
        ),
        "infra#1051 guard made case-sensitive": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("(?i:%(?:2e", "(?:%(?:2e"),
        ),
        "infra#1051 guard downgraded to a pass-through handler": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('respond "Bad request" 400', "reverse_proxy wrfcoin-testnet-frontend:5000"),
        ),
        "infra#1051 guard moved after the allowlist": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: (lambda m: s.replace(m, "").replace(
                "\thandle /api/* {", m + "\thandle /api/* {"
            ))(re.search(r"\t@noncanonical_uri \{.*?\n\t\}\n\thandle @noncanonical_uri \{.*?\n\t\}\n", s, re.S).group(0)),
        ),
        "infra#983 station-detail gate removed (reads admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "(observations|quality|submissions)$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "(observations|quality|submissions)$\n",
            ),
        ),
        "infra#983 station-list gate loosened to accept `true`": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/weather/stations\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "path /api/weather/stations\n\t\tvars {env.PUBLIC_READONLY_API} on true\n",
            ),
        ),
        "infra#983 station-detail regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("(observations|quality|submissions)$", "(observations|quality|submissions)"),
        ),
        "infra#983 station-detail regex widened to /earnings": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("(observations|quality|submissions)$", "(observations|quality|submissions|earnings)$"),
        ),
        "backend#1232 earnings gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "earnings$\n",
            ),
        ),
        "backend#1232 earnings query lock widened to admit limit=1": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/stations/[A-Za-z0-9_-]{1,64}/earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`",
                "path_regexp ^/api/stations/[A-Za-z0-9_-]{1,64}/earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\" || {query} == \"limit=1\"`",
            ),
        ),
        "backend#1232 earnings query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "earnings$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "backend#1232 earnings regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/earnings$\n", "/earnings\n"),
        ),
        "backend#1232 earnings widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_readonly_station_earnings {\n\t\tmethod GET",
                "@public_readonly_station_earnings {\n\t\tmethod GET POST",
            ),
        ),
        "backend#1232 earnings station-id length widened to 65+": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("{1,64}/earnings$", "{1,65}/earnings$"),
        ),
        "block detail query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "blocks/[0-9]{1,10}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "blocks/[0-9]{1,10}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "block detail gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "blocks/[0-9]{1,10}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "blocks/[0-9]{1,10}$\n",
            ),
        ),
        "block detail widened to any segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("blocks/[0-9]{1,10}$", "blocks/[^/]+$"),
        ),
        "block detail regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("blocks/[0-9]{1,10}$\n", "blocks/[0-9]{1,10}\n"),
        ),
        "block detail widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_block_detail {\n\t\tmethod GET", "@public_readonly_block_detail {\n\t\tmethod GET POST"),
        ),
        "epic8 compare query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "compare$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "compare$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "epic8 compare gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "compare$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "compare$\n",
            ),
        ),
        "epic8 compare widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("st_[0-9a-f]{12}/compare$", "[A-Za-z0-9_-]{1,64}/compare$"),
        ),
        "epic8 compare regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/compare$\n", "/compare\n"),
        ),
        "reward trail query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "reward-trail$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "reward-trail$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "reward trail gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "reward-trail$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "reward-trail$\n",
            ),
        ),
        "reward trail widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("st_[0-9a-f]{12}/reward-trail$", "[A-Za-z0-9_-]{1,64}/reward-trail$"),
        ),
        "reward trail regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/reward-trail$\n", "/reward-trail\n"),
        ),
        "station uptime query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "uptime$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "uptime$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "station uptime gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "uptime$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "uptime$\n",
            ),
        ),
        "station uptime widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("st_[0-9a-f]{12}/uptime$", "[A-Za-z0-9_-]{1,64}/uptime$"),
        ),
        "station uptime regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/uptime$\n", "/uptime\n"),
        ),
        "epic8 owner compare history bearer requirement removed (visitor requests proxied)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "compare/history$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "compare/history$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "epic8 owner compare history query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "compare/history$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "compare/history$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "epic8 owner compare history gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "compare/history$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "compare/history$\n",
            ),
        ),
        "epic8 owner compare history widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("st_[0-9a-f]{12}/compare/history$", "[A-Za-z0-9_-]{1,64}/compare/history$"),
        ),
        "epic8 owner compare history regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/compare/history$\n", "/compare/history\n"),
        ),
        "epic8 owner compare history admits POST": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "method GET\n\t\tpath_regexp ^/api/stations/st_[0-9a-f]{12}/compare/history$",
                "method GET POST\n\t\tpath_regexp ^/api/stations/st_[0-9a-f]{12}/compare/history$",
            ),
        ),
        "epic8 owner site check bearer requirement removed (visitor requests proxied)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "site-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "site-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "epic8 owner site check query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "site-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "site-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "epic8 owner site check gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "site-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "site-check$\n",
            ),
        ),
        "epic8 owner site check widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("st_[0-9a-f]{12}/site-check$", "[A-Za-z0-9_-]{1,64}/site-check$"),
        ),
        "epic8 owner site check regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/site-check$\n", "/site-check\n"),
        ),
        "epic8 owner site check admits POST": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "method GET\n\t\tpath_regexp ^/api/stations/st_[0-9a-f]{12}/site-check$",
                "method GET POST\n\t\tpath_regexp ^/api/stations/st_[0-9a-f]{12}/site-check$",
            ),
        ),
        "epic8 owner reading check bearer requirement removed (visitor requests proxied)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "reading-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "reading-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "epic8 owner reading check query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "reading-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "reading-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "epic8 owner reading check gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "reading-check$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "reading-check$\n",
            ),
        ),
        "epic8 owner reading check widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("st_[0-9a-f]{12}/reading-check$", "[A-Za-z0-9_-]{1,64}/reading-check$"),
        ),
        "epic8 owner reading check regex unanchored (prefix admit)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/reading-check$\n", "/reading-check\n"),
        ),
        "epic8 owner reading check admits POST": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "method GET\n\t\tpath_regexp ^/api/stations/st_[0-9a-f]{12}/reading-check$",
                "method GET POST\n\t\tpath_regexp ^/api/stations/st_[0-9a-f]{12}/reading-check$",
            ),
        ),
        "backend#1456 leaderboard gate removed (read admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/weather/leaderboard$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "path_regexp ^/api/weather/leaderboard$\n",
            ),
        ),
        "backend#1456 leaderboard query lock removed (any query admitted)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: re.sub(
                r"(path_regexp \^/api/weather/leaderboard\$\n\t\tvars \{env.PUBLIC_READONLY_API\} on\n)\t\texpression `[^\n]*`\n", r"\1", s
            ),
        ),
        "backend#1456 leaderboard limit widened past 30": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("[12][0-9]|30)$", "[12][0-9]|30|100)$"),
        ),
        "backend#1456 leaderboard geo param admitted": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("limit=([1-9]|[12][0-9]|30)$", "limit=([1-9]|[12][0-9]|30)(&country=[A-Z]{2})?$"),
        ),
        "backend#1456 leaderboard query regex unanchored": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("'^metric=", "'metric="),
        ),
        "backend#1456 leaderboard widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_readonly_weather_leaderboard {\n\t\tmethod GET",
                "@public_readonly_weather_leaderboard {\n\t\tmethod GET POST",
            ),
        ),
        "S1 wallet info Bearer requirement removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n\t}\n\thandle @public_readonly_wallet_info",
                "\t\texpression `{query} == \"\"`\n\t}\n\thandle @public_readonly_wallet_info",
            ),
        ),
        "S1 wallet transactions Bearer requirement removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\theader Authorization \"Bearer *\"\n\t}\n\thandle @public_readonly_wallet_transactions", "\t}\n\thandle @public_readonly_wallet_transactions"),
        ),
        "S1 wallet address regex widened to any path segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/wallet/0x[0-9A-Fa-f]{40}$", "^/api/wallet/[^/]+$"),
        ),
        "wallet transactions credit cursor widened to any character": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("(&creditAfter=[0-9a-f]{64})?", "(&creditAfter=.*)?"),
        ),
        "wallet transactions creditLimit widened to any number": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("(&creditLimit=([1-9]|[1-9][0-9]|100))?", "(&creditLimit=[0-9]+)?"),
        ),
        "S1 wallet transactions limit widened to 100": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("limit=([1-9]|[1-4][0-9]|50)&offset", "limit=([1-9]|[1-9][0-9]|100)&offset"),
        ),
        "S1 wallet gate removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/wallet/0x[0-9A-Fa-f]{40}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "path_regexp ^/api/wallet/0x[0-9A-Fa-f]{40}$\n",
            ),
        ),
        "S2a governance proposal id charset widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("proposals/[A-Za-z0-9_-]{1,128}$", "proposals/[^/]+$"),
        ),
        "S2a governance proposals widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/governance/proposals\n", "path /api/governance/proposals*\n"),
        ),
        "S2a governance treasury widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/governance/treasury\n", "path /api/governance/treasury*\n"),
        ),
        "S2b weather coordinates widened to two decimals": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("forecast/-?[0-9]{1,2}\\.[0-9],", "forecast/-?[0-9]{1,2}\\.[0-9]+,"),
        ),
        "S2b weather forecast query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" || {query} == \"days=14\"`", " || {query} == \"days=14\" || {query} != \"\"`"),
        ),
        "S2b weather dropped from its tight NOAA rate zone": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/weather/current/* /api/weather/forecast/*", "path /api/weather/current/*"),
        ),
        "world forecast coordinates widened to two decimals": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("world/-?[0-9]{1,2}\\.[0-9],", "world/-?[0-9]{1,2}\\.[0-9]+,"),
        ),
        "world forecast widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/weather/world/-?[0-9]{1,2}\\.[0-9],-?[0-9]{1,3}\\.[0-9]$", "^/api/weather/world/"),
        ),
        "world forecast dropped from the weather rate zone": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" /api/weather/world/*", ""),
        ),
        "S2b weather data/historical admitted": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/weather/current/-?", "^/api/weather/(current|data)/-?"),
        ),
        "backend#21 passkey send widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path_regexp ^/api/wallet/send-passkey$", "path_regexp ^/api/wallet/send-passkey"),
        ),
        "backend#21 passkey send body cap removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\t\tmax_size 32768\n", "\t\t\tmax_size 4GiB\n"),
        ),
        "backend#21 passkey send acquires a bearer requirement": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/wallet/send-passkey$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "path_regexp ^/api/wallet/send-passkey$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
            ),
        ),
        "backend#21 passkey nonce accepts uppercase or any-length address": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("send-passkey/nonce/0x[0-9a-f]{40}$", "send-passkey/nonce/0x[0-9a-fA-F]+$"),
        ),
        "backend#21 passkey nonce widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_wallet_send_passkey_nonce {\n\t\tmethod GET",
                "@public_wallet_send_passkey_nonce {\n\t\tmethod GET POST",
            ),
        ),
        "backend#30 public balance widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path_regexp ^/api/public/balance/0x[0-9a-fA-F]{40}$", "path_regexp ^/api/public/balance/"),
        ),
        "backend#30 public balance widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_balance_read {\n\t\tmethod GET", "@public_balance_read {\n\t\tmethod GET POST"),
        ),
        "backend#30 public balance ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/public/balance/0x[0-9a-fA-F]{40}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "path_regexp ^/api/public/balance/0x[0-9a-fA-F]{40}$\n",
            ),
        ),
        "wolfram reading check widened to the integrations prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/integrations/wolfram/reading-check\n\t\tvars", "path /api/integrations/*\n\t\tvars"
            ),
        ),
        "wolfram reading check widened beyond POST": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@wolfram_reading_check {\n\t\tmethod POST", "@wolfram_reading_check {\n\t\tmethod POST GET"),
        ),
        "wolfram reading check ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/integrations/wolfram/reading-check\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "path /api/integrations/wolfram/reading-check\n",
            ),
        ),
        "wolfram reading check admits a query (the AppID would reach access logs)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/integrations/wolfram/reading-check\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`",
                "path /api/integrations/wolfram/reading-check\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `true`",
            ),
        ),
        "wolfram reading check body cap removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @wolfram_reading_check {\n\t\trequest_body {\n\t\t\tmax_size 2KiB\n\t\t}\n",
                "handle @wolfram_reading_check {\n",
            ),
        ),
        "wolfram reading check rate zone loosened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/integrations/wolfram/reading-check\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 6",
                "path /api/integrations/wolfram/reading-check\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 600",
            ),
        ),
        "forecasters list widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path_regexp ^/api/forecasters$", "path_regexp ^/api/forecasters"),
        ),
        "forecaster profile admits a raw address": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/forecasters/c_[0-9a-f]{24}$", "path_regexp ^/api/forecasters/(c_[0-9a-f]{24}|0x[0-9a-fA-F]{40})$"
            ),
        ),
        "forecasters list query unlocked": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "expression `{query}.matches('^period=(7d|30d|all)&limit=([1-9]|[1-9][0-9]|100)$')`",
                "expression `{query}.matches('^period=')`",
            ),
        ),
        "forecasters list widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_forecasters {\n\t\tmethod GET", "@public_readonly_forecasters {\n\t\tmethod GET POST"),
        ),
        "explorer summary widened to the explorer prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/explorer/summary\n\t\tvars", "path /api/explorer/*\n\t\tvars"),
        ),
        "network nodes widened to the network prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/network/nodes\n\t\tvars", "path /api/network/*\n\t\tvars"),
        ),
        "network nodes ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/network/nodes\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/network/nodes\n"),
        ),
        "network nodes widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_network_nodes {\n\t\tmethod GET", "@public_readonly_network_nodes {\n\t\tmethod GET POST"),
        ),
        "network status ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/public/network-status\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/public/network-status\n"),
        ),
        "network status widened to the public prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/public/network-status\n\t\tvars", "path /api/public/*\n\t\tvars"),
        ),
        "network status takes a query": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_network_status {\n\t\tmethod GET\n\t\tpath /api/public/network-status\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`", "@public_readonly_network_status {\n\t\tmethod GET\n\t\tpath /api/public/network-status\n\t\tvars {env.PUBLIC_READONLY_API} on"),
        ),
        "public supply ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path_regexp ^/api/public/supply/(total|circulating|max)$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path_regexp ^/api/public/supply/(total|circulating|max)$\n"),
        ),
        "public supply widened to any leaf": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/public/supply/(total|circulating|max)$", "^/api/public/supply/[a-z]+$"),
        ),
        "public supply regex unanchored": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/public/supply/(total|circulating|max)$\n", "^/api/public/supply/(total|circulating|max)\n"),
        ),
        "public supply takes a query": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/public/supply/(total|circulating|max)$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "path_regexp ^/api/public/supply/(total|circulating|max)$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "public supply widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_supply {\n\t\tmethod GET", "@public_readonly_supply {\n\t\tmethod GET POST"),
        ),
        "public supply dropped from public_read limiter": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" /api/public/supply/total /api/public/supply/circulating /api/public/supply/max", ""),
        ),
        "competitions widened to any week segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("(current|[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3]))", "[^/]+"),
        ),
        "competitions ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("5[0-3])))?$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "5[0-3])))?$\n"),
        ),
        "notification subscribe Bearer removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/notifications/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "path /api/notifications/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "notification subscribe body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("handle @public_notifications_subscribe {\n\t\trequest_body {\n\t\t\tmax_size 4096", "handle @public_notifications_subscribe {\n\t\trequest_body {\n\t\t\tmax_size 1MB"),
        ),
        "notification list widened to any segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/notifications/subscriptions/0x[0-9a-fA-F]{40}$", "^/api/notifications/subscriptions/.+$"),
        ),
        "notification delete widened to GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_notifications_delete {\n\t\tmethod DELETE", "@public_notifications_delete {\n\t\tmethod DELETE GET"),
        ),
        "notify_write zone removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: re.sub(r"\t\tzone notify_write \{.*?\n\t\t\}\n", "", s, count=1, flags=re.S),
        ),
        "passkey notification challenge body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("handle @public_notifications_passkey_challenge {\n\t\trequest_body {\n\t\t\tmax_size 1024", "handle @public_notifications_passkey_challenge {\n\t\trequest_body {\n\t\t\tmax_size 4096"),
        ),
        "passkey notification subscribe content type removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/notifications/passkey/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Content-Type application/json\n",
                "path /api/notifications/passkey/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "passkey notification unsubscribe query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/notifications/passkey/unsubscribe\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "path /api/notifications/passkey/unsubscribe\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "passkey notification routes widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/notifications/passkey/challenge\n", "path /api/notifications/passkey/*\n"),
        ),
        "passkey notification subscribe ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/notifications/passkey/subscriptions\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/notifications/passkey/subscriptions\n"),
        ),
        "wallet security-key read path widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/wallet/0x[0-9a-f]{40}/security-key$", "^/api/wallet/[^/]+/security-key$"),
        ),
        "wallet send-allowlist read Bearer removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                'path_regexp ^/api/wallet/0x[0-9a-f]{40}/send-allowlist$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Authorization "Bearer *"\n',
                'path_regexp ^/api/wallet/0x[0-9a-f]{40}/send-allowlist$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n',
            ),
        ),
        "wallet security-key actions body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("handle @public_wallet_security_key_actions {\n\t\trequest_body {\n\t\t\tmax_size 32768", "handle @public_wallet_security_key_actions {\n\t\trequest_body {\n\t\t\tmax_size 1MB"),
        ),
        "wallet send-allowlist actions widened to a prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/wallet/send-allowlist/actions\n\t\tvars", "path /api/wallet/send-allowlist/*\n\t\tvars"),
        ),
        "wallet send-allowlist actions ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/wallet/send-allowlist/actions\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/wallet/send-allowlist/actions\n"),
        ),
        "wallet protection actions zone removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("zone wallet_protection_actions {", "zone wallet_protection_actions_removed {"),
        ),
        "wallet security-key actions dropped from their zone": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/wallet/security-key/actions /api/wallet/send-allowlist/actions /api/wallet/tagged-key/upgrade\n", "path /api/wallet/send-allowlist/actions /api/wallet/tagged-key/upgrade\n"),
        ),
        "wallet tagged-key read path widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/wallet/0x[0-9a-f]{40}/tagged-key$", "^/api/wallet/[^/]+/tagged-key$"),
        ),
        "wallet tagged-key upgrade body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("handle @public_wallet_tagged_key_upgrade {\n\t\trequest_body {\n\t\t\tmax_size 32768", "handle @public_wallet_tagged_key_upgrade {\n\t\trequest_body {\n\t\t\tmax_size 1MB"),
        ),
        "passkey notification routes dropped from notify_write": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" /api/notifications/unsubscribe /api/notifications/passkey/* /api/area-warnings/subscriptions /api/area-warnings/unsubscribe\n", " /api/notifications/unsubscribe /api/area-warnings/subscriptions /api/area-warnings/unsubscribe\n"),
        ),
        "page count body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("handle @public_page_counts {\n\t\trequest_body {\n\t\t\tmax_size 64", "handle @public_page_counts {\n\t\trequest_body {\n\t\t\tmax_size 4096"),
        ),
        "page count path widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/page-counts\n\t\tvars", "path /api/page-counts*\n\t\tvars"),
        ),
        "page count limit removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: re.sub(r"\t\tzone page_counts \{.*?\n\t\t\}\n", "", s, count=1, flags=re.S),
        ),
        "area warning reads counted with notification writes": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/api/area-warnings/subscriptions /api/area-warnings/unsubscribe\n", "/api/area-warnings/*\n"),
        ),
        "calibration certificate widened to any segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}$",
                "path_regexp ^/api/calibration-certificates/station/[^/]+$",
            ),
        ),
        "calibration certificate widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_readonly_calibration_certificate {\n\t\tmethod GET",
                "@public_readonly_calibration_certificate {\n\t\tmethod GET POST",
            ),
        ),
        "calibration certificate ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
                "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}$\n",
            ),
        ),
        "calibration certificate query unlocked": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`",
                "path_regexp ^/api/calibration-certificates/station/st_[0-9a-f]{12}$\n\t\tvars {env.PUBLIC_READONLY_API} on",
            ),
        ),
        "calibration at a moment widened to any segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/at/[0-9]{10}$", "/at/[^/]+$"),
        ),
        "calibration at a moment widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_calibration_at {\n\t\tmethod GET", "@public_readonly_calibration_at {\n\t\tmethod GET POST"),
        ),
        "calibration at a moment ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/at/[0-9]{10}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "/at/[0-9]{10}$\n"),
        ),
        "calibration at a moment query unlocked": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "/at/[0-9]{10}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`",
                "/at/[0-9]{10}$\n\t\tvars {env.PUBLIC_READONLY_API} on",
            ),
        ),
        "proof card widened to any segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path_regexp ^/api/proofs/[0-9a-f]{64}$", "path_regexp ^/api/proofs/[^/]+$"),
        ),
        "proof card query unlocked": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "expression `{query} == \"\" || {query}.matches('^h=[1-9][0-9]{0,11}$')`",
                "expression `{query}.matches('^h=')`",
            ),
        ),
        "proof card widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@public_readonly_proof_card {\n\t\tmethod GET", "@public_readonly_proof_card {\n\t\tmethod GET POST"),
        ),
        "proof card ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/proofs/[0-9a-f]{64}$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path_regexp ^/api/proofs/[0-9a-f]{64}$\n"
            ),
        ),
        "challenge writes without a wallet bearer": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/challenges(/join|/sync)?$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "path_regexp ^/api/challenges(/join|/sync)?$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "challenge board widened to any segment": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("^/api/challenges/code/[A-Z0-9]{4}-[A-Z0-9]{4}$", "^/api/challenges/code/[^/]+$"),
        ),
        "duel writes widened to any duel action": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/(accept|forecast))?$", "/[a-z]+)?$"),
        ),
        "forecast check hand-in body cap raised": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @public_forecast_check_submit {\n\t\trequest_body {\n\t\t\tmax_size 8192",
                "handle @public_forecast_check_submit {\n\t\trequest_body {\n\t\t\tmax_size 1048576",
            ),
        ),
        "attester settings ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/attester/settings\n\t\tvars {env.ATTESTER_SETTINGS_PUBLIC} on\n", "path /api/attester/settings\n"),
        ),
        "attester settings on the shared readonly gate": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("vars {env.ATTESTER_SETTINGS_PUBLIC} on", "vars {env.PUBLIC_READONLY_API} on"),
        ),
        "attester settings serves the whole directory": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\trewrite * /attester-888.conf\n", ""),
        ),
        "attester settings query unlocked": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/attester/settings\n\t\tvars {env.ATTESTER_SETTINGS_PUBLIC} on\n\t\texpression `{query} == \"\"`\n",
                                "path /api/attester/settings\n\t\tvars {env.ATTESTER_SETTINGS_PUBLIC} on\n"),
        ),
        "attester settings default on in the funnel compose": (
            "testnet/docker-compose.funnel-edge.yml",
            lambda s: s.replace("ATTESTER_SETTINGS_PUBLIC: ${ATTESTER_SETTINGS_PUBLIC:-off}", "ATTESTER_SETTINGS_PUBLIC: ${ATTESTER_SETTINGS_PUBLIC:-on}"),
        ),
        **{
            f"archive answers: {what}": ("testnet/edge/public_onboarding.caddy", lambda s, a=a, b=b: s.replace(a, b))
            for what, a, b in (
                ("read ungated", ARCHIVE_GET, ARCHIVE_GET.replace("\t\tvars {env.ARCHIVE_CONSENT_PUBLIC} on\n", "")),
                ("on the shared readonly gate", "vars {env.ARCHIVE_CONSENT_PUBLIC} on", "vars {env.PUBLIC_READONLY_API} on"),
                ("read without a wallet bearer", ARCHIVE_GET, ARCHIVE_GET.replace('\t\theader Authorization "Bearer *"\n', "")),
                ("read takes any query", ARCHIVE_GET, ARCHIVE_GET.replace('\t\texpression `{query} == ""`\n', "")),
                ("answer ungated", ARCHIVE_POST, ARCHIVE_POST.replace("\t\tvars {env.ARCHIVE_CONSENT_PUBLIC} on\n", "")),
                ("answer without JSON", ARCHIVE_POST, ARCHIVE_POST.replace("\t\theader Content-Type application/json\n", "")),
                ("answer takes any query", ARCHIVE_POST, ARCHIVE_POST.replace('\t\texpression `{query} == ""`\n', "")),
                ("answer admits PUT", ARCHIVE_POST, ARCHIVE_POST.replace("method POST", "method POST PUT")),
                ("raw station ids", "station-archive-consent/st_[0-9a-f]{12}$", "station-archive-consent/[A-Za-z0-9_-]{1,64}$"),
                ("regex unanchored", "station-archive-consent/st_[0-9a-f]{12}$", "station-archive-consent/st_[0-9a-f]{12}"),
                ("body cap raised", "\t\t\tmax_size 2048\n\t\t}\n\t\treverse_proxy wrfcoin-testnet-backend:4001\n\t}\n\n\t# Public block page", "\t\t\tmax_size 65536\n\t\t}\n\t\treverse_proxy wrfcoin-testnet-backend:4001\n\t}\n\n\t# Public block page"),
                ("rate zone loosened", "path /api/station-archive-consent/*\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 10", "path /api/station-archive-consent/*\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 1000"),
            )
        },
        **{
            f"archive answers default on in {name}": (
                f"testnet/{name}", lambda s: s.replace("${ARCHIVE_CONSENT_PUBLIC:-off}", "${ARCHIVE_CONSENT_PUBLIC:-on}"),
            )
            for name in ("docker-compose.funnel-edge.yml", "docker-compose.edge.yml")
        },
        "station registrar request ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/station-registrar/requests\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/station-registrar/requests\n"),
        ),
        "station registrar request body cap raised": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @public_station_registrar_request {\n\t\trequest_body {\n\t\t\tmax_size 8192",
                "handle @public_station_registrar_request {\n\t\trequest_body {\n\t\t\tmax_size 65536",
            ),
        ),
        "station registrar status path widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path_regexp ^/api/station-registrar/requests/mob-[0-9a-f]{32}$",
                "path_regexp ^/api/station-registrar/requests/.*$",
            ),
        ),
        "node address publish ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/node-addresses\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/node-addresses\n"),
        ),
        "node address publish body cap raised": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @public_node_address_publish {\n\t\trequest_body {\n\t\t\tmax_size 4096",
                "handle @public_node_address_publish {\n\t\trequest_body {\n\t\t\tmax_size 65536",
            ),
        ),
        "bond admission ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/bond-admission\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/bond-admission\n"),
        ),
        "bond admission body cap raised": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @public_bond_admission {\n\t\trequest_body {\n\t\t\tmax_size 49152",
                "handle @public_bond_admission {\n\t\trequest_body {\n\t\t\tmax_size 1048576",
            ),
        ),
        "bond admission query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/bond-admission\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "path /api/bond-admission\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "bond admission zone loosened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/bond-admission\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 3", "path /api/bond-admission\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 1000"),
        ),
        "bond admission recent ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/bond-admission/recent\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/bond-admission/recent\n"),
        ),
        "forecast submit without a wallet bearer": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/forecasts/submit\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "path /api/forecasts/submit\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "forecast draft body cap raised": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @public_forecasts_draft {\n\t\trequest_body {\n\t\t\tmax_size 2048",
                "handle @public_forecasts_draft {\n\t\trequest_body {\n\t\t\tmax_size 1048576",
            ),
        ),
        "forecast status ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/forecasts/status\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/forecasts/status\n"),
        ),
        "bucket leaderboard query lock widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('expression `{query} == "window=7" || {query} == "window=30"`', 'expression `{query} != "x"`'),
        ),
        "bucket forecast write without a wallet bearer": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('path /api/bucket-forecasts/forecast\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n\t\theader Authorization "Bearer *"\n',
                                'path /api/bucket-forecasts/forecast\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == ""`\n'),
        ),
        "bucket forecast body cap raised": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("handle @public_bucket_forecast {\n\t\trequest_body {\n\t\t\tmax_size 2048", "handle @public_bucket_forecast {\n\t\trequest_body {\n\t\t\tmax_size 1048576"),
        ),
        "forecast write zone loosened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/forecasts/draft /api/forecasts/submit\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 10", "path /api/forecasts/draft /api/forecasts/submit\n\t\t\t}\n\t\t\tkey {client_ip}\n\t\t\tevents 1000"),
        ),
        "duel record ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("/record$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "/record$\n"),
        ),
        "explorer summary ungated": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("path /api/explorer/summary\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "path /api/explorer/summary\n"),
        ),
        "infra#1095 owner-action relay widened beyond POST": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@station_owner_actions {\n\t\tmethod POST", "@station_owner_actions {\n\t\tmethod POST GET"),
        ),
        "bond-grant POST edge body cap removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @faucet_bond_grant {\n\t\trequest_body {\n\t\t\tmax_size 8KiB\n\t\t}\n",
                "handle @faucet_bond_grant {\n",
            ),
        ),
        "bond-grant POST edge body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @faucet_bond_grant {\n\t\trequest_body {\n\t\t\tmax_size 8KiB",
                "handle @faucet_bond_grant {\n\t\trequest_body {\n\t\t\tmax_size 2MB",
            ),
        ),
        # Scoped to the owner-action handler: the bond-grant handler carries the same 8 KiB cap, and a
        # file-wide replace would be rejected for the bond-grant route instead of this one.
        "infra#1095 owner-action relay edge body cap removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @station_owner_actions {\n\t\trequest_body {\n\t\t\tmax_size 8KiB\n\t\t}\n",
                "handle @station_owner_actions {\n",
            ),
        ),
        "infra#1095 owner-action relay edge body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @station_owner_actions {\n\t\trequest_body {\n\t\t\tmax_size 8KiB",
                "handle @station_owner_actions {\n\t\trequest_body {\n\t\t\tmax_size 2MB",
            ),
        ),
        "infra#1095 owner-action relay query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: re.sub(
                r"(path_regexp \^/api/stations/st_\[0-9a-f\]\{12\}/owner-actions\$\n)\t\texpression `[^\n]*`\n", r"\1", s, count=1
            ),
        ),
        "infra#1095 owner-action relay path widened to raw station ids": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "^/api/stations/st_[0-9a-f]{12}/owner-actions$\n\t\texpression",
                "^/api/weather/stations/[A-Za-z0-9_-]{1,64}/owner-actions$\n\t\texpression",
            ),
        ),
        "infra#1095 owner-action relay rate zone removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: re.sub(r"\t\tzone station_owner_actions \{.*?\n\t\t\}\n", "", s, count=1, flags=re.S),
        ),
        "infra#1095 owner-action relay rate zone loosened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("events 10\n\t\t\twindow 10m", "events 1000\n\t\t\twindow 10m"),
        ),
        "infra#1095 ownership read gate removed (admitted unconditionally)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "owner-actions$\n", "owner-actions$\n"
            ).replace(
                "/ownership$\n\t\tvars {env.PUBLIC_READONLY_API} on\n", "/ownership$\n"
            ),
        ),
        "infra#1095 ownership read query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "/ownership$\n\t\tvars {env.PUBLIC_READONLY_API} on\n\t\texpression `{query} == \"\"`\n",
                "/ownership$\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "infra#1095 ownership read widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_readonly_station_ownership {\n\t\tmethod GET",
                "@public_readonly_station_ownership {\n\t\tmethod GET POST",
            ),
        ),
        "infra#1095 route ledger entry deleted": (
            "testnet/edge/route-ledger.yml",
            lambda s: s.replace("station owner-action relay", "station routes"),
        ),
        "infra#983 station list widened beyond GET": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@public_readonly_stations {\n\t\tmethod GET",
                "@public_readonly_stations {\n\t\tmethod GET POST",
            ),
        ),
        "infra#983 gate borrowed by an ungated route (chain_stats)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/blockchain/stats\n",
                "path /api/blockchain/stats\n\t\tvars {env.PUBLIC_READONLY_API} on\n",
            ),
        ),
        "phone-station status widened to a prefix (/api/weather/stations/mobile*)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\tpath /api/weather/stations/mobile\n", "\t\tpath /api/weather/stations/mobile*\n"),
        ),
        "phone-station status widened beyond GET (phone registration reachable)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@station_mobile_status {\n\t\tmethod GET",
                "@station_mobile_status {\n\t\tmethod GET POST",
            ),
        ),
        "phone-station status query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/weather/stations/mobile\n\t\texpression `{query} == \"\"`\n",
                "path /api/weather/stations/mobile\n",
            ),
        ),
        "phone challenge widened beyond POST": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("@station_mobile_challenge {\n\t\tmethod POST", "@station_mobile_challenge {\n\t\tmethod POST GET"),
        ),
        "phone challenge Bearer lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/weather/stations/mobile/challenge\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "path /api/weather/stations/mobile/challenge\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "phone registration query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "method POST\n\t\tpath /api/weather/stations/mobile\n\t\texpression `{query} == \"\"`\n",
                "method POST\n\t\tpath /api/weather/stations/mobile\n",
            ),
        ),
        "phone registration widened to a prefix (/api/weather/stations/mobile*)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("method POST\n\t\tpath /api/weather/stations/mobile\n", "method POST\n\t\tpath /api/weather/stations/mobile*\n"),
        ),
        "phone registration Bearer lock loosened to any Authorization": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/weather/stations/mobile\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "path /api/weather/stations/mobile\n\t\texpression `{query} == \"\"`\n\t\theader Authorization *\n",
            ),
        ),
        "reading prepare Bearer lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "path /api/oracle/submit-data/prepare\n\t\texpression `{query} == \"\"`\n\t\theader Authorization \"Bearer *\"\n",
                "path /api/oracle/submit-data/prepare\n\t\texpression `{query} == \"\"`\n",
            ),
        ),
        "reading upload widened to the oracle prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@oracle_submit_data {\n\t\tmethod POST\n\t\tpath /api/oracle/submit-data\n",
                "@oracle_submit_data {\n\t\tmethod POST\n\t\tpath /api/oracle/*\n",
            ),
        ),
        "reading upload query lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "@oracle_submit_data {\n\t\tmethod POST\n\t\tpath /api/oracle/submit-data\n\t\texpression `{query} == \"\"`\n",
                "@oracle_submit_data {\n\t\tmethod POST\n\t\tpath /api/oracle/submit-data\n",
            ),
        ),
        "plain reading upload acquires the 10MB cap": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @oracle_submit_data {\n",
                "handle @oracle_submit_data {\n\t\trequest_body {\n\t\t\tmax_size 10MB\n\t\t}\n",
            ),
        ),
        "multipart upload body cap widened": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("max_size 10MB", "max_size 100MB"),
        ),
        "multipart upload body cap removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "handle @oracle_submit_data_multipart {\n\t\trequest_body {\n\t\t\tmax_size 10MB\n\t\t}\n",
                "handle @oracle_submit_data_multipart {\n",
            ),
        ),
        "multipart upload Bearer lock removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "\t\theader Authorization \"Bearer *\"\n\t\theader Content-Type multipart/form-data*\n\t}\n\thandle @oracle_submit_data_multipart",
                "\t\theader Content-Type multipart/form-data*\n\t}\n\thandle @oracle_submit_data_multipart",
            ),
        ),
        "multipart upload content type removed": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "\t\theader Content-Type multipart/form-data*\n\t}\n\thandle @oracle_submit_data_multipart",
                "\t}\n\thandle @oracle_submit_data_multipart",
            ),
        ),
        "multipart upload handled after the plain upload (10MB cap never applies)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: (lambda m: s.replace(m.group(1), "").replace(
                "\t# Read-only public viewer surface", m.group(1) + "\t# Read-only public viewer surface", 1
            ))(re.search(r"(\thandle @oracle_submit_data_multipart \{.*?\n\t\}\n)", s, re.S)),
        ),
        "site body cap exemption widened to unauthenticated uploads": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(
                "\t\t\tpath /api/oracle/submit-data\n\t\t\theader Authorization \"Bearer *\"\n",
                "\t\t\tpath /api/oracle/submit-data\n",
            ),
        ),
        "site body cap exemption widened to JSON bodies": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\t\theader Content-Type multipart/form-data*\n", ""),
        ),
        "site body cap exemption widened to the oracle prefix": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\t\tpath /api/oracle/submit-data\n", "\t\t\tpath /api/oracle/*\n"),
        ),
        "site body cap raised to 10MB": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("\t\tmax_size 2MB\n", "\t\tmax_size 10MB\n"),
        ),
        "site body cap detached from its matcher (the cap no longer applies)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace("request_body @sane_limits_capped {", "request_body @sane_limits_never {"),
        ),
        "phone routes ledger entry deleted": (
            "testnet/edge/route-ledger.yml",
            lambda s: s.replace("phone station registration and reading upload", "phone routes"),
        ),
        "stage15 station-list query lock removed (?lat=&lng= reaches NOAA)": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('\t\texpression `{query} == ""`\n', ""),
        ),
        "stage15 station-detail query lock widened to any limit": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('{query} == "limit=1"', '{query}.startsWith("limit=")'),
        ),
        "stage15 query lock borrowed as a widening OR on the station list": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace('expression `{query} == ""`', 'expression `{query} == "" || true`'),
        ),
        "infra#983 station-detail reads dropped from the public-read limiter": (
            "testnet/edge/public_onboarding.caddy",
            lambda s: s.replace(" /api/stations/* ", " "),
        ),
        "infra#983 funnel toggle defaults ON": (
            "testnet/docker-compose.funnel-edge.yml",
            lambda s: s.replace("${PUBLIC_READONLY_API:-off}", "${PUBLIC_READONLY_API:-on}"),
        ),
        "infra#983 direct-edge toggle hardcoded on": (
            "testnet/docker-compose.edge.yml",
            lambda s: s.replace("PUBLIC_READONLY_API: ${PUBLIC_READONLY_API:-off}", "PUBLIC_READONLY_API: \"on\""),
        ),
        "infra#983 ledger row for the gated reads deleted": (
            "testnet/edge/route-ledger.yml",
            lambda s: s.replace("PUBLIC_READONLY_API", "READONLY_TOGGLE"),
        ),
        "frontend CSP img-src widened to any https origin": (
            "testnet/nginx-frontend.conf",
            lambda s: s.replace("blob: https://tile.openstreetmap.org;", "blob: https:;"),
        ),
        "frontend CSP tile origin widened to a wildcard subdomain": (
            "testnet/nginx-frontend.conf",
            lambda s: s.replace("https://tile.openstreetmap.org", "https://*.openstreetmap.org"),
        ),
        "frontend CSP tile origin downgraded to http": (
            "testnet/nginx-frontend.conf",
            lambda s: s.replace("https://tile.openstreetmap.org", "http://tile.openstreetmap.org"),
        ),
        "frontend CSP tile origin leaked into connect-src": (
            "testnet/nginx-frontend.conf",
            lambda s: s.replace("connect-src 'self';", "connect-src 'self' https://tile.openstreetmap.org;"),
        ),
        "frontend CSP asset-location copy drifted from the server copy": (
            "testnet/nginx-frontend.conf",
            lambda s: (lambda i: s[:i] + s[i:].replace(
                "https://tile.openstreetmap.org;", "https://tile.openstreetmap.org https://a.tile.openstreetmap.org;", 1
            ))(s.rindex("add_header Content-Security-Policy")),
        ),
        "frontend CSP dropped from the static-asset location": (
            "testnet/nginx-frontend.conf",
            lambda s: (lambda i: s[:i] + s[i:].replace("add_header Content-Security-Policy", "# add_header Content-Security-Policy", 1))(
                s.rindex("add_header Content-Security-Policy")
            ),
        ),
        "funnel edge bound publicly instead of loopback": (
            "testnet/docker-compose.funnel-edge.yml",
            lambda s: s.replace('"127.0.0.1:8444:8444"', '"8444:8444"'),
        ),
    }

    for route, path in (
        ("earnings_leaderboard", "^/api/earnings/leaderboard$"),
        ("operator_profile", "^/api/operators/c_[0-9a-f]{24}/profile$"),
    ):
        prefix = f"@public_readonly_{route} {{\n\t\tmethod GET"
        mutations[f"B2 {route} non-GET admitted"] = (
            "testnet/edge/public_onboarding.caddy", lambda s, prefix=prefix: s.replace(prefix, prefix + " POST"),
        )
        gate = f"path_regexp {path}\n\t\tvars {{env.PUBLIC_READONLY_API}} on\n"
        mutations[f"B2 {route} gate removed"] = (
            "testnet/edge/public_onboarding.caddy", lambda s, gate=gate: s.replace(gate, gate.split("\n")[0] + "\n"),
        )
    mutations["B2 earnings reordered grammar"] = (
        "testnet/edge/public_onboarding.caddy",
        lambda s: s.replace("^role=(contribution|attester|producer|node|forecast)&period=(all|7d|30d)",
                            "^period=(all|7d|30d)&role=(contribution|attester|producer|node|forecast)"),
    )
    mutations["B2 profile widened to raw addresses"] = (
        "testnet/edge/public_onboarding.caddy",
        lambda s: s.replace("^/api/operators/c_[0-9a-f]{24}/profile$", "^/api/operators/[^/]+/profile$"),
    )
    mutations["B2 reads removed from limiter"] = (
        "testnet/edge/public_onboarding.caddy",
        lambda s: s.replace(" /api/earnings/leaderboard /api/operators/c_*/profile", ""),
    )

    clean = build_tree()
    try:
        verify(clean)
    finally:
        shutil.rmtree(clean, ignore_errors=True)
    print("  ok   unmutated copy passes (control)")

    failures = []
    for label, (rel, apply) in mutations.items():
        tree = build_tree(rel, apply)
        try:
            verify(tree)
            failures.append(label)
            print(f"  BAD  mutation survived: {label}")
        except AssertionError as error:
            print(f"  ok   mutation rejected: {label} ({error})")
        finally:
            shutil.rmtree(tree, ignore_errors=True)

    if failures:
        raise AssertionError(f"{len(failures)} mutation(s) survived the boundary verifier")
    print("SELF-TEST PASS: all boundary-weakening mutations are rejected")


if __name__ == "__main__":
    try:
        if "--self-test" in sys.argv[1:]:
            self_test()
        else:
            verify()
    except AssertionError as error:
        print(f"FAIL public exposure boundary: {error}", file=sys.stderr)
        raise SystemExit(1)
