# Station registrar service

Default **off**. It lets a phone owner get their station registered on chain
without the genesis governance key, once the chain feature
`station_registrar_key` is pinned and scheduled.

## Why it exists

A phone station only earns once a registration signed by an authorized key
is on chain. Today that key is the genesis governance key, which also
schedules chain features and signs upgrade notices. That key never goes
behind an automatic signer, so today every phone waits for the owner's batch
(`testnet/docs/MOBILE_STATION_ACTIVATION.md`).

`station_registrar_key` (core4, unscheduled) lets a registration be signed by
a key pinned in the node binary instead, but only for a **new phone-class
station**: `phone-barometer`, tier `unverified`, provenance `real`, the owner's
slot-0 `mob-` id, v2 with `expected_nonce` 0, coordinates exactly on the 0.1
degree grid, no elevation, at most one per block, and under a compiled
ceiling of 128 phone stations. The key can sign nothing else. This service
holds the online key's file and decides who gets a signature.

The chain's limits are what bound a stolen key. The limits below are what
stop a bad day before it is on chain.

## Flow

1. The phone (through the backend or the public edge) sends `POST
   /station-registrar/requests` with the owner-signed row it already builds
   for the owner's batch: `station_id`, `owner_address`, `owner_pubkey`,
   `owner_signature`, `latitude`, `longitude`, `hardware_model`,
   `provenance_class`, `data_quality_tier`. Nothing else.
2. The service checks it (below). If it passes, the answer is `202` with
   `status: held` and `releaseAt`, 24 h later.
3. After the hold, the release loop re-checks the chain, has the CLI sign
   with the online key, and submits it to the node's station route. One at a
   time: the next is signed only after the previous one shows in the
   registry and the chain has moved on a block.
4. `GET /station-registrar/requests/<station id>` answers `held`,
   `submitted`, `registered`, `refused` or `needs_review`. No address, no
   coordinates.

## Checks on a request, in order

| # | Check | Refusal |
|---|---|---|
| 1 | `STATION_REGISTRAR_ENABLED=true` and no stop file | 503 `REGISTRAR_STOPPED` |
| 2 | Chain id, network `testnet`, genesis hash, key file path, state file, node token, address salt ≥ 16 chars, at least one trusted proxy | 503 `REGISTRAR_UNAVAILABLE` |
| 3 | The visitor's address is known (from the edge's `X-Forwarded-For` only when the connection comes from a listed proxy) | 400 `CLIENT_ADDRESS_UNKNOWN` |
| 4 | Shape: exactly the nine fields; the chain's registrar limits (phone, unverified, real, slot-0 `mob-` id, on the grid, no elevation) | 422 `REGISTRATION_REFUSED` |
| 4a | Owner proof, checked locally (node:crypto, no I/O): `owner_pubkey` derives to `owner_address` and the ed25519 signature verifies over the chain's ownership message | 422 `REGISTRATION_REFUSED` |
| 4b | The limits (step 9), read-only on the current records | 409 / 429 |
| 5 | The node is on this chain; `station_registrar_key` is active; `station_coordinates_fixed_point` is not (this service doesn't build integer coordinates yet) | 503 `REGISTRAR_WRONG_CHAIN` / `REGISTRAR_NOT_ACTIVE` / `REGISTRAR_FORMAT_UNSUPPORTED` |
| 6 | The station is not in the registry and its owner-ledger nonce is 0 | 409 `STATION_ALREADY_REGISTERED` / `STATION_NOT_NEW` |
| 7 | Active phone stations in the registry < soft ceiling (default 128, never above it) | 409 `REGISTRAR_CEILING` |

The soft ceilings (step 7, and the website ceiling and per-owner count) count the
stations the node's station list marks with `ceiling_slot` (`phone` / `web`), which the
node computes by the chain's own rule: registry-active, the right hardware model, not
frozen or owner-deactivated. A node from before r4.8 lists no `ceiling_slot`; its rows
are not counted (the soft ceilings then never trip), and the chain's own ceilings still
refuse anything past 128.
| 8 | `wrfcoin station registrar-sign --check` (no key): the owner proof verifies and is bound to the address, and the row is inside the registrar limits, exactly as the chain checks it | 422 `REGISTRATION_REFUSED` |
| 9 | Limits, in one serialized step (below) | 409 / 429 |

Steps 1 to 4b need no node read and no CLI process, so a request they refuse costs
almost nothing. Steps 5 and 7 reuse a chain head and station list read in the last
30 s (one tick); a station found registered or with owner history is remembered (both
are permanent on chain). The release loop always reads the head fresh, and reads the
station list once per tick.

Before signing, the release loop repeats 5 to 7. A station registered some
other way during the hold is marked `refused` and never signed.

## Limits

Approved by the owner 2026-11-07. Off chain: they change without a release.

- **One request per station, ever.** The station id is derived from the
  wallet, so this is one per wallet.
- **20 a day in total**, over any trailing 24 h. While it is reached, each tick sends
  a critical `StationRegistrarDailyTotalReached` alert (counts only) to Alertmanager
  (`STATION_REGISTRAR_ALERTMANAGER_URL`). The URL alone does not page anyone:
  a person gets it only when Alertmanager's critical webhook points at the alert
  receiver (`ALERTMANAGER_WEBHOOK_URL=http://wrfcoin-alert-receiver:19093/alerts`)
  and the receiver's forwarding is set (`ALERT_FORWARD_URL`, for example the ntfy
  topic, and `ALERT_FORWARD_FORMAT=ntfy`). Forwarding is off by default
  (`docker-compose.alert-receiver.yml`), in which case the alert is only kept
  locally by the receiver.
- **3 a day per public address.** IPv6 counts per /48 (an IPv4-mapped address counts as its IPv4 address). Only an HMAC of the
  address (`STATION_REGISTRAR_IP_SALT`) is kept, for 30 days.
- **3 a day per 0.1 degree cell.**
- **24 h hold** between acceptance and signing, so a bad day can be stopped
  before anything is on chain.
- **Stop switch:** `STATION_REGISTRAR_ENABLED=false`, or create the file named
  by `STATION_REGISTRAR_STOP_FILE` (no restart). Both stop acceptance and
  signing. Stations already on chain stay.
- **At most one in flight.** One registrar registration per block is a chain
  rule (a second one in the same block is mined as nothing), so the service
  never sends two at once.
- **Never resent.** A submission whose answer was lost (`SUBMIT_UNKNOWN`) or a
  signer failure (`SIGN_FAILED`) pauses all releases until a person reads it
  back. One that isn't in the registry 6 blocks later goes to `needs_review`.

Left out: email, accounts, Play Integrity or App Attest.

## What is stored

One JSON file (`STATION_REGISTRAR_STATE_FILE`), mode 0600, rewritten
atomically. Per request: station id, the address HMAC, the cell (integer
tenths), times and status. While held it also keeps the owner-signed row (its
coordinates are on the 0.1 degree grid and become public on chain anyway).
The row is dropped once the request is submitted or refused. Finished records
are deleted after 30 days.

## Keys

- The service **never generates, copies or prints a key**. The operator
  provisions the online registrar key file (`STATION_REGISTRAR_KEY_FILE`,
  mode 0600, read-only mount). The cold spare never comes near this host.
- The CLI reads the file only on the final sign call, after every rule
  passed. The CLI child gets only `PATH` and `HOME`, never this service's
  token or salt.
- The registrar key must never be added to `WRFCOIN_ORACLE_GOVERNANCE_PUBKEYS`
  or any other env list: that list also trusts upgrade notices.
  `STATION_REGISTRAR_GOVERNANCE_KEYS` names those governance keys to this
  service. It accepts and signs nothing until the CLI has confirmed that no
  registrar key of this chain is among them, and it passes the list on with
  every sign call.
- What a stolen online key costs: up to 128 fake phone stations at most one a
  block (about 2.7 h to fill), phone class only, no effect on existing
  stations. The owner deactivates each with the governance key. Retiring the
  key is a schedule extension (`station_registrar_key_retire_0`/`_1`, core4
  #186); the pinned cold spare carries on.

## The CLI contract this service calls

First, once per process: `wrfcoin --json station registrar-keys --chain-id
<id> --network-id testnet --genesis-hash <block-1 hash> --allowlist <keys>`.
No key read. Answers `{ok: true, data: {registrar_keys, governance_keys}}`, or
`{ok: false}` when a registrar key is on the list or the build pins none. After
a refusal every request gets 503 and the release loop asks again.

Then `wrfcoin --json station registrar-sign --row-file <file> --chain-id <id>
--network-id testnet --genesis-hash <block-1 hash> --expected-nonce 0`, then:

- with `--check`: no key read. Answers `{ok: true, data: {station_id,
  owner_proof: "valid"}}` or `{ok: false, error: {message}}`.
- with `--submitted-at <unix> --key-file <file>
  --allowlist <keys> --out <file>`: signs one v2
  registration as the registrar key, refuses unless that key is pinned for the
  genesis, writes `{chain_id, network_id, submitted_at, transactions: [one]}`
  and answers `{ok: true, data: {signed: true, station_id, transaction_id,
  registrar_pubkey}}`. The service records `transaction_id` (64 hex) from this
  answer; the artifact's own `id` field is the hash as bytes. An answer
  without a hex `transaction_id`, or for another station, is treated as a
  signer failure: nothing is submitted and releases pause.

The command is core4's `station registrar-sign` (core4 #140). A build whose
table pins no registrar key for the genesis refuses every call, `--check`
included, so until the release that pins Tony's keys the service accepts
nothing (fail closed).

## Configuration

| Variable | Default |
|---|---|
| `STATION_REGISTRAR_ENABLED` | `false` |
| `STATION_REGISTRAR_STOP_FILE` | unset (a path; while that file exists, nothing is accepted or signed) |
| `WRFCOIN_CHAIN_ID`, `WRFCOIN_NETWORK_ID` | required; network must be `testnet` (or `mainnet` with `STATION_REGISTRAR_ALLOW_MAINNET=true` and chain id `111`) |
| `STATION_REGISTRAR_GENESIS_HASH` | required, the chain's published block-1 hash (64 hex) |
| `STATION_REGISTRAR_MAINNET_BLOCK_ONE` | **required on `mainnet` / chain `111`** (path to public full block-one JSON, verified against `STATION_REGISTRAR_GENESIS_HASH`); ignored on `testnet` |
| `STATION_REGISTRAR_GOVERNANCE_KEYS` | required: the governance public keys (64 hex, comma-separated), the same value as the node's `WRFCOIN_ORACLE_GOVERNANCE_PUBKEYS`. Missing, empty or mistyped answers 503 and `/health` is not green; on `mainnet` the service does not start. Compose sets it |
| `STATION_REGISTRAR_KEY_FILE` | required on `testnet` (path only; never used on `mainnet`) |
| `STATION_REGISTRAR_PKCS11_MODULE`, `STATION_REGISTRAR_HSM_TOKEN_LABEL`, `STATION_REGISTRAR_HSM_KEY_LABEL`, `STATION_REGISTRAR_HSM_PIN_ENV` | **required on `mainnet` / chain `111`** for PKCS#11 HSM signing (`--pkcs11-module`, `--token-label`, `--key-label`, `--pin-env`; default PIN env name `WRFCOIN_HSM_PIN`; PIN value is forwarded only via that named env var and never logged); ignored on `testnet` |
| `STATION_REGISTRAR_STATE_FILE` | required when enabled |
| `STATION_REGISTRAR_NODE_URL` | `http://127.0.0.1:8556` |
| `STATION_REGISTRAR_NODE_TOKEN` | the node bearer. Compose sets it from `WRFCOIN_REGISTRAR_TOKEN`, the scoped registrar token (see below); only while that is unset (no line) does it fall back to the env-file line `STATION_REGISTRAR_NODE_TOKEN` (the old copy of the operator token, migration only) |
| `STATION_REGISTRAR_IP_SALT` | required, ≥ 16 chars |
| `STATION_REGISTRAR_TRUSTED_PROXIES` | comma list of the proxy addresses allowed to set `X-Forwarded-For`; required (empty answers 503, or every visitor would share the proxy's per-address limit). Compose: `10.251.0.20`, the backend on `wrfcoin-ingress` |
| `STATION_REGISTRAR_CLI` | `wrfcoin` |
| `STATION_REGISTRAR_DAILY_TOTAL` | `20` (1–100) |
| `STATION_REGISTRAR_DAILY_PER_IP` | `3` (1–100) |
| `STATION_REGISTRAR_DAILY_PER_CELL` | `3` (1–100) |
| `STATION_REGISTRAR_HOLD_SECONDS` | `86400` (3600–604800) |
| `STATION_REGISTRAR_SOFT_CEILING` | `128` (1–128) |
| `STATION_REGISTRAR_CONFIRM_BLOCKS` | `6` |
| `STATION_REGISTRAR_TICK_SECONDS` | `30` |
| `STATION_REGISTRAR_HEALTH_MAX_TICK_AGE_SECONDS` | `0` (derives `max(tickSeconds * 3, 90)`) |
| `STATION_REGISTRAR_RETENTION_SECONDS` | `2592000` (30 days) |
| `STATION_REGISTRAR_ALERTMANAGER_URL` | compose: `http://alertmanager:9093`; empty sends no alert |
| `PORT` | `8095` |

## Website stations (`station_registrar_web_v1`)

Default **off** (`STATION_REGISTRAR_WEB_ENABLED=false`), on top of the phone switch.
Once core4's unscheduled `station_registrar_web_v1` is scheduled and active, the same
online key may also register a NEW website-connected station: `personal-weather-station`,
tier `unverified`, provenance `real`, a neutral `pws-` + 16 hex id, owner proof bound to
the address, the 0.1 degree grid, no elevation, under its own chain ceiling (128) and a
chain limit of 4 website stations per owner, one per block in its own slot.

The ownership check is the backend's (`website-station-auto-registration.ts`): the
owner's own brand account must list the station's device and show a reading in the
last 24 h, and that device must never have been claimed for another station. The
backend then calls `POST /station-registrar/web-requests` with `{ row, device_hash }`
and an `X-Registrar-Web-Signature` HMAC-SHA256 over the exact body with
`STATION_REGISTRAR_WEB_SHARED_SECRET`. A request without a valid HMAC is refused
before anything else, so nothing else on the network can skip the ownership check.

Then the same steps as a phone: the chain checks (`station_registrar_web_v1` active,
station new, website ceiling and the owner's count read from the registry), the keyless
CLI check with `--web`, then the limits, held 24 h, signed with `--web`, one at a time.
A held website record waits (it is not refused) while the website switch is off or the
feature is not active.

Website limits are counted apart from phones (a website request never uses a phone's
daily place, and the other way round):

| Variable | Default |
|---|---|
| `STATION_REGISTRAR_WEB_ENABLED` | `false` |
| `STATION_REGISTRAR_WEB_SHARED_SECRET` | required, ≥ 32 chars; the backend's value |
| `STATION_REGISTRAR_WEB_DAILY_TOTAL` | `20` (1–100) |
| `STATION_REGISTRAR_WEB_DAILY_PER_IP` | `3` (1–100) |
| `STATION_REGISTRAR_WEB_DAILY_PER_CELL` | `3` (1–100) |
| `STATION_REGISTRAR_WEB_DAILY_PER_OWNER` | `2` (1–100) |
| `STATION_REGISTRAR_WEB_HOLD_SECONDS` | `86400` (3600–604800) |
| `STATION_REGISTRAR_WEB_SOFT_CEILING` | `128` (1–128) |
| `STATION_REGISTRAR_WEB_PER_OWNER` | `4` (1–4) |

A device (its salted hash) already in a record is refused as `DUPLICATE_DEVICE` for as
long as the record is kept; the backend keeps its own claims for good. No device id,
brand key or finer location ever reaches this service.

## Image (compose profile `station-registrar`)

`docker compose --profile station-registrar` starts `wrfcoin-station-registrar`.
It has no host port. Only the backend proxy (backend `station-registrar-routes.ts`) calls it,
at `http://station-registrar-ingress:8095`: an alias on the pinned `wrfcoin-ingress` network
only, so the service always sees the backend at `10.251.0.20` and can trust its one
`X-Forwarded-For` value. The public edge reaches the backend, never this service.

1. Build the release CLI on CT102 inside the same base as the node image
   (Debian bookworm, glibc), from a core4 revision that pins the chain 888
   registrar keys (core4 #172, live since r4.3). Copy it to
   `testnet/services/station-registrar/bin/wrfcoin`; that directory is
   git-ignored.
2. Build with `STATION_REGISTRAR_CLI_SHA256=<sha256 of that file>`. The build
   refuses a missing or different hash, and a binary without `station
   registrar-keys` or `registrar-sign --allowlist`.
3. Key: the online seed file `registrar-online.key` (64 hex), owned by uid
   1001, mode 0600, in a host directory named by `STATION_REGISTRAR_KEY_DIR`,
   mounted read-only at `/run/station-registrar`. A missing directory or file
   means nothing is ever signed.
4. Set `STATION_REGISTRAR_GENESIS_HASH`, `WRFCOIN_REGISTRAR_TOKEN` and
   `STATION_REGISTRAR_IP_SALT` (16+ chars) in the host env file. Any of them
   empty answers 503. `STATION_REGISTRAR_ENABLED` stays `false` until the
   owner switches it on after `station_registrar_key` is active.

### Node token

The service needs a node bearer for five calls: the station list and the
registration submit (Operator-only routes), the per-station registration and
owner-ledger reads, and `GET /transactions/oracle/pending` (Reader routes).
`GET /network/info` takes no token.

Give it the scoped registrar token, not the operator token. A node with the
registrar role (core4 `ApiRole::Registrar`, env `WRFCOIN_REGISTRAR_TOKEN`)
admits that token on exactly those five routes, with station coordinates on
the public 0.1 degree grid, and refuses it (403) on every other route and on
the websocket. Compose passes the one env-file line `WRFCOIN_REGISTRAR_TOKEN`
to both `wrfcoin-node` and this service. Make it with `openssl rand -hex 32`
on the host; it must be 32+ characters and differ from every other token, or
the node ignores it (`check-env-completeness.sh` flags both).

Migration: a host set up before the registrar role has an env-file line
`STATION_REGISTRAR_NODE_TOKEN` holding a copy of `WRFCOIN_OPERATOR_TOKEN`.
Compose uses it only while `WRFCOIN_REGISTRAR_TOKEN` is unset (no line at all); a present-but-empty
`WRFCOIN_REGISTRAR_TOKEN` stays empty (503, fail closed) and the env check refuses it. Order: run a
node with the registrar role, add `WRFCOIN_REGISTRAR_TOKEN`, recreate the node
and this service, check, then delete the old line.

State lives in the named volume `station-registrar-state`
(`/var/lib/station-registrar/state.json`). The stop file is
`/var/lib/station-registrar/STOP`:
`docker exec wrfcoin-testnet-station-registrar touch /var/lib/station-registrar/STOP`.
The container runs read-only, no capabilities, `/tmp` tmpfs only.

## Health and restarts

`GET /health` tracks the last healthy release tick (`lastTickAt`, `lastOkTickAt`,
`lastTickAgeSeconds`, `lastTickOk`, `lastTickAction`, `lastTickReason`) and answers
HTTP `503` (`ok: false, stale: true`) once an enabled, configured, unpaused registrar
goes longer than `maxTickAgeSeconds` without a healthy tick. A stop file (`stopped: true`)
still answers `200` because it is a chosen pause, not an outage.

`governanceKeys` in the answer is `ok`, `unchecked`, `refused` or
`missing-or-invalid`. Anything but `ok` is a `503` while the service is on
(`lastTickReason: "governance-keys"`). Correct the setting and recreate the
container; the log has the CLI's reason.

- **Do not restart the registrar during a node outage.** When the node is down or
  unreachable, `/health` reports `lastTickOk: false, lastTickReason: "chain"` and flips
  to `503` after `maxTickAgeSeconds` (`RegistrarHealthProbeFailed` is inhibited per
  chain in Alertmanager while `ServiceDown{job=~"wrfcoin-node.*"}` or
  `ChainStalled|ChainTipStale` fires). Fix the node first; the registrar recovers to
  `200` automatically on the next release tick.
- Restart the registrar only when the node is healthy and the registrar container is
  wedged or its ticks remain stale (`lastTickReason != "chain"`).

## Not in this change

- The phone app does not call it yet.
- Nothing is enabled or deployed. The chain refuses every registrar
  registration until `station_registrar_key` is scheduled and active.

## Tests

`npm test` (or `bash scripts/tests/test-station-registrar-service.sh`). No
dependencies. The CLI and the node are stand-ins and no key is read or
written; core4 tests the signature and the chain rules. The station id is
checked against the vector frozen in core4.
