"""The daily job for our second copies: the job itself, its installer, units and guide. Stand-ins and temporary folders only."""
import configparser
import getpass
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

TESTNET = Path(__file__).resolve().parents[2] / "testnet"
SOURCE = TESTNET / "second-copies"
NAME = "wrfcoin-second-copies"
FILES = json.loads((SOURCE / "FILES.json").read_text())
SECRET = "user@do-not-show-this"
TOOL = """import json, os, sys
plan = json.load(open({plan!r}))
step = {name!r} + (" " + sys.argv[1] if {name!r} == "database" else "")
with open({log!r}, "a") as log: log.write(step + " " + os.environ.get("SECOND_COPY_FROM", "-") + chr(10))
text, code = plan[step]
print(text); sys.exit(code)
"""


class Machine:
    def __init__(self, tmp):
        self.tmp, self.job = tmp, tmp / "job"
        self.job.mkdir()
        shutil.copy(SOURCE / "second_copies.py", self.job)
        self.plan, self.log, self.report = tmp / "plan.json", tmp / "log", tmp / "report.prom"
        for name, file in (("archive", "archive_mirror.py"), ("database", "second_copy.py")):
            (self.job / file).write_text(TOOL.format(plan=str(self.plan), log=str(self.log), name=name))
        self.steps = {"archive": ["fetching\nOK: 3 days", 0], "database fetch": ["OK: fetched", 0], "database check": ["OK: whole", 0]}
        self.settings = {"schema": "wrfcoin-second-copies/v1", "archive": str(tmp / "archive.json"),
                         "database": {"SECOND_COPY_FROM_DIR": "/copies", "SECOND_COPY_FROM": f"ssh {SECRET}"},
                         "sign": ["sh", "-c", f"cat > {self.report}; echo {SECRET}; echo {SECRET} >&2"], "state": str(tmp / "state")}

    def run(self, ok=True, **changes):
        self.settings.update(changes)
        self.plan.write_text(json.dumps(self.steps))
        path = self.tmp / "settings.json"
        path.write_text(json.dumps(self.settings))
        done = subprocess.run([sys.executable, "-I", str(self.job / "second_copies.py"), str(path)], capture_output=True, text=True, check=False)
        said = done.stdout + done.stderr
        assert (done.returncode == 0) is ok, said
        assert (done.stdout.splitlines()[-1] == "OK") is ok
        assert "do-not-show" not in said
        return said

    def times(self):
        lines = [line.rsplit(" ", 1) for line in self.report.read_text().splitlines() if not line.startswith("#")]
        return {name.removeprefix("wrfcoin_second_").removesuffix("_timestamp_seconds"): int(value) for name, value in lines}

    def last(self, copy):
        return self.times()[f'copy_last_good_timestamp_seconds{{copy="{copy}"}}']

    def set_back(self, seconds):
        path = Path(self.settings["state"]) / "good.json"
        value = json.loads(path.read_text())
        value["good"] = {name: at - seconds for name, at in value["good"].items()}
        path.write_text(json.dumps(value))
        return value["good"]


@pytest.fixture
def machine(tmp_path):
    return Machine(tmp_path)


def test_both_copies_are_brought_up_to_date_checked_and_reported(machine):
    said = machine.run()
    assert "archive: OK: 3 days" in said and "database: OK: whole" in said
    assert [line.rsplit(" ", 2)[0] if "fetch" in line or "check" in line else line for line in machine.log.read_text().splitlines()][0] == "archive -"
    assert "database fetch ssh" in machine.log.read_text()  # its settings reach the tool, and only this tool
    assert machine.last("archive") > 1_700_000_000 and machine.last("database") > 1_700_000_000
    assert re.search(r"^wrfcoin_second_copies_sign_timestamp_seconds [0-9]+$", machine.report.read_text(), re.M)


@pytest.mark.parametrize("step,copy,other", [("archive", "archive", "database"), ("database fetch", "database", "archive"),
                                             ("database check", "database", "archive")])
@pytest.mark.parametrize("answer", [["PROBLEM: broken", 1], ["OFF: SECOND_COPY_FROM_DIR is not set", 0], ["OK: but it failed", 1],
                                    ["OK: early\nPROBLEM: late", 0], ["", 0]])
def test_a_copy_that_is_not_good_keeps_its_old_time_and_does_not_hold_up_the_other(machine, step, copy, other, answer):
    machine.run()
    before = machine.set_back(90_000)
    machine.steps[step] = answer
    machine.run(ok=False)
    assert machine.last(copy) == before[copy]
    assert machine.last(other) > before[other] + 80_000
    if step == "database fetch":
        assert machine.log.read_text().splitlines()[-1].startswith("database check")


def test_a_copy_that_was_never_good_is_reported_as_never(machine):
    machine.steps["archive"] = ["PROBLEM: nothing there", 1]
    machine.run(ok=False)
    assert machine.last("archive") == 0


def test_an_unreadable_record_alarms_early_not_late(machine):
    machine.run()
    (Path(machine.settings["state"]) / "good.json").write_text("{")
    machine.steps["archive"] = ["PROBLEM: broken", 1]
    machine.run(ok=False)
    assert machine.last("archive") == 0


def test_off_means_off(machine):
    example = json.loads((SOURCE / "settings.example.json").read_text())
    assert [example[key] for key in ("archive", "database", "sign")] == [None] * 3
    said = machine.run(archive=None, database=None, sign=None)
    assert "archive: OFF" in said and "database: OFF" in said
    assert not machine.log.exists() and not machine.report.exists()


def test_a_copy_switched_off_later_leaves_the_report(machine):
    machine.run()
    machine.run(database=None)
    assert list(machine.times()) == ["copies_sign", 'copy_last_good_timestamp_seconds{copy="archive"}']


def test_a_copy_cannot_be_on_without_a_sign(machine):
    assert "nobody would notice" in machine.run(ok=False, sign=None)
    assert not machine.log.exists()


@pytest.mark.parametrize("sign", [["false"], ["/no/such/command"]])
def test_a_sign_that_cannot_be_delivered_is_a_problem(machine, sign):
    assert "could not be delivered" in machine.run(ok=False, sign=sign)


@pytest.mark.parametrize("change", [{"archive": "here"}, {"database": {}}, {"database": {"SECOND_COPY_FROM_DIR": "/x", "PATH": "/x"}},
                                    {"database": {"SECOND_COPY_FROM_DIR": "/x", "SECOND_COPY_KEEP": 3}}, {"sign": "ssh"}, {"sign": []},
                                    {"state": "here"}, {"more": SECRET}, {"schema": "x"}])
def test_settings_are_strict(machine, change):
    machine.run(ok=False, **change)
    assert not machine.log.exists()


def test_the_real_database_tool_that_is_not_set_up_is_not_a_good_copy(machine):
    shutil.copy(TESTNET / "second-copy/second_copy.py", machine.job)
    assert "database: PROBLEM" in machine.run(ok=False, archive=None, database={"SECOND_COPY_FROM_DIR": "/no/such/folder", "SECOND_COPY_DIR": str(machine.tmp / "db")})
    assert machine.last("database") == 0


def test_the_sign_command_in_the_guide_works(machine, tmp_path):
    text = (SOURCE / "README.md").read_text()
    command = json.loads(re.search(r"```json\n(.*?)```", text, re.S)[1])
    assert command[0] == "ssh" and "BatchMode=yes" in command
    folder = tmp_path / "textfile"
    folder.mkdir()
    machine.run(sign=["sh", "-c", command[-1].replace("/var/lib/node_exporter/textfile_collector", str(folder))])
    assert [p.name for p in folder.iterdir()] == ["wrfcoin_second_copies.prom"]
    assert stat.S_IMODE((folder / "wrfcoin_second_copies.prom").stat().st_mode) == 0o644


class Host:
    """The installer, with a stand-in for systemctl."""

    def __init__(self, tmp):
        self.root, self.repo, self.log, self.timer, self.fail = (tmp / n for n in ("host", "repo", "calls", "timer", "fail"))
        shutil.copytree(SOURCE, tmp / "infra/second-copies", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(TESTNET / "second-copy", tmp / "infra/second-copy", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(TESTNET / "timer_install.py", tmp / "infra")
        self.kit = tmp / "infra/second-copies/install.py"
        (self.repo / "scripts").mkdir(parents=True)
        for entry in FILES["files"]:
            if entry["name"].startswith("archive_"):
                (self.repo / "scripts" / entry["name"]).write_text("# made up\n")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)
        (self.root / "etc/systemd/system").mkdir(parents=True)
        self.systemctl = tmp / "systemctl"
        self.systemctl.write_text(f"""#!/bin/sh
echo "$*" >>{self.log}
[ -e {self.fail} ] && [ "$1" = start ] && exit 1
case "$1 $2" in
  "is-active {NAME}@{getpass.getuser()}.timer") [ -e {self.timer} ] && echo active || echo inactive ;;
  "enable --now") touch {self.timer} ;;
  "disable --now") rm -f {self.timer} ;;
esac
""")
        self.systemctl.chmod(0o755)

    def run(self, *args, last):
        done = subprocess.run([sys.executable, str(self.kit), *map(str, args)], capture_output=True, text=True, check=False,
                              env={**os.environ, "ARCHIVE_ROOT": str(self.root), "SYSTEMCTL": str(self.systemctl)})
        said = done.stdout + done.stderr
        assert said.splitlines()[-1] == last, said
        return said

    def files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())


@pytest.mark.skipif(getpass.getuser() == "root", reason="the job never runs as root")
def test_it_installs_for_one_user_and_goes_away_again(tmp_path):
    host, user = Host(tmp_path), getpass.getuser()
    host.run("pin", host.repo, last="PIN_OK")
    host.fail.touch()
    before = host.files()
    host.run("install", host.repo / "scripts", user, last="INSTALL_FAILED")
    assert host.files() == before and not (host.root / "var").exists() and not (host.root / f"etc/{NAME}").exists()
    host.fail.unlink()
    host.run("install", host.repo / "scripts", user, last="INSTALL_OK")
    calls = host.log.read_text().splitlines()
    assert calls.index(f"start {NAME}@{user}.service") < calls.index(f"enable --now {NAME}@{user}.timer")
    settings = host.root / f"etc/{NAME}/settings.json"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600 and stat.S_IMODE((host.root / f"var/lib/{NAME}").stat().st_mode) == 0o700
    host.run("check", user, last="CHECK_OK")
    host.run("remove", user, last="REMOVE_OK")
    assert host.files() == [f"etc/{NAME}/settings.json"]


@pytest.mark.parametrize("user,reason", [("root", "ordinary user"), ("no-such-user-here", "no such user"), ("../x", "ordinary user"), ("a b", "ordinary user")])
def test_the_user_must_be_an_ordinary_one(tmp_path, user, reason):
    host = Host(tmp_path)
    host.run("pin", host.repo, last="PIN_OK")
    before = host.files()
    assert reason in host.run("install", host.repo / "scripts", user, last="INSTALL_FAILED")
    host.run("install", host.repo / "scripts", last="USAGE")
    assert host.files() == before


def test_units_list_and_settings_fit_together():
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(SOURCE / f"{NAME}@.service")
    service, state = unit["Service"], json.loads((SOURCE / "settings.example.json").read_text())["state"]
    places = {entry["name"]: entry for entry in FILES["files"]}
    assert service["ExecStart"] == f"/usr/bin/python3 -I {places['second_copies.py']['to']} /etc/{NAME}/settings.json"
    assert service["User"] == "%i" and state.startswith(service["ReadWritePaths"] + "/")
    for name, path in (("second_copies.py", SOURCE / "second_copies.py"), ("second_copy.py", TESTNET / "second-copy/second_copy.py"),
                       (f"{NAME}@.service", SOURCE / f"{NAME}@.service"), (f"{NAME}@.timer", SOURCE / f"{NAME}@.timer")):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == places[name]["sha256"], f"{name}: run install.py pin again"
    folder = {Path(entry["to"]).parent for entry in FILES["files"] if entry["to"].startswith("/opt/")}
    assert len(folder) == 1 and {"archive_mirror.py", "second_copy.py"} <= set(places)


def test_both_jobs_are_pinned_to_the_same_scripts():
    other = json.loads((TESTNET / "station-archive/FILES.json").read_text())
    assert other["commit"] == FILES["commit"]
    ours, theirs = ({e["name"]: e["sha256"] for e in value["files"] if e["name"].startswith("archive_")} for value in (FILES, other))
    assert all(theirs[name] == ours[name] for name in ours.keys() & theirs.keys())
