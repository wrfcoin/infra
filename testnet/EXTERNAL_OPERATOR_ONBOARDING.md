# External Operator Onboarding Guide (Chain 888)

Generic onboarding guide and role matrix for **non-owner** operators joining the WRFCoin public testnet (Chain **888**).

- For **permissionless sync nodes**, follow [`JOIN_TESTNET.md`](JOIN_TESTNET.md).
- For the **owner-operated house fleet** (YubiKey custody mapping and cutover), see [`ORACLE_ATTESTER_CUTOVER.md`](ORACLE_ATTESTER_CUTOVER.md).
- For **governance signer allowlist** verification, see [`ORACLE_GOVERNANCE_ALLOWLIST.md`](ORACLE_GOVERNANCE_ALLOWLIST.md).
- For **versioned Chain 888 attester parameters** (non-secret), see [`attester/attester-888.conf`](attester/attester-888.conf) (`WRFCOIN_ATTESTER_SETTINGS_VERSION=1`).

> **Zero shared keys:** Every role uses its own distinct key material, token labels, volumes, and API tokens. Never share signing keys across governance, snapshot, block-producer, and oracle-attester roles. Private keys, HSM PINs, and API tokens must never enter git, shell history, CI logs, or tickets.

---

## 1. Role Comparison Matrix

| Role | Capabilities | Required Keys & Custody | Bonding / Quorum Status (Today vs. Mainnet v1) | Volumes | Ports | API Credentials |
| --- | --- | --- | --- | --- | --- | --- |
| **Sync node** (follower) | Syncs Chain 888 from genesis, verifies blocks/state roots, serves local API, relays gossip/txs | Auto-generated P2P identity only (no consensus signing key) | **Today:** Permissionless, no bond required.<br>**Mainnet v1:** Same. | `node-data` (chain DB) | Outbound TCP `9000` only (inbound `9000` optional); API `8556` local/private | `WRFCOIN_READER_TOKEN` for `/addresses/*`, `/metrics`, `/network/peers/*`; never expose Operator token |
| **Bonded node** (snapshot / DA server) | Sync node + serves bonded snapshots/DA over P2P (`WRFCOIN_P2P_SERVE_BONDED_SNAPSHOTS`) | Dedicated P2P identity + snapshot server signing key (bound to `WRFCOIN_SERVICE_ID`) | **Today:** On-chain node bond required; inbound TCP `9000` + `WRFCOIN_P2P_EXTERNAL_ADDR` required.<br>**Mainnet v1:** Full node-share settlement & slashing active. | `node-data` + dedicated snapshot-signer volume | **Inbound TCP `9000` required**; API `8556` private/reverse-proxied | `WRFCOIN_READER_TOKEN` (+ private `WRFCOIN_OPERATOR_TOKEN` only for local admin receipt checks) |
| **External oracle attester** | Polls `/transactions/oracle/pending`, validates observations against an independent reference weather station, signs `OracleAttestation` txs | Dedicated ed25519 key in YubiKey (PIV) or SoftHSM **separate** from producer/snapshot/governance keys | **Today:** Must be seated in on-chain `oracle_set` via governance-signed `OracleRegistration` (`MAX_ORACLE_SET_SIZE = 256`, lowercase canonical hex, unique keys, `1 <= oracle_quorum <= oracle_set.len()`).<br>**Mainnet v1:** Multi-operator committee with dynamic BFT `2/3 + 1` quorum. | **`oracle-attester-data:/app/data` only** — never mount `node-data` | No inbound ports required (talks to co-located `http://wrfcoin-node:8556`) | Scoped `WRFCOIN_ORACLE_TOKEN` (`ApiRole::Oracle`); never give attester container `WRFCOIN_OPERATOR_TOKEN` |
| **External block producer** | Produces blocks in canonical `producer_id` turn order (`producer_turn_order_v1`), signs block headers & BFT finality votes (when `bft_finality_v1` activates) | Dedicated hardware-backed ed25519 key (PIV 9A / PKCS#11) + separate `0x` `payout_address` (decoupled per §R2) | **Today:** **Not yet open to outsiders.** `producer_set_change_v1` requires 90-day attester tenure (`ATTESTER_TENURE_SECS`), outsider share `< 1/3`, and a producer bond (`10 × NODE_BOND_UNITS`), but `producer_set_tx::producer_bond_units` currently returns `None` so every outsider seat is refused.<br>**Mainnet v1:** Open via governance-signed `producer_set_change_v1` once producer bonds ship. | `node-data` + HSM/PKCS#11 socket/volume (never share with attester) | **Inbound TCP `9000` required**; API `8556` strictly private | Separate `WRFCOIN_OPERATOR_TOKEN` kept off public ingress; `WRFCOIN_READER_TOKEN` for monitoring scrapes |

---

## 2. External Oracle Attester Onboarding Checklist

Copy [`.env.external-attester.example`](.env.external-attester.example) to a private host-only env file (mode `0600`, outside git). Do **not** copy an owner host's `.env` or reuse any owner token label.

1. **Co-locate a healthy Chain 888 node first.**
   - Verify your `wrfcoin-node` is synced and passes `/network/info` with genesis hash `0x553a3758386d9631037d7469686acb4a121ced81dcf5cde256e2d05667c5f332` and `peer_count >= 1`.
   - Confirm `GET /transactions/oracle/pending` responds using your scoped `WRFCOIN_ORACLE_TOKEN` (not `WRFCOIN_OPERATOR_TOKEN`).
   - Confirm `WRFCOIN_ORACLE_GOVERNANCE_PUBKEYS` matches [`ORACLE_GOVERNANCE_ALLOWLIST.md`](ORACLE_GOVERNANCE_ALLOWLIST.md) inside the running container process.

2. **Choose independent weather reference settings (never hardcode `KDLH`).**
   - Set `WRFCOIN_ATTESTER_NWS_STATION` deliberately to the ICAO reference station nearest your region (for example, `KORD`, `KBOS`, `KDEN`) or the explicit sentinel `PHYSICS_ONLY` for no-reference capped mode. Compose fails closed if empty or unset.
   - Align non-secret operational parameters with [`attester/attester-888.conf`](attester/attester-888.conf):
     - `WRFCOIN_ATTESTER_REFERENCE_MODE=shadow`
     - `WRFCOIN_ATTESTER_MAX_REFERENCE_KM=10`
     - `WRFCOIN_ATTESTER_POLL_SECS=5`
     - `WRFCOIN_ATTESTER_MAX_AGE_SECS=3600`
     - `WRFCOIN_ATTESTER_MAX_FUTURE_SKEW_SECS=300`
     - `WRFCOIN_ATTESTER_REFERENCE_MAX_PAIR_SECS=1800`

3. **Provision dedicated key custody (separate from all other roles).**
   - Choose a **unique** `WRFCOIN_ATTESTER_HSM_TOKEN_LABEL`, `WRFCOIN_ATTESTER_HSM_KEY_LABEL`, `WRFCOIN_ATTESTER_HSM_PUBKEY_LABEL`, `WRFCOIN_ATTESTER_HSM_PIN`, and (for SoftHSM) `WRFCOIN_ATTESTER_HSM_SO_PIN` (never `0000`).
   - **SoftHSM:** keep `WRFCOIN_ATTESTER_HSM_PROVISION=0` by default. Set it to `1` **only** during the attended key-generation step with profile `attester-softhsm`, then immediately revert to `0`.
   - **YubiKey / PC/SC:** layer [`docker-compose.oracle-attester-yubikey.pcsc.example.yml`](docker-compose.oracle-attester-yubikey.pcsc.example.yml) and set `WRFCOIN_PCSC_SOCKET_DIR`. Do not start `oracle-softhsm-init`.
   - Populate all three anti-reuse inventory variables with **verified public hex keys**:
     - `WRFCOIN_ATTESTER_FORBID_GOVERNANCE_PUBKEY`
     - `WRFCOIN_ATTESTER_FORBID_SNAPSHOT_PUBKEY`
     - `WRFCOIN_ATTESTER_FORBID_PRODUCER_PUBKEY`
   - Do **not** invent these values or derive them from private keys; the daemon refuses to start without them.

4. **Non-mutating preflight compose render check.**
   Pass your private host-only env file explicitly with `--env-file` and inspect **only** mount `source`/`target` pairs, environment **key** names, and the non-secret `WRFCOIN_ATTESTER_HSM_PROVISION` flag (never print tokens, PINs, or full `config` output):
   ```bash
   ENV_FILE=/path/to/private/external-attester.env
   docker compose \
     --env-file "$ENV_FILE" \
     -f docker-compose.testnet.yml \
     -f docker-compose.oracle-attester.yml \
     --profile attester config --format json \
     | python3 -c '
   import json, sys
   cfg = json.load(sys.stdin)
   svc = cfg["services"]["oracle-attester"]
   env = svc.get("environment") or {}
   mounts = [
       {"source": m.get("source"), "target": m.get("target")}
       for m in svc.get("volumes", [])
   ]
   print("services:", sorted(cfg.get("services", {})))
   print("mounts:", mounts)
   print("env_keys:", sorted(env.keys()))
   print("WRFCOIN_ATTESTER_HSM_PROVISION:", env.get("WRFCOIN_ATTESTER_HSM_PROVISION"))
   expected = [{"source": "oracle-attester-data", "target": "/app/data"}]
   if mounts != expected:
       raise SystemExit(f"REFUSED: oracle-attester must mount only {expected}, got {mounts}")
   '
   ```
   Confirm:
   - `oracle-attester` mounts **only** `oracle-attester-data` → `/app/data` (fails loudly if `node-data` or any other volume is mounted).
   - No software private-key env vars are injected.
   - `WRFCOIN_ATTESTER_HSM_PROVISION` is `0` before steady-state startup.

5. **Share only your public key & proof of possession for governance seating.**
   - Wait for the chain governance owner to submit and mine the `OracleRegistration` transaction carrying the full absolute `oracle_set` (canonical lowercase 64-char hex, unique decoded keys, `<= 256` entries) and valid `oracle_quorum`.
   - Run one dry activation cycle first with `WRFCOIN_ATTESTER_ONCE=1 docker compose ... run --rm --no-deps oracle-attester` (never `up`, which restarts in a loop), confirm logs show the expected public oracle id and chain identity `888/testnet`, then enable the long-running `attester` profile.

6. **Verify live admission.**
   - `GET /transactions/oracle/config` (with Reader token) lists your lowercase public key inside `oracle_set`.
   - `GET /transactions/oracle/status` shows pending commits reaching quorum without rising backlog.
   - Your peer converges on the same height and state root as the rest of the network.

---

## 3. External Block Producer Readiness Checklist

External block-producer seats are governed by `core4`'s `producer_set_change_v1` transaction flow (no manual genesis edits, no out-of-band env overrides):

1. **Current release gate (important):**
   - `producer_set_tx::producer_bond_units` currently returns `None` in `core4`, so **all outsider producer seats are refused** until the release that implements producer bonds (`PRODUCER_BOND_MIN_UNITS = 10 × NODE_BOND_UNITS`).
   - Outsider seats also require:
     - Strictly less than 1/3 of total seats (`3 × outsiders < members`).
     - At least 90 days of seated attester tenure (`ATTESTER_TENURE_SECS = 90 × 86_400`) measured against the carrying block's header timestamp.
     - Valid non-empty trimmed `producer_id`, unique on-curve ed25519 `public_key`, and canonical `0x` `payout_address` (enforced at mempool admission, block classification, and state apply after `core4` PR #468).

2. **Governance activation parameters:**
   - Every change is a full-replacement `ProducerSetChangeEnvelope` signed in the chain-bound V2 frame by a governance key from `schedule_extension_authority`.
   - Enforces a minimum lead time of `PRODUCER_SET_CHANGE_MIN_LEAD_BLOCKS = 512` blocks (one node epoch) between the carrying block and `effective_height`, and at most one change per block (`MAX_PRODUCER_SET_CHANGES_PER_BLOCK = 1`).
   - Turns follow canonical `producer_id` sort order (`h mod N`) with 60 s primary spacing and 60 s fallback step per rank.

3. **Hardware custody & pre-seating checks:**
   - Generate the producer signing key on dedicated hardware (PIV 9A / PKCS#11) completely separate from governance, snapshot, and attester keys.
   - Generate a separate coinbase `payout_address` (`0x` + 40 lowercase hex — **not** the `wrf...` string returned by `PublicKey::to_address()`).
   - Ensure inbound TCP `9000` is reachable and `WRFCOIN_P2P_EXTERNAL_ADDR` is explicitly set.

4. **Required observability before & after seating:**
   - `GET /node/sync/status`: `sync_status == "synced"`, `peer_count >= 1`, `p2p_sync.state` healthy (not `stalled` or `validation_halted`).
   - `GET /network/producers` (Reader token): confirms your `producer_id`, `public_key`, `payout_address`, `set_epoch`, `set_effective_height`, and `blocks_in_window`.
   - `GET /metrics` (Reader token): monitor:
     - `wrfcoin_chain_bft_finality_active` and `wrfcoin_chain_bft_finalized_height` (distinct from the probabilistic fallback floor)
     - `wrfcoin_consensus_validator_participation_rate`
     - `wrfcoin_bft_finality_votes_received_total` (deduplicated after `core4` PR #469)
     - `wrfcoin_bft_finality_certificates_emitted_total`

---

## 4. Security & DoS Guardrails

- **Role-separated API tokens:**
  - `WRFCOIN_READER_TOKEN`: read-only endpoints (`/metrics`, `/network/peers/*`, `/addresses/*`, `/transactions/oracle/config|status`).
  - `WRFCOIN_ORACLE_TOKEN`: attester submission and `/transactions/oracle/pending` only.
  - `WRFCOIN_OPERATOR_TOKEN`: admin endpoints (`/transactions/governance/*`, `/operator/partition-mode`, `/transactions/oracle/registrations`). **Never expose `WRFCOIN_OPERATOR_TOKEN` to the public internet or mount it into the attester container.**
- **Reverse-proxy & rate-limit posture (aligned with `core4` PR #470):**
  - Only set `WRFCOIN_TRUSTED_PROXY` to the exact IP(s) of your reverse proxy so untrusted callers cannot spoof `X-Forwarded-For` / `X-Real-IP`.
  - HTTP rate limits normalize native IPv6 clients to `/64` (and IPv4-mapped IPv6 to IPv4) and fail closed with HTTP `429` + `Retry-After` once `MAX_TRACKED_IPS` is full of live entries.
  - P2P inbound rate limits and verify budgets retain active windows across disconnect/reconnect flapping, check per-peer ceilings before the shared global `preauth_budget`, and canonicalize IPv4-mapped IPv6 addresses (`core4` PR #469 & #470).
- **Recommended alerts to wire up:**
  - Sync stall (`sync_status != "synced"` or `chain_last_block_age_secs >= 231` s on Chain 888).
  - Peer loss (`peer_count == 0`) or low outbound diversity.
  - Attester quorum lag (`commits_pending_quorum` monotonically growing) or repeated attester cycle errors.
  - BFT finality stall (once `bft_finality_v1` activates: `wrfcoin_chain_bft_last_advance_timestamp_seconds` not advancing or `validator_participation_rate` dropping below threshold).
  - High HTTP `429` rate or P2P `messages_rejected` spike.
- **Ceremony scale note:** `POST /transactions/oracle/registrations` carries O(N^2) absolute-set payloads under the 64 KiB JSON body cap (~20 oracles per ceremony batch ceiling today, below `MAX_ORACLE_SET_SIZE = 256`). Mid-chain single additions remain unaffected.
