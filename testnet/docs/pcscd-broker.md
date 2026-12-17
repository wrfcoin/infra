# Share a PC/SC daemon on a desktop host

The optional broker owns the selected USB readers. The node and oracle attester keep their own HSM settings and access the same Unix socket through a read-only volume. The service has no network, published ports, PINs or key labels. With polkit disabled, access to that volume grants access to the readers. Mount it only in the two signing services.

Build locally from the repository root on the target architecture. The second command is a manual, USB-free check that an empty reader list fails health.

```sh
docker build -t wrfcoin/pcscd-broker:local -f infra/docker/Dockerfile.pcscd-broker infra/docker
bash testnet/scripts/test-pcscd-no-usb.sh wrfcoin/pcscd-broker:local
```

**Boot waits for the configured keys.** Compose holds both clients until all expected readers are attached and the broker passes health. After a reboot check USB/IP attachment before starting the stack.

The image is local-only. Never pull it as a substitute for the reviewed build. The host needs Compose with support for `!reset` and `!override` (2.24.4 or newer). Use the deployment's full project, ordered Compose file list, profiles and environment file. Keep the desktop YubiKey overlays that select hardware custody. Append the following files last.

| Reader layout | Files in order |
| --- | --- |
| One key with two slots | `docker-compose.pcscd-broker.yml` |
| Two separate keys | `docker-compose.pcscd-broker.yml`, then `docker-compose.pcscd-broker-second-key.yml` |

- Set `PCSC_USB_1` to a single verified USB character device under `/dev/bus/usb/BBB/DDD`. For two keys set `PCSC_USB_2` to the other device. Never pass the bus directory. Reconfirm device identity after any reboot or reconnect. Never give a reader to two daemons.
- For a single key use the same token label in both clients. Select the matching private and public key labels for PIV Authentication (9A) on the producer and Digital Signature (9C) on the attester. With two keys preserve the existing role labels, token selection and PIN references. This overlay does not provision keys.
- Check the merged model privately. Only the broker should have USB devices. Each client must retain its data and log mounts, with a read-only socket volume at `/run/pcscd` in place of the previous tmpfs. Systems already sharing a host pcscd socket keep that arrangement and omit these overlays.
- Stop both previous reader owners before starting the broker. Wait for a healthy socket before recreating either client, including when using `--no-deps`. For rollback stop the clients and broker before returning to the previous file set. Preserve data volumes.
- A healthy socket alone cannot establish signing. Test the exact image with spare hardware first. Verify both roles sign and stay in sync after the transition. Never use production readers for a rehearsal.

## Restart and recovery

**A broker crash or restart invalidates both existing client sessions.** Compose waits for health when starting dependencies. It does not restart existing clients when Docker restarts their dependency. Run the host watcher continuously under the operator's process supervisor whenever this overlay is active. Only the host needs Docker access. Never mount the Docker socket in the broker or either signer.

### Supervise the watcher

Use one instance per Compose project. The example assumes WSL with systemd enabled, Docker Engine managed by docker.service, and a local operator account named wrfcoin with Docker access. Set User in a systemd drop-in if the account differs. Docker access is privileged. Install only reviewed files and keep them root-owned. On WSL the units start when the distribution boots. They cannot start a stopped distribution.

Set PROJECT to the exact lower-case Compose project. Install an executable at /usr/local/libexec/wrfcoin-pcscd-guard-$PROJECT that exits zero **only** during the safe post-production window for this host and with verified USB mappings. It receives no arguments. Failure, absence or timeout holds recovery. For a service named node add --node node to ExecStart. From the repository root run the following after configuring the guard.

```sh
sudo install -D -m 0755 testnet/scripts/pcscd-recovery.py /usr/local/libexec/wrfcoin-pcscd-recovery.py
sudo install -m 0755 testnet/scripts/pcscd-ws-guard.py /usr/local/libexec/
sudo install -m 0644 testnet/systemd/pcscd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now "wrfcoin-pcscd-watch@$PROJECT.service" "wrfcoin-pcscd-alert@$PROJECT.timer"
systemctl is-active "wrfcoin-pcscd-watch@$PROJECT.service" "wrfcoin-pcscd-alert@$PROJECT.timer"
```

The independent timer checks every minute and emits a daemon.alert journal message when the watcher is inactive. Route the wrfcoin-pcscd tag to local monitoring. Verify with journalctl -t wrfcoin-pcscd. Check the watcher journal for held recovery or unhealthy readers.

The watcher checks the mapped USB character devices even if the broker is stopped. A missing device or an unmapped Yubico reader alongside a stale path triggers an immediate journal message and daemon.alert. A new number cannot prove identity. The watcher never guesses a replacement. Attester health timeout alerts immediately. Other holds alert after five continuous minutes, allowing a normal three-block rotation. Each alert fires once per incident and resets on a successful poll.

For a three-producer chain 888 deployment use the built-in `verified_tip` reader. The guard executable receives no arguments from the watcher. In the wrapper, set SLOT and PUBLIC_KEY to the independently verified zero-based rotation index and lowercase 64-hex producer public key. Check the USB identities first, then finish with this command.

```sh
exec /usr/local/libexec/pcscd-ws-guard.py --local --slot "$SLOT" --producer "$PUBLIC_KEY"
```

The reader makes only GETs to `127.0.0.1:8556`. It requires the expected genesis, testnet 888, synced status and at least one peer. It compares the full block at the reported height against the latest summary, including height, hash and UTC timestamp. This verifies a consistent local view. Independent peer agreement requires separate evidence. The reader converts the ISO 8601 timestamp to Unix seconds and the block producer bytes to hex. The guard checks the actual producer and height modulo three, rejecting fallback producers and tip ages outside −2 to 10 seconds.

For another three-producer chain on the same host, name the chain in full. The guard then expects exactly that chain and reads that node's loopback port.

```sh
exec /usr/local/libexec/pcscd-ws-guard.py --local --slot "$SLOT" --producer "$PUBLIC_KEY" \
  --chain-id "$CHAIN_ID" --network-id "$NETWORK_ID" --genesis "$GENESIS" --port "$API_PORT"
```

All four options are required together, with `--local`. A missing or malformed option, or a node that reports any other chain, network or genesis, holds recovery. Take the 64-hex genesis from the verified genesis record, not from the node being checked. Run one watcher per Compose project, each with its own guard wrapper and broker. The timing still assumes 77-second blocks with fallback steps of 60 seconds.

The reader supports Python 3.10 and later. It truncates nine-digit UTC fractions to microseconds before parsing.

A locked rolling ledger at `~/.local/state/wrfcoin-pcscd/tip-reads` limits this account to 30 local reads per minute across guard invocations, including failed requests. A node on another port has its own ledger (`tip-reads-$API_PORT`) with the same limit. Before each read the guard sets the ledger directory to mode 0700. During a sustained hold the watcher polls every nine seconds. Seven polls and one extra pre-restart check use 24 reads, leaving six for other checks. Use a single supervisor account. An unreadable ledger, exhausted budget, malformed reply, redirect or timeout holds recovery. Without `--local`, the helper retains the trusted JSON stdin interface.

The watcher refuses empty broker device mappings. Each restart uses an explicit `docker restart --time 30` to override the Compose stop grace. This reserves 30 seconds of the 40-second post-primary window for shutdown. It cannot guarantee Docker completion time.

The watcher checks the broker ID, start time, socket volume and client mounts. On startup it detects older clients. After a healthy broker restart it restarts the stale attester, waits up to about a minute for Docker health and rechecks identities and health before restarting the node. A newer attester can stay running while the node waits. Stopped clients require operator attention. The watcher preserves the existing file set and mounts.

Both watch and one-shot recovery require --guard. For one recovery stop the watcher first, check the project and both clients, then run the command below. Resume supervision after checking the result. If the producer cannot sign and the guard cannot establish a safe window, escalate to the operator for coordinated recovery.

```sh
python3 testnet/scripts/pcscd-recovery.py --project "$PROJECT" --guard "/usr/local/libexec/wrfcoin-pcscd-guard-$PROJECT" --recover
```

On each start the broker removes stale PID and socket files from its own volume. Every three seconds the probe establishes a PC/SC context and lists readers through the socket. It requires exactly one reader, or two with the second overlay. Docker limits the probe to two seconds. The probe never opens a card. Check signing and peer agreement separately.

After USB reattachment, reconfirm the device identities and paths. A restart retains the old device mapping. Pause the watcher, stop both clients, update the verified paths and **recreate the broker** using the full deployment file set. Wait for health and start the attester, then the node. Resume monitoring. Never share a socket volume across brokers.
