# Offline Distribution Preflight (`testnet/scripts/distribution_preflight.py`)

Portable, stdlib-only offline checker that compares a public `manifest.json` and
`SHA256SUMS` against independently supplied expected artifact metadata (such as
Windows and Android release entries) while preserving unrelated manifest entries.

No signing, keys, network calls, containers, live services, or writes to static
payloads are performed.

## Usage

```sh
python3 testnet/scripts/distribution_preflight.py \
  --manifest path/to/manifest.json \
  --sums path/to/SHA256SUMS \
  --expected path/to/expected.json
```

Optional flag: `--format json` for machine-readable output.

Exit codes:

- `0` (`STATUS: PREFLIGHT_OK`): expected entries, `SHA256SUMS`, URLs, digests,
  sizes, commits, and tags match, with no duplicates, swaps, or stale values.
- `1` (`STATUS: REFUSED` or `REFUSED: <code>` on `stderr`): mismatch, stale
  record, duplicate, swap, malformed input, symlink/traversal, or usage error.

## Expected Metadata Format (`wrfcoin-distribution-expected/1`)

```json
{
  "schema": "wrfcoin-distribution-expected/1",
  "artifacts": {
    "node-windows-x86_64": {
      "repo": "wrfcoin/core4",
      "url": "https://github.com/wrfcoin/core4/releases/download/v-tag/wrfcoin-node-0.13.0-g1234abcd-windows-x86_64-setup.exe",
      "filename": "wrfcoin-node-0.13.0-g1234abcd-windows-x86_64-setup.exe",
      "size": 15000000,
      "sha256": "<64-lowercase-hex>",
      "commit": "<40-lowercase-hex>",
      "tag": "v-tag"
    }
  },
  "previous": []
}
```

Include prior release digests/commits/URLs/tags in `previous` during a version
rotation so stale or half-rotated manifests are explicitly flagged as
`stale-artifact`.

## Safe Path Handling and Schema Notes

- Input files are read by walking every directory component with `dir_fd` and
  `O_DIRECTORY | O_NOFOLLOW` (relative paths supported; `..` traversal, trailing
  slashes, symlinks, and unsupported platforms without those flags are refused).
- Duplicate JSON keys and non-standard JSON constants (`NaN`, `Infinity`) are
  refused.
- **Schema note:** the public frontend `manifest.json` uses `"repo"`, whereas
  `testnet/scripts/public_release.py` emits `"repository"`. This checker
  validates the public frontend `manifest.json` format (`"repo"`).

## Limitations (Integrity vs. Authenticity)

- Passing `PREFLIGHT_OK` confirms consistency with operator-supplied expected
  metadata and `SHA256SUMS` only.
- It does **not** verify detached signatures, trust anchors, binary code signing,
  or live origin serving. `AUTHENTICITY` is always reported as `unverified`.
