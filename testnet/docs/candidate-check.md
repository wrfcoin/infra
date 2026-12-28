# Sidecar candidate verification (`testnet/scripts/candidate_check.py`)

Offline, stdlib-only reader for the two pinned candidate records defined by the
core4 release candidate specification (`wrfcoin-release-candidate/1` and
`wrfcoin-release-artifacts/1`). It validates the `sidecar` role set
(`station-registrar` and `bond-admission`) and compares staged CLI binaries
against operator-supplied pins.

It does not generate records from files, promote candidates, sign artifacts,
execute staged binaries, invoke Docker, or contact any network.

## Usage

Print the canonical SHA-256 pin for a complete-enough source or artifacts record
(a partial artifacts record with `windows: null` is accepted when `sidecar` is
populated, and vice versa):

```sh
python3 testnet/scripts/candidate_check.py pin SOURCE_OR_ARTIFACTS.json
```

Verify both pinned records and the exact pair of staged sidecar CLI binaries
(minimal runnable form):

```sh
python3 testnet/scripts/candidate_check.py verify \
  SOURCE.json "$SOURCE_PIN" \
  ARTIFACTS.json "$ARTIFACTS_PIN" \
  --arch amd64 \
  station-registrar=/path/to/registrar/wrfcoin \
  bond-admission=/path/to/admission/wrfcoin
```

Optional switches for `verify`:

- `--core-commit SHA`: require `source.core_commit == SHA`.
- `--infra-commit SHA`: require `source.infra_commit == SHA`.
- `--tag TAG`: require `source.tag == TAG`.
- `--build-inputs ROLE=SHA256`: repeatable; require
  `sidecar[ROLE].built_by.build_inputs_sha256 == SHA256`.

Exit codes:

- `0`: Records and staged CLI bytes match the supplied pins and flags. Prints
  `RECORD_VERIFIED ...` followed by a reminder that this is not image provenance
  or approval.
- `1`: Refused. Prints one `REFUSED: <code>` line per refusal to `stderr`.

## What it checks

- Canonical JSON parsing (rejects duplicate object keys and non-standard
  `NaN`/`Infinity` constants) and exact SHA-256 pin matching (`pin_of`).
- Exact field sets, schemas, non-placeholder values, full lowercase 40-hex
  commits (not a repeated single hex digit), release tag format, `platforms`
  subset/uniqueness, and `previous` sidecar pair shape.
- Candidate binding (`artifacts.source_sha256 == SOURCE_PIN`).
- Exact sidecar role set (`station-registrar`, `bond-admission`), non-placeholder
  `arch`, `cli_sha256`, `built_by.{builder, run, features, build_inputs_sha256}`,
  and refusal when a non-first-install role reuses `previous[role].cli_sha256`.
- Operator-supplied `--arch` exact match (no silent architecture aliasing) and
  optional `--core-commit`, `--infra-commit`, `--tag`, and `--build-inputs`
  matches.
- Safe regular-file reads walking every directory component with `dir_fd` and
  `O_DIRECTORY | O_NOFOLLOW` (relative paths supported, `..` traversal refused,
  no silent zero-flag fallback on unsupported platforms), refusing missing
  files, symlinks in any directory or final component, directories/FIFOs/devices,
  trailing slashes, and record files substituted as payload paths.
- Specific payload mismatch diagnostics: `payload-is-previous:<role>`,
  `payload-is-other-role:<role>`, or `digest:<role>`.

## Limitations and undefined upstream fields

- **Record verification is not provenance or approval.** Pins and digests catch
  mismatches and accidental swaps. They do not verify signatures, builder log
  authenticity, container image layers, or operator authorization.
- **No new sidecar `image_digest` field.** `wrfcoin-release-artifacts/1` carries
  `arch`, `cli_sha256`, and `built_by` per sidecar role, but no digest for the
  built container image. Only `previous[role].image_digest` is present in the
  source record (when `first_install` is `false`).
- **No canonical `arch` enum upstream.** The upstream schema only requires a
  non-placeholder token string for `arch` (without mandating `amd64` vs
  `x86_64` vs `x64`). This tool compares `--arch` strictly without inventing an
  alias mapping.
- **No upstream `build_inputs_sha256` recipe, `builder` allowlist, or required
  `features` policy.** Upstream validates only format and non-placeholder rules.
  Use `--build-inputs ROLE=SHA256` to check against an externally computed value.
- **Ignored sibling section on `verify`.** Matching upstream
  `artifacts(..., "sidecar")`, a non-null `windows` section is not validated by
  `verify` (only `pin` validates whichever sections are non-null).
- **Duplicate `cli_sha256` across sidecar roles.** Unlike Windows digests,
  upstream does not forbid identical `cli_sha256` values for both sidecar roles.
  This tool preserves that rule; swap detection (`payload-is-other-role:<role>`)
  applies when the recorded digests differ.
