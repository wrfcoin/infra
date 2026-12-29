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

### Chain 111 Recovery Overlay & Co-Restored Files (`mainnet/compose.recovery.yml` — RENDER-ONLY / HOLD)

> **Important:** The testnet (`888`) commands in sections 1, 3, and 4 above are **reference only** — do **not** run them as Chain 111 steps. Auxiliary services (`wrfcoin-backend`, `wrfcoin-station-registrar`, `wrfcoin-bond-admission`) are **disabled** (`deploy.replicas: 0`) under this recovery overlay, so the Post-Restore Checklist below applies to a full stack, not to an isolated recovery render.

**HOLD.** Only the owner may authorize an isolated rehearsal, in writing, on a disposable copy after the checks below. No real recovery start, producer signing, voting or proposals are authorized. P2P has its own transport identity.

#### Image and reviewed record

On the authorized build host use pinned sibling checkouts `core4/` and `infra/` from their parent directory. Set CORE_COMMIT and INFRA_COMMIT to the approved full revisions and IMAGE to a candidate repository tag. Use a fresh workspace and keep the metadata file with the build evidence.

```bash
set -euo pipefail
ctx=$(mktemp -d)
git -C core4 archive --prefix=core4/ "${CORE_COMMIT:?}" | tar -x -C "$ctx"
git -C infra archive --prefix=infra/ "${INFRA_COMMIT:?}" | tar -x -C "$ctx"
cp "$ctx/infra/testnet/workspace.dockerignore" "$ctx/.dockerignore"
features=full-mining,p2p,hsm,upgrade-notice-fetch,local-proposal-reservation,pin-rejection-fence,share-block-slots
docker buildx build --platform linux/amd64 --target recovery --load --provenance=false \
  --build-arg "CARGO_FEATURES=$features" --build-arg "WRFCOIN_BUILD_REVISION=$CORE_COMMIT" \
  --metadata-file recovery-build.json -t "${IMAGE:?}" -f "$ctx/infra/infra/docker/Dockerfile.core" "$ctx"
```

Record the build metadata digest and image ID separately. Obtain the immutable repository digest and node SHA-256 from the approved release handoff and the shim SHA-256 from the reviewed infra tree. The authorized image custodian must preload that exact digest on the operator host. Stop if no matching RepoDigest is available. A local tag alone is insufficient.

Use a local rootful Linux Docker host without UID remapping, Python 3.11+ and Compose 2.24.4+. Run from the reviewed infra root with host access to Docker and volume metadata. `MAINNET_BASE` is an **operator-supplied**, separately reviewed, self-contained four-service Mainnet Compose base file (not supplied by [`mainnet/rehearsal/README.md`](../mainnet/rehearsal/README.md) or checked into `infra` today), with no external includes or environment files. Prepare a separate directory owned by 1001:1001 mode 0500 or 0700 with only `wrfcoin_recovery_reader_token` and `wrfcoin_recovery_storage_key`, regular 0400 files owned by 1001:1001. Never put their contents in a record.

For each path review one JSON file. Use absolute canonical paths and lowercase SHA-256 hex. Required fields are
- `purpose` and `RECOVERY_VOLUME` as paired below, `RECOVERY_NODE_IMAGE` (repository@sha256:digest), `image_id` (sha256:ID), `node_sha256`, `shim_sha256`, `features` (the exact string above), `compose_min` (e.g. "2.24.4").
- `MAINNET_GENESIS_HASH` (actual block-one hash), `BLOCK_ONE_FILE` and `block_one_file_sha256` for the independently verified JSON, `WRFCOIN_PRESSURE_WORKER_PUBKEY`, `PRESSURE_GID` (string), `RECOVERY_P2P_BOOTSTRAP` (approved peer list) and `RECOVERY_SECRETS_DIR`.
- `mainnet_base` (MAINNET_BASE), `inventory` and `restored_baseline` each use `{"path":"/absolute/file","sha256":"..." }`. The latter two files use `{"block_one_hash":"...","verified":true,"files":{"path":"sha256", "...":"..."}}`. Inventory keys are absolute preserved-copy paths, baseline keys are relative to the volume root. Only mark verified after checking every file and its origin. Stop on unresolved evidence.

#### Procedure

1. **Stop and fence every writer and scheduled signer for the key:**
   - Stop every container, service, timer, cron job, backup job, and second host configured with this producer key.
   - Confirm exclusive custody: no process or host can write to the volume, sign with the key, or restart automatically.
2. **Inventory and preserve EVERY surviving local copy (before restoring anything):**
   - Find and copy read-only to evidence storage **every** surviving local `bft_high_water.json` and `bft_high_water.proposal.json` (plus any sidecar or backup copy), **regardless of height, age, or readability**.
   - Record each copy's exact path, timestamp, and SHA-256 hash — or an explicit `UNREADABLE` error if it cannot be read — in a dated inventory list. Do **not** skip older, same-height, or malformed files. Mark every file whose height or digest cannot be read with certainty as `UNRESOLVED`; it stays on the list until it is resolved.
   - Keep `WRFCOIN_PIN_FENCE_FILE` **outside** any DB restore. Never recreate an empty PIN marker file to re-enter signing.
3. **Restore separately into the isolated volume:**
   - **A. Rehearsal** uses `purpose=rehearsal` and `wrfcoin_mainnet_111_rehearsal_data`, a disposable copy with separate custody and no producer keys. Never use the fenced destination here.
   - **B. Real recovery** uses `purpose=recovery` and `wrfcoin_mainnet_111_recovery_data`. Keep it offline and fenced. This first restore into the separate volume is the only write allowed after step 2 until clearance. Never copy rehearsal changes back.
   - For either path, restore into an existing dedicated local volume. Record every regular file and its SHA-256, including nonempty `wrfcoin.redb`, `bft_high_water.json` and `bft_high_water.proposal.json`. Use 1001:1001 with directory 0700 and DB 0600. Only the separate P2P `peer_identity.key` may be present as a key file, 0400 or 0600. Require local-proposal-reservation.
4. **Run DB and identity checks on the restored volume:** run three separate checks and record what cannot be checked yet:
   - **(a) Restored DB file SHA-256:** set `RESTORED_DIR` to the verified mount point of the existing volume for this path (do not create or mount a volume for this check), then compare `sha256sum -- "${RESTORED_DIR:?}/wrfcoin.redb"` against `files["wrfcoin.redb"]` in `restored_baseline` **and** against the trusted Chain 111 backup manifest's recorded `wrfcoin.redb` SHA-256 field (no Chain 111 backup-manifest schema exists in `infra` yet; record the exact manifest name and field in step 2).
   - **(b) Block-one JSON file SHA-256:** compare `sha256sum -- "${BLOCK_ONE_FILE:?}"` against `block_one_file_sha256` in the reviewed JSON record. This verifies file bytes only, not the canonical block hash.
   - **(c) Canonical block-one hash (offline `core4` CLI):** run the supported offline CLI command (requires a subcommand in addition to both flags per `core4` `tools/cli/WrfcoinCLI/src/main.rs:146-162,426-428` and `commands/mainnet_keys.rs:24-47`):
     ```bash
     wrfcoin --mainnet-block-one "$BLOCK_ONE_FILE" --mainnet-block-hash "$MAINNET_GENESIS_HASH" config
     ```
     Success: exits `0`, which happens only after verifying `height == 1`, `chain_id == "111"`, `network_id == "mainnet"`, the canonical V2 block hash, and `mainnet::validate_genesis`. Failure: non-zero exit (for example `mainnet block does not match the independent hash`, parse error, or invalid genesis metadata).
   - **Internal DB identity without starting a signer (missing evidence today):** no approved standalone identity report exists today that reads `chain_id`, `network_id`, block-one hash, or tip height directly from `wrfcoin.redb` without starting a node. Record this check as missing evidence until a dedicated read-only inspector exists or an isolated non-signing rehearsal node reads `/network/info`.
   - The preflight checks file hashes, restricted top-level names, and record agreement, not internal DB state. Confirm no other writer or automatic restart.
5. **Run the preflight** on the reviewed file for this path. Type YES only for local inspection, creation of a stopped mount-free container, copying files for host hashing, its removal and offline render. No image program runs. Stop on any refusal.
   ```bash
   python3 -IB mainnet/recovery_preflight.py /absolute/reviewed.json
   ```
6. **HOLD — stop here.** Require `OK RENDER_ONLY HOLD`. For A only, the owner may then separately authorize one isolated follow-only rehearsal on the disposable copy. Record the result and discard the copy. For B require that rehearsal evidence and rerun preflight immediately before reconciliation and clearance. No real start is approved by this guide.

**Mandatory reconciliation for B before leaving `WRFCOIN_SYNC_ONLY=1`:**
- **Rule:** A restored producer stays in `WRFCOIN_SYNC_ONLY=1` (follow-only; no producer signing, voting, or proposals) until the **owner** reconciles it against **every copy listed in the step 2 inventory** **and** the **independent source**: a host or read-only archive that was NOT restored and never rolled back. The owner then records written clearance.
- **Inventory equality check:** At clearance, the list of reconciled **local** records **must equal the step 2 inventory** (matched by path and SHA-256 hash), and the restored volume must equal the restored baseline from step 3. The independent source is compared in addition. After any new signing activity, any change to an inventoried file or to the evidence, or any unexplained change to the restored volume, **stop and restart reconciliation** from step 1.
- **What must be compared (exact values from restored volume, every inventoried local copy, and the independent source):**
  - `chain_id` (`111`), `network_id` (`mainnet`), and actual **block-one hash** (`genesis_hash`).
  - Latest common **block height**, **tip hash**, and **state root**.
  - Highest **BFT vote height AND block hash** for this producer key (`bft_high_water.json` across the restored volume, every inventoried local copy, and the independent source).
  - Highest **proposal height AND signing digest** for this producer key (`bft_high_water.proposal.json` across the restored volume, every inventoried local copy — including any unpublished, interrupted, or ambiguous signing attempt — and the independent source).
  - **`WRFCOIN_PIN_FENCE_FILE` state** on the host (present, regular file, zero bytes; no unresolved PIN rejection).
  - **Exclusive custody check:** confirm no second process, container, or host is running or scheduled with this producer key.
- **STOP and restart reconciliation conditions (keep `WRFCOIN_SYNC_ONLY=1`, do not sign):**
  - Any difference in `chain_id`, `network_id`, block-one hash, tip hash, or state root at a common height.
  - Any **same-height different hash or digest** between any two of: the restored volume, any inventoried copy, and the independent source.
  - Any **higher vote or proposal record** on any inventoried copy or the independent source than the restored record.
  - Any **missing, unreadable, malformed, unverified, or `UNRESOLVED` record**, or any discrepancy between the reconciled list and the step 2 inventory.
  - Any **new signing activity, changed inventoried file or evidence, or unexplained change to the restored volume** after step 2 (only the initial restore into B is permitted before clearance).
  - Any missing/nonempty `WRFCOIN_PIN_FENCE_FILE`, missing record from the independent source, or unconfirmed exclusive custody.
- **Owner clearance (dated written sign-off before supervised restart):** exact restored host/key label (no secrets, serials, or PINs), UTC timestamp, full step 2 inventory hash list, restored baseline and independent source used, exact compared values, clean PIN fence and exclusive custody confirmation, and authorization to exit `WRFCOIN_SYNC_ONLY=1` for **one** supervised producer start.
- **Who may clear the hold:** Only the **owner**. **Mainnet v1 recovery remains BLOCKED (HOLD).**

### Post-Restore / Post-Rollback Checklist (full stack only — aux services are disabled in recovery)
- [ ] All containers healthy (`docker compose ps` and `/readyz` semantic health check green).
- [ ] Restored tip hash at pre-backup height matches the recorded hash.
- [ ] PostgreSQL table count and latest indexed block match chain height.
- [ ] Redis healthy and cache/queue state recovered.
- [ ] Side-location backup volumes retained until operator explicitly approves reclamation.
- [ ] Secret rotation triggered via [`vault-secret-rotation.md`](vault-secret-rotation.md) if `.env` or host exposure was involved.

---

## 5. Human / CI Verification Boundary

The checks above cover static syntax, script contracts, and documented procedure alignment in `infra`. **Physical backup/restore rehearsal, oracle HSM failover, and full P0 A / P0 B verification on a live Chain 111 stack have not been executed here and remain mandatory Human / CI gates before any public Mainnet v1 launch.**
