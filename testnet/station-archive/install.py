#!/usr/bin/env python3
"""Install, check or remove the daily station archive run on the backend's host. Python 3.9 or newer, standard library.

  install.py check                    changes nothing; says what is missing or different and whether the timer is on
  install.py install SCRIPTS_FOLDER   SCRIPTS_FOLDER is `scripts/` of storage-providers at the commit in FILES.json
  install.py remove                   timer and service off, then the installed files; the archive stays

Run as root. The last line is always one of CHECK_OK, CHECK_DIFFERENT, INSTALL_OK, INSTALL_FAILED, REMOVE_OK,
REMOVE_INCOMPLETE or USAGE; the exit code is 0 only for the three with OK.

install stops before the first write when a file from FILES.json is there with other content; remove the old version
first. It copies the files, makes one test run and only then switches the timer on. If anything fails on the way,
everything it wrote is taken back. A first install is a rehearsal: it stops when the settings say that days are
published while nothing has been published yet.

The settings and the private word list belong to the host. They are never overwritten, removed or shown.

For whoever prepares a new version:  install.py pin STORAGE_PROVIDERS_CHECKOUT   writes FILES.json and the unit's path.
For tests: ARCHIVE_ROOT puts every path below another folder, SYSTEMCTL replaces systemctl.
"""
import hashlib
import json
import os
import re
import signal
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("ARCHIVE_ROOT", "")
SYSTEMCTL = os.environ.get("SYSTEMCTL", "systemctl")
NAME = "wrfcoin-station-archive"
SCHEMA = "wrfcoin-station-archive-files/v1"
SCRIPTS = ("archive_daily.py", "archive_days.py", "archive_readme.txt", "archive_remove.py", "archive_station_job.py",
           "archive_index.py", "archive_publish.py", "archive_station_day.py", "archive_keeper.py", "archive_chain.py",
           "archive_verify.py")
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
UNITS = (f"{NAME}.service", f"{NAME}.timer")
SETTINGS, WORDS = f"/etc/{NAME}/settings.json", f"/etc/{NAME}/private-words.json"
ARCHIVE, STATE = "/var/lib/wrfcoin-archive", "/var/lib/wrfcoin-archive-run"
METRICS = "/var/lib/node_exporter/textfile_collector"
RESULT, MARKER = f"{METRICS}/wrfcoin_station_archive.prom", f"{METRICS}/wrfcoin_station_archive_expected.prom"
MARKER_TEXT = ("# HELP wrfcoin_station_archive_expected 1 = this host should run the daily archive.\n"
               "# TYPE wrfcoin_station_archive_expected gauge\nwrfcoin_station_archive_expected 1\n")


class Stop(Exception):
    """A plain reason why nothing more is done."""


def at(path: str) -> str:
    return ROOT + path


def digest(path: str):
    """SHA-256 of a regular file; None when nothing is there; "other" for a link or folder."""
    if not os.path.lexists(path):
        return None
    if os.path.islink(path) or not os.path.isfile(path):
        return "other"
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def read_files() -> dict:
    with open(os.path.join(HERE, "FILES.json"), encoding="ascii") as handle:
        value = json.load(handle)
    commit = value["commit"]
    if value["schema"] != SCHEMA or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Stop("FILES.json is not a file list for this installer")
    wanted = {**{name: f"/opt/{NAME}/{commit}/{name}" for name in SCRIPTS},
              **{name: f"/etc/systemd/system/{name}" for name in UNITS}}
    if {entry["name"]: entry["to"] for entry in value["files"]} != wanted or len(value["files"]) != len(wanted):
        raise Stop("FILES.json does not name exactly the files and places this installer knows")
    return value


def systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run([SYSTEMCTL, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, check=False)
    if check and done.returncode != 0:
        raise Stop(f"systemctl {args[0]} failed")
    return done


def active(unit: str) -> bool:
    return systemctl("is-active", unit, check=False).stdout.strip() in ("active", "activating", "reloading")


def write(path: str, data: bytes, mode: int) -> None:
    """Write beside the target, read back, then rename."""
    partial = f"{path}.partial"
    try:
        with open(partial, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(partial, mode)
        if ROOT == "":
            os.chown(partial, 0, 0)
        if digest(partial) != hashlib.sha256(data).hexdigest():
            raise Stop(f"{path} could not be written correctly")
        os.replace(partial, path)
    finally:
        if os.path.lexists(partial):
            os.unlink(partial)


def check(files: dict) -> bool:
    good = True
    for entry in files["files"]:
        found = digest(at(entry["to"]))
        if found != entry["sha256"]:
            good = False
            print(f"{'missing' if found is None else 'different'}: {entry['to']}")
    for path, what in ((SETTINGS, "settings"), (WORDS, "private word list")):
        there = os.path.isfile(at(path))
        good = good and there
        print(f"{what}: {'there' if there else 'missing'}")
    on = active(UNITS[1])
    print(f"timer: {'on' if on else 'off'}")
    return good and on


def install(files: dict, folder: str) -> None:
    contents = {}
    for entry in files["files"]:
        source = os.path.join(folder if entry["name"] in SCRIPTS else HERE, entry["name"])
        if digest(source) != entry["sha256"]:
            raise Stop(f"{entry['name']} is not the one in FILES.json; nothing was written")
        with open(source, "rb") as handle:
            contents[entry["to"]] = handle.read()
        if digest(at(entry["to"])) not in (None, entry["sha256"]):
            raise Stop(f"{entry['to']} is there with other content; nothing was written")
    if not os.path.isdir(at(METRICS)):
        raise Stop(f"{METRICS} is missing, so no alert would work; nothing was written")
    if not os.path.isfile(at(WORDS)):
        raise Stop(f"{WORDS} is missing; nothing was written")
    if active(UNITS[0]):
        raise Stop("a run is going on; nothing was written")
    settings = at(SETTINGS)
    if os.path.lexists(settings):
        with open(settings, "rb") as handle:
            if json.loads(handle.read()).get("publish") is not False and not os.path.lexists(at(f"{ARCHIVE}/current")):
                raise Stop("the settings publish days, but nothing was rehearsed and published yet; nothing was written")

    undo = []

    def folder_for(path: str, mode: int) -> None:
        if not os.path.isdir(path):
            folder_for(os.path.dirname(path), 0o755)
            os.mkdir(path)
            undo.append((os.rmdir, path))
            os.chmod(path, mode)

    def put(path: str, data: bytes, mode: int) -> None:
        if not os.path.lexists(path):
            undo.append((os.unlink, path))
            write(path, data, mode)
    try:
        folder_for(at(ARCHIVE), 0o755)
        folder_for(at(STATE), 0o700)
        with open(os.path.join(HERE, "settings.example.json"), "rb") as handle:
            put(settings, handle.read(), 0o600)
        for entry in files["files"]:
            folder_for(os.path.dirname(at(entry["to"])), 0o755)
            put(at(entry["to"]), contents[entry["to"]], int(entry["mode"], 8))
        undo.append((lambda _: systemctl("daemon-reload", check=False), ""))
        systemctl("daemon-reload")
        print("files are in place; the test run may take some minutes", flush=True)
        systemctl("start", UNITS[0])
        undo.append((lambda unit: systemctl("disable", "--now", unit, check=False), UNITS[1]))
        systemctl("enable", "--now", UNITS[1])
        put(at(MARKER), MARKER_TEXT.encode(), 0o644)
        if not check(files):
            raise Stop("the check after the installation failed")
    except BaseException:
        for number in SIGNALS:  # a second signal must not stop the way back
            signal.signal(number, signal.SIG_IGN)
        # Units first off, then files, then folders. daemon-reload comes again at the end, when the units are gone.
        for step, target in reversed(undo):
            try:
                step(target)
            except OSError as error:
                if not isinstance(error, FileNotFoundError):
                    print(f"left behind: {target.removeprefix(ROOT)}")
        systemctl("daemon-reload", check=False)
        raise


def remove(files: dict) -> bool:
    if os.path.lexists(at(f"/etc/systemd/system/{UNITS[1]}")):
        systemctl("disable", "--now", UNITS[1])
    if active(UNITS[0]):
        systemctl("stop", UNITS[0])
    good = True
    for entry in files["files"]:
        path = at(entry["to"])
        found = digest(path)
        if found == entry["sha256"]:
            os.unlink(path)
        elif found is not None:
            good = False
            print(f"kept, because it is not ours any more: {entry['to']}")
    for path in (at(MARKER), at(RESULT)):
        if os.path.lexists(path):
            os.unlink(path)
    for path in (at(f"/opt/{NAME}/{files['commit']}"), at(f"/opt/{NAME}")):
        try:
            os.rmdir(path)  # only when empty
        except OSError:
            pass
    systemctl("daemon-reload")
    print(f"still there: the archive in {ARCHIVE}, its record in {STATE}, the settings and the private word list")
    return good


def pin(checkout: str) -> None:
    def git(*args):
        return subprocess.run(["git", "-C", checkout, *args], check=True, capture_output=True, text=True).stdout.strip()
    if git("status", "--porcelain"):
        raise Stop("the checkout has changes that are not committed")
    commit = git("rev-parse", "HEAD")
    unit = os.path.join(HERE, UNITS[0])
    with open(unit, encoding="ascii") as handle:
        text = re.sub(rf"(/opt/{NAME}/)[0-9a-f]{{40}}/", rf"\g<1>{commit}/", handle.read())
    with open(unit, "w", encoding="ascii") as handle:
        handle.write(text)
    files = [{"name": name, "to": f"/opt/{NAME}/{commit}/{name}", "owner": "root", "mode": "0644",
              "sha256": digest(os.path.join(checkout, "scripts", name))} for name in SCRIPTS]
    files += [{"name": name, "to": f"/etc/systemd/system/{name}", "owner": "root", "mode": "0644",
               "sha256": digest(os.path.join(HERE, name))} for name in UNITS]
    with open(os.path.join(HERE, "FILES.json"), "w", encoding="ascii") as handle:
        json.dump({"schema": SCHEMA, "repo": "wrfcoin/storage-providers", "commit": commit, "files": files}, handle, indent=2)
        handle.write("\n")


def main(argv) -> int:
    def stop(*_):
        raise Stop("stopped from outside")
    for number in SIGNALS:
        signal.signal(number, stop)
    command = argv[0] if argv else ""
    if (command, len(argv)) not in (("check", 1), ("install", 2), ("remove", 1), ("pin", 2)):
        print("usage: install.py check | install SCRIPTS_FOLDER | remove\nUSAGE")
        return 2
    bad = {"check": "CHECK_DIFFERENT", "install": "INSTALL_FAILED", "remove": "REMOVE_INCOMPLETE", "pin": "PIN_FAILED"}[command]
    good = {"check": "CHECK_OK", "install": "INSTALL_OK", "remove": "REMOVE_OK", "pin": "PIN_OK"}[command]
    try:
        if sys.version_info < (3, 9):
            raise Stop("Python 3.9 or newer is needed")
        if command != "pin" and ROOT == "" and os.geteuid() != 0:
            raise Stop("run this as root")
        if command == "pin":
            pin(argv[1])
            done = True
        else:
            files = read_files()
            done = check(files) if command == "check" else remove(files) if command == "remove" \
                else install(files, argv[1]) is None
    except Stop as reason:
        print(reason)
        done = False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        print(f"unexpected: {type(error).__name__}")  # the message could hold a value from the settings
        done = False
    print(good if done else bad)
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
