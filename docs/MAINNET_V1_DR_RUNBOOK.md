# Mainnet v1 Incident & Disaster Recovery Runbook

> **Status: PRE-LAUNCH HOLD — Mainnet (Chain 111) recovery BLOCKED.** This runbook consolidates existing **testnet (`888`)** `infra` operational playbooks and pre-launch gates for Mainnet v1 (`chain 111`). It does **not** certify Mainnet deployment readiness. **Mainnet recovery operations remain BLOCKED pending validated Chain 111 inputs, image references, and volume scope.** Physical backup/restore rehearsal, oracle ceremony execution, and live observation intake rehearsal on a live Chain 111 stack remain **Human / CI gates**.

Related canonical **testnet (`888`)** references (do not duplicate procedures here; do not run unmodified against Chain 111):
- Launch checklist: [`../testnet/LAUNCH_READINESS_CHECKLIST.md`](../testnet/LAUNCH_READINESS_CHECKLIST.md)
- Oracle attester cutover: [`../testnet/ORACLE_ATTESTER_CUTOVER.md`](../testnet/ORACLE_ATTESTER_CUTOVER.md)
- Backup & restore drill: [`../testnet/RESTORE_DRILL.md`](../testnet/RESTORE_DRILL.md)
- PostgreSQL PITR: [`../testnet/POSTGRES_PITR_RUNBOOK.md`](../testnet/POSTGRES_PITR_RUNBOOK.md)
- Secret rotation: [`vault-secret-rotation.md`](vault-secret-rotation.md)

---

## 1. Pre-Launch Pass/Fail Gates

Do **not** open public Chain 111 traffic until **every** gate below reports `PASS`:

1. **Release Identity Gate (P0 A):**
   - Separate versioned Mainnet (`111`/`mainnet`) configuration exists outside `testnet/docker-compose.testnet.yml`.
   - Rendered configuration agrees on `chain_id`, `network_id`, genesis hash (`WRFCOIN_GENESIS_HASH` in API vs `MAINNET_GENESIS_HASH` in mobile release record), and activation heights across node, follower, registrar, and API.
   - Clean restart of node + independent follower + API yields the exact same block-one hash.
2. **Live Pressure-Worker Receipt Gate (P0 B):**
   - Supervised pressure-worker service and Unix socket mount are configured with the release `WRFCOIN_PRESSURE_WORKER_PUBKEY` matching API and mobile.
   - One live observation is rehearsed end-to-end (submission → worker receipt → inclusion → reveal → mobile verification), including worker restart and retry.
3. **Environment, Image, Seed & P2P Preflight:**
   - `bash testnet/scripts/deploy-hygiene-preflight.sh`
   - `bash testnet/scripts/validate-runtime-image.sh --profile public-release --image "$WRFCOIN_TESTNET_RUNTIME_IMAGE"`
   - `bash testnet/check-seeds.sh`
   - `bash testnet/check-p2p-external-addr.sh --require "$WRFCOIN_P2P_EXTERNAL_ADDR"` (portable across Linux `timeout`, Homebrew `gtimeout`, and stock macOS `python3` fallback; note that the `python3` `socket.create_connection` timeout applies per connection attempt and leaves DNS resolution outside the deadline)
   - `bash testnet/check-env-completeness.sh` (testnet helper; verify `.env` mode `0600` and no stray `.env.bak*`)
4. **Testnet (`888`) Readiness Gate & Alert Delivery (reference only — not a Chain 111 gate):**
   - `bash testnet/scripts/alert-delivery-canary.sh` on each node host within 5 minutes of snapshot collection.
   - `bash testnet/scripts/deploy-status-snapshot.sh` followed by `bash testnet/scripts/launch-readiness-gate.sh --n5 <n5-snapshot.json> --desktop <desktop-snapshot.json>` — this script **requires `--n5` and `--desktop` snapshots and evaluates a testnet (`888`) schema**. Do **not** treat it as a Chain 111 readiness gate until a validated Mainnet schema and snapshot inputs exist.
5. **Cross-Repo Boundary Check:**
   - `core4` long-duration soak/replay gates, independent external audit sign-off, and Windows code-signing certificates are tracked as separate owner gates.

---

## 2. Oracle Outage / Quorum Drop Playbook

**Trigger:** Contributions stop finalizing while block production continues, or `oracle-attester` alerts fire. A registered 2-of-3 quorum loses finality when fewer than **2 distinct registered public keys** remain online. Two processes sharing one key do **not** satisfy quorum.

1. **Triage (read-only):**
   - Check `/network/info`, `/node/resources`, and oracle status endpoints on the reference node.
   - Confirm whether the outage is host-side (process/container/USB token), network-side (RPC/seed reachability), or reference-data side (`WRFCOIN_ATTESTER_NWS_STATION` / `PHYSICS_ONLY` mode).
2. **Verify custody invariants before restart:**
   - Follow Phase 0 of [`../testnet/ORACLE_ATTESTER_CUTOVER.md`](../testnet/ORACLE_ATTESTER_CUTOVER.md).
   - Never substitute a software key, never mount `node-data` into `oracle-attester`, and never log HSM PINs or private keys.
3. **Recovery:**
   - Restart only the degraded host's `oracle-attester` (and `oracle-softhsm-init` if token re-init is required).
   - Confirm **two distinct registered public keys** submit accepted attestations for a genuine observation before declaring quorum restored.
4. **Escalation:**
   - If hardware token loss forces an epoch re-key or oracle-set change, stop and escalate to the owner for the governed key ceremony.

---

## 3. Finality Stall / Peer Partition Playbook

**Trigger:** `wrfcoin_chain_height` stops advancing, `/node/resources` reports `stalled`, `wrfcoin_state_divergence_total > 0`, or peer count drops to `0`.

1. **Freeze promotion & capture evidence:**
   - Capture node height, tip hash, peer count, running image ID, genesis hash, and state root from every participating node before restarting anything.
   - Save targeted node logs for fork/reorg/validation/panic inspection.
2. **Diagnose partition vs. stall:**
   - Validate seed configuration parity: `bash testnet/check-seeds.sh`.
   - Validate each advertising node's reachable address: `bash testnet/check-p2p-external-addr.sh --require "$WRFCOIN_P2P_EXTERNAL_ADDR"`.
   - Compare `chain_id`, `network_id`, genesis hash, and running binary/image ID across all nodes. A mixed fleet across a fail-closed wire change will partition (see note in [`../testnet/docker-compose.image-rollback.yml`](../testnet/docker-compose.image-rollback.yml)).
3. **Contain divergence:**
   - If `wrfcoin_state_divergence_total > 0`, **do not** blindly restart or wipe volumes. Isolate the diverging node, preserve its volume snapshot for forensic replay, and verify which tip matches the canonical genesis + quorum attestations.
4. **Rollback if caused by a bad deploy (testnet reference vs. Chain 111):**
   - On **testnet (`888`)**, [`../testnet/docker-compose.image-rollback.yml`](../testnet/docker-compose.image-rollback.yml) explicitly selects `wrfcoin/native-chain:testnet-rollback` (`pull_policy: never`). Apply it atomically across all coordinated testnet nodes so the fleet stays version-matched.
   - On **Mainnet (`111`)**, rollback is **BLOCKED** until a Chain 111 rollback compose overlay and pinned Mainnet image reference are defined and reviewed. Do **not** apply the `testnet-rollback` override to Chain 111.
   - After any approved rollback, confirm `wrfcoin_chain_height` resumes advancing and `wrfcoin_state_divergence_total == 0`.

---

## 4. Backup, Restore Verification & Rollback Checklist

### Routine Backups
- Node/stack backup script: [`../testnet/backup.sh`](../testnet/backup.sh) (produces Postgres dumps, blockchain snapshot/tarball, Redis RDB).
- PostgreSQL base backup + WAL PITR: [`../testnet/scripts/pg-basebackup.sh`](../testnet/scripts/pg-basebackup.sh) and [`../testnet/scripts/pg-restore-pitr.sh`](../testnet/scripts/pg-restore-pitr.sh); see [`../testnet/POSTGRES_PITR_RUNBOOK.md`](../testnet/POSTGRES_PITR_RUNBOOK.md).

### Restore Verification Procedure (testnet `888` defaults — Chain 111 BLOCKED)
- Manual drill checklist (testnet): [`../testnet/RESTORE_DRILL.md`](../testnet/RESTORE_DRILL.md).
- Automated end-to-end verification script (testnet): [`../testnet/scripts/backup-restore-verification.sh`](../testnet/scripts/backup-restore-verification.sh)
  - **Scope caveat:** defaults to `testnet/docker-compose.testnet.yml` and testnet volume paths/names. **Mainnet (`111`) backup/restore verification is BLOCKED** until validated Chain 111 Compose inputs, image references, and volume scope are defined.
  - Requires explicit `--i-understand` (or `I_UNDERSTAND=1`).
  - Records pre-backup height, tip hash, and state root; runs `backup.sh`; **moves** (never deletes) existing volumes to a timestamped side location; restores; waits for `/readyz`; asserts restored chain hash consistency.
  - On failure, leaves side-location volumes untouched and prints emergency rollback commands.

### Post-Restore / Post-Rollback Checklist
- [ ] All containers healthy (`docker compose ps` and `/readyz` semantic health check green).
- [ ] Restored tip hash at pre-backup height matches the recorded hash.
- [ ] PostgreSQL table count and latest indexed block match chain height.
- [ ] Redis healthy and cache/queue state recovered.
- [ ] Side-location backup volumes retained until operator explicitly approves reclamation.
- [ ] Secret rotation triggered via [`vault-secret-rotation.md`](vault-secret-rotation.md) if `.env` or host exposure was involved.

---

## 5. Human / CI Verification Boundary

The checks above cover static syntax, script contracts, and documented procedure alignment in `infra`. **Physical backup/restore rehearsal, oracle HSM failover, and full P0 A / P0 B verification on a live Chain 111 stack have not been executed here and remain mandatory Human / CI gates before any public Mainnet v1 launch.**
