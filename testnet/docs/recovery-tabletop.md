# Recovery Tabletop Model & Operator Checklist

Offline tabletop model for the incident scenarios in
[`docs/MAINNET_V1_DR_RUNBOOK.md`](../../docs/MAINNET_V1_DR_RUNBOOK.md). No live
commands, network calls, containers, keys, or volumes are touched. Mainnet v1
(`chain 111`) remains on **HOLD**, and approved topology is preserved unchanged.

Run locally:

```sh
python3 testnet/scripts/recovery_tabletop.py \
  testnet/fixtures/recovery-tabletop-scenarios.json
python3 scripts/tests/test_recovery_tabletop.py -v
```

## Exact Quorum Thresholds (verified against core4 source)

| Mechanism | Formula | 3 equal-weight seats | 4 equal-weight seats |
|---|---|---|---|
| BFT finality | `accumulated * 3 > total * 2` (`required = floor(total * 2 / 3) + 1`) | `201/300` (**3 of 3**; 2 of 3 stalls) | `267/400` (**3 of 4**; tolerates 1 loss) |
| Oracle quorum (`N >= 3`, active from height `0`) | `max(2, floor(N * 2 / 3) + 1)` | **3 of 3** (2 distinct keys stalls) | **3 of 4** (tolerates 1 loss) |

Duplicate processes sharing a single key always count as **1** distinct seat or
oracle identity. Continued block production **never** implies finalized
progress or oracle quorum health.

> **Runbook reconciliation note:** `docs/MAINNET_V1_DR_RUNBOOK.md` currently
> mentions a "2-of-3" quorum threshold. Under core4's strict `> 2/3` BFT and
> `compute_oracle_quorum(3) == 3` formulas, a 3-seat set requires **all 3**
> distinct seats for both BFT finality and oracle quorum. Confirm intended
> operational wording and seat-count policy before lifting any launch hold.

## Modelled Core4 Code Behavior vs. Conservative Operator Recommendations

### Modelled Core4 code behavior (`bft_high_water.rs` and `launch_api/main.rs`)

- On `NodeRole::Producing`, `bft_recovery_fenced(tip)` reconciles local and
  external `bft_high_water.json` records:
  - Missing external record on an enrolled database, corrupt/symlinked record,
    height `0`, or conflicting same-height hashes **refuse producer startup**.
  - When `local == Some(highest)`, the fence stays closed while `tip < height`
    (local votes ahead of tip count).
  - When external leads local history (`local != Some(highest)`), the fence
    stays closed while **`tip <= height`** (including equality!).
  - When `tip > height` on an external-only high-water mark, the fence stays
    closed unless the archived block at `height` matches `highest.block_hash`.
- A process that starts fenced (`effective_role = "sync_only"`, status
  `bft_recovery_fenced`) is **not** authorized to produce and keeps signing
  disabled. Even when the storage guard does not fence startup, DR recovery
  never authorizes signing without separate human approval.
- Under explicit `WRFCOIN_SYNC_ONLY=1`, Core4 skips `bft_recovery_fenced` and
  `META_BFT_LAST_VOTED` lookup (`bft_vote_at_boot`), so read-only sync-only
  startup ignores unusable signing history while signing remains disabled.

### Conservative operator recommendations (separate from code behavior)

- For `corrupt`, `symlink`, or `conflicting_same_height_hash` records, **do not**
  start even a sync-only process against the original storage. Clone/isolate
  the volumes for forensic inspection first.
- Keep signing disabled and never copy signing credentials into recovery
  environments, even if `bft_recovery_fenced` returns `false`.
- Confirm scope, hold, and independent approval before any re-entry.

## Concise Operator Checklist (no live commands)

1. **Confirm scope & hold:** verify network ID, chain ID, genesis/block-one hash,
   epoch, approved topology, and active launch hold before taking any action.
2. **Fence signing first:** keep signing disabled during every recovery step;
   confirm the original producer cannot run concurrently and has no auto-restart
   path active.
3. **Separate production from finality:** do not declare recovery from advancing
   block height alone; check BFT finalized height and distinct participating
   oracle keys against the thresholds above.
4. **Refuse mixed identities:** treat wrong `chain_id`, `network_id`,
   `genesis_hash`, `epoch`, `validator_set_hash`, unregistered oracle keys, and
   duplicate-key processes as rejected/stalled, not partial quorum.
5. **Handle mixed binary rollouts atomically:** if any node lacks a scheduled
   activation at height `H`, expect it to stop cleanly at `H - 1` (exit code
   `70`, volume intact; rollback refusal exit code `71`). Do not force an
   unsupported binary past `H`.
6. **Protect `bft_high_water.json` separately from `redb` backups:** on an
   enrolled database, missing, corrupt, symlinked, or conflicting same-height
   vote records refuse producer startup. Treat a fenced startup
   (`bft_recovery_fenced`) as non-producing observation, not authorization to
   produce.
7. **Require independent approval before re-entry:** verify prior vote/proposal
   and finalized commitments at the same height, preserve evidence, and obtain
   separate human sign-off before re-enabling any signer.

## What This Model Does Not Demonstrate

These checks are offline arithmetic and state-transition models over synthetic
inputs. They do **not** demonstrate:

- real outages or network partitions,
- physical backup/restore or host replacement,
- cryptographic signatures or HSM custody,
- hardware device receipts,
- externally measured availability, or
- live network execution or Mainnet launch readiness.
