#!/usr/bin/env python3
"""Once a day on the machine that keeps our second copies: bring them up to date, check them, and say so to the monitoring.

  second_copies.py SETTINGS

Two copies, each off until it is set up:
  archive    the public station archive, by `archive_mirror.py` beside this file
  database   the locked database copies, by `second_copy.py` beside this file: first `fetch`, then `check`

For each copy that is on, the time of its last good check goes to the monitoring on the server, as one small text sent to
the command in "sign". The alert is there: it fires when a time is more than two days old. So it also notices when this
machine is off, or when this job is gone. That is why a copy cannot be on without a sign.

SETTINGS (mode 0600; it may hold an address, so it is never printed):

  {"schema":"wrfcoin-second-copies/v1",
   "archive":null,        or the path of the settings file for archive_mirror.py
   "database":null,       or {"SECOND_COPY_FROM_DIR":"...", ...}: the settings of second_copy.py for this machine
   "sign":null,           or the command that takes the text on its standard input, as a list: ["ssh", ...]
   "state":"/var/lib/wrfcoin-second-copies/state"}

One line for each copy, then `OK` with exit code 0 or `PROBLEM` with exit code 1. A problem with one copy does not hold up
the other.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA, STATE_SCHEMA = "wrfcoin-second-copies/v1", "wrfcoin-second-copies-state/v1"
COPIES = ("archive", "database")
HOURS = 3600


def read_settings(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict) or value.get("schema") != SCHEMA or set(value) != {"schema", "state", "sign", *COPIES}:
        raise ValueError("not a settings file for the second copies")
    if not isinstance(value["state"], str) or not os.path.isabs(value["state"]):
        raise ValueError("the state setting must be an absolute path")
    if value["archive"] is not None and not (isinstance(value["archive"], str) and os.path.isabs(value["archive"])):
        raise ValueError("the archive setting must be null or an absolute path")
    database = value["database"]
    if database is not None and not (isinstance(database, dict) and database.get("SECOND_COPY_FROM_DIR") and all(
            re.fullmatch(r"SECOND_COPY_[A-Z_]+", key) and isinstance(text, str) for key, text in database.items())):
        raise ValueError("the database setting must be null or hold SECOND_COPY_FROM_DIR and only SECOND_COPY_ names with text")
    sign = value["sign"]
    if sign is not None and not (isinstance(sign, list) and sign and all(isinstance(part, str) and part for part in sign)):
        raise ValueError("the sign setting must be null or a command as a list")
    if sign is None and any(value[name] is not None for name in COPIES):
        raise ValueError("a copy is on, but there is no sign: nobody would notice when it stops")
    return value


def step(name: str, args: list, env: dict, limit: int) -> bool:
    """Run one tool. Good means exit code 0 AND a last line that starts with OK: `OFF` ends with 0 too."""
    try:
        done = subprocess.run([sys.executable, "-I", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace", env=env, timeout=limit, check=False)
    except subprocess.TimeoutExpired:
        print(f"{name}: PROBLEM: it took too long", flush=True)
        return False
    lines = [line for line in done.stdout.splitlines() if line.strip()] or ["PROBLEM: it said nothing"]
    for line in lines[-20:]:
        print(f"{name}: {line}", flush=True)
    return done.returncode == 0 and lines[-1].startswith("OK")


def run_copy(name: str, settings: dict) -> bool:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "USER", "LOGNAME") if key in os.environ}
    if name == "archive":
        return step(name, [os.path.join(HERE, "archive_mirror.py"), settings["archive"]], env, 3 * HOURS)
    env.update(settings["database"])
    tool = os.path.join(HERE, "second_copy.py")
    fetched = step(name, [tool, "fetch"], env, 2 * HOURS)
    # Also after a failed fetch: the newest copy here may still be good and recent enough.
    return step(name, [tool, "check"], env, HOURS) and fetched


def write(path: str, text: str) -> None:
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(handle, "w", encoding="ascii") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def read_good(path: str) -> dict:
    """{copy: time of its last good check}. An unreadable file counts as never: that alarms too early, not too late."""
    try:
        with open(path, encoding="ascii") as handle:
            value = json.load(handle)
        if value["schema"] != STATE_SCHEMA:
            return {}
        return {name: at for name, at in value["good"].items() if name in COPIES and type(at) is int and at > 0}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def sign_text(names: list, good: dict, now: int) -> str:
    base = "wrfcoin_second_cop"
    lines = [f"# HELP {base}ies_sign_timestamp_seconds When the machine with the second copies last reported.",
             f"# TYPE {base}ies_sign_timestamp_seconds gauge", f"{base}ies_sign_timestamp_seconds {now}"]
    if names:
        lines += [f"# HELP {base}y_last_good_timestamp_seconds When this copy was last complete, checked and recent. 0 = never.",
                  f"# TYPE {base}y_last_good_timestamp_seconds gauge"]
        lines += [f'{base}y_last_good_timestamp_seconds{{copy="{name}"}} {good.get(name, 0)}' for name in names]
    return "\n".join(lines) + "\n"


def send(command: list, text: str) -> bool:
    """Deliver the text. Neither the command nor what it says is ever shown: both may hold an address."""
    try:
        return subprocess.run(command, input=text, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=120, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run(settings: dict, now=time.time) -> bool:
    os.makedirs(settings["state"], mode=0o700, exist_ok=True)
    path = os.path.join(settings["state"], "good.json")
    good, fine, names = read_good(path), True, []
    for name in COPIES:
        if settings[name] is None:
            print(f"{name}: OFF", flush=True)
            continue
        names.append(name)
        if run_copy(name, settings):
            good[name] = int(now())
        else:
            fine = False
    write(path, json.dumps({"schema": STATE_SCHEMA, "good": good}) + "\n")
    if settings["sign"] is not None and not send(settings["sign"], sign_text(names, good, int(now()))):
        print("PROBLEM: the sign could not be delivered to the monitoring", flush=True)
        fine = False
    return fine


def main(argv) -> int:
    if len(argv) != 1:
        print("usage: second_copies.py SETTINGS")
        return 2
    try:
        fine = run(read_settings(argv[0]))
    except (OSError, ValueError, KeyError, TypeError) as error:
        # The settings may hold an address: only our own words are shown.
        print(f"PROBLEM: {error if type(error) is ValueError else type(error).__name__}")
        return 1
    print("OK" if fine else "PROBLEM: see above")
    return 0 if fine else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
