# Desktop node with a dedicated USB signer

`docker-compose.hardware-only.desktop.yml` is an optional **last overlay**. It removes the node's software-token initializer and the corresponding dependency. It leaves the PostgreSQL and Redis health gates in place. No default startup path selects it.

Use only with an already provisioned desktop YubiKey node, direct access to one selected USB device, and separate snapshot and producer labels. The desktop YubiKey overlay by itself maps the entire USB bus. Narrow that mapping in the existing deployment inputs **before** comparing renders. The following is a synthetic example of the shape of that earlier input. Device numbers can change after reattachment.

```yaml
services:
  wrfcoin-node:
    devices: !override
      - /dev/bus/usb/099/003:/dev/bus/usb/099/003:rw
```

Do not use this overlay for a software token, sync-only role, seed, shared reader, PC/SC broker, or a stack with other node dependencies or data consumers. Compose must support `!reset` and `!override`. The fixture uses Compose 5.1.4.

## Compare before considering any change

From the repository root, let the Bash array `base` contain the full approved Compose options, including the project, environment, ordered files and profiles. Both renders must use identical inputs except for the final overlay. Compare the normal, candidate and rollback configurations separately. Do not use `--no-interpolate`. Rendered JSON can contain credentials. Do not print, upload or commit it.

```bash
python3 testnet/scripts/check-desktop-hardware-only.py \
  <(docker compose "${base[@]}" config --format json) \
  <(docker compose "${base[@]}" -f testnet/docker-compose.hardware-only.desktop.yml config --format json)
```

A nonzero status or either render failing means stop. The checker accepts only the expected baseline and exactly two removals. It compares all remaining fields, including images, labels, security settings, devices, network and volume definitions, environment, and dependency conditions. Object key order may vary. The overlay does not invoke the checker automatically.

## Recovery and custody limits

**Incompatible with boot-heal.sh.** Its standard and forced recovery paths require every configured initializer to be in the effective service list and to pass the existing identity and storage checks. An orphaned container cannot establish that membership. A boot command using a different file list could still reintroduce the initializer. Keep generic recovery out of this variant and require a separately reviewed boot and rollback procedure using the complete file list.

Rendering neither stops an old container nor disables its restart policy. A successful comparison does not establish exclusive live volume access, custody of the signer, reader availability, backups, or a safe cutover. Independently verify these before any deployment. Preserve existing identity data and rollback assets. Do not use orphan removal, volume deletion or automatic token initialization as a migration procedure. Reverting the file list alone is not a safe rollback.
