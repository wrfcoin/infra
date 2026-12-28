#!/usr/bin/env python3
"""Offline unit and CLI tests for testnet/scripts/distribution_preflight.py.

Synthetic fixtures only; no signing, keys, network, or live services.
Uses stdlib unittest so it runs directly with python3 or under pytest.

Run: python3 scripts/tests/test_distribution_preflight.py
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "testnet" / "scripts"))
import distribution_preflight as dp  # noqa: E402


def h(label):
    return hashlib.sha256(label.encode()).hexdigest()


SRC_COMMIT = h("core4-source-v1")[:40]

WIN_V1 = {
    "id": "node-windows-x86_64",
    "kind": "file",
    "repo": "wrfcoin/core4",
    "url": "https://github.com/wrfcoin/core4/releases/download/v888-windows-preview-12/wrfcoin-node-0.12.0-gf1fc7adb-windows-x86_64-setup.exe",
    "size": 14512701,
    "sha256": h("win-v1"),
    "tag": "v888-windows-preview-12",
    "commit": "f1fc7adb" + h("win-v1-tail")[:32],
    "signedBy": None,
    "published": True,
}
APK_V1 = {
    "id": "android-apk",
    "kind": "file",
    "repo": "wrfcoin/mobile",
    "url": "https://wrfcoin.com/downloads/wrfcoin-0.2.0-10-a2f3fb6f9c83.apk",
    "size": 81654174,
    "sha256": h("apk-v1"),
    "commit": "a2f3fb6f9c83" + h("apk-v1-tail")[:28],
    "signedBy": "WRFCoin release key (synthetic)",
    "published": True,
}

WIN_V2_COMMIT = "1234abcd" + h("win-v2-tail")[:32]
WIN_V2 = {
    "id": "node-windows-x86_64",
    "kind": "file",
    "repo": "wrfcoin/core4",
    "url": "https://github.com/wrfcoin/core4/releases/download/v888-windows-preview-13/wrfcoin-node-0.13.0-g1234abcd-windows-x86_64-setup.exe",
    "size": 15000000,
    "sha256": h("win-v2"),
    "tag": "v888-windows-preview-13",
    "commit": WIN_V2_COMMIT,
    "signedBy": None,
    "published": True,
}
APK_V2_COMMIT = "deadbeef0123" + h("apk-v2-tail")[:28]
APK_V2 = {
    "id": "android-apk",
    "kind": "file",
    "repo": "wrfcoin/mobile",
    "url": "https://wrfcoin.com/downloads/wrfcoin-0.2.1-11-deadbeef0123.apk",
    "size": 82000000,
    "sha256": h("apk-v2"),
    "commit": APK_V2_COMMIT,
    "signedBy": "WRFCoin release key (synthetic)",
    "published": True,
}


def make_manifest(win=WIN_V1, apk=APK_V1, extra=()):
    return {
        "generated": "2026-12-28T00:00:00Z",
        "release": None,
        "artifacts": [
            {
                "id": "node-source",
                "kind": "git",
                "repo": "wrfcoin/core4",
                "url": "https://github.com/wrfcoin/core4",
                "tag": None,
                "commit": SRC_COMMIT,
                "published": True,
            },
            copy.deepcopy(apk),
            {
                "id": "cli-source",
                "kind": "git",
                "repo": "wrfcoin/core4",
                "url": "https://github.com/wrfcoin/core4",
                "tag": None,
                "commit": SRC_COMMIT,
                "published": True,
            },
            {
                "id": "cli-linux-x86_64",
                "kind": "file",
                "url": None,
                "size": None,
                "sha256": None,
                "signedBy": None,
                "published": False,
            },
            copy.deepcopy(win),
            *[copy.deepcopy(item) for item in extra],
        ],
    }


def make_sums(manifest):
    lines = []
    for a in manifest["artifacts"]:
        if a.get("kind") == "file" and a.get("published") is True:
            name = a["url"].rsplit("/", 1)[-1]
            lines.append(f"{a['sha256']}  {name}\n")
    return "".join(lines)


def make_expected(win=WIN_V1, apk=APK_V1, previous=()):
    def entry(item):
        return {
            "repo": item["repo"],
            "url": item["url"],
            "filename": item["url"].rsplit("/", 1)[-1],
            "size": item["size"],
            "sha256": item["sha256"],
            "commit": item["commit"],
            "tag": item.get("tag"),
        }

    return {
        "schema": dp.EXPECTED_SCHEMA,
        "artifacts": {
            "node-windows-x86_64": entry(win),
            "android-apk": entry(apk),
        },
        "unchanged": {a["id"]: a for a in make_manifest()["artifacts"]
                      if a["id"] not in (win["id"], apk["id"])},
        "previous": [
            {
                "id": p["id"],
                "sha256": p["sha256"],
                "commit": p["commit"],
                "url": p["url"],
                "tag": p.get("tag"),
            }
            for p in previous
        ],
    }


class DistributionPreflightTests(unittest.TestCase):
    def codes(self, report):
        return {f["code"] for f in report["findings"]}

    def test_current_public_record_shape_and_unrelated_entries_preserved(self):
        extra_file = {
            "id": "cli-macos-arm64",
            "kind": "file",
            "repo": "wrfcoin/core4",
            "url": "https://github.com/wrfcoin/core4/releases/download/v888-cli-1/wrfcoin-cli-macos-arm64.tar.gz",
            "size": 4096,
            "sha256": h("cli-macos"),
            "tag": "v888-cli-1",
            "commit": SRC_COMMIT,
            "signedBy": None,
            "published": True,
        }
        manifest = make_manifest(extra=[extra_file])
        sums = make_sums(manifest)
        expected = make_expected()
        self.assertEqual(dp.compare_distribution(manifest, sums, expected)["status"], "REFUSED")
        expected["unchanged"][extra_file["id"]] = extra_file
        report = dp.compare_distribution(manifest, sums, expected)
        self.assertEqual(report["status"], "PREFLIGHT_OK")
        self.assertEqual(report["findings"], [])
        self.assertEqual(
            report["preserved_entries"],
            ["cli-linux-x86_64", "cli-macos-arm64", "cli-source", "node-source"],
        )
        self.assertEqual(report["authenticity"], "unverified")

    def test_independent_pins_cover_every_unrelated_entry(self):
        for mutate in ("change", "remove", "malformed"):
            manifest, expected = make_manifest(), make_expected()
            if mutate == "change":
                manifest["artifacts"][0]["commit"] = "1a" * 20
            elif mutate == "remove":
                manifest["artifacts"].pop(0)
            else:
                for row in [manifest["artifacts"][0], expected["unchanged"]["node-source"]]:
                    row["url"] = "https://example.invalid/source"
            report = dp.compare_distribution(manifest, make_sums(manifest), expected)
            self.assertEqual(report["status"], "REFUSED", mutate)
            self.assertNotIn("node-source", report["preserved_entries"])

    def test_noncanonical_urls_do_not_throw_or_echo(self):
        for host in ("github.com:abc", "[bad", "github.com:", "GitHub.COM", "git\thub.com", "github.com:443"):
            url = WIN_V1["url"].replace("github.com", host)
            self.assertIsNone(dp._parse_canonical_url(url, "file"))

    def test_tool_source_tag_and_distribution_tag(self):
        m, e = make_manifest(), make_expected()
        w = m["artifacts"][4]
        w["repository"] = w.pop("repo")
        e["artifacts"][w["id"]]["release_tag"] = m["release"] = w["tag"]
        e["artifacts"][w["id"]]["tag"] = w["tag"] = "source-1"
        src = m["artifacts"][0]
        src["repository"] = src.pop("repo")
        src["url"] += "/tree/" + src["commit"]
        e["unchanged"][src["id"]] = copy.deepcopy(src)
        def status():
            return dp.compare_distribution(m, make_sums(m), e)["status"]
        self.assertEqual(status(), "PREFLIGHT_OK")
        pin = e["artifacts"][w["id"]]
        pin["url"] = w["url"] = w["url"].replace("/wrfcoin/core4/", "/wrfcoin/infra/")
        self.assertEqual(status(), "REFUSED")
        pin["distribution_repo"] = "wrfcoin/infra"
        self.assertEqual(status(), "PREFLIGHT_OK")
        m["release"] = "other"
        self.assertEqual(status(), "REFUSED")
        m["release"] = WIN_V1["tag"]
        w["repo"] = "wrfcoin/other"
        self.assertEqual(status(), "REFUSED")
        del w["repo"]
        src["url"] = src["url"][:-1] + ("a" if src["url"][-1] != "a" else "b")
        e["unchanged"][src["id"]] = copy.deepcopy(src)
        self.assertEqual(status(), "REFUSED")

    def test_synthetic_version_rotation_and_stale_refusal(self):
        v2_manifest = make_manifest(win=WIN_V2, apk=APK_V2)
        v2_sums = make_sums(v2_manifest)
        v2_expected = make_expected(win=WIN_V2, apk=APK_V2, previous=[WIN_V1, APK_V1])
        ok = dp.compare_distribution(v2_manifest, v2_sums, v2_expected)
        self.assertEqual(ok["status"], "PREFLIGHT_OK")

        # Stale full v1 manifest against v2 expected -> stale-artifact.
        v1_manifest = make_manifest(win=WIN_V1, apk=APK_V1)
        stale = dp.compare_distribution(v1_manifest, make_sums(v1_manifest), v2_expected)
        self.assertEqual(stale["status"], "REFUSED")
        self.assertIn("stale-artifact", self.codes(stale))

        # Half-rotated manifest (new Windows, old APK) -> stale-artifact.
        half = make_manifest(win=WIN_V2, apk=APK_V1)
        half_res = dp.compare_distribution(half, make_sums(half), v2_expected)
        self.assertEqual(half_res["status"], "REFUSED")
        self.assertIn("stale-artifact", self.codes(half_res))

        # New manifest paired with old SHA256SUMS -> refused.
        mixed_sums = dp.compare_distribution(v2_manifest, make_sums(v1_manifest), v2_expected)
        self.assertEqual(mixed_sums["status"], "REFUSED")
        self.assertIn("sums-manifest-mismatch", self.codes(mixed_sums))

    def test_swapped_entries_and_sums_digests_refused(self):
        # Windows entry carries APK sha256/url.
        swapped = make_manifest()
        for a in swapped["artifacts"]:
            if a["id"] == "node-windows-x86_64":
                a["sha256"] = APK_V1["sha256"]
        res = dp.compare_distribution(swapped, make_sums(swapped), make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("swapped-artifact", self.codes(res))

        # SHA256SUMS swaps digests between the two filenames.
        manifest = make_manifest()
        apk_name = APK_V1["url"].rsplit("/", 1)[-1]
        win_name = WIN_V1["url"].rsplit("/", 1)[-1]
        bad_sums = f"{WIN_V1['sha256']}  {apk_name}\n{APK_V1['sha256']}  {win_name}\n"
        res = dp.compare_distribution(manifest, bad_sums, make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("sums-manifest-mismatch", self.codes(res))

    def test_duplicate_manifest_and_sums_entries_refused(self):
        # Duplicate id in manifest.
        dup_id = make_manifest(extra=[WIN_V1])
        res = dp.compare_distribution(dup_id, make_sums(make_manifest()), make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("duplicate-id", self.codes(res))

        # Duplicate filename across distinct ids.
        alias = {
            **APK_V1,
            "id": "android-alias",
            "url": f"https://www.wrfcoin.com/downloads/{APK_V1['url'].rsplit('/', 1)[-1]}",
            "sha256": h("other-sha"),
        }
        dup_name = make_manifest(extra=[alias])
        res = dp.compare_distribution(dup_name, make_sums(make_manifest()), make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("duplicate-filename", self.codes(res))

        # Duplicate sha256 across distinct ids.
        dup_sha_item = {
            **APK_V1,
            "id": "android-copy",
            "url": "https://wrfcoin.com/downloads/wrfcoin-0.2.0-10-copy.apk",
        }
        dup_sha = make_manifest(extra=[dup_sha_item])
        res = dp.compare_distribution(dup_sha, make_sums(dup_sha), make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("duplicate-sha256", self.codes(res))

        # Duplicate line in SHA256SUMS.
        manifest = make_manifest()
        good_sums = make_sums(manifest)
        first_line = good_sums.splitlines(keepends=True)[0]
        res = dp.compare_distribution(manifest, good_sums + first_line, make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("sums-duplicate-filename", self.codes(res))

        # Extra unrelated/stale line in SHA256SUMS not in manifest.
        extra_sums = good_sums + f"{h('stale-extra')}  old-unrelated.bin\n"
        res = dp.compare_distribution(manifest, extra_sums, make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("sums-manifest-mismatch", self.codes(res))

    def test_malformed_urls_checksums_sizes_sums_and_no_untrusted_echo(self):
        sentinel = "UNTRUSTED_ECHO_GUARD_7b1c"
        manifest = make_manifest()
        manifest["artifacts"].append({"id": sentinel, "kind": "invalid"})
        res = dp.compare_distribution(manifest, make_sums(make_manifest()), make_expected())
        self.assertEqual(res["status"], "REFUSED")
        self.assertIn("malformed-artifact", self.codes(res))
        self.assertNotIn(sentinel, json.dumps(res["findings"]))
        self.assertNotIn(sentinel, dp.format_report(res))

        # Malformed SHA256SUMS lines.
        m = make_manifest()
        for bad_sums in (
            "not-a-checksum-line\n",
            f"{APK_V1['sha256']} *{APK_V1['url'].rsplit('/', 1)[-1]}\n",
            f"{APK_V1['sha256']}  ../evil.apk\n",
            f"{'0' * 64}  {APK_V1['url'].rsplit('/', 1)[-1]}\n",
        ):
            r = dp.compare_distribution(m, bad_sums, make_expected())
            self.assertEqual(r["status"], "REFUSED")
            self.assertIn("sums-malformed-line", self.codes(r))

        # Unsafe URL in expected/manifest.
        bad_m = make_manifest(
            apk={**APK_V1, "url": f"{APK_V1['url']}?x=1"}
        )
        r = dp.compare_distribution(bad_m, make_sums(make_manifest()), make_expected())
        self.assertEqual(r["status"], "REFUSED")
        self.assertIn("invalid-url", self.codes(r))

        # Size mismatch & zero/placeholder.
        bad_size = make_manifest(win={**WIN_V1, "size": 0})
        r = dp.compare_distribution(bad_size, make_sums(bad_size), make_expected())
        self.assertEqual(r["status"], "REFUSED")
        self.assertIn("size-mismatch", self.codes(r))

    def test_previous_record_validation_and_optional_omission(self):
        manifest = make_manifest()
        sums = make_sums(manifest)

        # Optional previous omitted or [] remains valid.
        exp_omitted = make_expected()
        del exp_omitted["previous"]
        self.assertEqual(dp.compare_distribution(manifest, sums, exp_omitted)["status"], "PREFLIGHT_OK")
        exp_empty = make_expected()
        exp_empty["previous"] = []
        self.assertEqual(dp.compare_distribution(manifest, sums, exp_empty)["status"], "PREFLIGHT_OK")

        # Valid previous record with full identity fields (as in version rotation).
        exp_valid_full = make_expected(win=WIN_V2, apk=APK_V2, previous=[WIN_V1, APK_V1])
        m_v2 = make_manifest(win=WIN_V2, apk=APK_V2)
        self.assertEqual(dp.compare_distribution(m_v2, make_sums(m_v2), exp_valid_full)["status"], "PREFLIGHT_OK")

        # Invalid previous entries must all be refused.
        bad_previous = [
            {},
            {"id": "unknown", "commit": WIN_V1["commit"]},
            {"id": "node-windows-x86_64"},
            {"id": "node-windows-x86_64", "sha256": None, "commit": None, "url": None, "tag": None},
            {"id": "node-windows-x86_64", "sha256": "bad"},
            {"id": "node-windows-x86_64", "sha256": "0" * 64},
            {"id": "node-windows-x86_64", "commit": "abc1234"},
            {"id": "node-windows-x86_64", "url": "https://evil.example/x.exe"},
            {"id": "node-windows-x86_64", "tag": " invalid "},
            {"id": "node-windows-x86_64", "repo": "other/core4", "sha256": WIN_V1["sha256"]},
            {"id": "node-windows-x86_64", "filename": "../bad.exe", "sha256": WIN_V1["sha256"]},
            {"id": "node-windows-x86_64", "size": 0, "sha256": WIN_V1["sha256"]},
            {"id": "node-windows-x86_64", "sha256": WIN_V1["sha256"], "extra": "x"},
            # One valid field does not excuse a malformed sibling field.
            {"id": "node-windows-x86_64", "sha256": WIN_V1["sha256"], "commit": "bad"},
            {"id": "node-windows-x86_64", "sha256": WIN_V1["sha256"], "url": "http://wrfcoin.com/downloads/a.apk"},
            {"id": "node-windows-x86_64", "sha256": WIN_V1["sha256"], "tag": "bad/tag"},
        ]
        for entry in bad_previous:
            with self.subTest(entry=entry):
                exp = make_expected(win=WIN_V2, apk=APK_V2)
                exp["previous"] = [entry]
                res = dp.compare_distribution(m_v2, make_sums(m_v2), exp)
                self.assertEqual(res["status"], "REFUSED")
                self.assertIn("expected-previous-invalid", self.codes(res))

    def test_cli_relative_paths_symlinks_traversal_and_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            real = root / "real"
            real.mkdir()
            manifest = make_manifest()
            (real / "manifest.json").write_text(json.dumps(manifest))
            (real / "SHA256SUMS").write_text(make_sums(manifest))
            (real / "expected.json").write_text(json.dumps(make_expected()))

            # Parent symlink refused.
            link = root / "link"
            link.symlink_to(real, target_is_directory=True)
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = dp.main([
                    "--manifest", str(link / "manifest.json"),
                    "--sums", str(real / "SHA256SUMS"),
                    "--expected", str(real / "expected.json"),
                ])
            self.assertEqual(code, 1)
            self.assertIn("symlink", err.getvalue())

            # Parent traversal refused.
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = dp.main([
                    "--manifest", str(real / "../real/manifest.json"),
                    "--sums", str(real / "SHA256SUMS"),
                    "--expected", str(real / "expected.json"),
                ])
            self.assertEqual(code, 1)
            self.assertIn("traversal", err.getvalue())

            # Duplicate JSON key refused.
            (real / "dup.json").write_text('{"artifacts": [], "artifacts": []}')
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                code = dp.main([
                    "--manifest", str(real / "dup.json"),
                    "--sums", str(real / "SHA256SUMS"),
                    "--expected", str(real / "expected.json"),
                ])
            self.assertEqual(code, 1)
            self.assertIn("duplicate-key", err.getvalue())

            # Relative paths succeed and state unverified authenticity.
            cwd = os.getcwd()
            try:
                os.chdir(root)
                err, out = io.StringIO(), io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                    code = dp.main([
                        "--manifest", "real/manifest.json",
                        "--sums", "./real/SHA256SUMS",
                        "--expected", "real/expected.json",
                    ])
                self.assertEqual((code, err.getvalue()), (0, ""))
                self.assertIn("PREFLIGHT_OK", out.getvalue())
                self.assertIn("not authenticated", out.getvalue().lower())
            finally:
                os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
