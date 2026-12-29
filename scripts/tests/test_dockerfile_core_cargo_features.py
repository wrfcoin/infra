#!/usr/bin/env python3
"""Offline tests for Dockerfile.core CARGO_FEATURES ARG and non-empty guard."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DEFAULT_DOCKERFILE = Path(__file__).resolve().parents[2] / "infra/docker/Dockerfile.core"
EXPECTED_DEFAULT = "full-mining,p2p,hsm,upgrade-notice-fetch"


def extract_node_builder(dockerfile_text: str) -> tuple[str | None, str]:
    m = re.search(
        r"^FROM builder-base AS node-builder\n(.*?)^FROM ",
        dockerfile_text,
        re.MULTILINE | re.DOTALL,
    )
    if not m:
        raise AssertionError("node-builder stage not found")
    stage = m.group(1)
    arg_m = re.search(r'^ARG CARGO_FEATURES="([^"]*)"$', stage, re.MULTILINE)
    default_val = arg_m.group(1) if arg_m else None
    run_m = re.search(r"^RUN (.*?)\n\s*\n", stage + "\n\n", re.MULTILINE | re.DOTALL)
    if not run_m:
        raise AssertionError("node-builder RUN step not found")
    # Collapse Dockerfile backslash line continuations the same way BuildKit does.
    script = re.sub(r"\\\n", "", run_m.group(1))
    return default_val, script


def run_stage_script(script: str, cargo_features: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as td:
        bin_dir = Path(td)
        cargo_log = bin_dir / "cargo.args"
        stub = bin_dir / "cargo"
        stub.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{cargo_log}'\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", CARGO_FEATURES=cargo_features)
        proc = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
        proc.cargo_args = cargo_log.read_text(encoding="utf-8").splitlines() if cargo_log.exists() else []  # type: ignore[attr-defined]
        return proc


class DockerfileCoreCargoFeaturesTests(unittest.TestCase):
    def setUp(self) -> None:
        df = Path(os.environ.get("DOCKERFILE_CORE_PATH", DEFAULT_DOCKERFILE))
        self.text = df.read_text(encoding="utf-8")
        self.default_val, self.script = extract_node_builder(self.text)

    def test_declares_exact_default(self) -> None:
        self.assertEqual(self.default_val, EXPECTED_DEFAULT)
        self.assertIn('--features "${CARGO_FEATURES}"', self.script)

    def test_refuses_empty_value(self) -> None:
        for bad in ("", "   ", "\t\n"):
            proc = run_stage_script(self.script, bad)
            self.assertNotEqual(proc.returncode, 0, f"expected refusal for {bad!r}")
            self.assertEqual(proc.cargo_args, [], f"cargo ran for {bad!r}")
            self.assertIn("must not be empty", proc.stderr)

    def test_forwards_default_and_custom_features(self) -> None:
        for val in (
            EXPECTED_DEFAULT,
            "full-mining,p2p,hsm,upgrade-notice-fetch,local-proposal-reservation,pin-rejection-fence",
        ):
            proc = run_stage_script(self.script, val)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            idx = proc.cargo_args.index("--features")
            self.assertEqual(proc.cargo_args[idx + 1], val)


if __name__ == "__main__":
    unittest.main()
