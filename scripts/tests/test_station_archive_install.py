"""The daily station archive's installer, units and settings, in a temporary folder with a stand-in for systemctl."""
import configparser
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "testnet/station-archive"
UNIT = "wrfcoin-station-archive"
FILES = json.loads((SOURCE / "FILES.json").read_text())
SCRIPTS = [entry["name"] for entry in FILES["files"] if entry["to"].startswith("/opt/")]
SECRET = "do-not-show-this"


class Host:
    def __init__(self, tmp):
        self.kit, self.repo, self.root, self.log = tmp / "infra/kit", tmp / "repo", tmp / "host", tmp / "calls"
        shutil.copytree(SOURCE, self.kit, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(SOURCE.parent / "timer_install.py", self.kit.parent)
        self.scripts = self.repo / "scripts"
        self.scripts.mkdir(parents=True)
        for name in SCRIPTS:
            (self.scripts / name).write_text(f"# made up {name}\n")
        self.metrics = self.root / "var/lib/node_exporter/textfile_collector"
        self.conf = self.root / "etc" / UNIT
        for folder in (self.metrics, self.conf, self.root / "etc/systemd/system", self.root / "opt"):
            folder.mkdir(parents=True)
        self.words = self.conf / "private-words.json"
        self.words.write_text(SECRET)
        # `fail` holds the systemctl command that fails; `timer` exists while the timer is on.
        self.fail, self.timer, self.running = tmp / "fail", tmp / "timer", tmp / "running"
        self.log.touch()
        self.systemctl = tmp / "systemctl"
        self.systemctl.write_text(f"""#!/bin/sh
echo "$*" >>{self.log}
[ -e {self.fail} ] && [ "$(cat {self.fail})" = "$1" ] && exit 1
case "$1 $2" in
  "is-active {UNIT}.timer") [ -e {self.timer} ] && echo active || echo inactive ;;
  "is-active {UNIT}.service") [ -e {self.running} ] && echo activating || echo inactive ;;
  "enable --now") touch {self.timer}; [ ! -e {tmp}/late ] || exit 1 ;;
  "disable --now") rm -f {self.timer} ;;
  "start "*) [ ! -e {tmp}/slow ] || sleep 30 ;;
esac
""")
        self.systemctl.chmod(0o755)
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)
        self.run("pin", self.repo, last="PIN_OK")
        self.commit = json.loads((self.kit / "FILES.json").read_text())["commit"]
        self.code = self.root / "opt" / UNIT / self.commit

    def start(self, *args):
        return subprocess.Popen([sys.executable, str(self.kit / "install.py"), *map(str, args)], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                env={**os.environ, "ARCHIVE_ROOT": str(self.root), "SYSTEMCTL": str(self.systemctl)})

    def run(self, *args, last):
        process = self.start(*args)
        said = process.communicate(timeout=60)[0]
        assert said.splitlines()[-1] == last, said
        assert (process.returncode == 0) is last.endswith("_OK")
        assert SECRET not in said
        return said

    def tree(self):
        return {str(p.relative_to(self.root)): (p.read_bytes() if p.is_file() else None, stat.S_IMODE(p.stat().st_mode))
                for p in self.root.rglob("*")}

    def calls(self):
        return [line for line in self.log.read_text().splitlines() if not line.startswith("is-active")]


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_install_tests_first_and_switches_the_timer_on_last(host):
    host.run("check", last="CHECK_DIFFERENT")
    host.run("install", host.scripts, last="INSTALL_OK")
    assert host.calls() == ["daemon-reload", f"start {UNIT}.service", f"enable --now {UNIT}.timer"]
    assert sorted(p.name for p in host.code.iterdir()) == sorted(SCRIPTS)
    settings = json.loads((host.conf / "settings.json").read_text())
    assert (settings["publish"], settings["firstDay"]) == (False, None)
    modes = {path: stat.S_IMODE((host.root / path).stat().st_mode) for path in (
        f"etc/{UNIT}/settings.json", "var/lib/wrfcoin-archive", "var/lib/wrfcoin-archive-run", f"opt/{UNIT}/{host.commit}")}
    assert list(modes.values()) == [0o600, 0o755, 0o700, 0o755]
    marker = (host.metrics / "wrfcoin_station_archive_expected.prom").read_text()
    assert marker.endswith("\nwrfcoin_station_archive_expected 1\n")
    host.run("check", last="CHECK_OK")
    host.run("install", host.scripts, last="INSTALL_OK")  # again changes nothing


def test_check_names_what_is_wrong(host):
    host.run("install", host.scripts, last="INSTALL_OK")
    (host.code / SCRIPTS[0]).write_text("changed")
    (host.code / SCRIPTS[1]).unlink()
    host.timer.unlink()
    before = host.tree()
    said = host.run("check", last="CHECK_DIFFERENT")
    assert f"different: /opt/{UNIT}/{host.commit}/{SCRIPTS[0]}" in said and f"/{SCRIPTS[1]}" in said and "timer: off" in said
    assert host.tree() == before


@pytest.mark.parametrize("trouble", ["other script", "missing script", "target exists", "no words", "no metrics folder",
                                     "running", "publishing at once"])
def test_nothing_is_written_when_something_is_not_right(host, trouble):
    if trouble == "other script":
        (host.scripts / SCRIPTS[-1]).write_text("other")
    elif trouble == "missing script":
        (host.scripts / SCRIPTS[-1]).unlink()
    elif trouble == "target exists":
        (host.root / f"etc/systemd/system/{UNIT}.timer").write_text("somebody else's")
    elif trouble == "no words":
        host.words.unlink()
    elif trouble == "no metrics folder":
        host.metrics.rmdir()
    elif trouble == "running":
        host.running.touch()
    else:
        (host.conf / "settings.json").write_text(json.dumps({"publish": True, "note": SECRET}))
    before = host.tree()
    assert "nothing was written" in host.run("install", host.scripts, last="INSTALL_FAILED")
    assert host.tree() == before
    assert host.calls() == []


@pytest.mark.parametrize("step", ["start", "enable", "daemon-reload"])
def test_a_failure_on_the_way_puts_everything_back(host, step):
    before = host.tree()
    host.fail.write_text(step)
    host.run("install", host.scripts, last="INSTALL_FAILED")
    assert host.tree() == before
    assert not host.timer.exists()
    assert host.calls()[-1] == "daemon-reload"
    host.fail.unlink()
    host.run("install", host.scripts, last="INSTALL_OK")


def test_a_timer_that_came_on_before_the_failure_is_switched_off(host, tmp_path):
    before = host.tree()
    (tmp_path / "late").touch()
    host.run("install", host.scripts, last="INSTALL_FAILED")
    assert host.tree() == before
    assert not host.timer.exists()


def test_broken_settings_are_not_shown_or_replaced(host):
    (host.conf / "settings.json").write_text("{" + SECRET)
    before = host.tree()
    host.run("install", host.scripts, last="INSTALL_FAILED")
    assert host.tree() == before


def test_check_sees_that_only_the_timer_is_off(host):
    host.run("install", host.scripts, last="INSTALL_OK")
    host.timer.unlink()
    host.run("check", last="CHECK_DIFFERENT")


def test_a_stop_from_outside_puts_everything_back(host, tmp_path):
    before = host.tree()
    (tmp_path / "slow").touch()
    process = host.start("install", host.scripts)
    for _ in range(200):
        if f"start {UNIT}.service" in host.log.read_text():
            break
        time.sleep(0.05)
    process.send_signal(signal.SIGTERM)
    said = process.communicate(timeout=60)[0]
    assert (process.returncode, said.splitlines()[-1]) == (1, "INSTALL_FAILED")
    assert host.tree() == before


def test_a_failed_install_keeps_settings_that_were_there(host):
    (host.conf / "settings.json").write_text(json.dumps({"publish": False, "note": SECRET}))
    before = host.tree()
    host.fail.write_text("start")
    host.run("install", host.scripts, last="INSTALL_FAILED")
    assert host.tree() == before


def test_remove_takes_only_our_own_files(host):
    host.run("install", host.scripts, last="INSTALL_OK")
    keep = {"var/lib/wrfcoin-archive/index": "x", "var/lib/wrfcoin-archive-run/days.json": "x",
            "var/lib/node_exporter/textfile_collector/other.prom": "x"}
    for path, text in keep.items():
        (host.root / path).write_text(text)
    (host.metrics / "wrfcoin_station_archive.prom").write_text("x")
    said = host.run("remove", last="REMOVE_OK")
    assert "/var/lib/wrfcoin-archive" in said
    files = {path for path, (data, _) in host.tree().items() if data is not None}
    assert files == {*keep, f"etc/{UNIT}/settings.json", f"etc/{UNIT}/private-words.json"}
    assert not (host.root / "opt" / UNIT).exists() and not host.timer.exists()
    host.run("remove", last="REMOVE_OK")


def test_remove_keeps_a_file_that_was_changed(host):
    host.run("install", host.scripts, last="INSTALL_OK")
    (host.code / SCRIPTS[0]).write_text("changed")
    assert "kept" in host.run("remove", last="REMOVE_INCOMPLETE")
    assert [p.name for p in host.code.iterdir()] == [SCRIPTS[0]]
    assert not host.timer.exists()


def test_the_list_cannot_name_another_place(host):
    path = host.kit / "FILES.json"
    value = json.loads(path.read_text())
    value["files"][0]["to"] = "/etc/passwd"
    path.write_text(json.dumps(value))
    for command in (["check"], ["install", host.scripts], ["remove"]):
        host.run(*command, last={"check": "CHECK_DIFFERENT", "install": "INSTALL_FAILED", "remove": "REMOVE_INCOMPLETE"}[command[0]])
    host.run("remove", "x", last="USAGE")


def test_unit_settings_and_list_name_the_same_places():
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(SOURCE / f"{UNIT}.service")
    service, settings = unit["Service"], json.loads((SOURCE / "settings.example.json").read_text())
    script = (SOURCE / "install.py").read_text()
    daily = next(entry["to"] for entry in FILES["files"] if entry["name"] == "archive_daily.py")
    assert service["ExecStart"] == f"/usr/bin/python3 -I {daily} /etc/{UNIT}/settings.json"
    assert settings["privateWords"] == f"/etc/{UNIT}/private-words.json"
    writable = service["ReadWritePaths"].split()
    assert [settings["archive"], settings["state"], str(Path(settings["metrics"]).parent)] == writable
    for path in writable:
        assert f'"{path}"' in script
    assert (service["Nice"], service["IOSchedulingClass"], service["TimeoutStartSec"]) == ("19", "idle", "150min")
    assert settings["publish"] is False
    pins = (SOURCE.parent / "JOIN_TESTNET.md").read_text()
    assert f"`0x{settings['genesisHash']}`" in pins and (settings["chainId"], settings["networkId"]) == ("888", "testnet")
    compose = (SOURCE.parent / "docker-compose.testnet.yml").read_text()
    assert f"container_name: {settings['container']}\n" in compose
    assert f"127.0.0.1}}:{settings['api'].rsplit(':', 1)[1]}:4001" in compose


def test_the_listed_units_are_the_ones_here():

    listed = {entry["name"]: entry["sha256"] for entry in FILES["files"]}
    for name in (f"{UNIT}.service", f"{UNIT}.timer"):
        assert hashlib.sha256((SOURCE / name).read_bytes()).hexdigest() == listed[name]
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in listed.values())
