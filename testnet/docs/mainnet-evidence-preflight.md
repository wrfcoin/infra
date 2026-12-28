# Mainnet v1 P0 Evidence Preflight (`testnet/scripts/mainnet_evidence_preflight.py`)

Offline, stdlib-only checker for the two P0 pre-launch gates documented in
[`docs/MAINNET_V1_DR_RUNBOOK.md`](../../docs/MAINNET_V1_DR_RUNBOOK.md):

- **P0 A — Release Identity Gate:** separate versioned Mainnet (`111`/`mainnet`)
  configuration outside `testnet/docker-compose.testnet.yml`, consistent
  `chain_id`, `network_id`, genesis hash (`WRFCOIN_GENESIS_HASH` across
  `node`/`follower`/`registrar`/`api` vs `MAINNET_GENESIS_HASH` in `mobile`),
  `block_one_hash`, `activations`, explicit `role` labels, and clean restart
  evidence across `node`, `follower`, and `api`.
- **P0 B — Live Pressure-Worker Receipt Gate:** supervised pressure-worker
  service with an absolute, non-world-accessible Unix socket, matching
  `WRFCOIN_PRESSURE_WORKER_PUBKEY` across `pressure_worker`, `api`, and
  `mobile`, cross-gate genesis agreement, monotonic end-to-end observation
  continuity (`submission` → `worker_receipt` → `inclusion` → `reveal` →
  `mobile_verification`), worker restart with a changed `instance_id`, and at
  least one non-duplicate post-restart retry served by the restarted instance.

## Usage

```sh
python3 testnet/scripts/mainnet_evidence_preflight.py BUNDLE.json \
  --max-age-seconds 3600 \
  [--as-of 2026-12-27T12:00:00Z] \
  [--format text|json] \
  [--fixture-mode]
```

Exit codes and verdicts:

- `0` with `VERDICT: READY_FOR_HUMAN_REVIEW`: structurally complete
  `live_candidate` bundle with zero findings. **Not acceptance, approval, or
  proof of live execution.**
- `0` with `VERDICT: FIXTURE_COMPLETE` (only with `--fixture-mode`): pure
  `synthetic` bundle with zero structural findings. **Not ready for human
  review, not proof, not acceptance.**
- `1` with `VERDICT: REFUSED` (or `REFUSED: <code>` on `stderr`): missing,
  inconsistent, stale, mixed-run, placeholder, reversed-timestamp, duplicate-retry,
  forbidden-field, or synthetic-as-proof evidence.

## Refused Conditions

- Missing gates, services, restart records, continuity stages, or post-restart
  retries.
- Inconsistent `chain_id`, `network_id`, genesis hash, `block_one_hash`,
  `activations`, `role`, `config_sha256`, `worker_pubkey`, or continuity digests.
- Stale evidence (`as_of - collected_at > --max-age-seconds`) or mixed `run_id`
  values across records.
- Placeholder/invalid digests (all-zero, repeated single hex character,
  placeholder words, `<...>` markers).
- Timestamp reversal (future timestamps, `after_timestamp < before_timestamp`,
  out-of-order continuity stages or retries).
- Duplicate retries (reused `attempt_id`, `idempotency_key`, `commit_id`,
  `work_hash`, `receipt_digest`, or `event_id`).
- Synthetic evidence in default mode, mixed synthetic markers inside
  `live_candidate` bundles, or self-certification keys (`claims_proof`,
  `approved`, `accepted`, `production_ready`).
- Secret, credential, signer-material, or station-identifier fields anywhere in
  the bundle, duplicate JSON keys, non-standard JSON constants, or symlinked
  input files.

## Boundaries and Undefined Policy Items

This checker does **not** define production policy and does **not** lift the
Mainnet v1 pre-launch hold. The following remain undefined in
`docs/MAINNET_V1_DR_RUNBOOK.md` and require human/owner decisions:

- Approved Chain 111 activation names and heights.
- Canonical Mainnet Compose file path outside `testnet/docker-compose.testnet.yml`.
- Production freshness window (supplied explicitly via `--max-age-seconds`).
- Real Chain 111 genesis hash, block-one hash, `WRFCOIN_PRESSURE_WORKER_PUBKEY`,
  pinned image digests, and volume scope.
- Cryptographic verification of Ed25519 receipts, release signatures, HSM
  custody, live socket permissions, and physical disaster-recovery rehearsals.
- The local schema `wrfcoin-mainnet-evidence-preflight/1` is an offline input
  contract for this tool only, not a production sign-off standard.
