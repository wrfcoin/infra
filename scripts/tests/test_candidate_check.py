#!/usr/bin/env python3
"""Offline unit and CLI tests for testnet/scripts/candidate_check.py.

Synthetic records and temporary files only; no network, Docker, secrets, or
external repositories required. Matches the wrfcoin-release-candidate/1 and
wrfcoin-release-artifacts/1 schemas and refusal codes.

Run: python3 scripts/tests/test_candidate_check.py
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "testnet" / "scripts"))
import candidate_check as cc  # noqa: E402

SEEN = set()
DROP = object()


def h(text):
    return hashlib.sha256(text.encode()).hexdigest()


CORE_COMMIT = h("core")[:40]
INFRA_COMMIT = h("infra")[:40]
SOURCE = {
    "schema": cc.SOURCE,
    "core_commit": CORE_COMMIT,
    "infra_commit": INFRA_COMMIT,
    "tag": "v1.2.3",
    "platforms": ["linux-x86_64"],
    "previous": {
        "station-registrar": {"first_install": True},
        "bond-admission": {
            "first_install": False,
            "image_digest": "sha256:" + h("prev-image"),
            "cli_sha256": h("old cli bond-admission"),
        },
    },
}
CLI_BYTES = {role: ("synthetic cli bytes for " + role).encode() for role in cc.SIDECARS}
OLD_CLI_BYTES = {role: ("old cli " + role).encode() for role in cc.SIDECARS}
WINDOWS_DIGESTS = {role: h("windows " + role) for role in cc.WINDOWS}


def sidecar_entry(role, arch="amd64", cli_sha=None, features=None, build_inputs=None):
    return {
        "arch": arch,
        "cli_sha256": cli_sha if cli_sha is not None else hashlib.sha256(CLI_BYTES[role]).hexdigest(),
        "built_by": {
            "builder": "builder-a",
            "run": "run-1",
            "features": ["hsm"] if features is None else features,
            "build_inputs_sha256": h("inputs") if build_inputs is None else build_inputs,
        },
    }


def make_artifacts(windows="full", sidecar="full"):
    win = None
    if windows == "full":
        win = {
            "repository": cc.REPOSITORY,
            "head_repository": cc.REPOSITORY,
            "event": "push",
            "run_id": "123",
            "run_attempt": "1",
            "digests": dict(WINDOWS_DIGESTS),
        }
    sc = None
    if sidecar == "full":
        sc = {role: sidecar_entry(role) for role in cc.SIDECARS}
    return {
        "schema": cc.ARTIFACTS,
        "source_sha256": cc.pin_of(SOURCE),
        "windows": win,
        "sidecar": sc,
    }


def put(doc, path, value):
    doc = copy.deepcopy(doc)
    *parents, last = path.split(".")
    at = doc
    for key in parents:
        at = at[key]
    if value is DROP:
        del at[last]
    else:
        at[last] = value
    return doc


class Case(unittest.TestCase):
    def refused(self, code, call, *args, **kwargs):
        with self.subTest(code=code), self.assertRaises(cc.Refused) as caught:
            call(*args, **kwargs)
        self.assertEqual(str(caught.exception), code)
        SEEN.add(code)

    def make_dir(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        for name, data in files.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return root

    def run_cli(self, argv):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = cc.main(argv)
        return code, err.getvalue().splitlines(), out.getvalue().splitlines()


class SourceRecordTests(Case):
    def test_valid_source_and_formatting_invariance(self):
        pin = cc.pin_of(SOURCE)
        self.assertEqual(cc.source(json.dumps(SOURCE), pin), SOURCE)
        self.assertEqual(cc.source(json.dumps(SOURCE, indent=2, sort_keys=True) + "\n", pin), SOURCE)

    def test_envelope_and_pin_refusals(self):
        raw, pin = json.dumps(SOURCE), cc.pin_of(SOURCE)
        self.refused("record-unset", cc.source, "", pin)
        for bad_pin in ("", "0" * 64, pin[:63], pin.upper(), "not-a-pin"):
            self.refused("pin-unset", cc.source, raw, bad_pin)
        self.refused("pin-mismatch", cc.source, raw, h("other"))
        self.refused("not-json", cc.source, "{", pin)
        self.refused("not-json", cc.source, '{"schema": NaN}', pin)
        self.refused("duplicate-key", cc.source, '{"tag": "v1.0.0", "tag": "v1.0.1"}', pin)

    def test_source_field_refusals(self):
        img = "previous.bond-admission.image_digest"
        for code, path, value in (
            ("source-fields", "tag", DROP),
            ("source-fields", "extra", "x"),
            ("source-schema", "schema", cc.ARTIFACTS),
            ("core_commit-unset", "core_commit", "a" * 40),
            ("core_commit-unset", "core_commit", CORE_COMMIT[:39]),
            ("infra_commit-unset", "infra_commit", "TODO"),
            ("tag-unset", "tag", "1.2.3"),
            ("tag-unset", "tag", "v1.2.3 "),
            ("tag-unset", "tag", "v1.2.3\n"),
            ("platforms-unset", "platforms", []),
            ("platforms-unset", "platforms", ["amiga"]),
            ("platforms-unset", "platforms", ["linux-x86_64", "linux-x86_64"]),
            ("previous-roles", "previous.bond-admission", DROP),
            ("previous-roles", "previous.extra-role", {"first_install": True}),
            ("previous-unset", "previous.bond-admission", None),
            ("previous-unset", "previous.bond-admission.first_install", "no"),
            ("previous-fields", "previous.station-registrar.cli_sha256", h("x")),
            ("previous-fields", "previous.bond-admission.cli_sha256", DROP),
            ("previous-fields", "previous.bond-admission.extra", "x"),
            ("previous-image-not-a-digest", img, "registrar:latest"),
            ("previous-image-not-a-digest", img, "sha256:" + "0" * 64),
            ("previous-cli-unset", "previous.bond-admission.cli_sha256", "0" * 64),
            ("bad-shape", "platforms", [["linux-x86_64"]]),
        ):
            doc = put(SOURCE, path, value)
            self.refused(code, cc.source, json.dumps(doc), cc.pin_of(doc))


class ArtifactsRecordTests(Case):
    def check(self, doc, section="sidecar", src=SOURCE):
        return cc.artifacts(json.dumps(doc), cc.pin_of(doc), cc.pin_of(src), src, section)

    def test_valid_full_and_partial_records(self):
        full = make_artifacts()
        self.assertEqual(self.check(full, "windows"), full["windows"])
        self.assertEqual(self.check(full, "sidecar"), full["sidecar"])

        # Partial records: windows may be null when checking sidecar, and vice versa.
        sidecar_only = make_artifacts(windows=None)
        self.assertEqual(self.check(sidecar_only, "sidecar"), sidecar_only["sidecar"])
        self.assertEqual(cc.checked_pin(json.dumps(sidecar_only)), cc.pin_of(sidecar_only))
        self.refused("windows-unset", self.check, sidecar_only, "windows")

        windows_only = make_artifacts(sidecar=None)
        self.assertEqual(self.check(windows_only, "windows"), windows_only["windows"])
        self.assertEqual(cc.checked_pin(json.dumps(windows_only)), cc.pin_of(windows_only))
        self.refused("sidecar-unset", self.check, windows_only, "sidecar")

    def test_artifacts_field_refusals(self):
        role = "sidecar.bond-admission"
        for code, section, path, value in (
            ("artifacts-fields", "windows", "note", "x"),
            ("artifacts-schema", "windows", "schema", cc.SOURCE),
            ("artifacts-for-another-candidate", "windows", "source_sha256", h("other")),
            ("windows-unset", "windows", "windows", None),
            ("sidecar-unset", "sidecar", "sidecar", None),
            ("windows-fields", "windows", "windows.run_id", DROP),
            ("repository", "windows", "windows.repository", "fork/core4"),
            ("repository", "windows", "windows.head_repository", "fork/core4"),
            ("event", "windows", "windows.event", "pull_request"),
            ("run", "windows", "windows.run_id", "TBD"),
            ("run", "windows", "windows.run_attempt", ""),
            ("windows-roles", "windows", "windows.digests.cli", DROP),
            ("windows-digest-unset", "windows", "windows.digests.cli", "0" * 64),
            ("windows-digests-repeat", "windows", "windows.digests.cli", WINDOWS_DIGESTS["node"]),
            ("sidecar-roles", "sidecar", role, DROP),
            ("sidecar-roles", "sidecar", "sidecar.other", sidecar_entry("bond-admission")),
            ("sidecar-fields", "sidecar", role + ".arch", DROP),
            ("sidecar-fields", "sidecar", role + ".extra", "x"),
            ("sidecar-digest-unset", "sidecar", role + ".cli_sha256", "todo"),
            ("sidecar-digest-unset", "sidecar", role + ".arch", "unknown"),
            ("built_by-fields", "sidecar", role + ".built_by.run", DROP),
            ("built_by-fields", "sidecar", role + ".built_by.extra", "x"),
            ("built_by-unset", "sidecar", role + ".built_by.builder", "placeholder"),
            ("built_by-unset", "sidecar", role + ".built_by.build_inputs_sha256", ""),
            ("built_by-unset", "sidecar", role + ".built_by.build_inputs_sha256", "0" * 64),
            ("built_by-unset", "sidecar", role + ".built_by.features", "hsm"),
            ("built_by-unset", "sidecar", role + ".built_by.features", ["hsm", ""]),
            ("previous-cli-is-the-new-cli", "sidecar", role + ".cli_sha256", h("old cli bond-admission")),
        ):
            self.refused(code, self.check, put(make_artifacts(), path, value), section)

    def test_duplicate_keys_nested_in_sidecar(self):
        raw = json.dumps(make_artifacts())
        dup = raw.replace('"arch": "amd64"', '"arch": "arm64", "arch": "amd64"', 1)
        self.assertNotEqual(dup, raw)
        self.refused("duplicate-key", cc.artifacts, dup, cc.pin_of(make_artifacts()), cc.pin_of(SOURCE), SOURCE, "sidecar")

    def test_checked_pin_refusals(self):
        self.assertEqual(cc.checked_pin(json.dumps(SOURCE)), cc.pin_of(SOURCE))
        self.assertEqual(cc.checked_pin(json.dumps(make_artifacts())), cc.pin_of(make_artifacts()))
        self.refused("tag-unset", cc.checked_pin, json.dumps(put(SOURCE, "tag", "TODO")))
        empty = make_artifacts(windows=None, sidecar=None)
        self.refused("nothing-to-approve", cc.checked_pin, json.dumps(empty))
        self.refused("artifacts-schema", cc.checked_pin, json.dumps(put(make_artifacts(), "source_sha256", "x")))
        self.refused("event", cc.checked_pin, json.dumps(put(make_artifacts(), "windows.event", "schedule")))


class VerifySidecarsTests(Case):
    def verify(self, files, src=SOURCE, art=None, arch="amd64", build_inputs=None,
               core_commit=None, infra_commit=None, tag=None, src_pin=None, art_pin=None,
               extra_paths=None):
        art = make_artifacts() if art is None else art
        folder = self.make_dir(files)
        paths = {role: folder / role for role in files}
        if extra_paths:
            paths.update(extra_paths)
        return cc.verify_sidecars(
            json.dumps(src),
            cc.pin_of(src) if src_pin is None else src_pin,
            json.dumps(art),
            cc.pin_of(art) if art_pin is None else art_pin,
            paths,
            arch=arch,
            expected_build_inputs=build_inputs,
            core_commit=core_commit,
            infra_commit=infra_commit,
            tag=tag,
        )

    def test_accepts_matching_full_and_partial_windows_records(self):
        self.assertEqual(self.verify(CLI_BYTES), [])
        self.assertEqual(self.verify(CLI_BYTES, art=make_artifacts(windows=None)), [])
        self.assertEqual(
            self.verify(
                CLI_BYTES,
                arch="amd64",
                build_inputs={"station-registrar": h("inputs")},
                core_commit=CORE_COMMIT,
                infra_commit=INFRA_COMMIT,
                tag="v1.2.3",
            ),
            [],
        )

    def test_arch_and_build_inputs_and_candidate_binding_refusals(self):
        self.assertEqual(self.verify(CLI_BYTES, arch="arm64"), ["arch-mismatch:bond-admission", "arch-mismatch:station-registrar"])
        self.assertEqual(self.verify(CLI_BYTES, arch=""), ["arch-unset"])
        self.assertEqual(self.verify(CLI_BYTES, arch="unknown"), ["arch-unset"])
        self.assertEqual(
            self.verify(CLI_BYTES, build_inputs={"bond-admission": h("other-inputs")}),
            ["build-inputs-mismatch:bond-admission"],
        )
        self.assertEqual(self.verify(CLI_BYTES, core_commit=h("other")[:40]), ["core-commit-mismatch"])
        self.assertEqual(self.verify(CLI_BYTES, infra_commit=h("other")[:40]), ["infra-commit-mismatch"])
        self.assertEqual(self.verify(CLI_BYTES, tag="v9.9.9"), ["tag-mismatch"])
        other_src = put(SOURCE, "tag", "v9.9.9")
        self.assertEqual(self.verify(CLI_BYTES, src=other_src), ["artifacts-for-another-candidate"])
        self.assertEqual(self.verify(CLI_BYTES, art=make_artifacts(sidecar=None)), ["sidecar-unset"])

    def test_digest_wrong_role_previous_missing_and_substituted_paths(self):
        self.assertEqual(self.verify({**CLI_BYTES, "station-registrar": b"tampered"}), ["digest:station-registrar"])
        swapped = {
            "station-registrar": CLI_BYTES["bond-admission"],
            "bond-admission": CLI_BYTES["station-registrar"],
        }
        self.assertEqual(
            self.verify(swapped),
            ["payload-is-other-role:bond-admission", "payload-is-other-role:station-registrar"],
        )
        self.assertEqual(
            self.verify({**CLI_BYTES, "bond-admission": OLD_CLI_BYTES["bond-admission"]}),
            ["payload-is-previous:bond-admission"],
        )
        # Missing role in mapping
        self.assertEqual(self.verify({"station-registrar": CLI_BYTES["station-registrar"]}), ["role-set"])

        # Missing, symlinked, and directory-substituted paths
        folder = self.make_dir(CLI_BYTES)
        missing = folder / "does-not-exist"
        self.assertEqual(
            cc.verify_sidecars(
                json.dumps(SOURCE), cc.pin_of(SOURCE),
                json.dumps(make_artifacts()), cc.pin_of(make_artifacts()),
                {"station-registrar": missing, "bond-admission": folder / "bond-admission"},
                arch="amd64",
            ),
            ["payload-missing:station-registrar"],
        )
        sym = folder / "sym-registrar"
        os.symlink(folder / "station-registrar", sym)
        self.assertEqual(
            cc.verify_sidecars(
                json.dumps(SOURCE), cc.pin_of(SOURCE),
                json.dumps(make_artifacts()), cc.pin_of(make_artifacts()),
                {"station-registrar": sym, "bond-admission": folder / "bond-admission"},
                arch="amd64",
            ),
            ["payload-is-symlink:station-registrar"],
        )
        sub_dir = folder / "dir-registrar"
        sub_dir.mkdir()
        self.assertEqual(
            cc.verify_sidecars(
                json.dumps(SOURCE), cc.pin_of(SOURCE),
                json.dumps(make_artifacts()), cc.pin_of(make_artifacts()),
                {"station-registrar": sub_dir, "bond-admission": folder / "bond-admission"},
                arch="amd64",
            ),
            ["payload-not-regular-file:station-registrar"],
        )
        # Record file substituted as payload
        src_path = folder / "source.json"
        art_path = folder / "artifacts.json"
        src_path.write_text(json.dumps(SOURCE))
        art_path.write_text(json.dumps(make_artifacts()))
        code, err, _ = self.run_cli([
            "verify", str(src_path), cc.pin_of(SOURCE),
            str(art_path), cc.pin_of(make_artifacts()),
            "--arch", "amd64",
            f"station-registrar={src_path}",
            f"bond-admission={folder / 'bond-admission'}",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(err, ["REFUSED: payload-is-record:station-registrar"])

    def test_previous_cli_equal_to_new_cli_refused_in_artifacts(self):
        art = put(make_artifacts(), "sidecar.bond-admission.cli_sha256", h("old cli bond-admission"))
        self.assertEqual(self.verify(CLI_BYTES, art=art), ["previous-cli-is-the-new-cli"])


class CommandLineTests(Case):
    def test_pin_and_verify_end_to_end(self):
        art = make_artifacts(windows=None)
        folder = self.make_dir({
            "source.json": json.dumps(SOURCE).encode(),
            "artifacts.json": json.dumps(art).encode(),
            **CLI_BYTES,
        })
        src_pin, art_pin = cc.pin_of(SOURCE), cc.pin_of(art)
        self.assertEqual(self.run_cli(["pin", str(folder / "source.json")]), (0, [], [src_pin]))
        self.assertEqual(self.run_cli(["pin", str(folder / "artifacts.json")]), (0, [], [art_pin]))

        verify_args = [
            "verify", str(folder / "source.json"), src_pin,
            str(folder / "artifacts.json"), art_pin,
            "--arch", "amd64",
            f"station-registrar={folder / 'station-registrar'}",
            f"bond-admission={folder / 'bond-admission'}",
        ]
        code, err, out = self.run_cli(verify_args)
        self.assertEqual((code, err), (0, []))
        self.assertTrue(out[0].startswith("RECORD_VERIFIED sidecar=2 "), out)
        self.assertIn("does not prove image provenance", out[1])

        # Symlinked record file refused
        sym_src = folder / "sym-source.json"
        os.symlink(folder / "source.json", sym_src)
        code, err, _ = self.run_cli(["pin", str(sym_src)])
        self.assertEqual((code, err), (1, ["REFUSED: record-is-symlink"]))

        # Missing record file refused
        code, err, _ = self.run_cli(["pin", str(folder / "missing.json")])
        self.assertEqual((code, err), (1, ["REFUSED: record-missing"]))

        # Optional checks pass and fail
        code, err, _ = self.run_cli(
            verify_args + ["--core-commit", CORE_COMMIT, "--infra-commit", INFRA_COMMIT,
                           "--tag", "v1.2.3", "--build-inputs", f"bond-admission={h('inputs')}"]
        )
        self.assertEqual((code, err), (0, []))
        code, err, _ = self.run_cli(verify_args + ["--build-inputs", "bond-admission=bad"])
        self.assertEqual((code, err), (1, ["REFUSED: build-inputs-set"]))

    def test_parent_symlink_traversal_relative_paths_and_unsupported_platform(self):
        art = make_artifacts(windows=None)
        folder = self.make_dir({
            "real/source.json": json.dumps(SOURCE).encode(),
            "real/artifacts.json": json.dumps(art).encode(),
            "real/station-registrar": CLI_BYTES["station-registrar"],
            "real/bond-admission": CLI_BYTES["bond-admission"],
        })
        src_pin, art_pin = cc.pin_of(SOURCE), cc.pin_of(art)
        link_dir = folder / "link"
        os.symlink(folder / "real", link_dir, target_is_directory=True)

        # Parent symlink on record path (pin and verify for source and artifacts).
        code, err, _ = self.run_cli(["pin", str(link_dir / "source.json")])
        self.assertEqual((code, err), (1, ["REFUSED: record-is-symlink"]))
        for rec_args in (
            [str(link_dir / "source.json"), src_pin, str(folder / "real/artifacts.json"), art_pin],
            [str(folder / "real/source.json"), src_pin, str(link_dir / "artifacts.json"), art_pin],
        ):
            code, err, _ = self.run_cli([
                "verify", *rec_args, "--arch", "amd64",
                f"station-registrar={folder / 'real/station-registrar'}",
                f"bond-admission={folder / 'real/bond-admission'}",
            ])
            self.assertEqual((code, err), (1, ["REFUSED: record-is-symlink"]))

        # Parent symlink on payload paths (both roles).
        code, err, _ = self.run_cli([
            "verify", str(folder / "real/source.json"), src_pin,
            str(folder / "real/artifacts.json"), art_pin,
            "--arch", "amd64",
            f"station-registrar={link_dir / 'station-registrar'}",
            f"bond-admission={link_dir / 'bond-admission'}",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(
            err,
            ["REFUSED: payload-is-symlink:bond-admission", "REFUSED: payload-is-symlink:station-registrar"],
        )

        # Parent traversal ('..') refused on record and payload paths (without normalization).
        code, err, _ = self.run_cli(["pin", str(folder / "real/../real/source.json")])
        self.assertEqual((code, err), (1, ["REFUSED: record-path-traversal"]))
        code, err, _ = self.run_cli(["pin", "../source.json"])
        self.assertEqual((code, err), (1, ["REFUSED: record-path-traversal"]))
        code, err, _ = self.run_cli([
            "verify", str(folder / "real/source.json"), src_pin,
            str(folder / "real/artifacts.json"), art_pin,
            "--arch", "amd64",
            f"station-registrar={folder / 'real/../real/station-registrar'}",
            f"bond-admission={folder / 'real/bond-admission'}",
        ])
        self.assertEqual((code, err), (1, ["REFUSED: payload-path-traversal:station-registrar"]))

        # Trailing slash refused as non-regular file.
        code, err, _ = self.run_cli(["pin", str(folder / "real") + "/"])
        self.assertEqual((code, err), (1, ["REFUSED: record-not-regular-file"]))

        # Relative paths remain supported for both records and payloads.
        cwd = os.getcwd()
        try:
            os.chdir(folder)
            self.assertEqual(self.run_cli(["pin", "real/source.json"]), (0, [], [src_pin]))
            self.assertEqual(self.run_cli(["pin", "./real/artifacts.json"]), (0, [], [art_pin]))
            code, err, out = self.run_cli([
                "verify", "real/source.json", src_pin,
                "./real/artifacts.json", art_pin,
                "--arch", "amd64",
                "station-registrar=real/station-registrar",
                "bond-admission=./real/bond-admission",
            ])
            self.assertEqual((code, err), (0, []))
            self.assertTrue(out[0].startswith("RECORD_VERIFIED sidecar=2 "), out)
        finally:
            os.chdir(cwd)

        # Unsupported environments fail explicitly instead of falling back to 0.
        with mock.patch.object(cc.os, "supports_dir_fd", set()):
            code, err, _ = self.run_cli(["pin", str(folder / "real/source.json")])
            self.assertEqual((code, err), (1, ["REFUSED: unsupported-platform"]))
        for attr in ("O_DIRECTORY", "O_NOFOLLOW"):
            saved = getattr(cc.os, attr)
            delattr(cc.os, attr)
            try:
                code, err, _ = self.run_cli(["pin", str(folder / "real/source.json")])
                self.assertEqual((code, err), (1, ["REFUSED: unsupported-platform"]))
            finally:
                setattr(cc.os, attr, saved)

        SEEN.update({"record-path-traversal", "unsupported-platform"})

    def test_role_set_and_usage_refusals(self):
        args = [f"{role}=x" for role in cc.SIDECARS]
        self.assertEqual(set(cc.roles(args)), set(cc.SIDECARS))
        for bad in (args[1:], args + ["station-registrar=y"], args[1:] + ["other=x"],
                    args[1:] + ["station-registrar="], args[1:] + ["station-registrar"]):
            self.refused("role-set", cc.roles, bad)

        for argv in (
            [],
            ["approve"],
            ["generate"],
            ["pin"],
            ["pin", "a", "b"],
            ["verify"],
            ["verify", "s", "sp", "a", "ap", "station-registrar=x", "bond-admission=y"],  # missing --arch
            ["verify", "s", "sp", "a", "ap", "--arch", "amd64", "--arch", "arm64", "station-registrar=x", "bond-admission=y"],
            ["verify", "s", "sp", "a", "ap", "--arch", "amd64", "--unknown", "x", "station-registrar=x", "bond-admission=y"],
        ):
            code, err, _ = self.run_cli(argv)
            self.assertEqual(code, 1, argv)
            self.assertEqual(err, ["REFUSED: usage"], argv)
        SEEN.add("usage")


class ZEveryCoreRuleHasACase(unittest.TestCase):
    def test_every_core_refusal_code_was_seen(self):
        text = (REPO_ROOT / "testnet" / "scripts" / "candidate_check.py").read_text()
        lines = text.splitlines()
        codes = {
            m.group(1)
            for n, line in enumerate(lines)
            if (m := re.search(r'"([a-z_]+(?:-[a-z]+)*)"\)$', line))
            and re.search(r"\b(need|fields)\(", lines[n - 1] + line)
        }
        codes |= set(re.findall(r'Refused\("([a-z-]+)"\)', text))
        codes |= {"windows-unset", "sidecar-unset"}
        # Exclude CLI/file codes exercised in CommandLineTests/VerifySidecarsTests assertions.
        cli_codes = {
            "record-missing", "record-is-symlink", "record-not-regular-file",
            "build-inputs-set", "arch-unset", "core-commit-mismatch",
            "infra-commit-mismatch", "tag-mismatch",
        }
        missing = (codes - cli_codes) - SEEN
        self.assertGreater(len(codes), 35, sorted(codes))
        self.assertEqual(missing, set())


def load_tests(loader, _tests, _pattern):
    return unittest.TestSuite(
        loader.loadTestsFromTestCase(c)
        for c in (
            SourceRecordTests,
            ArtifactsRecordTests,
            VerifySidecarsTests,
            CommandLineTests,
            ZEveryCoreRuleHasACase,
        )
    )


if __name__ == "__main__":
    unittest.main()
