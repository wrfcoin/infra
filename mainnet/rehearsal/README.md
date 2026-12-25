# Chain 111 post-cut rehearsal

This overlay supplies shared identity, public block-one inputs and the pressure listener to an **isolated, separately reviewed Mainnet Compose base**. It cannot cut genesis, select images, configure custody, enroll operators or authorize a launch. Do not use the testnet stack as a base. Its other defaults, bootstrap files and services target a different network. No services are enabled by this change.

## Offline checks

From this directory, run the following with Python 3, PyYAML for tests, Node 24, Linux systemd tools and a sibling backend checkout.

```sh
python3 -IB test_render.py
node check_receipt.cjs ../../../backend
systemd-analyze verify "$PWD"/wrfcoin-pressure.socket "$PWD"/wrfcoin-pressure.service
python3 -IB ../../testnet/services/pressure-worker/test_supervised.py
```

The receipt check uses an ephemeral key and simulated node input. The render tests exercise the overlay with fixture values. Neither establishes deployment readiness.

## Rehearsal inputs

1. Use the same independently verified lowercase 64-hex MAINNET_GENESIS_HASH and WRFCOIN_PRESSURE_WORKER_PUBKEY as the mobile build. Export both, plus an absolute BLOCK_ONE_FILE on the Docker host and PRESSURE_GID, the nonzero numeric host GID of wrf-pressure-clients. Use a host with matching container group mapping. Keep private material out of the render stream.
2. The base must supply the four named services, their approved images, isolation, other required credentials and bootstrap configuration. Verify the block-one file with the pinned Core4 CLI and compare the actual node and follower genesis after restart. The overlay assumes an existing chain and never changes activation heights.
3. On the isolated Linux host, provide the unprivileged wrf-pressure user and primary group, the separate wrf-pressure-clients group and a dedicated worker-owned 0600 PKCS#8 Ed25519 PEM at /etc/wrfcoin/pressure/worker.pem. Place the reviewed Node 24 executable at /opt/wrfcoin/node/bin/node and supervised.py, worker.cjs and profile.cjs from ../../testnet/services/pressure-worker in /opt/wrfcoin/pressure. Keep the programs root owned. Use the supplied system units only on the rehearsal host. Start the socket before the API so the runtime directory exists. Only the API receives the socket directory. Never mount the PEM into clients.
4. Validate the complete rendered stack without saving or logging the render. Use Bash with tracing disabled and an absolute MAINNET_BASE path. The check compares public inputs and client mounts. It cannot verify external files, signatures, group membership or connectivity.

```bash
set -o pipefail
docker compose -f "${MAINNET_BASE:?}" -f compose.identity.yml \
  --profile station-registrar --profile bond-admission config --format json \
  | python3 -IB check_render.py
```

5. Before approval, record an isolated new reading through receipt verification, commit, reveal and independent replay. Interrupt the worker during a second reading, verify the queued retry and confirm the worker identity is unchanged. Prove mobile accepts the same receipt. A receipt alone does not demonstrate inclusion or payout. Keep distribution and activation off until these checks have independent evidence.

## Checking the independent follower

Run `python3 -IB test_nodes.py` offline. For a post-cut check, capture fresh private `/network/info` responses from the restarted API node and an independent follower. With MAINNET_GENESIS_HASH still exported, run `python3 -IB check_nodes.py node.json follower.json`. Keep captures outside Git. This checks the declared identity, genesis pin, sync state and pressure task. It cannot prove capture provenance, compare state roots or establish that the API can reach the worker.
