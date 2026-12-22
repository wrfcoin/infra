"""Images named wrfcoin/... are built locally and must never be fetched from a registry."""
import sys
from pathlib import Path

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
