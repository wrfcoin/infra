#!/usr/bin/env bash
# Was the chain kept across a restart or a restore? Sourced by the two drills.

# A block hash as one lower-case form, or nothing if it is not one.
normal_hash() {
  local hash="${1,,}"
  hash="${hash#0x}"
  if [[ "${hash}" =~ ^[0-9a-f]{64}$ && "${hash}" != "$(printf '0%.0s' {1..64})" ]]; then
    printf '%s' "${hash}"
  fi
}

# A block height: a plain whole number.
valid_height() {
  [[ "${1-}" =~ ^(0|[1-9][0-9]{0,17})$ ]]
}

# compare_chain_head BEFORE_HEIGHT BEFORE_TIP AFTER_HEIGHT AFTER_TIP HASH_AT_BEFORE_HEIGHT
# Reads and changes nothing. Prints one line; 0 only if both hashes prove that the chain was kept:
#   same: ...       the same block is still the tip
#   advanced: ...   the old tip is still in the chain, with newer blocks on top
#   failed: ...     anything else, a missing fact included
# HASH_AT_BEFORE_HEIGHT is the hash of the block that the node now has at the old height. It is only
# needed if the height went up. "advanced" does not say which node produced the newer blocks.
compare_chain_head() {
  local before_height="${1-}" after_height="${3-}" before_tip after_tip kept
  before_tip="$(normal_hash "${2-}")"
  after_tip="$(normal_hash "${4-}")"
  kept="$(normal_hash "${5-}")"
  if ! valid_height "${before_height}" || ! valid_height "${after_height}"; then
    echo "failed: no valid height (before '${before_height}', after '${after_height}')"; return 1
  fi
  if [ -z "${before_tip}" ] || [ -z "${after_tip}" ]; then
    echo "failed: no valid tip hash (before '${2-}', after '${4-}')"; return 1
  fi
  if [ "${after_height}" -lt "${before_height}" ]; then
    echo "failed: the height went down, ${before_height} to ${after_height}"; return 1
  fi
  if [ "${after_height}" -eq "${before_height}" ]; then
    if [ "${after_tip}" != "${before_tip}" ]; then
      echo "failed: another tip at the same height ${before_height}: ${before_tip}, now ${after_tip}"; return 1
    fi
    echo "same: height ${after_height} and tip hash match"; return 0
  fi
  if [ -z "${kept}" ]; then
    echo "failed: the hash of block ${before_height} could not be read back, so the higher chain proves nothing"; return 1
  fi
  if [ "${kept}" != "${before_tip}" ]; then
    echo "failed: a different chain: block ${before_height} was ${before_tip}, now ${kept}"; return 1
  fi
  echo "advanced: $((after_height - before_height)) block(s) on top of the old tip, which is still block ${before_height}"
}

# The hash of the block the node has at a height, or nothing.
block_hash_at() {
  curl -sf --max-time 10 "$1/chain/block/$2" 2>/dev/null | jq -r '.data.hash // .hash // empty' 2>/dev/null || true
}
