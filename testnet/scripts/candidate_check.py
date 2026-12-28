#!/usr/bin/env python3
"""Offline sidecar candidate record reader and staged CLI verifier. Stdlib only.

  candidate_check.py pin FILE
  candidate_check.py verify SOURCE SOURCE_PIN ARTIFACTS ARTIFACTS_PIN \\
      --arch ARCH [--core-commit SHA] [--infra-commit SHA] [--tag TAG] \\
      [--build-inputs ROLE=SHA256 ...] \\
      station-registrar=FILE bond-admission=FILE

Reads two operator-pinned JSON records matching the core4 schemas:
  wrfcoin-release-candidate/1   source record (written before any build)
  wrfcoin-release-artifacts/1   artifacts record (digests copied from build logs)

There is no command that generates a record from files, promotes a candidate,
signs anything, runs a staged binary, or contacts a network or container runtime.
Passing verification only confirms that the records and staged CLI bytes match
the operator-supplied pins; it does not prove image provenance, signatures,
builder log authenticity, or release approval.
"""
import errno
import hashlib
import json
import os
import pathlib
import re
import stat
import sys

SOURCE = "wrfcoin-release-candidate/1"
ARTIFACTS = "wrfcoin-release-artifacts/1"
TARGETS = {
    "linux-x86_64": "x86_64-unknown-linux-gnu",
    "linux-aarch64": "aarch64-unknown-linux-gnu",
    "windows-x86_64.exe": "x86_64-pc-windows-msvc",
    "macos-x86_64": "x86_64-apple-darwin",
    "macos-aarch64": "aarch64-apple-darwin",
}
SIDECARS = ("station-registrar", "bond-admission")
WINDOWS = ("setup", "node", "cli", "attester")
REPOSITORY = "wrfcoin/core4"
EVENTS = ("push", "workflow_dispatch")

_PLACEHOLDERS = ("todo", "tbd", "unset", "unknown", "placeholder", "none", "null")


class Refused(Exception):
    pass


def need(ok, code):
    if not ok:
        raise Refused(code)


def commit(v):
    return isinstance(v, str) and bool(re.fullmatch(r"[0-9a-f]{40}", v)) and len(set(v)) > 1


def release_tag(v):
    return isinstance(v, str) and bool(re.fullmatch(r"v\d+(\.\d+)*(-[0-9A-Za-z.]+)?", v))


def sha256(v):
    return isinstance(v, str) and bool(re.fullmatch(r"(?!0{64})[0-9a-f]{64}", v))


def image(v):
    return isinstance(v, str) and v.startswith("sha256:") and sha256(v[7:])


def text(v):
    return (
        isinstance(v, str)
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/#-]*", v))
        and v.lower() not in _PLACEHOLDERS
    )


def fields(obj, names, code):
    """Exactly these keys: missing or extra fields refuse."""
    need(isinstance(obj, dict) and set(obj) == set(names), code)


def _pairs(pairs):
    out = dict(pairs)
    need(len(out) == len(pairs), "duplicate-key")
    return out


def _no_constant(token):
    raise ValueError(f"non-standard JSON constant: {token}")


def parse(raw):
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Refused("not-json")


def pin_of(doc):
    """SHA-256 over canonical parsed JSON, matching core4 release_candidate.py."""
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _pinned(raw, pin):
    need(raw, "record-unset")
    need(sha256(pin), "pin-unset")
    doc = parse(raw)
    need(pin_of(doc) == pin, "pin-mismatch")
    return doc


def _shaped(check):
    def run(*args):
        try:
            return check(*args)
        except (TypeError, KeyError, AttributeError, ValueError, RecursionError):
            raise Refused("bad-shape")
    return run


@_shaped
def source(raw, pin):
    r = _pinned(raw, pin)
    fields(r, ("schema", "core_commit", "infra_commit", "tag", "platforms", "previous"), "source-fields")
    need(r["schema"] == SOURCE, "source-schema")
    need(commit(r["core_commit"]), "core_commit-unset")
    need(commit(r["infra_commit"]), "infra_commit-unset")
    need(release_tag(r["tag"]), "tag-unset")
    p = r["platforms"]
    need(isinstance(p, list) and p and len(set(p)) == len(p) and set(p) <= set(TARGETS), "platforms-unset")
    fields(r["previous"], SIDECARS, "previous-roles")
    for role in SIDECARS:
        prev = r["previous"][role]
        need(isinstance(prev, dict) and isinstance(prev.get("first_install"), bool), "previous-unset")
        if prev["first_install"]:
            fields(prev, ("first_install",), "previous-fields")
        else:
            fields(prev, ("first_install", "image_digest", "cli_sha256"), "previous-fields")
            need(image(prev["image_digest"]), "previous-image-not-a-digest")
            need(sha256(prev["cli_sha256"]), "previous-cli-unset")
    return r


@_shaped
def artifacts(raw, pin, src_pin, src, section):
    """section: 'windows' or 'sidecar'. A section not yet filled is null and refuses only its reader."""
    a = _pinned(raw, pin)
    fields(a, ("schema", "source_sha256", "windows", "sidecar"), "artifacts-fields")
    need(a["schema"] == ARTIFACTS, "artifacts-schema")
    need(a["source_sha256"] == src_pin, "artifacts-for-another-candidate")
    body = a[section]
    need(body is not None, section + "-unset")
    if section == "windows":
        fields(body, ("repository", "head_repository", "event", "run_id", "run_attempt", "digests"), "windows-fields")
        need(body["repository"] == REPOSITORY and body["head_repository"] == REPOSITORY, "repository")
        need(body["event"] in EVENTS, "event")
        need(text(body["run_id"]) and text(body["run_attempt"]), "run")
        fields(body["digests"], WINDOWS, "windows-roles")
        need(all(sha256(v) for v in body["digests"].values()), "windows-digest-unset")
        need(len(set(body["digests"].values())) == len(WINDOWS), "windows-digests-repeat")
    else:
        fields(body, SIDECARS, "sidecar-roles")
        for role in SIDECARS:
            s = body[role]
            fields(s, ("arch", "cli_sha256", "built_by"), "sidecar-fields")
            need(text(s["arch"]) and sha256(s["cli_sha256"]), "sidecar-digest-unset")
            b = s["built_by"]
            fields(b, ("builder", "run", "features", "build_inputs_sha256"), "built_by-fields")
            need(text(b["builder"]) and text(b["run"]) and sha256(b["build_inputs_sha256"]), "built_by-unset")
            need(isinstance(b["features"], list) and all(text(f) for f in b["features"]), "built_by-unset")
            prev = src["previous"][role]
            need(prev["first_install"] or prev["cli_sha256"] != s["cli_sha256"], "previous-cli-is-the-new-cli")
    return body


@_shaped
def checked_pin(raw):
    """Pin of a record complete enough to approve; placeholders and empty artifacts records refuse."""
    doc = parse(raw)
    pin = pin_of(doc)
    if doc.get("schema") == SOURCE:
        source(raw, pin)
    else:
        need(doc.get("schema") == ARTIFACTS and sha256(doc.get("source_sha256")), "artifacts-schema")
        need(doc.get("windows") is not None or doc.get("sidecar") is not None, "nothing-to-approve")
        for section in ("windows", "sidecar"):
            if doc[section] is not None:
                artifacts(
                    raw,
                    pin,
                    doc["source_sha256"],
                    {"previous": {r: {"first_install": True} for r in SIDECARS}},
                    section,
                )
    return pin


def _safe_open_flags():
    """Return (dir_flags, file_flags) or refuse when dir_fd/O_DIRECTORY/O_NOFOLLOW are unavailable."""
    if os.open not in os.supports_dir_fd:
        raise Refused("unsupported-platform")
    for name in ("O_RDONLY", "O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_CLOEXEC"):
        if not hasattr(os, name):
            raise Refused("unsupported-platform")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    return dir_flags, file_flags


def _map_open_error(exc, missing_code, symlink_code, nonreg_code):
    if exc.errno == errno.ELOOP:
        return Refused(symlink_code)
    if exc.errno in (errno.ENOENT, errno.ENOTDIR):
        return Refused(missing_code)
    return Refused(nonreg_code)


def _map_dir_open_error(exc, comp, dir_fd, missing_code, symlink_code, nonreg_code):
    if exc.errno == errno.ELOOP:
        return Refused(symlink_code)
    if exc.errno == errno.ENOTDIR:
        # On Linux, O_DIRECTORY | O_NOFOLLOW on a symlink returns ENOTDIR instead of ELOOP.
        try:
            if stat.S_ISLNK(os.lstat(comp, dir_fd=dir_fd).st_mode):
                return Refused(symlink_code)
        except OSError:
            pass
        return Refused(missing_code)
    if exc.errno == errno.ENOENT:
        return Refused(missing_code)
    return Refused(nonreg_code)


def _read_regular_bytes(path, missing_code, symlink_code, nonreg_code, traversal_code):
    """Walk every directory component with dir_fd + O_DIRECTORY | O_NOFOLLOW; refuse '..' and symlinks."""
    dir_flags, file_flags = _safe_open_flags()
    raw_path = os.fspath(path)
    if not isinstance(raw_path, str):
        raw_path = os.fsdecode(raw_path)
    if not raw_path or "\x00" in raw_path or raw_path.endswith("/"):
        raise Refused(nonreg_code)

    is_abs = raw_path.startswith("/")
    parts = [part for part in raw_path.split("/") if part and part != "."]
    if not parts:
        raise Refused(nonreg_code)
    if any(part == ".." for part in parts):
        raise Refused(traversal_code)

    dir_fd = -1
    file_fd = -1
    try:
        try:
            dir_fd = os.open("/" if is_abs else ".", dir_flags)
        except OSError as exc:
            raise _map_open_error(exc, missing_code, symlink_code, nonreg_code)

        for comp in parts[:-1]:
            try:
                next_fd = os.open(comp, dir_flags, dir_fd=dir_fd)
            except OSError as exc:
                raise _map_dir_open_error(exc, comp, dir_fd, missing_code, symlink_code, nonreg_code)
            os.close(dir_fd)
            dir_fd = next_fd

        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=dir_fd)
        except OSError as exc:
            raise _map_open_error(exc, missing_code, symlink_code, nonreg_code)
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused(nonreg_code)
        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            return handle.read(), (st.st_dev, st.st_ino)
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _read_record(path):
    raw_bytes, file_id = _read_regular_bytes(
        path,
        "record-missing",
        "record-is-symlink",
        "record-not-regular-file",
        "record-path-traversal",
    )
    try:
        return raw_bytes.decode("utf-8"), file_id
    except UnicodeDecodeError:
        raise Refused("not-json")


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def verify_sidecars(
    source_raw,
    source_pin,
    artifacts_raw,
    artifacts_pin,
    files,
    *,
    arch,
    expected_build_inputs=None,
    core_commit=None,
    infra_commit=None,
    tag=None,
    record_ids=None,
):
    """Verify sidecar records and staged CLI files. Returns sorted list of refusal codes."""
    try:
        src = source(source_raw, source_pin)
        sidecar = artifacts(artifacts_raw, artifacts_pin, source_pin, src, "sidecar")
    except Refused as exc:
        return [str(exc)]

    out = []
    if not text(arch):
        out.append("arch-unset")
    if core_commit is not None and core_commit != src["core_commit"]:
        out.append("core-commit-mismatch")
    if infra_commit is not None and infra_commit != src["infra_commit"]:
        out.append("infra-commit-mismatch")
    if tag is not None and tag != src["tag"]:
        out.append("tag-mismatch")

    build_inputs = {} if expected_build_inputs is None else expected_build_inputs
    if not isinstance(build_inputs, dict) or not all(
        role in SIDECARS and sha256(value) for role, value in build_inputs.items()
    ):
        out.append("build-inputs-set")
        build_inputs = {}

    if not isinstance(files, dict) or set(files) != set(SIDECARS):
        out.append("role-set")
    present_roles = set(files) & set(SIDECARS) if isinstance(files, dict) else set()
    protected = set() if record_ids is None else set(record_ids)

    for role in sorted(present_roles):
        entry = sidecar[role]
        if text(arch) and entry["arch"] != arch:
            out.append(f"arch-mismatch:{role}")
        if role in build_inputs and entry["built_by"]["build_inputs_sha256"] != build_inputs[role]:
            out.append(f"build-inputs-mismatch:{role}")
        try:
            data, file_id = _read_regular_bytes(
                files[role],
                f"payload-missing:{role}",
                f"payload-is-symlink:{role}",
                f"payload-not-regular-file:{role}",
                f"payload-path-traversal:{role}",
            )
        except Refused as exc:
            out.append(str(exc))
            continue
        if file_id in protected:
            out.append(f"payload-is-record:{role}")
            continue
        got = _sha256_bytes(data)
        if got == entry["cli_sha256"]:
            continue
        prev = src["previous"][role]
        if not prev["first_install"] and got == prev["cli_sha256"]:
            out.append(f"payload-is-previous:{role}")
        elif any(got == sidecar[other]["cli_sha256"] for other in SIDECARS if other != role):
            out.append(f"payload-is-other-role:{role}")
        else:
            out.append(f"digest:{role}")

    return sorted(out)


def roles(args):
    """Parse exact station-registrar=FILE bond-admission=FILE arguments."""
    out = {}
    for arg in args:
        role, sep, path = arg.partition("=")
        need(sep and path and role in SIDECARS and role not in out, "role-set")
        out[role] = pathlib.Path(path)
    need(set(out) == set(SIDECARS), "role-set")
    return out


def _parse_build_input(arg, seen):
    role, sep, value = arg.partition("=")
    need(sep and role in SIDECARS and role not in seen and sha256(value), "build-inputs-set")
    seen[role] = value


def _parse_verify_args(argv):
    need(len(argv) >= 5, "usage")
    source_path, source_pin, artifacts_path, artifacts_pin = argv[1:5]
    arch = None
    core_commit = None
    infra_commit = None
    tag = None
    build_inputs = {}
    role_args = []
    idx = 5
    while idx < len(argv):
        token = argv[idx]
        if token == "--arch":
            need(arch is None and idx + 1 < len(argv), "usage")
            arch = argv[idx + 1]
            idx += 2
        elif token == "--core-commit":
            need(core_commit is None and idx + 1 < len(argv), "usage")
            core_commit = argv[idx + 1]
            idx += 2
        elif token == "--infra-commit":
            need(infra_commit is None and idx + 1 < len(argv), "usage")
            infra_commit = argv[idx + 1]
            idx += 2
        elif token == "--tag":
            need(tag is None and idx + 1 < len(argv), "usage")
            tag = argv[idx + 1]
            idx += 2
        elif token == "--build-inputs":
            need(idx + 1 < len(argv), "usage")
            _parse_build_input(argv[idx + 1], build_inputs)
            idx += 2
        elif token.startswith("-"):
            raise Refused("usage")
        else:
            role_args.append(token)
            idx += 1
    need(arch is not None, "usage")
    return (
        pathlib.Path(source_path),
        source_pin,
        pathlib.Path(artifacts_path),
        artifacts_pin,
        arch,
        core_commit,
        infra_commit,
        tag,
        build_inputs,
        roles(role_args),
    )


def main(argv):
    try:
        if argv[:1] == ["pin"] and len(argv) == 2:
            raw, _ = _read_record(pathlib.Path(argv[1]))
            print(checked_pin(raw))
            return 0
        if argv[:1] == ["verify"]:
            (
                source_path,
                source_pin,
                artifacts_path,
                artifacts_pin,
                arch,
                core_commit,
                infra_commit,
                tag,
                build_inputs,
                files,
            ) = _parse_verify_args(argv)
            source_raw, source_id = _read_record(source_path)
            artifacts_raw, artifacts_id = _read_record(artifacts_path)
            refusals = verify_sidecars(
                source_raw,
                source_pin,
                artifacts_raw,
                artifacts_pin,
                files,
                arch=arch,
                expected_build_inputs=build_inputs,
                core_commit=core_commit,
                infra_commit=infra_commit,
                tag=tag,
                record_ids={source_id, artifacts_id},
            )
            if refusals:
                for code in refusals:
                    print("REFUSED:", code, file=sys.stderr)
                return 1
            src = source(source_raw, source_pin)
            print(
                f"RECORD_VERIFIED sidecar={len(SIDECARS)} core_commit={src['core_commit']} "
                f"infra_commit={src['infra_commit']} tag={src['tag']} arch={arch}"
            )
            print(
                "NOTE: record and staged CLI digests match operator-supplied pins; "
                "this does not prove image provenance, signatures, builder log authenticity, "
                "or release approval."
            )
            return 0
        raise Refused("usage")
    except (Refused, OSError, IndexError) as exc:
        print("REFUSED:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
