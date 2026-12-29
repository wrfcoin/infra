#!/bin/sh
# Chain 111 (mainnet) follow-only recovery startup shim.
# Status: PRE-LAUNCH HOLD — no recovery start authorized until a rehearsal passes.
#
# Purpose: launch_api reads WRFCOIN_READER_TOKEN and WRFCOIN_STORAGE_ENCRYPTION_KEY
# from environment variables (not *_FILE paths). This wrapper reads those two
# mounted secret files, exports them, and execs /usr/local/bin/wrfcoin-node.
#
# Fail-closed rules:
#   - WRFCOIN_SYNC_ONLY must be literal "1"
#   - Refuses if any signing or HSM environment variable is present (even if empty)
#   - Refuses if any unexpected file or key file exists in /run/secrets or /data
#   - Refuses if either secret file is missing, a symlink, empty, unreadable, or world-accessible
#   - Refuses if WRFCOIN_READER_TOKEN or WRFCOIN_STORAGE_ENCRYPTION_KEY is already set in env
#   - Never prints any secret value or environment dump

set -eu

SECRETS_DIR="/run/secrets"
DATA_DIR="/data"
NODE_BIN="/usr/local/bin/wrfcoin-node"
READER_FILE="${SECRETS_DIR}/wrfcoin_recovery_reader_token"
STORAGE_FILE="${SECRETS_DIR}/wrfcoin_recovery_storage_key"

die() {
  printf 'REFUSED: %s\n' "$1" >&2
  exit 1
}

# 1. Must be strictly follow-only.
if [ "${WRFCOIN_SYNC_ONLY:-}" != "1" ]; then
  die "WRFCOIN_SYNC_ONLY must be 1"
fi

# 2. Refuse if either target env var was already supplied directly.
if env | grep -q '^WRFCOIN_READER_TOKEN='; then
  die "WRFCOIN_READER_TOKEN must come from secret file, not env"
fi
if env | grep -q '^WRFCOIN_STORAGE_ENCRYPTION_KEY='; then
  die "WRFCOIN_STORAGE_ENCRYPTION_KEY must come from secret file, not env"
fi

# 3. Refuse if any signing or HSM env var is present (even empty).
if env | grep -qE '^(WRFCOIN_HSM_|WRFCOIN_SIGN|WRFCOIN_PRODUCER|WRFCOIN_PRIVATE_KEY|WRFCOIN_VALIDATOR_KEY|WRFCOIN_PIN|PKCS11_|SOFTHSM|HSM_)'; then
  die "signing or HSM setting present in environment"
fi

# 4. Refuse unexpected files or key files in SECRETS_DIR.
if [ ! -d "$SECRETS_DIR" ]; then
  die "secrets directory missing"
fi
for entry in "$SECRETS_DIR"/* "$SECRETS_DIR"/.*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  base="${entry##*/}"
  case "$base" in
    .|..|wrfcoin_recovery_reader_token|wrfcoin_recovery_storage_key) ;;
    *) die "unexpected file in secrets directory" ;;
  esac
done

# 5. Refuse obvious signing/HSM key files in DATA_DIR.
# Exception: launch_api persists P2P transport identity at /data/peer_identity.key
# (core4 6027ed41 native-chain/src/bin/launch_api/main.rs:3272-3279,3646-3662).
# Allow ONLY that exact filename when it is a regular file (not a symlink), owned
# by the runtime UID, readable, and mode 0400 or 0600 (matching core4
# shared-protocol/src/security/key_file.rs DISALLOWED_MASK = 0o177).
RUNTIME_UID="$(id -u)"
# Opening the store must not initialize an empty recovery destination.
DB_UID="$RUNTIME_UID"
db="$DATA_DIR/wrfcoin.redb"
if [ ! -d "$DATA_DIR" ] || [ -L "$DATA_DIR" ] || [ ! -r "$DATA_DIR" ] ||
   [ ! -w "$DATA_DIR" ] || [ ! -x "$DATA_DIR" ]; then
  die "data directory unavailable"
fi
if [ -L "$db" ] || [ ! -f "$db" ] || [ ! -s "$db" ] || [ ! -r "$db" ] ||
   [ ! -w "$db" ]; then
  die "restored database missing or inaccessible"
fi
[ "$(stat -c '%u' "$db")" = "$DB_UID" ] || die "restored database owner"
[ "$(stat -c '%a' "$db")" = 600 ] || die "restored database owner access"

check_peer_identity_key() {
  path="$1"
  if [ -L "$path" ]; then
    die "peer_identity.key must not be a symlink"
  fi
  if [ ! -f "$path" ]; then
    die "peer_identity.key must be a regular file"
  fi
  if [ ! -r "$path" ]; then
    die "peer_identity.key unreadable"
  fi
  owner="$(stat -c '%u' "$path" 2>/dev/null || true)"
  if [ "$owner" != "$RUNTIME_UID" ]; then
    die "peer_identity.key must be owned by runtime UID"
  fi
  mode="$(stat -c '%a' "$path" 2>/dev/null || true)"
  case "$mode" in
    400|600) ;;
    *) die "peer_identity.key must have mode 0400 or 0600" ;;
  esac
}

if [ -d "$DATA_DIR" ]; then
  for entry in "$DATA_DIR"/* "$DATA_DIR"/.*; do
    [ -e "$entry" ] || [ -L "$entry" ] || continue
    base="${entry##*/}"
    case "$base" in
      .|..) continue ;;
      peer_identity.key)
        check_peer_identity_key "$entry"
        ;;
      *.pem*|*.key*|*signing*|*producer*|*hsm*|*pkcs11*|tokens)
        die "signing or HSM key file present in data directory"
        ;;
    esac
  done
fi

read_secret_file() {
  path="$1"
  label="$2"
  if [ -L "$path" ]; then
    die "${label} must not be a symlink"
  fi
  if [ ! -f "$path" ]; then
    die "${label} missing or not a regular file"
  fi
  if [ ! -r "$path" ]; then
    die "${label} unreadable"
  fi
  # Reject world-readable/writable/executable bits (mode o+rwx != 0).
  mode="$(stat -c '%a' "$path" 2>/dev/null || true)"
  case "$mode" in
    *[!0-7]*|"") die "cannot read permissions for ${label}" ;;
  esac
  other_bits="${mode#"${mode%?}"}"
  if [ "$other_bits" != "0" ]; then
    die "${label} must not be world-accessible"
  fi
  # Read value and strip trailing CR/LF without ever printing it.
  val="$(tr -d '\r\n' < "$path")"
  if [ -z "$val" ]; then
    die "${label} is empty"
  fi
  printf '%s' "$val"
}

WRFCOIN_READER_TOKEN="$(read_secret_file "$READER_FILE" "wrfcoin_recovery_reader_token")"
WRFCOIN_STORAGE_ENCRYPTION_KEY="$(read_secret_file "$STORAGE_FILE" "wrfcoin_recovery_storage_key")"
export WRFCOIN_READER_TOKEN WRFCOIN_STORAGE_ENCRYPTION_KEY

# Only execute the exact pinned node binary (no arbitrary command override).
if [ "$#" -gt 0 ]; then
  die "unexpected command arguments"
fi
if [ ! -x "$NODE_BIN" ]; then
  die "node binary missing or not executable"
fi

exec "$NODE_BIN"
