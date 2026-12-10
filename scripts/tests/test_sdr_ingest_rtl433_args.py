"""sdr-ingest live mode: the rtl_433 argument list and the live-output filter.

rtl_433 facts (src/rtl_433.c, README protocol list):
- `-R 0` prints "Disabling all device decoders" and clears every decoder.
- `-a <x>` with x != 42 prints "Use -a for testing only" and exit(1)s.
- `-f` sets the receive frequency; `-d :<serial>` picks a dongle by serial.
- Live JSON names the decoder in `model` ("Acurite-5n1", "Fineoffset-WHx080"),
  not in a `protocol` name.
"""
import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SVC = os.path.join(ROOT, "testnet", "services", "sdr-ingest", "src", "sdr-ingest.js")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _js(expr, env=None):
    code = "const m = require(%s); process.stdout.write(JSON.stringify(%s));" % (json.dumps(SVC), expr)
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30,
                         env={"PATH": os.environ.get("PATH", ""), **(env or {})})
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _args(env):
    return _js("m.buildRtl433Args(%s)" % json.dumps(env))


def test_default_args_enable_weather_decoders():
    a = _args({})
    assert a[:2] == ["-F", "json"]
    assert "-a" not in a
    pairs = list(zip(a, a[1:]))
    assert ("-R", "0") not in pairs
    assert [v for k, v in pairs if k == "-R"] == ["40", "12", "32", "155", "78"]
    assert ("-f", "433.92M") in pairs
    assert "-d" not in a


def test_frequency_setting_passed_as_f():
    a = _args({"SDR_FREQUENCY": "915M"})
    assert ("-f", "915M") in list(zip(a, a[1:]))
    assert a.count("-f") == 1


def test_device_setting_passed_as_d():
    a = _args({"SDR_DEVICE": ":00000433"})
    assert ("-d", ":00000433") in list(zip(a, a[1:]))


def test_empty_decoders_means_rtl433_defaults_and_zero_rejected():
    assert "-R" not in _args({"SDR_DECODERS": ""})
    code = "(() => { try { m.buildRtl433Args({SDR_DECODERS: '0'}); return 'no-throw'; } catch (e) { return 'threw'; } })()"
    assert _js(code) == "threw"


def test_live_model_lines_pass_filter_and_normalize():
    live = [
        {"model": "Acurite-5n1", "id": 1, "temperature_C": 20.0, "humidity": 50},
        {"model": "Fineoffset-WHx080", "id": 2, "temperature_C": 10.0},
        {"model": "Fineoffset-WH65B", "id": 3, "temperature_C": 11.0},
        {"model": "Oregon-WGR968", "id": 4},
    ]
    allowed = ["acurite", "oregon", "fine_offset"]
    got = _js("%s.map(o => m.isAllowedProtocol(o, %s))" % (json.dumps(live), json.dumps(allowed)))
    assert got == [True, True, True, True]
    assert _js("m.isAllowedProtocol({model: 'LaCrosse-TX141THBv2'}, %s)" % json.dumps(allowed)) is False
    wrf = _js("m.normalizeToWRF(%s)" % json.dumps(live[1]))
    assert wrf["source"]["protocol"] == "Fineoffset-WHx080"
    assert wrf["observations"]["temperature_c"] == 10.0
    assert "wind_speed_ms" in wrf["observations"]


def test_fixture_lines_still_pass_filter():
    fx = os.path.join(ROOT, "testnet", "services", "sdr-ingest", "fixtures", "sample_rtl433.jsonl")
    with open(fx) as f:
        lines = [json.loads(l) for l in f if l.strip()]
    got = _js("%s.map(o => m.isAllowedProtocol(o, ['acurite','oregon','fine_offset']))" % json.dumps(lines))
    assert all(got) and len(got) == 5


def _fwd(obs, owner_ids):
    return _js("m.shouldForward(%s, %s, ['acurite','oregon','fine_offset'])" % (json.dumps(obs), json.dumps(owner_ids)))


def test_unlisted_device_of_supported_model_is_not_forwarded():
    # Owner ruling 2026-12-10: neighbours' stations are never forwarded.
    neighbour = {"model": "Acurite-5n1", "id": 999, "temperature_C": 20.0}
    assert _fwd(neighbour, "") is False                 # default: forward nothing
    assert _fwd(neighbour, "Acurite-5n1:1234") is False  # same model, other id
    assert _fwd(neighbour, "Fineoffset-WHx080:999") is False  # same id, other model


def test_listed_owner_device_is_forwarded():
    own = {"model": "Acurite-5n1", "id": 1234}
    assert _fwd(own, "Acurite-5n1:1234") is True
    assert _fwd(own, " Fineoffset-WHx080:7 , Acurite-5n1:1234 ") is True
    # listed but an unsupported protocol family stays dropped
    assert _fwd({"model": "LaCrosse-TX141THBv2", "id": 5}, "LaCrosse-TX141THBv2:5") is False


def test_main_loops_use_owner_gate():
    with open(SVC) as f:
        src = f.read()
    # both the live and the fixture loop must go through the owner gate
    assert src.count("shouldForward(obs)") == 2
    assert "isAllowedProtocol(obs))" not in src
