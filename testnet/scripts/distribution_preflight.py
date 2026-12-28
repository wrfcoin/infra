#!/usr/bin/env python3
"""Offline distribution preflight comparing manifest.json, SHA256SUMS, and expected pins.

Stdlib only. No signing, keys, network access, Docker, live services, or edits to
published/static files. Checks Windows and Android artifact entries against
independently supplied expected metadata while preserving unrelated entries and
rejecting stale, duplicate, swapped, or malformed records.

Consistency with operator-supplied metadata does NOT prove detached signature
authenticity, trust-anchor validity, or live origin serving.

Usage:
  distribution_preflight.py --manifest MANIFEST.json --sums SHA256SUMS \
      --expected EXPECTED.json [--format text|json]
"""
import errno
import json
import os
import pathlib
import re
import stat
import sys
import urllib.parse

EXPECTED_SCHEMA = "wrfcoin-distribution-expected/1"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT40_RE = re.compile(r"^[0-9a-f]{40}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REPO_RE = re.compile(r"^wrfcoin/[A-Za-z0-9][A-Za-z0-9._-]*$")
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
ALLOWED_PREV_KEYS = frozenset({"id", "sha256", "commit", "url", "tag", "repo", "filename", "size"})
GH_FILE_PATH_RE = re.compile(
    r"^/wrfcoin/([A-Za-z0-9._-]+)/releases/download/([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._+-]*)$"
)
GH_GIT_PATH_RE = re.compile(r"^/wrfcoin/([A-Za-z0-9._-]+)$")
SUMS_LINE_RE = re.compile(r"^([0-9a-f]{64})  ([A-Za-z0-9][A-Za-z0-9._+-]*)$")
ENCODED_TRICK_RE = re.compile(r"%2e|%2f|%5c|%00", re.IGNORECASE)
TRUSTED_HOSTS = frozenset({"wrfcoin.com", "www.wrfcoin.com"})


class Refused(Exception):
    pass


def _pairs(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise Refused("duplicate-key")
    return out


def _no_constant(token):
    raise ValueError(f"non-standard JSON constant: {token}")


def _safe_open_flags():
    if os.open not in os.supports_dir_fd:
        raise Refused("unsupported-platform")
    for name in ("O_RDONLY", "O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_CLOEXEC"):
        if not hasattr(os, name):
            raise Refused("unsupported-platform")
    return (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
    )


def _map_dir_error(exc, comp, dir_fd):
    if exc.errno == errno.ELOOP:
        return Refused("input-is-symlink")
    if exc.errno == errno.ENOTDIR:
        try:
            if stat.S_ISLNK(os.lstat(comp, dir_fd=dir_fd).st_mode):
                return Refused("input-is-symlink")
        except OSError:
            pass
        return Refused("input-missing")
    if exc.errno == errno.ENOENT:
        return Refused("input-missing")
    return Refused("input-not-regular-file")


def _read_regular_text(path):
    dir_flags, file_flags = _safe_open_flags()
    raw_path = os.fspath(path)
    if not isinstance(raw_path, str):
        raw_path = os.fsdecode(raw_path)
    if not raw_path or "\x00" in raw_path or raw_path.endswith("/"):
        raise Refused("input-not-regular-file")

    is_abs = raw_path.startswith("/")
    parts = [part for part in raw_path.split("/") if part and part != "."]
    if not parts:
        raise Refused("input-not-regular-file")
    if any(part == ".." for part in parts):
        raise Refused("input-path-traversal")

    dir_fd = -1
    file_fd = -1
    try:
        try:
            dir_fd = os.open("/" if is_abs else ".", dir_flags)
        except OSError as exc:
            raise Refused("input-is-symlink" if exc.errno == errno.ELOOP else "input-missing")
        for comp in parts[:-1]:
            try:
                next_fd = os.open(comp, dir_flags, dir_fd=dir_fd)
            except OSError as exc:
                raise _map_dir_error(exc, comp, dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise Refused("input-is-symlink")
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                raise Refused("input-missing")
            raise Refused("input-not-regular-file")
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("input-not-regular-file")
        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            return handle.read().decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("input-not-utf8")
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _load_json(path):
    raw = _read_regular_text(path)
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Refused("not-json")


def _non_placeholder_hex(value):
    return bool(value) and len(set(value)) > 1


def _exact_str(value):
    if not isinstance(value, str) or not value or value.strip() != value:
        return None
    if any(ch in value for ch in "\r\n\x00"):
        return None
    return value


def _is_sha256(value):
    s = _exact_str(value)
    return bool(s and SHA256_RE.fullmatch(s) and _non_placeholder_hex(s))


def _is_commit(value, full=False):
    s = _exact_str(value)
    pat = COMMIT40_RE if full else COMMIT_RE
    return bool(s and pat.fullmatch(s) and _non_placeholder_hex(s))


def _is_pos_int(value):
    return type(value) is int and value > 0


def _parse_canonical_url(raw_url, kind):
    s = _exact_str(raw_url)
    if not s:
        return None
    if "\\" in s or "?" in s or "#" in s or ENCODED_TRICK_RE.search(s):
        return None
    if s.startswith("/"):
        if kind != "file" or s.startswith("//") or not s.startswith("/downloads/"):
            return None
        name = s[len("/downloads/"):]
        if not FILE_NAME_RE.fullmatch(name) or name == ".." or "/" in name:
            return None
        return {"url": s, "host": "same-origin", "repo": None, "tag": None, "filename": name}

    try:
        parsed = urllib.parse.urlsplit(s)
        host = (parsed.hostname or "").lower()
        if s != f"https://{host}{parsed.path}" or any(ord(c) <= 32 for c in s):
            return None
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path
    if "//" in path or any(seg == ".." for seg in path.split("/")):
        return None

    if kind == "file":
        if host in TRUSTED_HOSTS:
            if not path.startswith("/downloads/"):
                return None
            name = path[len("/downloads/"):]
            if not FILE_NAME_RE.fullmatch(name) or "/" in name:
                return None
            return {"url": s, "host": host, "repo": None, "tag": None, "filename": name}
        if host == "github.com":
            m = GH_FILE_PATH_RE.fullmatch(path)
            if not m:
                return None
            repo_name, tag, name = m.groups()
            return {"url": s, "host": host, "repo": f"wrfcoin/{repo_name}", "tag": tag, "filename": name}
        return None

    if host != "github.com":
        return None
    m = GH_GIT_PATH_RE.fullmatch(path)
    if not m:
        return None
    return {"url": s, "host": host, "repo": f"wrfcoin/{m.group(1)}", "tag": None, "filename": None}


def _add(findings, code, scope, message):
    findings.append({"code": code, "scope": scope, "message": message})


def _parse_sums(sums_text, findings):
    entries = {}
    seen_sha = {}
    if "\r" in sums_text:
        _add(findings, "sums-malformed-line", "SHA256SUMS", "CR/CRLF line endings are not permitted")
    lines = sums_text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        m = SUMS_LINE_RE.fullmatch(line)
        if not m:
            _add(findings, "sums-malformed-line", "SHA256SUMS", "expected '<64-hex>  <filename>'")
            continue
        sha, name = m.groups()
        if not _non_placeholder_hex(sha):
            _add(findings, "sums-malformed-line", "SHA256SUMS", "placeholder checksum is not permitted")
            continue
        if name in entries:
            _add(findings, "sums-duplicate-filename", "SHA256SUMS", "duplicate filename in SHA256SUMS")
            continue
        if sha in seen_sha:
            _add(findings, "sums-duplicate-sha256", "SHA256SUMS", "duplicate checksum in SHA256SUMS")
        seen_sha[sha] = name
        entries[name] = sha
    return entries


def _validate_expected(expected, findings):
    if not isinstance(expected, dict) or expected.get("schema") != EXPECTED_SCHEMA:
        _add(findings, "expected-schema-invalid", "expected", "unexpected or missing expected schema")
        return {}, []
    raw_arts = expected.get("artifacts")
    if not isinstance(raw_arts, dict) or not raw_arts:
        _add(findings, "expected-artifacts-invalid", "expected", "expected artifacts map missing or empty")
        return {}, []

    validated = {}
    for aid, entry in raw_arts.items():
        if not isinstance(aid, str) or not ID_RE.fullmatch(aid) or not isinstance(entry, dict):
            _add(findings, "expected-artifact-invalid", "expected", "malformed expected artifact entry")
            continue
        parsed_url = _parse_canonical_url(entry.get("url"), "file")
        if not parsed_url:
            _add(findings, "expected-url-invalid", aid, "expected URL is not canonical or trusted")
            continue
        repo = _exact_str(entry.get("repo"))
        filename = _exact_str(entry.get("filename"))
        tag = entry.get("tag")
        if tag is not None:
            tag = _exact_str(tag)
            if not tag or not TAG_RE.fullmatch(tag):
                _add(findings, "expected-artifact-invalid", aid, "invalid expected tag")
                continue
        if not repo or not filename or filename != parsed_url["filename"]:
            _add(findings, "expected-artifact-invalid", aid, "expected repo or filename invalid/mismatched")
            continue
        distribution = entry.get("distribution_repo", repo)
        if not REPO_RE.fullmatch(repo) or distribution not in (repo, "wrfcoin/infra"):
            _add(findings, "expected-artifact-invalid", aid, "unexpected distribution repository")
            continue
        if "distribution_repo" in entry and (not entry.get("release_tag") or not parsed_url["repo"]):
            _add(findings, "expected-artifact-invalid", aid, "distribution requires explicit release tag and GitHub URL")
            continue
        if parsed_url["repo"] is not None and parsed_url["repo"] != distribution:
            _add(findings, "expected-artifact-invalid", aid, "expected repo does not match URL")
            continue
        release_tag = entry.get("release_tag", tag)
        if "release_tag" in entry and (not _exact_str(release_tag) or not TAG_RE.fullmatch(release_tag)
                                        or parsed_url["tag"] != release_tag):
            _add(findings, "expected-artifact-invalid", aid, "invalid release tag")
            continue
        if parsed_url["tag"] is not None and release_tag is not None and parsed_url["tag"] != release_tag:
            _add(findings, "expected-artifact-invalid", aid, "expected tag does not match URL")
            continue
        if not _is_sha256(entry.get("sha256")) or not _is_pos_int(entry.get("size")) or not _is_commit(entry.get("commit"), full=True):
            _add(findings, "expected-artifact-invalid", aid, "expected sha256, size, or commit invalid")
            continue
        if aid == "node-windows-x86_64":
            stamp = re.fullmatch(r"wrfcoin-node-\d+\.\d+\.\d+-g([0-9a-f]{7,40})-windows-x86_64-setup\.exe", filename)
            if not tag or repo != "wrfcoin/core4" or not stamp or not entry["commit"].startswith(stamp[1]):
                _add(findings, "expected-artifact-invalid", aid, "inconsistent Windows identity")
                continue
        validated[aid] = {
            "release_tag": entry.get("release_tag"),
            "repo": repo,
            "url": parsed_url["url"],
            "filename": filename,
            "size": entry["size"],
            "sha256": entry["sha256"],
            "commit": entry["commit"],
            "tag": tag,
        }

    previous = []
    if "previous" in expected:
        raw_prev = expected["previous"]
        if not isinstance(raw_prev, list):
            _add(findings, "expected-previous-invalid", "expected", "previous must be a list")
        else:
            for item in raw_prev:
                if not isinstance(item, dict) or not item or not set(item).issubset(ALLOWED_PREV_KEYS):
                    _add(findings, "expected-previous-invalid", "expected", "previous entry must be a non-empty object with allowed keys")
                    continue
                prev_id = _exact_str(item.get("id"))
                if not prev_id or prev_id not in validated:
                    _add(findings, "expected-previous-invalid", "expected", "previous entry must reference a known expected id")
                    continue

                sha = item.get("sha256")
                commit = item.get("commit")
                url = item.get("url")
                tag = item.get("tag")
                repo = item.get("repo")
                filename = item.get("filename")
                size = item.get("size")
                parsed_prev_url = None
                valid_entry = True
                ident_count = 0

                if sha is not None:
                    if not _is_sha256(sha):
                        valid_entry = False
                    else:
                        ident_count += 1
                if commit is not None:
                    if not _is_commit(commit, full=True):
                        valid_entry = False
                    else:
                        ident_count += 1
                if url is not None:
                    parsed_prev_url = _parse_canonical_url(url, "file")
                    if not parsed_prev_url:
                        valid_entry = False
                    else:
                        url = parsed_prev_url["url"]
                        ident_count += 1
                if tag is not None:
                    tag_s = _exact_str(tag)
                    if not tag_s or not TAG_RE.fullmatch(tag_s):
                        valid_entry = False
                    else:
                        tag = tag_s
                        ident_count += 1
                if repo is not None:
                    repo_s = _exact_str(repo)
                    if not repo_s or not REPO_RE.fullmatch(repo_s):
                        valid_entry = False
                    else:
                        repo = repo_s
                if filename is not None:
                    fn_s = _exact_str(filename)
                    if not fn_s or not FILE_NAME_RE.fullmatch(fn_s) or fn_s == "..":
                        valid_entry = False
                    else:
                        filename = fn_s
                if size is not None and not _is_pos_int(size):
                    valid_entry = False

                if valid_entry and parsed_prev_url is not None:
                    if repo is not None and parsed_prev_url["repo"] is not None and repo != parsed_prev_url["repo"]:
                        valid_entry = False
                    if tag is not None and parsed_prev_url["tag"] is not None and tag != parsed_prev_url["tag"]:
                        valid_entry = False
                    if filename is not None and filename != parsed_prev_url["filename"]:
                        valid_entry = False

                if not valid_entry or ident_count == 0:
                    _add(
                        findings,
                        "expected-previous-invalid",
                        prev_id,
                        "previous entry has malformed fields or lacks a valid identity field",
                    )
                    continue

                previous.append({
                    "id": prev_id,
                    "sha256": sha,
                    "commit": commit,
                    "url": url,
                    "tag": tag,
                })
    return validated, previous


def _source_matches(entry):
    repo = entry.get("repo", entry.get("repository"))
    commit = entry.get("commit")
    if not _exact_str(repo) or not REPO_RE.fullmatch(repo) or not _is_commit(commit, full=True):
        return False
    base = "https://github.com/" + repo
    return entry.get("url") in (base, base + "/tree/" + commit)


def compare_distribution(manifest, sums_text, expected):
    """Compare manifest.json and SHA256SUMS against independently supplied expected metadata."""
    findings = []
    if not isinstance(manifest, dict) or not isinstance(manifest.get("artifacts"), list):
        _add(findings, "malformed-manifest", "manifest", "manifest must contain an artifacts list")
        return {
            "schema": EXPECTED_SCHEMA,
            "status": "REFUSED",
            "authenticity": "unverified",
            "preserved_entries": [],
            "findings": findings,
        }
    if not isinstance(sums_text, str):
        _add(findings, "sums-malformed-line", "SHA256SUMS", "SHA256SUMS must be text")
        sums_text = ""

    expected_map, previous_list = _validate_expected(expected, findings)
    sums_map = _parse_sums(sums_text, findings)

    by_id = {}
    published_files = {}
    seen_urls = {}
    seen_names = {}
    seen_shas = {}
    preserved = []
    unchanged = expected.get("unchanged", {}) if isinstance(expected, dict) else {}
    if not isinstance(unchanged, dict) or set(unchanged) & set(expected_map):
        _add(findings, "unchanged-invalid", "expected", "expected sets must be disjoint maps")
        unchanged = {}

    for entry in manifest["artifacts"]:
        if not isinstance(entry, dict):
            _add(findings, "malformed-artifact", "manifest", "artifact entry must be an object")
            continue
        aid = _exact_str(entry.get("id"))
        kind = entry.get("kind")
        if not aid or not ID_RE.fullmatch(aid) or kind not in ("file", "git"):
            _add(findings, "malformed-artifact", "manifest", "artifact has invalid id or kind")
            continue
        if aid in by_id:
            _add(findings, "duplicate-id", aid if aid in expected_map else "manifest", "duplicate artifact id")
            continue
        by_id[aid] = entry

        if "repository" in entry and entry.get("repo", entry["repository"]) != entry["repository"]:
            _add(findings, "repo-mismatch", "manifest", "conflicting repository fields")
        if aid not in expected_map:
            if type(entry.get("published")) is not bool or json.dumps(entry, sort_keys=True) != json.dumps(unchanged.get(aid), sort_keys=True):
                _add(findings, "unconfirmed-entry", "manifest", "unrelated entry missing or changed")
            elif kind == "git" and entry["published"] and not _source_matches(entry):
                _add(findings, "invalid-url", "manifest", "invalid pinned source identity")
            else:
                preserved.append(aid)

        if kind == "file" and entry.get("published") is True:
            parsed_url = _parse_canonical_url(entry.get("url"), "file")
            sha = _exact_str(entry.get("sha256"))
            if not parsed_url:
                _add(findings, "invalid-url", aid if aid in expected_map else "manifest", "published file URL is not canonical or trusted")
                continue
            if not _is_sha256(sha):
                _add(findings, "sha256-invalid", aid if aid in expected_map else "manifest", "published file sha256 is invalid or placeholder")
                continue
            url = parsed_url["url"]
            fname = parsed_url["filename"]
            if url in seen_urls:
                _add(findings, "duplicate-url", aid if aid in expected_map else "manifest", "duplicate canonical download URL")
            else:
                seen_urls[url] = aid
            if fname in seen_names:
                _add(findings, "duplicate-filename", aid if aid in expected_map else "manifest", "duplicate download filename")
            else:
                seen_names[fname] = aid
            if sha in seen_shas:
                _add(findings, "duplicate-sha256", aid if aid in expected_map else "manifest", "duplicate file sha256")
            else:
                seen_shas[sha] = aid
            published_files[fname] = (aid, sha, parsed_url)

    if set(unchanged) - set(by_id):
        _add(findings, "missing-unchanged", "manifest", "pinned unrelated entries missing")

    # Check exact SHA256SUMS <-> published file set parity.
    if set(sums_map) != set(published_files):
        _add(findings, "sums-manifest-mismatch", "SHA256SUMS", "SHA256SUMS filenames differ from published file artifacts")
    for fname in sorted(set(sums_map) & set(published_files)):
        _, m_sha, _ = published_files[fname]
        if sums_map[fname] != m_sha:
            _add(findings, "sums-manifest-mismatch", fname, "SHA256SUMS digest differs from manifest")

    # Build lookup sets for swap and stale detection.
    other_shas = {aid: exp["sha256"] for aid, exp in expected_map.items()}
    other_urls = {aid: exp["url"] for aid, exp in expected_map.items()}
    prev_by_id = {}
    for prev in previous_list:
        if prev["id"]:
            prev_by_id.setdefault(prev["id"], []).append(prev)

    for aid, exp in sorted(expected_map.items()):
        entry = by_id.get(aid)
        if entry is None:
            _add(findings, "missing-artifact", aid, "expected artifact missing from manifest")
            continue
        if entry.get("kind") != "file":
            _add(findings, "wrong-kind", aid, "expected artifact kind 'file'")
            continue
        if entry.get("published") is not True:
            _add(findings, "not-published", aid, "expected artifact is not marked published")
            continue

        # Detect stale records from a prior release before generic mismatch reporting.
        is_stale = False
        for prev in prev_by_id.get(aid, []):
            if (
                (prev["sha256"] and entry.get("sha256") == prev["sha256"])
                or (prev["commit"] and entry.get("commit") == prev["commit"])
                or (prev["url"] and entry.get("url") == prev["url"])
                or (prev["tag"] and entry.get("tag") == prev["tag"])
            ):
                is_stale = True
                break
        if is_stale:
            _add(findings, "stale-artifact", aid, "manifest still carries a previous release value")

        # Detect swapped identity across expected artifacts.
        swapped = any(
            other_id != aid
            and (
                entry.get("sha256") == other_shas[other_id]
                or entry.get("url") == other_urls[other_id]
            )
            for other_id in expected_map
        )
        if swapped:
            _add(findings, "swapped-artifact", aid, "artifact carries another expected artifact's digest or URL")

        if exp["release_tag"] is not None and manifest.get("release") != exp["release_tag"]:
            _add(findings, "tag-mismatch", aid, "release tag differs from independent pin")
        if entry.get("repo", entry.get("repository")) != exp["repo"]:
            _add(findings, "repo-mismatch", aid, "artifact repo does not match expected repo")
        if entry.get("url") != exp["url"]:
            _add(findings, "url-mismatch", aid, "artifact URL does not match expected URL")
        if not _is_pos_int(entry.get("size")) or entry.get("size") != exp["size"]:
            _add(findings, "size-mismatch", aid, "artifact size does not match expected positive integer size")
        if entry.get("sha256") != exp["sha256"]:
            _add(findings, "sha256-mismatch", aid, "artifact sha256 does not match expected sha256")
        if entry.get("commit") != exp["commit"]:
            _add(findings, "commit-mismatch", aid, "artifact commit does not match expected commit")
        if entry.get("tag") != exp["tag"]:
            _add(findings, "tag-mismatch", aid, "artifact tag does not match expected tag")
        if sums_map.get(exp["filename"]) != exp["sha256"]:
            _add(findings, "sums-manifest-mismatch", aid, "expected filename/digest missing or mismatched in SHA256SUMS")

    return {
        "schema": EXPECTED_SCHEMA,
        "status": "PREFLIGHT_OK" if not findings else "REFUSED",
        "authenticity": "unverified",
        "preserved_entries": sorted(preserved),
        "findings": findings,
        "note": (
            "Offline consistency check only against independently supplied expected metadata and SHA256SUMS. "
            "No detached signature or trust anchor is checked here; artifacts are not authenticated."
        ),
    }


def format_report(report):
    lines = [
        f"STATUS: {report['status']}",
        f"AUTHENTICITY: {report['authenticity']}",
        f"PRESERVED_UNRELATED: {', '.join(report['preserved_entries']) or '(none)'}",
    ]
    if report["findings"]:
        lines.append(f"FINDINGS ({len(report['findings'])}):")
        for item in report["findings"]:
            lines.append(f"  [{item['code']}] {item['scope']}: {item['message']}")
    lines.append(
        "NOTE: Offline consistency check only against operator-supplied expected metadata and SHA256SUMS; "
        "detached signatures and trust anchors are not verified, and artifacts are not authenticated."
    )
    return "\n".join(lines)


def _parse_args(argv):
    manifest = None
    sums = None
    expected = None
    fmt = "text"
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--manifest" and manifest is None and idx + 1 < len(argv):
            manifest = pathlib.Path(argv[idx + 1])
            idx += 2
        elif tok == "--sums" and sums is None and idx + 1 < len(argv):
            sums = pathlib.Path(argv[idx + 1])
            idx += 2
        elif tok == "--expected" and expected is None and idx + 1 < len(argv):
            expected = pathlib.Path(argv[idx + 1])
            idx += 2
        elif tok == "--format" and idx + 1 < len(argv) and argv[idx + 1] in ("text", "json"):
            fmt = argv[idx + 1]
            idx += 2
        else:
            raise Refused("usage")
    if manifest is None or sums is None or expected is None:
        raise Refused("usage")
    return manifest, sums, expected, fmt


def main(argv):
    try:
        manifest_path, sums_path, expected_path, fmt = _parse_args(argv)
        manifest = _load_json(manifest_path)
        sums_text = _read_regular_text(sums_path)
        expected = _load_json(expected_path)
        report = compare_distribution(manifest, sums_text, expected)
    except (Refused, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    if fmt == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0 if report["status"] == "PREFLIGHT_OK" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
