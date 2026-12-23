#!/usr/bin/env python3
"""Local proof for the read-only archive route (archive.caddy).

Runs Caddyfile.funnel exactly as shipped in one throwaway container of the local-only
``wrfcoin/edge-caddy:testnet-local`` image, on an ephemeral 127.0.0.1 port, and removes that container by its id.
It contacts no other host. The files served are made up.

    python3 testnet/edge/verify_archive_route_runtime.py [--edge DIR]
"""
import argparse
import base64
import hashlib
import http.client
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IMAGE = "wrfcoin/edge-caddy:testnet-local"
failures = 0


def cid(data):
    raw = bytes([1, 0x55, 0x12, 0x20]) + hashlib.sha256(data).digest()
    return "b" + base64.b32encode(raw).decode().lower().rstrip("=")


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=60).stdout.strip()


def expect(name, condition, detail=""):
    global failures
    failures += not condition
    print(f"{'PASS' if condition else 'FAIL'} {name}{'' if condition else ' ' + str(detail)}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--edge", type=Path, default=Path(__file__).resolve().parent)
    edge = parser.parse_args().edge.resolve()
    page, big = b"<html><script>alert(1)</script></html>", b"x" * (1024 * 1024)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        root.chmod(0o755)
        public = root / "releases" / "one" / "ipfs"
        public.mkdir(parents=True)
        for data in (page, big):
            (public / cid(data)).write_bytes(data)
        (public / "newest.json").write_text('{"schema":"wrfcoin-archive-newest/v1"}\n')
        (public / "notes.txt").write_text("not named by the index")
        (root / "releases" / "one" / "outside.txt").write_text("outside")
        (root / "current").symlink_to("releases/one")
        mounts = []
        for name, target in (("Caddyfile.funnel", "Caddyfile"), ("public_onboarding.caddy",) * 2,
                             ("downloads.caddy",) * 2, ("archive.caddy",) * 2):
            mounts += ["-v", f"{edge / name}:/etc/caddy/{target}:ro"]
        container = docker("create", "-p", "127.0.0.1::8444", *mounts, "-v", f"{root}:/srv/wrfcoin-archive:ro", IMAGE)
        try:
            docker("start", container)
            port = int(docker("port", container, "8444/tcp").rsplit(":", 1)[1])

            def ask(path, method="GET", headers=None, body=None):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    connection.request(method, path, body=body, headers=headers or {})
                    response = connection.getresponse()
                    return response.status, dict((k.lower(), v) for k, v in response.getheaders()), response.read()
                finally:
                    connection.close()

            for _ in range(60):
                try:
                    ask("/downloads/none")
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                raise SystemExit("the edge did not start: " + docker("logs", "--tail", "5", container))

            status, headers, body = ask(f"/ipfs/{cid(page)}")
            expect("a published address is served unchanged", (status, body) == (200, page), status)
            expect("it is a download of unknown type, never a page",
                   headers.get("content-type") == "application/octet-stream"
                   and headers.get("content-disposition") == "attachment"
                   and headers.get("x-content-type-options") == "nosniff", headers)
            expect("it may be cached for good", "immutable" in headers.get("cache-control", ""), headers)
            status, _, body = ask(f"/ipfs/{cid(big)}")
            expect("a 1 MiB file arrives whole", (status, body) == (200, big), status)
            status, headers, body = ask(f"/ipfs/{cid(page)}", "HEAD")
            expect("HEAD works", (status, body, headers.get("content-length")) == (200, b"", str(len(page))), headers)
            status, headers, _ = ask("/ipfs/newest.json")
            expect("newest.json is served and rechecked", (status, headers.get("cache-control")) == (200, "no-cache"),
                   (status, headers))
            status, headers, _ = ask(f"/ipfs/{cid(b'never published')}")
            expect("an unpublished address is 404 and not remembered",
                   (status, headers.get("cache-control")) == (404, "no-store"), (status, headers))
            for path in ("/ipfs/", "/ipfs/notes.txt", "/ipfs/../outside.txt", "/ipfs/%2e%2e/outside.txt",
                         f"/ipfs/{cid(page)}/", f"/ipfs/{cid(page)}?x=1", "/ipfs/newest.json?x=1",
                         "/ipfs/QmbFMke1KXqnYyBBWxB74N4c5SBnJMVAiMNRcGu6x1AwQH", "/ipfs/" + cid(page).upper()):
                status, _, body = ask(path)
                expect(f"{path[:40]} is not served", status not in (200, 206) and b"outside" not in body, status)
            for method in ("POST", "PUT", "DELETE", "OPTIONS"):
                status, _, _ = ask(f"/ipfs/{cid(page)}", method, body=b"x")
                expect(f"{method} is refused", status == 405, status)
            status, _, _ = ask("/ipfs/none", "POST", body=b"x")
            expect("a write is refused before any file lookup", status == 405, status)
            answers = [ask("/ipfs/newest.json")[0] for _ in range(60)]
            expect("one visitor is limited to 60 reads a minute", answers[0] == 200 and answers[-1] == 429, answers)
        finally:
            docker("rm", "-f", container)
    print("ARCHIVE_ROUTE_OK" if not failures else f"ARCHIVE_ROUTE_FAILED {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
