# N5 heartbeat: LEAD deployment runbook

This is source and local-test evidence only. No host inspection, deployment,
node-image rebuild, chain submission, merge, or runtime cadence observation was
performed by this lane. Deploy only after both PRs have been reviewed.

Collector code is owned by core4. Companion collector head:
`de83205cbb572630f6b4f5ced0f85aa000bd1739`. Its base is
`29c698504` and its changes are confined to the shared Ambient pipeline and
its inclusion tests. The base has no `tests/security` or `tests/utils` delta
against node pin `355ae7a3`; this does not establish the live collector revision.

At infra `c9badeec`, single-collector mounts are
`${CORE4_PATH:-<repo-root>/core4}/tests/{security,utils}`;
multi-collector mounts are
`${MULTI_COLLECTOR_CORE4:-<repo-root>/core4}/tests/{security,utils}`.
These bind mounts select a host tree, not the node image's revision. Per LEAD,
the live source is `<repo-root>/core4`; its SHA is **UNKNOWN** to
this lane because host inspection is prohibited. The new overlay's
`COLLECTOR_CORE4_PATH` replaces only those two mounts in each collector.
Existing default mounts, commands, roster and state volumes remain intact.

## Preflight and stage (LEAD on CT101 only)

1. Record actual script mount sources without inspecting container environment:

   ```sh
   docker inspect wrfcoin-testnet-weather-collector wrfcoin-testnet-weather-collector-multi --format '{{.Name}}{{range .Mounts}}{{if or (eq .Destination "/app/tests/security") (eq .Destination "/app/tests/utils")}} {{.Source}} -> {{.Destination}}{{end}}{{end}}'
   git -C <repo-root>/core4 rev-parse HEAD
   git -C <repo-root>/core4 status --short -- tests/security tests/utils
   ```

   Resolve each actual mounted source separately if paths differ. Stop if the
   revision cannot be established, or those source directories are dirty.
   Record the current infra revision and complete live Compose file list too.
   Confirm both collectors' existing pending state, signing identity and
   watermarks are on their dedicated persistent volumes; do not recreate a
   collector with state only in its writable container layer.

2. Fetch the reviewed collector head and establish that all other collector
   source matches the mounted tree before selecting the new release directory:

   ```sh
   COLLECTOR_SHA=de83205cbb572630f6b4f5ced0f85aa000bd1739
   git -C <repo-root>/core4 fetch origin "$COLLECTOR_SHA"
   git -C <repo-root>/core4 diff --quiet HEAD 29c698504 -- tests/security tests/utils
   # STOP if the preceding command is nonzero; reconcile the collector base first.
   git -C <repo-root>/core4 worktree add --detach "<repo-root>/releases/core4-collector-$COLLECTOR_SHA" "$COLLECTOR_SHA"
   ```

   Repeat the source comparison against the multi collector's actual base if
   different. Do not switch `CORE4_PATH`, modify the existing core4 checkout,
   or rebuild/recreate the node. Use the reviewed infra head to stage ONLY
   `testnet/docker-compose.block-heartbeat.yml` and
   `testnet/services/block-heartbeat/` into the existing deployment's infra
   tree; the daemon's read-only bind mount is `./services/block-heartbeat`,
   relative to the Compose project directory (`testnet/`), so it always runs
   the code beside the compose file it was rendered from. Fetch/archive
   or copy these exact paths from the reviewed infra release, rather than
   replacing the live Compose chain with a different stack.

   ```sh
   INFRA_HEARTBEAT_SHA=REPLACE_WITH_REVIEWED_INFRA_FULL_HEAD
   git -C <repo-root>/infra fetch origin "$INFRA_HEARTBEAT_SHA"
   git -C <repo-root>/infra archive "$INFRA_HEARTBEAT_SHA" \
     testnet/docker-compose.block-heartbeat.yml testnet/services/block-heartbeat \
     | tar -x -C <repo-root>/infra
   ```

   Select the full reviewed SHA from the infra PR; do not substitute a moving
   branch name. These are newly added paths. Record their source SHA in the
   deployment receipt. The existing node and other Compose services are not
   recreated by the service-specific commands below.

3. In the existing CT101 `.env`, add these non-secret settings (retain existing
   operator-token wiring by NAME; no new credential is required):

   ```dotenv
   BLOCK_HEARTBEAT_INTERVAL_SECONDS=77
   COLLECTOR_CORE4_PATH=<repo-root>/releases/core4-collector-de83205cbb572630f6b4f5ced0f85aa000bd1739
   WEATHER_COLLECTOR_MINE=true
   WEATHER_COLLECTOR_MULTI_MINE=true
   ```

   Add `block-heartbeat-n5` to enabled profiles. Add
   `docker-compose.block-heartbeat.yml` LAST to the existing Compose chain.
   The following function shows the supplied three-file N5 base; preserve any
   additional live overlays in their existing order BEFORE the new overlay:

   ```sh
   cd <repo-root>/infra/testnet
   dc() {
     docker compose --env-file .env --profile collector --profile block-heartbeat-n5 \
       -f docker-compose.testnet.yml -f docker-compose.override.yml \
       -f docker-compose.cut-miner.yml -f docker-compose.block-heartbeat.yml "$@"
   }
   dc config --quiet
   dc up -d --no-deps block-heartbeat
   dc ps block-heartbeat
   ```

   Wait for heartbeat health and successful height/status logs. This healthcheck
   needs a recent successful production, not merely a running PID. 503/partition
   and network failures back off; persistent refusal becomes unhealthy.

4. Set `WEATHER_COLLECTOR_MINE=false` in `.env`, then:

   ```sh
   dc up -d --no-deps --force-recreate weather-collector
   dc exec -T weather-collector node -e 'const p=require("/app/tests/security/lib/ambient-pipeline.cjs");if(p.collectorMineEnabled())process.exit(1)'
   ```

   Observe commit inclusion, reveal inclusion and the existing
   `pending_reconciliation`/finalization outcomes. Then set
   `WEATHER_COLLECTOR_MULTI_MINE=false` and run the corresponding two commands
   for `weather-collector-multi`. Keep all identity, roster, state, command and
   registration settings unchanged. Two temporary producers during this
   transition are expected; cadence verification starts after BOTH switches.

5. Wait at least 16 minutes after the second switch, then sample the latest
   twelve block timestamps (13 GETs total; no retries). Run inside the heartbeat
   container, so auth stays in its environment and never appears in argv:

   ```sh
   dc exec -T block-heartbeat node - <<'JS'
   (async () => {
     const base='http://wrfcoin-node:8556';
     async function get(path) {
       const response=await fetch(base+path,{headers:{Authorization:'Bearer '+process.env.WRFCOIN_OPERATOR_TOKEN},signal:AbortSignal.timeout(10000)});
       if(!response.ok)throw Error('sample HTTP '+response.status);
       const value=await response.json();return value.data||value;
     }
     const tip=(await get('/blockchain')).height;
     if(!Number.isSafeInteger(tip)||tip<12)throw Error('invalid height');
     let prior;
     for(let height=tip-11;height<=tip;height++) {
       const block=await get('/chain/block/'+height);
       const timestamp=Date.parse(block.timestamp)/1000;
       if(!Number.isFinite(timestamp)||block.height!==height)throw Error('invalid block');
       const gap=prior===undefined?null:timestamp-prior;
       console.log(JSON.stringify({height,gap_seconds:gap}));
       if(gap!==null&&Math.abs(gap-77)>10)throw Error('cadence outside 77 +/- 10 seconds');
       prior=timestamp;
     }
   })().catch(error=>{console.error(error.message);process.exitCode=1});
   JS
   ```

   If migration produced many extra blocks, ensure all twelve sampled blocks
   were produced after the second switch. A passed timestamp sample establishes
   observed cadence only; reward finalization remains a separate observation.

## Rollback (LEAD)

Stop the heartbeat first: `dc stop block-heartbeat`. Set both
`WEATHER_COLLECTOR_MINE=true` and `WEATHER_COLLECTOR_MULTI_MINE=true` in `.env`
(`COLLECTOR_MINE=true` is the shared fallback). Recreate each collector with
`dc up -d --no-deps --force-recreate SERVICE`. Keep the reviewed collector tree
and its persistent state mounts: the default true path retains the existing
collector-driven mining behavior. Do not remove volumes or change signing
identity. Remove the heartbeat profile from the enabled set after rollback.

## Reveal timing and issuance (core4 355ae7a3)

`shared-protocol/src/common/constants.rs:121-135` defines base commit/reveal
windows 720/1440 and the 14,400-second cap.
`proof_of_publishing.rs:2066-2089` scales by the scheduled target block time
with a three-block floor. At the supplied >=40500, <100000 tier (600-second
target), both windows are three blocks: 231 seconds at actual 77-second cadence.
Commits are tracked independently; confirmed records proceed while unresolved
records remain pending without blocking new cycles. Bound expiry and existing
max-age policies retire stale records with durable terminal reading IDs.
A commit is confirmed by two canonical status reads, then its reveal normally
lands in the next block, well inside this window. Each inclusion wait is bounded
to three actual intervals (231 seconds); a failed reveal wait preserves pending
state rather than promising inclusion. Backoff/partition can expire a commit.

`meteo-types/src/lib.rs:388-393` defaults to 14,400 seconds per block plus
900 seconds skew. `weather/validation.rs:663-690` uses the greater of the
block-count allowance and accepting-block timestamp gap + 900 when the
WeatherSkewBlockTimeAllowance gate and prior block timestamp are available.
This is the post-halt skew rule, not a 77-second reveal-age limit.
`blockchain/transaction.rs:2863-2873` binds the observation timestamp in the
commit hash; this change retains that timestamp unchanged through the wait.

Emission uses `INITIAL_BLOCK_REWARD=800 WRF`, genesis target 14,400 seconds,
126,000,000 scheduled seconds per reduction, 2/3 retention, and
`adjusted_block_reward=base*target/14400` (proof_of_publishing.rs:453-474,
534-573,613-623,700-713). Testnet shares are [6900,1500,1000,500,100] bps
(line 833); coinbase is 2500 bps of the contribution slice (1124-1140).
Empty-liveness coinbase is divided by 10 (445,3710-3716).

Nominal WRF/day at a fixed height/period, rounded to six decimals:

| Height/period | Actual interval | Total emission budget | Qualifying coinbase | Empty-liveness coinbase |
|---|---:|---:|---:|---:|
| 40500 / first period | 60 s | 48000.000000 | 8280.000000 | 828.000000 |
| 40500 / first period | 77 s | 37402.597399 | 6451.948052 | 645.194805 |
| 43000 / second period | 60 s | 32000.000000 | 5520.000000 | 552.000000 |
| 43000 / second period | 77 s | 24935.064933 | 4301.298698 | 430.129866 |

These are source-derived rates, not observed total issuance: unused role slices
are not automatically minted, empty blocks use the reduced coinbase, actual
heights can cross reduction boundaries, and supply caps still apply. The lane
cannot establish current height without forbidden live inspection. 77 is the
owner-selected approximate replacement for the old burst cadence; 60 increases
the nominal fixed-height rate by 28.333333% compared with 77.

## Local gates

Core4: 19 inclusion/transport/full-batch and stale-record controls, 77 existing multi collector
controls, and 23 existing Jest tests (119 assertions/controls total). Infra: 6 heartbeat tests and
5 Compose render controls; ShellCheck and targeted ESLint pass. The repository
Jest passes 23 assertions but exits 1 on asynchronous teardown; that exit also
reproduces on the pristine reviewed collector head. It is not a green process gate.
No Rust build was required. CI and deployment evidence are separate.

## Producer rotation mode (infra#1327, opt-in)

The original hold conditions are met: node-share payouts are running, and core4#3590 (submit gossip) is in every
node build. Deployment is a separate owner-approved step (see "Staged rollout"). With the rotation env unset the
heartbeat behaves exactly as above (N5-only, fixed 77 s grid).

Env (all three seated producers run their own heartbeat against their own node):

| Variable | Meaning |
|---|---|
| `BLOCK_HEARTBEAT_ROTATION` | Must be exactly `mango-mini,n5-node-a,producer-standby`: sorted by producer_id, the order consensus turn order (core4 `producer_turn_order_v1`) uses. The heartbeat refuses to start on any other order |
| `BLOCK_HEARTBEAT_SELF` | This host's roster id |
| `BLOCK_HEARTBEAT_FALLBACK_STEP_SECONDS` | Fallback step per rank, default 60 (1-600) |
| `BLOCK_HEARTBEAT_MAX_SKEW_SECONDS` | Refuse to mine if the tip timestamp is further than this in the future of the local clock, default 5 |
| `BLOCK_HEARTBEAT_MAX_SELF_STREAK` | 0 = off (default). N = never mine on top of N consecutive blocks this host produced itself. Identity is read hash-bound from the decided tip by parent hash: from `GET /chain/producers` (fixed-size entries) on nodes that have it, else from `GET /chain/header/{h}` under a 1 MiB cap. An identity that cannot be confirmed holds the guard (`streak_unknown`, no mine). **On a node without `/chain/producers`, a tip whose header is over the cap (a very large block) or unreadable holds the guard for as long as that block is the tip**: that host stops mining until another producer extends the chain. The ws and Mango profiles set 1. Leave it off on N5 to keep "N5 alone keeps the chain going", or set it to require two live producers |
| `BLOCK_HEARTBEAT_MIN_PEERS` | 0 = off (default). N = never mine while the local node's `GET /network/info` `peer_count` is below N (`isolated`) or unreadable (`peers_unknown`): an isolated node cannot see the real tip, and a turn mined there is an orphan. With it on, the peer count is read every poll (one extra local read per 5 s) and read again right before each mine request, after every other read, so a peer lost during the producer reads still holds. Set 1 on ws and Mango; leave it off on N5 ("N5 alone keeps the chain going"). Holding is not a failed mine: health stays fresh. Rotation mode only; legacy mode refuses it |
| `BLOCK_HEARTBEAT_PEER_SETTLE_SECONDS` | Default 30 (0-600). After the peer count was last below the minimum, or after the heartbeat starts, hold this long (`peer_settle`) when the tip is older than 2 intervals, so the node can sync blocks it missed before this host builds on a stale tip. 12-15 h59507: ws started with 0 peers on a 211 s old tip and mined at once while N5 had already made that height as fallback (one-block orphan) |
| (part of `BLOCK_HEARTBEAT_MIN_PEERS`) | With the peer guard on, a node that is still fetching blocks is not asked either (`catching_up`): the tip is older than 2 intervals and `GET /node/sync/status` names a `target_height` at least 2 above it. The hold ends after 30 minutes without a new tip, so a peer that names a height nobody has cannot stop this host. 12-26: ws came back 1,800 blocks behind, had peers, and built two blocks on its own old tip |

Rule: each tick reads `GET /chain/blocks?limit=1`, a bounded summary of the tip (height, hash, timestamp; no
transactions), so a large tip block cannot make every producer discard it (responses over 64 KiB are dropped). The owner of `next = tip+1` is `ROSTER[next % 3]` and mines once
`now - tip_ts >= interval`; a non-owner mines only when `now - tip_ts >= interval + rank*step`
(rank 1 or 2 = distance after the owner). The host mines only to its own pinned payout address
(`n5-node-a 0x680d…0ed0`, `producer-standby 0x39ee…5b1a`, `mango-mini 0xc536…a990`, from core4
`genesis_producer_pins.rs`); startup refuses if `WRFCOIN_MINER_ADDRESS` differs. A skewed clock logs
`{"status":"clock_skew"}` once and does not mine. Logs carry only status/height.

**N5 enable step:** add `testnet/docker-compose.block-heartbeat-rotation.n5.yml` to the compose file set (after `docker-compose.block-heartbeat.yml`). The base N5 service is unchanged, so its default render never drifts. **Compare-and-mine.** The mine request carries `expected_parent` (the tip hash the decision was made on) and
`expected_parent_height`. A node with core4 compare-and-mine builds only on exactly that block, checked under its
production lock and held to commit; otherwise it answers 409 `CONFLICT` (stale tip) and nothing is built. The
heartbeat re-reads and decides again on the next poll. **Only that stale-tip 409 is exempt** from the failure count;
any other 409 (for example `PRODUCER_NOT_AUTHORIZED`) is a failed mine (15 s retry, counts toward unhealthy).

**Legacy audit (detection only).** A node without compare-and-mine ignores the two fields. After every 201 the
heartbeat logs (with a running `count`):
- `unexpected_height` when the returned height is not tip + 1 (the node was not on the decided tip). This needs no
  read.
- `parent_unverified` when the returned block, matched by **both** its height and the returned hash, is not in a
  bounded read of the newest blocks (a reorg replaced it, no hash came back, or the read failed).
- `parent_mismatch` when it is there and its parent is not the decided tip.

None of these stops the block, which is already made. Where the parent must be bound, run nodes with compare-and-mine.

**Roster source (follow-up).** The roster is a static, sorted env value today, which is right while the producer set
is the genesis three. Once a producer-set change is scheduled, the heartbeat should read the roster from the node's
producer set at tip + 1 (sorted by producer_id), not from env, so it can never disagree with consensus turn order.

**Self-streak identity.** The guard walks back from the exact tip hash the decision used, by parent hash, never by
height alone. Identity comes from `GET /chain/producers?limit=N`, a fixed-size entry per block (height, hash, parent,
producer key) whatever the block's size. On a node without that route it falls back to `GET /chain/header/{h}`
(1 MiB cap) and checks the header's declared hash. Results:
- `clear`: a block is confirmed to be another producer's (an unsigned, all-zero key counts as another producer).
- `streak`: all N blocks are confirmed to be this host's.
- **unknown**: missing, over the cap, a different hash, or a malformed key. Unknown is held like a streak (logged
  `streak_unknown`), so an unconfirmed identity never lets a host extend its own run.

**Fallback overlap (by design).** Ranks set when each producer becomes *eligible*; they do not stop an eligible
producer. Once rank 2 opens (interval + 2 x step after the tip), the owner and both fallbacks are all eligible. If a
block from one of them has not reached another by then (delayed gossip), both build a child of the same parent. Fork
choice keeps one (taller wins; on a tie each node keeps the first it saw) and the other is dropped. Compare-and-mine
does not prevent this, because both parents are real tips. It only stops a host building on a tip it did not check.
A test in `heartbeat.test.cjs` pins this behaviour.

Rotation runtime: 5 s poll, 15 s retry after a failed mine. The health file is refreshed on every successful tip read
until 3 mines in a row have failed (for example a detached hardware key). It is then not refreshed until a mine
succeeds. The last refresh stays valid for 3 x interval + 10 s (241 s at 77 s). After that, Docker reports unhealthy
once 3 consecutive 30 s probes fail, so roughly 4-6 minutes after the third failure. A successful mine within that
window clears it without Docker ever reporting unhealthy.

Compose: profiles `block-heartbeat-ws` and `block-heartbeat-mango` (run on their own hosts).
**N5's `COLLECTOR_MINE` (and `WEATHER_COLLECTOR_MINE` / `WEATHER_COLLECTOR_MULTI_MINE`) must be
`false` before rotation is enabled on N5**, or collectors mine out of turn.

### Staged rollout (each step gated)

Prerequisites for full protection, all on main: compare-and-mine on `POST /blocks/mine` (core4#283) and the
fixed-size producer read `GET /chain/producers` (core4#284). They reach a producer only in a node release that
carries them. Before that release, rotation still works, but parent binding is detection only (`unexpected_height`,
`parent_unverified` and `parent_mismatch` in the logs), and the streak guard uses the capped header fallback above.
The deployment kit records which node build each producer runs and which protection is live.

| Step | Gate to proceed |
|---|---|
| 0. Verify (read-only) | Each host's compose renders and its token matches its node; clocks within 2 s; no collector or synthetic collector mines on N5; each node accepts Host `wrfcoin-node` |
| 1. One canary block from ws, then one from Mango | All three nodes accept the block, signed by that host's pinned key; N5's next block builds on it |
| 2. ws and Mango in standby (600 s interval) | Heartbeats healthy; they mine only if the chain stalls about 10 minutes |
| 3. N5 in rotation | N5 makes its own turns at 77 s and covers the other turns as fallback (about 137 s average); no fork |
| 4. ws active (77 s) | ws is a **primary** for its turns (h % 3 == 2), not fallback only; about one block in three; no fork; payout to `0x39ee…` observed |
| 5. Mango active, a day later | Mango's blocks accepted; no OOM (node limit 8 G) |

Roster order is the consensus order (sorted by producer_id). Before any producer-set change, read the roster from the
node's producer set at tip + 1 instead of from env (see "Roster source").

Rollback at every step: stop the new heartbeat profile; N5's heartbeat alone keeps the chain going.

## Mainnet profile (`WRFCOIN_NETWORK_ID=mainnet`)

On mainnet the roster is not compiled in. The heartbeat reads the chain's genesis producer-set file, the same file
every node of that chain reads through `WRFCOIN_GENESIS_PRODUCER_SET` (version 1: `producer_id`, `payout_address`,
`public_key`), after checking its sha256:

| Variable | Meaning |
|---|---|
| `BLOCK_HEARTBEAT_ROSTER_FILE` | Path to the genesis producer-set JSON inside the container (mount it read-only) |
| `BLOCK_HEARTBEAT_ROSTER_SHA256` | Its sha256, 64 lowercase hex. A different file refuses to start |
| `WRFCOIN_CHAIN_ID` | Exactly the string `111` (core4 `crypto::mainnet::CHAIN_ID`), never read as a number |
| `WRFCOIN_GENESIS_HASH` | The chain's block-one hash. Required on mainnet once the chain has block one; optional on testnet |

Rotation mode works as on testnet, with the roster, payout addresses and public keys taken from the file
(`BLOCK_HEARTBEAT_ROTATION` must list the file's producer ids, sorted). A file that repeats a producer id or a
public key is refused. In single-miner mode the configured payout must be a seated producer's address; the node's
own producer authority and payout check is what ties that payout to its signer.

### Chain identity before every mine (both networks)
Before each mine the heartbeat reads `GET /network/info` from the node at its configured address. It mines only if
that node reports exactly the configured `chain_id` and `network_id` (string comparison; a JSON number or another
spelling is a different chain) and, once the node has block one, a `genesis_hash` equal to `WRFCOIN_GENESIS_HASH`.
On mainnet an unset pin past height zero is `genesis_unpinned`. A node that reports height zero while the heartbeat
decided on a positive tip is `identity_mismatch` (`chain_height`), not block one. If `/network/info` cannot be read
(transport, HTTP status or JSON failure, for example a 503; a body that reports ids is always checked, even without
`chain_height`), mainnet and any pinned heartbeat do not mine; a testnet heartbeat with no pin logs
`identity_unreadable` and mines as it did before, so a flaky read cannot stop a testnet chain. A read that succeeds
with another chain refuses on every network. Any mismatch logs `identity_mismatch` with the
field name (never a value), skips the mine, and counts as a failed mine, so the container turns unhealthy after three.
This catches a heartbeat pointed at the wrong node when testnet and mainnet run side by side.

### Block one
No heartbeat mines block one. At a verified height zero (`/chain/blocks` answers `{"blocks":[],"chain_height":0,
"returned":0}`; on mainnet single-miner mode, `/network/info` `chain_height` 0) the heartbeat logs
`awaiting_block_one` once, stays healthy, and does not mine. Block one is the operator's single cut on one seated
producer (`POST /blocks/mine` once, after the genesis oracle registrations are in that node's mempool), checked
against the published genesis. Then set `WRFCOIN_GENESIS_HASH` on every node and heartbeat and start the heartbeats.
Rotation takes turns from block two (`h mod 3` over the sorted roster). Testnet chains are already past block one.
