"""Exercise the actual container build instruction with a local fake Cargo."""
import os
from pathlib import Path
import re
import subprocess

import pytest


FILE = Path(__file__).resolve().parents[2] / "infra/docker/Dockerfile.core"
PIN = "0123456789abcdef" * 2 + "01234567"


def default_features():
    """The feature list Docker supplies when no build argument is given."""
    return re.search(r'^ARG CARGO_FEATURES="([^"]+)"$', stage("node-builder")[0], re.M).group(1)


def stage(name):
    body = FILE.read_text().split("FROM builder-base AS " + name + "\n", 1)[1].split("\nFROM ", 1)[0]
    instructions = [ln for ln in body.replace("\\\n", " ").splitlines() if ln.startswith("RUN ")]
    assert len(instructions) == 1
    return body, instructions[0][4:]


@pytest.mark.parametrize("value", [None, "", PIN])
def test_revision_reaches_cargo_only_for_pinned_builds(tmp_path, value):
    body, run = stage("node-builder")
    cargo = tmp_path / "cargo"
    cargo.write_text('#!/bin/sh\nprintf "%s\\n" "${WRFCOIN_BUILD_COMMIT-missing}" "$*"\n')
    cargo.chmod(0o700)
    env = {"PATH": str(tmp_path) + ":/usr/bin:/bin", "CARGO_FEATURES": default_features()}
    if value is not None:
        env["WRFCOIN_BUILD_REVISION"] = value
    outcome = subprocess.run(["/bin/sh", "-c", run], cwd=tmp_path, env=env,
                             text=True, capture_output=True, check=True)
    revision, args = outcome.stdout.splitlines()
    assert revision == (value or "missing")
    assert re.search(r"^ARG WRFCOIN_BUILD_REVISION$", body, re.M)
    assert "--locked" in args and "--bin launch_api" in args
    assert args.endswith("--features " + default_features())
    assert "--locked" in stage("attester-builder")[1]
    assert not os.path.exists(tmp_path / "target")


@pytest.mark.parametrize("value", [PIN[:8], "origin/main", PIN.upper(), PIN+"0", "0"*40, PIN+"\n"])
def test_malformed_builder_pin_stops_before_cargo(tmp_path, value):
    cargo = tmp_path / "cargo"
    cargo.write_text("#!/bin/sh\necho called\n")
    cargo.chmod(0o700)
    env = {"PATH": str(tmp_path) + ":/usr/bin:/bin", "WRFCOIN_BUILD_REVISION": value,
           "CARGO_FEATURES": default_features()}
    outcome = subprocess.run(["/bin/sh", "-c", stage("node-builder")[1]], cwd=tmp_path,
                             env=env, text=True, capture_output=True)
    assert outcome.returncode != 0
    assert "called" not in outcome.stdout
