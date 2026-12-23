"""The archive route is plain files in both edges and their compose files (runtime proof: verify_archive_route_runtime.py)."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_route_never_proxies_and_never_lists():
    rules = [line.split("#")[0] for line in (ROOT / "testnet/edge/archive.caddy").read_text().splitlines()]
    text = "\n".join(rules)
    assert "reverse_proxy" not in text and "browse" not in text
    assert text.count("root * /srv/wrfcoin-archive/current") == text.count("file_server") == 2


def test_both_edges_import_limit_and_mount_it_read_only():
    for caddy, compose in (("Caddyfile", "docker-compose.edge.yml"), ("Caddyfile.funnel", "docker-compose.funnel-edge.yml")):
        lines = [line.strip() for line in (ROOT / "testnet/edge" / caddy).read_text().splitlines()]
        for wanted in ("import archive.caddy", "import public_archive", "import public_archive_limits"):
            assert lines.count(wanted) == 1, (caddy, wanted)
        services = yaml.safe_load((ROOT / "testnet" / compose).read_text())["services"]
        volumes = [v for service in services.values() for v in service.get("volumes", [])]
        assert "./edge/archive.caddy:/etc/caddy/archive.caddy:ro" in volumes
        assert "${WRFCOIN_ARCHIVE_DIR:-/var/lib/wrfcoin-archive}:/srv/wrfcoin-archive:ro" in volumes
