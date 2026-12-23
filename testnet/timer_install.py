#!/usr/bin/env python3
"""Install, check or remove one of our timers on a host. Python 3.9 or newer, standard library.

Each job has its own small install.py that describes the job and calls `main` here:

  install.py check [USER]                    changes nothing; says what is missing or different and whether the timer is on
  install.py install SCRIPTS_FOLDER [USER]   SCRIPTS_FOLDER is `scripts/` of storage-providers at the commit in FILES.json
  install.py remove [USER]                   timer and service off, then the installed files; settings and data stay

USER is only for a job that runs as an ordinary user. Run the commands as root. The last line is always one of CHECK_OK,
CHECK_DIFFERENT, INSTALL_OK, INSTALL_FAILED, REMOVE_OK, REMOVE_INCOMPLETE or USAGE; the exit code is 0 only with OK.

install stops before the first write when a file from FILES.json is there with other content; remove the old version
first. It copies the files, makes one test run and only then switches the timer on. If anything fails on the way,
everything it wrote is taken back. Settings are never overwritten, removed or shown.

For whoever prepares a new version:  install.py pin STORAGE_PROVIDERS_CHECKOUT   writes FILES.json and the unit's path.
For tests: ARCHIVE_ROOT puts every path below another folder, SYSTEMCTL replaces systemctl.
"""
import hashlib
import json
import os
import pwd
import re
import signal
import subprocess
import sys

ROOT = os.environ.get("ARCHIVE_ROOT", "")
SYSTEMCTL = os.environ.get("SYSTEMCTL", "systemctl")
SCHEMA = "wrfcoin-timer-files/v1"
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Job:
    """What one install.py says about its job."""

    def __init__(self, here, name, scripts, *, local=None, folders=(), needs=(), metrics=None, result=None, marker=None,
                 marker_text="", guard=None, per_user=False, stays=""):
        self.here, self.name, self.scripts = here, name, tuple(scripts)  # scripts of storage-providers
        self.local = dict(local or {})  # {file name: path from here}: scripts of this repository
        self.folders, self.needs = tuple(folders), tuple(needs)  # ((path, mode), ...) and ((path, what it is), ...)
        self.metrics, self.result, self.marker, self.marker_text = metrics, result, marker, marker_text
        self.guard = guard or (lambda settings: None)  # a reason why these settings must not be installed yet, or None
        self.per_user, self.user, self.stays = per_user, None, stays
        suffix = "@" if per_user else ""
        self.files = (f"{name}{suffix}.service", f"{name}{suffix}.timer")
        self.settings = f"/etc/{name}/settings.json"

    @property
    def service(self):
        return self.files[0].replace("@", f"@{self.user}")

    @property
    def timer(self):
        return self.files[1].replace("@", f"@{self.user}")

    def source(self, name, checkout_scripts):
        if name in self.scripts:
            return os.path.join(checkout_scripts, name)
        return os.path.join(self.here, self.local.get(name, name))

    def places(self, commit):
        return {**{name: f"/opt/{self.name}/{commit}/{name}" for name in (*self.scripts, *self.local)},
                **{name: f"/etc/systemd/system/{name}" for name in self.files}}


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


def read_files(job: Job) -> dict:
    with open(os.path.join(job.here, "FILES.json"), encoding="ascii") as handle:
        value = json.load(handle)
    commit = value["commit"]
    if value["schema"] != SCHEMA or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Stop("FILES.json is not a file list for this installer")
    wanted = job.places(commit)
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


def owner(job: Job) -> tuple:
    """(uid, gid) of the job's user; root for a job without one."""
    if job.user is None:
        return 0, 0
    entry = pwd.getpwnam(job.user)
    return entry.pw_uid, entry.pw_gid


def write(path: str, data: bytes, mode: int, ids=(0, 0)) -> None:
    """Write beside the target, read back, then rename."""
    partial = f"{path}.partial"
    try:
        with open(partial, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(partial, mode)
        if ROOT == "":
            os.chown(partial, *ids)
        if digest(partial) != hashlib.sha256(data).hexdigest():
            raise Stop(f"{path} could not be written correctly")
        os.replace(partial, path)
    finally:
        if os.path.lexists(partial):
            os.unlink(partial)


def check(job: Job, files: dict) -> bool:
    good = True
    for entry in files["files"]:
        found = digest(at(entry["to"]))
        if found != entry["sha256"]:
            good = False
            print(f"{'missing' if found is None else 'different'}: {entry['to']}")
    for path, what in ((job.settings, "settings"), *job.needs):
        there = os.path.isfile(at(path))
        good = good and there
        print(f"{what}: {'there' if there else 'missing'}")
    on = active(job.timer)
    print(f"timer: {'on' if on else 'off'}")
    return good and on


def install(job: Job, files: dict, folder: str) -> None:
    contents = {}
    for entry in files["files"]:
        source = job.source(entry["name"], folder)
        if digest(source) != entry["sha256"]:
            raise Stop(f"{entry['name']} is not the one in FILES.json; nothing was written")
        with open(source, "rb") as handle:
            contents[entry["to"]] = handle.read()
        if digest(at(entry["to"])) not in (None, entry["sha256"]):
            raise Stop(f"{entry['to']} is there with other content; nothing was written")
    if job.metrics and not os.path.isdir(at(job.metrics)):
        raise Stop(f"{job.metrics} is missing, so no alert would work; nothing was written")
    for path, what in job.needs:
        if not os.path.isfile(at(path)):
            raise Stop(f"the {what} {path} is missing; nothing was written")
    if active(job.service):
        raise Stop("a run is going on; nothing was written")
    settings, ids = at(job.settings), owner(job)
    if os.path.lexists(settings):
        with open(settings, "rb") as handle:
            reason = job.guard(json.loads(handle.read()))
        if reason:
            raise Stop(f"{reason}; nothing was written")

    undo = []

    def folder_for(path: str, mode: int, ids=(0, 0)) -> None:
        if not os.path.isdir(path):
            folder_for(os.path.dirname(path), 0o755)
            os.mkdir(path)
            undo.append((os.rmdir, path))
            os.chmod(path, mode)
            if ROOT == "":
                os.chown(path, *ids)

    def put(path: str, data: bytes, mode: int, ids=(0, 0)) -> None:
        if not os.path.lexists(path):
            undo.append((os.unlink, path))
            write(path, data, mode, ids)
    try:
        for path, mode in job.folders:
            folder_for(at(path), mode, ids)
        folder_for(os.path.dirname(settings), 0o700, ids)
        with open(os.path.join(job.here, "settings.example.json"), "rb") as handle:
            put(settings, handle.read(), 0o600, ids)
        for entry in files["files"]:
            folder_for(os.path.dirname(at(entry["to"])), 0o755)
            put(at(entry["to"]), contents[entry["to"]], int(entry["mode"], 8))
        systemctl("daemon-reload")
        print("files are in place; the test run may take some minutes", flush=True)
        systemctl("start", job.service)
        undo.append((lambda unit: systemctl("disable", "--now", unit, check=False), job.timer))
        systemctl("enable", "--now", job.timer)
        if job.marker:
            put(at(job.marker), job.marker_text.encode(), 0o644)
        if not check(job, files):
            raise Stop("the check after the installation failed")
    except BaseException:
        for number in SIGNALS:  # a second signal must not stop the way back
            signal.signal(number, signal.SIG_IGN)
        # The timer first, then files, then folders. A folder that was filled in the meantime stays.
        for step, target in reversed(undo):
            try:
                step(target)
            except OSError as error:
                if not isinstance(error, FileNotFoundError):
                    print(f"left behind: {target.removeprefix(ROOT)}")
        systemctl("daemon-reload", check=False)
        raise


def remove(job: Job, files: dict) -> bool:
    if os.path.lexists(at(f"/etc/systemd/system/{job.files[1]}")):
        systemctl("disable", "--now", job.timer)
    if active(job.service):
        systemctl("stop", job.service)
    good = True
    for entry in files["files"]:
        path = at(entry["to"])
        found = digest(path)
        if found == entry["sha256"]:
            os.unlink(path)
        elif found is not None:
            good = False
            print(f"kept, because it is not ours any more: {entry['to']}")
    for path in (job.marker, job.result):
        if path and os.path.lexists(at(path)):
            os.unlink(at(path))
    for path in (at(f"/opt/{job.name}/{files['commit']}"), at(f"/opt/{job.name}")):
        try:
            os.rmdir(path)  # only when empty
        except OSError:
            pass
    systemctl("daemon-reload")
    print(f"still there: {job.stays}")
    return good


def pin(job: Job, checkout: str) -> None:
    def git(*args):
        return subprocess.run(["git", "-C", checkout, *args], check=True, capture_output=True, text=True).stdout.strip()
    if git("status", "--porcelain"):
        raise Stop("the checkout has changes that are not committed")
    commit = git("rev-parse", "HEAD")
    unit = os.path.join(job.here, job.files[0])
    with open(unit, encoding="ascii") as handle:
        text = re.sub(rf"(/opt/{job.name}/)[0-9a-f]{{40}}/", rf"\g<1>{commit}/", handle.read())
    with open(unit, "w", encoding="ascii") as handle:
        handle.write(text)
    files = [{"name": name, "to": place, "owner": "root", "mode": "0644",
              "sha256": digest(job.source(name, os.path.join(checkout, "scripts")))} for name, place in job.places(commit).items()]
    with open(os.path.join(job.here, "FILES.json"), "w", encoding="ascii") as handle:
        json.dump({"schema": SCHEMA, "repo": "wrfcoin/storage-providers", "commit": commit, "files": files}, handle, indent=2)
        handle.write("\n")


def main(job: Job, argv) -> int:
    def stop(*_):
        raise Stop("stopped from outside")
    for number in SIGNALS:
        signal.signal(number, stop)
    command, more = argv[0] if argv else "", 1 if job.per_user else 0
    if (command, len(argv)) not in (("check", 1 + more), ("install", 2 + more), ("remove", 1 + more), ("pin", 2)):
        user = " USER" if job.per_user else ""
        print(f"usage: install.py check{user} | install SCRIPTS_FOLDER{user} | remove{user}\nUSAGE")
        return 2
    bad = {"check": "CHECK_DIFFERENT", "install": "INSTALL_FAILED", "remove": "REMOVE_INCOMPLETE", "pin": "PIN_FAILED"}[command]
    good = {"check": "CHECK_OK", "install": "INSTALL_OK", "remove": "REMOVE_OK", "pin": "PIN_OK"}[command]
    try:
        if sys.version_info < (3, 9):
            raise Stop("Python 3.9 or newer is needed")
        if command != "pin" and ROOT == "" and os.geteuid() != 0:
            raise Stop("run this as root")
        if job.per_user and command != "pin":
            job.user = argv[-1]
            if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", job.user) or job.user == "root":
                raise Stop("USER must be the name of an ordinary user")
            try:
                pwd.getpwnam(job.user)
            except KeyError:
                raise Stop("there is no such user") from None
        if command == "pin":
            pin(job, argv[1])
            done = True
        else:
            files = read_files(job)
            done = check(job, files) if command == "check" else remove(job, files) if command == "remove" \
                else install(job, files, argv[1]) is None
    except Stop as reason:
        print(reason)
        done = False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        print(f"unexpected: {type(error).__name__}")  # the message could hold a value from the settings
        done = False
    print(good if done else bad)
    return 0 if done else 1

