"""Images named wrfcoin/... are built locally and must never be fetched from a registry."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from check_local_image_pull import check_text, check_tree  # noqa: E402

A = "wrfcoin/" + "a:x"  # split, so the install-command check does not read the examples


def lines(text, path="a.yml"):
    return [line for line, _ in check_text(path, text)]


def test_repository_never_fetches_a_local_image():
    assert list(check_tree(ROOT)) == []


def test_compose_service_needs_the_setting():
    service = "services:\n  a:\n    image: wrfcoin/a:x\n    environment:\n      A: 1\n"
    assert lines(service) == [3]
    assert lines(service.replace("    image", "    pull_policy: never\n    image")) == []
    assert lines(service + "    pull_policy: never\n") == []
    assert lines(service.replace("wrfcoin/a:x", "${IMG:-wrfcoin/a:x}")) == [3]
    assert lines(service.replace("wrfcoin/a:x", "docker.io/wrfcoin/a:x")) == [3]


def test_setting_must_be_never_and_on_the_same_service():
    assert lines("services:\n  a:\n    image: wrfcoin/a:x\n  b:\n    image: redis\n    pull_policy: never\n") == [3]
    assert lines("services:\n  a:\n    image: wrfcoin/a:x\n    pull_policy: always\n") == [3]
    assert lines("services:\n  a:\n    image: wrfcoin/a:x\n    build:\n      context: .\n") == [3]
    assert lines("services:\n  a:\n    image: wrfcoin/a:x\n    # pull_policy: never\n") == [3]


def test_kubernetes_container_needs_the_setting():
    pod = "containers:\n  - name: a\n    image: wrfcoin/a:x\n  - name: b\n    image: redis\n    imagePullPolicy: Never\n"
    assert lines(pod) == [3]
    assert lines(pod.replace("a:x\n", "a:x\n    imagePullPolicy: Never\n")) == []


def test_commands():
    assert lines(f"docker run --rm {A} ls", "a.sh") == [1]
    assert lines(f"docker run --rm \\\n  -v a:/b \\\n  {A}", "a.sh") == [1]
    assert lines(f"docker run --pull never {A}\ndocker create --pull=never {A}", "a.sh") == []
    assert lines(f"docker pull {A}", "a.sh") == [1]
    assert lines(f"docker run redis\n# docker run {A}\ndocker run ghcr.io/{A}", "a.sh") == []


def test_a_variable_holding_a_local_image():
    script = f'IMAGE="${{X:-{A}}}"\ndocker run --rm "$IMAGE"\n'
    assert lines(script, "a.sh") == [2]
    assert lines(script.replace("run", "run --pull never"), "a.sh") == []
    assert lines(script.replace(A, "redis:7"), "a.sh") == []


def test_python_argument_lists():
    call = 'run("docker", "run", "--rm",\n    "-v", "a:b", IMAGE, "x")\n'
    assert lines(call, "a.py") == [1]
    assert lines(call.replace('"--rm"', '"--rm", "--pull", "never"'), "a.py") == []
    assert lines(call.replace('"--rm"', '"--pull=never"'), "a.py") == []


@pytest.mark.parametrize("path, text", [
    ("a.ts", f"const I = process.env.I || '{A}';"),
    ("a.mjs", f'const i = env.I ?? "{A}";'),
    ("a.py", f'I = os.environ.get("I", "{A}")'),
    ("a.tf", f'  default     = "{A}"'),
])
def test_no_default_image(path, text):
    assert lines(text, path) == [1]
    assert lines(text.replace(A, "registry.example/a:x"), path) == []


def test_a_folder_without_files_is_not_a_pass(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    with pytest.raises(SystemExit):
        list(check_tree(tmp_path))
