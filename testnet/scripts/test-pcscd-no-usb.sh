#!/usr/bin/env bash
# Optional local integration check. Only the newly created container is used.
set -euo pipefail
image=${1:?pass the local broker image}
cid=$(docker run --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true --pids-limit 32 --memory 64m \
  --tmpfs /run/pcscd -d "$image")
trap 'docker rm -f "$cid" >/dev/null' EXIT
for _ in {1..40}; do
  if [[ $(docker inspect -f '{{.State.Health.Status}}' "$cid") == unhealthy ]]; then
    # Distinguish a missing reader from a broken daemon or probe.
    docker exec "$cid" python3 -I -c '
import ctypes as c
lib = c.CDLL("libpcsclite.so.1")
ctx = c.c_long()
assert lib.SCardEstablishContext(2, None, None, c.byref(ctx)) == 0
size = c.c_ulong()
assert lib.SCardListReaders(ctx, None, None, c.byref(size)) & 0xffffffff == 0x8010002e
assert lib.SCardReleaseContext(ctx) == 0'
    rc=0
    docker exec "$cid" /usr/local/bin/pcsc-health || rc=$?
    [[ "$rc" == 1 ]]
    echo "PC/SC connected, no readers, broker unhealthy"
    exit 0
  fi
  sleep 1
done
exit 1
