"""Render the optional PC/SC transport without secrets, a daemon or USB access."""

import json
import os
import re
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def test_pcscd_broker_is_opt_in_and_owns_only_selected_devices(tmp_path):
    # Exercise actual Compose list merging, including both older USB overlays.
    files = [
        ROOT / "testnet" / f"docker-compose.{name}.yml"
        for name in (
            "testnet",
            "desktop",
            "yubikey.desktop",
            "oracle-attester",
            "oracle-attester-yubikey.desktop",
        )
    ]

    def render(*extra):
        cmd = ["docker", "compose", "--env-file", "/dev/null", "--profile", "attester"]
        for path in [*files, *extra]:
            cmd.extend(["-f", str(path)])
        result = subprocess.run(
            cmd + ["config", "--no-interpolate", "--format", "json"],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)["services"]

    # Render only the transport against a synthetic pair with real interpolation.
    pair = tmp_path / "pair.yml"
    pair.write_text(
        "services:\n  wrfcoin-node: {image: example/node}\n  oracle-attester: {image: example/attester}\n"
    )
    base = render()
    assert "pcscd-broker" not in base
    overlays = []
    flags = ["-f", str(pair)]
    devices = {}
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PCSC_USB_")}
    for count, suffix in enumerate(["pcscd-broker", "pcscd-broker-second-key"], 1):
        source = ROOT / "testnet" / f"docker-compose.{suffix}.yml"
        flags.extend(["-f", str(source)])
        cmd = [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            *flags,
            "config",
            "--format",
            "json",
        ]
        missing = subprocess.run(cmd, env={**clean, **devices}, capture_output=True)
        assert (
            missing.returncode != 0 and f"PCSC_USB_{count}".encode() in missing.stderr
        )
        devices[f"PCSC_USB_{count}"] = f"/dev/bus/usb/099/00{count}"
        model = json.loads(
            subprocess.run(
                cmd,
                env={**clean, **devices},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        assert len(model["services"]["pcscd-broker"]["devices"]) == count
        # Avoid interpolating other services' settings in the full desktop render.
        overlay = tmp_path / f"{suffix}.yml"
        text = source.read_text()
        for name, path in devices.items():
            text = re.sub(r"\$\{" + name + r":[^}]+\}", path, text)
        overlay.write_text(text)
        overlays.append(overlay)
        services = render(*overlays)
        broker = services["pcscd-broker"]
        assert [d["source"] for d in broker["devices"]] == [
            f"/dev/bus/usb/099/00{i}" for i in range(1, count + 1)
        ]
        assert all(
            d["source"] == d["target"] and d["permissions"] == "rw"
            for d in broker["devices"]
        )
        assert broker["network_mode"] == "none" and not broker.get("ports")
        assert (
            broker["read_only"]
            and broker["cap_drop"] == ["ALL"]
            and not broker.get("cap_add")
        )
        assert not broker.get("environment") and not broker.get("privileged")
        assert broker["restart"] == "unless-stopped"
        assert broker["healthcheck"]["test"] == [
            "CMD",
            "/usr/local/bin/pcsc-health",
        ] + (["2"] if count == 2 else [])
        assert broker["security_opt"] == ["no-new-privileges:true"]
        assert broker["mem_limit"] in ("64m", 67108864, "67108864")
        assert int(broker["pids_limit"]) == 32
        assert broker["volumes"][0]["target"] == "/run/pcscd"
        assert not broker["volumes"][0].get("read_only")
        assert broker["pull_policy"] == "never"
        for name in ("wrfcoin-node", "oracle-attester"):
            before, after = base[name], services[name]
            assert before["devices"] and not after.get("devices")
            assert after["tmpfs"] == [m for m in before["tmpfs"] if m != "/run/pcscd"]
            assert after["depends_on"]["pcscd-broker"]["condition"] == "service_healthy"
            assert after["environment"] == before["environment"]
            (socket,) = [m for m in after["volumes"] if m["target"] == "/run/pcscd"]
            assert (
                socket["source"] == broker["volumes"][0]["source"]
                and socket["read_only"]
            )
            assert all(m in after["volumes"] for m in before["volumes"])


def test_recovery_orders_existing_clients_after_healthy_broker():
    import runpy
    import pytest

    helper = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    recover = helper["recover"]
    started = {"broker": 2, "attester": 1, "node": 1}
    current = {"healthy": False}
    calls = []

    def snapshot():
        return helper["Snapshot"](
            "broker",
            str(started["broker"]),
            current["healthy"],
            "attester",
            "node",
            min(started["attester"], started["node"]) < started["broker"],
            True,
        )

    def restart(cid):
        calls.append(cid)
        started[cid] = 3

    assert recover(snapshot, restart, None) is None
    assert not calls
    current["healthy"] = True
    generation = recover(snapshot, restart, None)
    assert calls == ["attester", "node"]
    assert recover(snapshot, restart, generation) == generation
    assert calls == ["attester", "node"]
    started["broker"] = 4
    current["healthy"] = False
    assert recover(snapshot, restart, generation) == generation
    assert len(calls) == 2
    current["healthy"] = True
    recover(snapshot, restart, generation)
    assert calls == ["attester", "node"] * 2

    def crash_during_recovery(cid):
        calls.append(cid)
        current["healthy"] = False

    with pytest.raises(RuntimeError):
        recover(snapshot, crash_during_recovery, generation)
    assert calls[-1] == "attester"


def test_health_requires_context_and_expected_readers():
    import runpy
    from unittest.mock import Mock

    probe = runpy.run_path(str(ROOT / "infra/docker/pcsc-health.py"))["healthy"]
    lib = Mock()
    lib.SCardEstablishContext.return_value = 1
    assert not probe(lib, 1)
    lib.SCardListReaders.assert_not_called()
    lib.SCardEstablishContext.return_value = 0
    lib.SCardListReaders.return_value = 1
    assert not probe(lib, 1)
    lib.SCardReleaseContext.assert_called_once()

    def readers(ctx, groups, buf, length):
        buf.raw = data.ljust(len(buf), b"\0")
        length._obj.value = len(data)
        return 0

    lib.SCardListReaders.side_effect = readers
    for data, count in [(b"\0\0", 0), (b"one\0\0", 1), (b"one\0two\0\0", 2)]:
        for expected in (1, 2):
            assert probe(lib, expected) == (count == expected)
    assert lib.SCardReleaseContext.call_count == 7


def test_inspect_and_snapshot(monkeypatch):
    import runpy
    import pytest

    helper = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    state = {"running": True, "ready": "healthy"}
    mount = {"Name": "socket", "Destination": "/run/pcscd", "Type": "volume"}
    ids = ["pcscd-broker"]

    def docker(*args):
        if args[0] == "ps":
            assert args[4:6] == ("label=com.docker.compose.project=demo", "--filter")
            return (
                "\n".join(ids)
                if args[-1].endswith("=pcscd-broker")
                else args[-1].split("=")[-1]
            )
        assert args[0] == "inspect"
        broker = args[-1] == "pcscd-broker"
        start = "2026-12-01T01:01:01" + (".1Z" if broker else ".09Z")
        return json.dumps(
            [
                dict(
                    state,
                    started=start,
                    devices=[
                        {
                            "PathOnHost": "/dev/bus/usb/099/001",
                            "PathInContainer": "/dev/bus/usb/099/001",
                        }
                    ]
                    if broker
                    else None,
                ),
                [
                    dict(mount, RW=broker)
                    if broker
                    else dict(mount, RW=False, Name="socket")
                ],
            ]
        )

    monkeypatch.setitem(helper["inspect"].__globals__, "docker", docker)
    monkeypatch.setattr(
        Path, "is_char_device", lambda path: str(path) == "/dev/bus/usb/099/001"
    )
    snap = helper["snapshot"]("demo", "node")
    assert snap.stale and snap.healthy and snap.node == "node" and snap.attester_healthy
    state["ready"] = "starting"
    assert not helper["snapshot"]("demo", "node").attester_healthy
    with pytest.raises(RuntimeError):
        helper["inspect"]("demo", "node", False)
    mount["Name"] = "different"
    with pytest.raises(RuntimeError):
        helper["snapshot"]("demo", "node")
    state["running"] = False
    with pytest.raises(RuntimeError):
        helper["inspect"]("demo", "node", True)
    ids.append("duplicate")
    with pytest.raises(RuntimeError):
        helper["inspect"]("demo", "pcscd-broker", False)


def test_wait_for_attester_and_window(monkeypatch):
    import runpy
    import pytest

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    snap = h["Snapshot"]("b", "2", True, "a", "n", True, False)
    calls = []
    ready = False

    def poll():
        return snap._replace(attester_healthy=ready)

    def tick(seconds):
        nonlocal ready
        assert calls == ["a"]
        ready = True

    monkeypatch.setattr(h["time"], "sleep", tick)
    with pytest.raises(RuntimeError):
        h["recover"](poll, calls.append, None, guard=lambda: False)
    assert not calls
    h["recover"](poll, calls.append, None, guard=lambda: True)
    assert calls == ["a", "n"] and ready
    calls.clear()
    monkeypatch.setattr(h["time"], "sleep", lambda _: None)
    with pytest.raises(RuntimeError):
        h["recover"](lambda: snap, calls.append, None)
    assert calls == ["a"]


def test_resume_when_window_closes_after_attester():
    import runpy
    import pytest

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    snap = h["Snapshot"]("b", "2", True, "a", "n", True, True)
    calls = []
    with pytest.raises(RuntimeError):
        h["recover"](lambda: snap, calls.append, None, guard=lambda: not calls)
    assert calls == ["a"]
    snap = snap._replace(attester_stale=False)
    assert h["recover"](lambda: snap, calls.append, None) == ("b", "2")
    assert calls == ["a", "n"]


def test_broker_image_runs_only_the_foreground_daemon():
    source = (ROOT / "infra/docker/Dockerfile.pcscd-broker").read_text()
    (entry,) = [
        json.loads(line.removeprefix("ENTRYPOINT "))
        for line in source.splitlines()
        if line.startswith("ENTRYPOINT ")
    ]
    assert entry[:2] == ["/bin/sh", "-ec"]
    assert entry[2].split("; ") == [
        "rm -f /run/pcscd/pcscd.pid /run/pcscd/pcscd.comm",
        "exec /usr/sbin/pcscd --foreground --disable-polkit",
    ]
    assert "--auto-exit" not in source
    assert "COPY pcsc-health.py /usr/local/bin/pcsc-health" in source
    assert [
        line for line in source.splitlines() if line.startswith("HEALTHCHECK ")
    ] == [
        'HEALTHCHECK --interval=3s --timeout=2s --start-period=5s --retries=5 CMD ["/usr/local/bin/pcsc-health"]'
    ]


def test_ws_primary_guard():
    import runpy

    allowed = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-ws-guard.py"))["allowed"]
    key = "ab" * 32
    point = dict(height=101, stamp=1000, hash="cd" * 32, producer=key)
    assert allowed(point, 2, key, 1010)
    for changes in [
        dict(height=102),
        dict(producer="ef" * 32),
        dict(stamp=1003),
        dict(hash=""),
        dict(stamp=float("nan")),
        dict(height=-1),
    ]:
        assert not allowed({**point, **changes}, 2, key, 1000)
    assert not allowed(point, 2, key, 1011)
    assert not allowed(point, 1, key, 1000)


def test_renumbered_usb_holds_even_before_broker_health(monkeypatch, capsys, tmp_path):
    import runpy
    import pytest
    import syslog

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    g = h["inspect"].__globals__
    monkeypatch.setitem(g, "USB_SYS", tmp_path)
    reader = tmp_path / "reader"
    reader.mkdir()
    (reader / "idVendor").write_text("1050")
    (reader / "busnum").write_text("99")
    (reader / "devnum").write_text("9")
    path = "/dev/bus/usb/099/003"
    devices = [{"PathOnHost": path, "PathInContainer": path}]

    def docker(*args):
        if args[0] == "ps":
            return "broker"
        return json.dumps([{"running": False, "devices": devices}, []])

    monkeypatch.setitem(g, "docker", docker)
    monkeypatch.setattr(
        Path, "is_char_device", lambda p: str(p) == "/dev/bus/usb/099/009"
    )
    messages = []
    monkeypatch.setattr(syslog, "syslog", lambda *args: messages.append(args))
    alerts = h["Alerts"]()
    with pytest.raises(h["UsbChanged"]) as err:
        h["snapshot"]("demo", "node")
    alerts.hold(err.value, 0)
    assert "USB" in capsys.readouterr().err
    (reader / "devnum").write_text("3")
    monkeypatch.setattr(Path, "is_char_device", lambda p: str(p) == path)
    with pytest.raises(RuntimeError, match="service stopped"):
        h["snapshot"]("demo", "node")
    devices.clear()
    with pytest.raises(h["UsbChanged"]):
        h["snapshot"]("demo", "node")
    assert messages == [
        (
            syslog.LOG_ALERT,
            "USB mapping stale. New reader device number detected. Verify and recreate the broker.",
        )
    ]


def test_held_and_attester_alerts(monkeypatch):
    import runpy
    import syslog
    import pytest

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    alerts = h["Alerts"]()
    messages = []
    monkeypatch.setattr(
        syslog, "syslog", lambda level, text: messages.append((level, text))
    )
    for t in (0, 299):
        alerts.hold(RuntimeError("sensitive"), t)
    assert not messages
    alerts.hold(RuntimeError(), 300)
    alerts.hold(RuntimeError(), 301)
    assert messages == [(syslog.LOG_ALERT, "Recovery held for at least 300 seconds.")]
    snap = h["Snapshot"]("b", "2", True, "a", "n", True, False)
    monkeypatch.setattr(h["time"], "sleep", lambda _: None)
    with pytest.raises(h["AttesterTimeout"]) as err:
        h["recover"](lambda: snap, lambda _: None, None)
    alerts.hold(err.value, 302)
    assert messages[-1] == (
        syslog.LOG_ALERT,
        "Attester health timeout. Node restart held.",
    )
    alerts.clear()
    alerts.hold(RuntimeError(), 700)
    assert len(messages) == 2


def test_unhealthy_broker_holds_cli_recovery(monkeypatch):
    import runpy
    import sys
    import syslog
    import pytest
    from unittest.mock import Mock

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    g = h["main"].__globals__
    snap = h["Snapshot"]("b", "2", False, "a", "n", True)
    monkeypatch.setitem(g, "snapshot", lambda *_: snap)
    monkeypatch.setattr(syslog, "openlog", lambda *a, **kw: None)
    monkeypatch.setattr(syslog, "syslog", lambda *a: None)
    docker = Mock()
    hold = Mock()
    monkeypatch.setitem(g, "docker", docker)
    monkeypatch.setattr(h["Alerts"], "hold", hold)

    def stop(seconds):
        # At most seven polls plus one extra guard call in a minute.
        assert 3 * (60 // seconds + 2) <= 24
        assert seconds < 10  # keep polling inside the post-primary window
        raise StopIteration

    monkeypatch.setattr(h["time"], "sleep", stop)
    for mode in ("--recover", "--watch"):
        monkeypatch.setattr(
            sys, "argv", ["watcher", "--project", "demo", "--guard", "/bin/false", mode]
        )
        if mode == "--recover":
            assert h["main"]() == 1
        else:
            with pytest.raises(StopIteration):
                h["main"]()
        hold.assert_called_once()
        assert str(hold.call_args.args[0]) == "broker is not healthy"
        hold.reset_mock()
    docker.assert_not_called()


def test_restart_caps_stop_grace(monkeypatch):
    import runpy
    from unittest.mock import Mock

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-recovery.py"))
    docker = Mock()
    monkeypatch.setitem(h["restart"].__globals__, "docker", docker)
    h["restart"]("client")
    docker.assert_called_once_with("restart", "--time", "30", "client")


def _tip_routes(h, timestamp="2026-12-16T07:28:00+00:00"):
    info = dict(
        chain_id="888",
        network_id="testnet",
        sync_status="synced",
        peer_count=1,
        chain_height=101,
        genesis_hash="0x" + h["GENESIS"],
    )
    block = dict(
        height=101,
        hash="cd" * 32,
        timestamp=timestamp,
        producer_pubkey=[171] * 32,
    )
    summary = dict(chain_height=101, blocks=[dict(block)])
    return {
        "/network/info": info,
        "/chain/block/101": block,
        "/chain/blocks?limit=1": summary,
    }


def test_verified_tip_loopback_http(monkeypatch, tmp_path):
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import runpy
    import threading

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-ws-guard.py"))
    g = h["verified_tip"].__globals__
    routes = _tip_routes(h, "2026-12-16T07:28:00.123456789+00:00")
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = json.dumps({"success": True, "data": routes[self.path]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    directory = tmp_path / "existing"
    directory.mkdir()
    directory.chmod(0o755)
    ledger = directory / "tip-reads"
    monkeypatch.setitem(g, "BUDGET", ledger)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:

        def connect(host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8556)
            return HTTPConnection(*server.server_address, timeout=timeout)

        monkeypatch.setitem(g, "HTTPConnection", connect)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            point = h["verified_tip"]()
        finally:
            server.shutdown()
            thread.join()
    assert point == dict(
        height=101, hash="cd" * 32, producer="ab" * 32, stamp=1797406080.123456
    )
    assert seen == list(routes)
    assert len(ledger.read_text().splitlines()) == 3
    assert directory.stat().st_mode & 0o777 == 0o700


def test_local_verified_tip(monkeypatch):
    import runpy
    import pytest

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-ws-guard.py"))
    routes = _tip_routes(h)
    info, block, summary = routes.values()
    monkeypatch.setitem(h["verified_tip"].__globals__, "get_local", routes.__getitem__)
    assert h["verified_tip"]() == dict(
        height=101, hash="cd" * 32, stamp=1797406080, producer="ab" * 32
    )
    for obj, field, bad in [
        (info, "peer_count", 0),
        (info, "sync_status", "syncing"),
        (info, "chain_id", "111"),
        (info, "network_id", "mainnet"),
        (info, "genesis_hash", "0x" + "00" * 32),
        (block, "producer_pubkey", [True] * 32),
        (block, "producer_pubkey", [0] * 32),
        (block, "hash", "ef" * 32),
        (summary, "chain_height", 102),
        (summary, "blocks", []),
        (summary["blocks"][0], "timestamp", "2026-12-16T07:28:01Z"),
    ]:
        with monkeypatch.context() as m:
            m.setitem(obj, field, bad)
            with pytest.raises(ValueError):
                h["verified_tip"]()
    for bad in (1797406080000, "2026-12-16T07:28:00"):
        block["timestamp"] = summary["blocks"][0]["timestamp"] = bad
        with pytest.raises(ValueError):
            h["verified_tip"]()


def test_local_read_budget_and_redirect_refusal(monkeypatch, tmp_path):
    import runpy
    import pytest
    from unittest.mock import Mock

    path = str(ROOT / "testnet/scripts/pcscd-ws-guard.py")
    http = Mock()
    res = http.return_value.getresponse.return_value
    res.status = 200
    res.read.return_value = b'{"data":{"chain_id":"888"}}'
    for _ in range(2):
        h = runpy.run_path(path)
        g = h["get_local"].__globals__
        monkeypatch.setitem(g, "BUDGET", tmp_path / "reads")
        monkeypatch.setitem(g, "HTTPConnection", http)
        for _ in range(15):
            assert h["get_local"]("/network/info") == {"chain_id": "888"}
    with pytest.raises(ValueError):
        h["get_local"]("/network/info")
    assert http.call_count == 30
    assert all(c.args == ("127.0.0.1", 8556) for c in http.call_args_list)
    assert all(
        c.args == ("GET", "/network/info")
        for c in http.return_value.request.call_args_list
    )
    monkeypatch.setitem(g, "BUDGET", tmp_path / "redirect")
    res.status = 302
    with pytest.raises(ValueError):
        h["get_local"]("/network/info")
    assert http.call_count == 31


OTHER = dict(chain_id="111", network_id="mainnet", genesis="5a" * 32)


def _guard_process(tmp_path, routes, *options):
    """Run the real guard script against a loopback node. Returns (exit code, paths read)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = json.dumps({"success": True, "data": routes[self.path]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        port = str(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            code = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "testnet/scripts/pcscd-ws-guard.py"),
                    "--slot",
                    "2",
                    "--producer",
                    "ab" * 32,
                    *[port if o == "PORT" else o for o in options],
                ],
                env={"HOME": str(tmp_path)},
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            ).returncode
        finally:
            server.shutdown()
            thread.join()
    return code, seen, port


def _other_chain_routes():
    import runpy
    from datetime import datetime, timezone

    h = runpy.run_path(str(ROOT / "testnet/scripts/pcscd-ws-guard.py"))
    routes = _tip_routes(h, datetime.now(timezone.utc).isoformat())
    routes["/network/info"].update(
        chain_id=OTHER["chain_id"],
        network_id=OTHER["network_id"],
        genesis_hash="0x" + OTHER["genesis"],
    )
    return routes


OTHER_OPTIONS = [
    "--local",
    "--chain-id",
    OTHER["chain_id"],
    "--network-id",
    OTHER["network_id"],
    "--genesis",
    OTHER["genesis"],
    "--port",
    "PORT",
]


def test_guard_opens_for_an_explicitly_named_chain(tmp_path):
    code, seen, port = _guard_process(tmp_path, _other_chain_routes(), *OTHER_OPTIONS)
    assert code == 0
    assert seen == ["/network/info", "/chain/block/101", "/chain/blocks?limit=1"]
    # Its reads are charged to that node's own ledger, not to the chain 888 one.
    ledgers = tmp_path / ".local/state/wrfcoin-pcscd"
    assert [p.name for p in ledgers.iterdir()] == [f"tip-reads-{port}"]
    assert len((ledgers / f"tip-reads-{port}").read_text().splitlines()) == 3


def test_guard_holds_when_the_node_is_not_the_named_chain(tmp_path):
    for field, reported in [
        ("chain_id", "888"),
        ("chain_id", 111),
        ("chain_id", "0111"),
        ("network_id", "testnet"),
        ("genesis_hash", "0x" + "5b" * 32),
        ("genesis_hash", None),
        ("sync_status", "syncing"),
        ("peer_count", 0),
    ]:
        routes = _other_chain_routes()
        routes["/network/info"][field] = reported
        code, seen, _ = _guard_process(tmp_path, routes, *OTHER_OPTIONS)
        assert code == 1, (field, reported)
        assert seen == ["/network/info"], (field, reported)


def test_guard_refuses_partial_or_malformed_chain_options(tmp_path):
    routes = _other_chain_routes()
    full = OTHER_OPTIONS[1:]
    partial = [
        ["--local", *full[:i], *full[i + 2 :]] for i in range(0, len(full), 2)
    ]
    malformed = [
        ["--local", *full[:i], flag, bad, *full[i + 2 :]]
        for i, flag, bad in [
            (0, "--chain-id", ""),
            (2, "--network-id", ""),
            (4, "--genesis", "0x" + OTHER["genesis"]),
            (4, "--genesis", "5A" * 32),
            (4, "--genesis", "00" * 32),
            (6, "--port", "0"),
            (6, "--port", "65536"),
        ]
    ]
    without_local = [full]
    for options in partial + malformed + without_local:
        code, seen, _ = _guard_process(tmp_path, routes, *options)
        assert code == 2, options
        assert seen == [], options


def test_local_node_reader_survives_slow_replay(tmp_path):
    """A local reader must stay up even when replay exceeds the idle timeout."""
    entry = (ROOT / "infra/docker/hsm-entrypoint.sh").read_text()
    entry = entry.replace("/run/pcscd", str(tmp_path / "reader"))
    entry = entry.replace("/usr/local/bin/wrfcoin-node", str(tmp_path / "node"))
    for name, body in {
        "id": "echo 0",
        "gosu": 'shift; exec "$@"',
        "pcscd": r'printf "%s\n" "$@" > flags',
        "node": 'test -s flags && grep -qx -- --foreground flags && ! grep -qx -- --auto-exit flags',
    }.items():
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)
    subprocess.run(
        ["/bin/sh"], input=entry, text=True, cwd=tmp_path, check=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "WRFCOIN_HSM_MODULE_PATH": "libykcs11.so"},
    )
