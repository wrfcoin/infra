# Share a PC/SC daemon on a desktop host

The optional broker owns the selected USB readers. The node and oracle attester keep their own HSM settings and access the same Unix socket through a read-only volume. The service has no network, published ports, PINs or key labels. With polkit disabled, access to that volume grants access to the readers. Mount it only in the two signing services.

Build locally from the repository root on the target architecture.

```sh
docker build -t wrfcoin/pcscd-broker:local - < infra/docker/Dockerfile.pcscd-broker
```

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
