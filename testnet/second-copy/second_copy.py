#!/usr/bin/env python3
"""An encrypted second copy of the database, on another machine. Standard library plus `age`; see README.md.

  make      on the server: lock the newest nightly backup to the public keys
  fetch     on the other machine: get the newest locked copy, check it, keep the limits
  check     on the other machine: is the newest copy whole and recent? Needs no key
  new-key   at a keyboard: make a key pair; the private half is shown once, locked with a passphrase
  restore   at a keyboard: open a copy into a throwaway PostgreSQL and compare it with its own list
  extract   at a keyboard: open a copy into a new private folder, for a real recovery

Everything is off until SECOND_COPY_KEYS (make) or SECOND_COPY_FROM_DIR (fetch, check) is set. The server
only ever has public keys, so neither it nor the other machine can open a copy. Nothing readable is written
to a disk by make, fetch, check or new-key.
"""
import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import termios
import threading
import time
from pathlib import Path

STAMP_RE = re.compile(r"[0-9]{8}_[0-9]{6}")
NAME_RE = re.compile(r"wrfcoin-db-([0-9]{8}_[0-9]{6})\.tar\.gz\.age")
PUBLIC_KEY_RE = re.compile(r"age1[02-9ac-hj-np-z]{58}")
DIR_RE = re.compile(r"/[A-Za-z0-9_./-]+")
RCLONE_RE = re.compile(r"[A-Za-z0-9_-]+:[A-Za-z0-9_./-]*")
TABLE = r'(?:"(?:[^"]|"")+"|[^\s".]+)\.(?:"(?:[^"]|"")+"|[^\s".]+)'
TABLE_RE = re.compile(TABLE)
COPY_RE = re.compile(rb"COPY (" + TABLE.encode() + rb") (?:\(.*\))? ?FROM stdin;\n")
AGE_HEADER = b"age-encryption.org/v1\n"
DUMP_START, DUMP_END = b"-- PostgreSQL database dump\n", b"-- PostgreSQL database dump complete\n"
# The only settings that go into a copy: without them, data inside the database cannot be read or used.
# Every other password can be replaced, and producer and signing keys must never be here.
SECRETS = ("API_KEY_ENCRYPTION_KEY", "ENCRYPTION_KEY", "MFA_ENCRYPTION_KEY", "WEB_PUSH_VAPID_PUBLIC_KEY", "WEB_PUSH_VAPID_PRIVATE_KEY")
NEEDED_SECRET = "API_KEY_ENCRYPTION_KEY"
GIB = 1024 ** 3
CHUNK = 1024 * 1024


class Refused(Exception):
    """Something is not as it must be. The message is safe to print: it never holds a key or data."""


def say(text):
    print(text, flush=True)


def number(name, default, low, high):
    raw = os.environ.get(name, "").strip() or str(default)
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise Refused(f"{name} must be a whole number from {low} to {high}")
    return int(raw)


def folder(name, default=None):
    raw = os.environ.get(name, "").strip() or default
    if raw is None or not DIR_RE.fullmatch(raw) or ".." in raw.split("/"):
        raise Refused(f"{name} must be an absolute path of letters, digits and _ . / -")
    return raw.rstrip("/") or "/"


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if path.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Refused(f"{path} must be a real folder that only you can open (chmod 700)")
    return path


def age():
    tool = os.environ.get("SECOND_COPY_AGE", "age")
    if not shutil.which(tool) or not shutil.which(tool + "-keygen"):
        raise Refused("age is not installed (Debian and Ubuntu: apt install age)")
    return tool


def server_time(stamp):
    """backup.sh names its folders in the server's own time zone, so only the server may read them this way."""
    return dt.datetime.strptime(stamp, "%Y%m%d_%H%M%S").timestamp()


def about(name):
    """Unix time of a copy from its name alone: right to within a time zone, enough to count days."""
    return dt.datetime.strptime(NAME_RE.fullmatch(name).group(1) + "+0000", "%Y%m%d_%H%M%S%z").timestamp()


def hours(since):
    return (time.time() - since) / 3600


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def write_whole(path, data):
    part = Path(f"{path}.part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, path)


# ---- make (server) ---------------------------------------------------------------------------------------

def public_keys():
    raw = os.environ.get("SECOND_COPY_KEYS", "").strip()
    if not raw:
        return None
    text = Path(raw).read_text(encoding="ascii", errors="replace")
    if "AGE-SECRET-KEY" in text.upper() or "BEGIN AGE" in text.upper():
        raise Refused("the key file holds a PRIVATE key. Remove it from this machine and make a new pair")
    keys = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not keys or not all(PUBLIC_KEY_RE.fullmatch(k) for k in keys) or len(set(keys)) != len(keys):
        raise Refused("the key file must hold one age public key (age1...) per line, each once")
    return keys


def scan_dump(path):
    """Rows per table and checksum of a plain pg_dump file, which must be complete."""
    rows, digest, table = {}, hashlib.sha256(), None
    with open(path, "rb") as f:
        head = f.read(4096)
        f.seek(max(0, path.stat().st_size - 4096))
        if DUMP_START not in head or DUMP_END not in f.read():
            raise Refused("the backup's postgres.sql is not a complete dump")
        f.seek(0)
        for line in f:
            digest.update(line)
            if table is not None:
                if line == b"\\.\n":
                    table = None
                else:
                    rows[table] += 1
            elif line.startswith(b"COPY ") and line.endswith(b" FROM stdin;\n"):
                if not (m := COPY_RE.fullmatch(line)) or m.group(1).decode() in rows:
                    raise Refused("the backup's postgres.sql names a table in a way that cannot be counted")
                table = m.group(1).decode()
                rows[table] = 0
    if table is not None or not rows:
        raise Refused("the backup's postgres.sql ends inside a table, or holds none")
    version = re.search(rb"-- Dumped from database version ([0-9]+)", head)
    if not version:
        raise Refused("the backup's postgres.sql does not say which PostgreSQL made it")
    return rows, digest.hexdigest(), int(version.group(1))


def named_secrets(env_file):
    found = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name in SECRETS and value.strip():
            found[name] = value.strip()
    if NEEDED_SECRET not in found:
        raise Refused(f"the backup's settings hold no {NEEDED_SECRET}; without it the station keys in the copy could not be read")
    return found


class Hashing(io.RawIOBase):
    """Reads a file through a checksum, so what was packed can be compared with what was counted."""
    def __init__(self, f):
        self.f, self.digest = f, hashlib.sha256()

    def read(self, n=-1):
        block = self.f.read(n)
        self.digest.update(block)
        return block


def make():
    keys = public_keys()
    if keys is None:
        say("OFF: SECOND_COPY_KEYS is not set")
        return
    tool, keep = age(), number("SECOND_COPY_SERVER_KEEP", 3, 1, 30)
    out = private_dir(folder("SECOND_COPY_OUT", "/var/lib/wrfcoin/second-copy"))
    backups = Path(folder("BACKUP_DIR", "/mnt/tank/backups/testnet"))
    # backup.sh publishes postgres.dump last, after pg_restore could read it: its presence means "checked".
    ready = sorted(d.name for d in backups.iterdir() if STAMP_RE.fullmatch(d.name) and all((d / n).is_file() for n in ("postgres.dump", "postgres.sql", "env.bak")))
    if not ready:
        raise Refused(f"no checked backup in {backups}")
    stamp = ready[-1]
    if not 0 <= hours(server_time(stamp)) + 0.1 <= number("SECOND_COPY_MAX_BACKUP_AGE_H", 26, 1, 24 * 14):
        raise Refused(f"the newest checked backup, {stamp}, is too old or in the future")
    name = f"wrfcoin-db-{stamp}.tar.gz.age"
    if (out / f"{name}.json").exists():
        say(f"OK: {name} is already there")
        return
    dump = backups / stamp / "postgres.sql"
    rows, digest, major = scan_dump(dump)
    inside = {"backup": stamp, "postgres_major": major, "dump_sha256": digest, "rows": rows}
    env = "".join(f"{k}={v}\n" for k, v in named_secrets(backups / stamp / "env.bak").items())
    part = out / f"{name}.part"
    part.unlink(missing_ok=True)
    try:
        # Straight into age: the packed data is never on a disk unlocked.
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as target:
            lock = subprocess.Popen([tool, *(a for k in keys for a in ("-r", k))], stdin=subprocess.PIPE, stdout=target)
            try:
                with gzip.GzipFile(fileobj=lock.stdin, mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w|") as tar:
                    for member, data in (("list.json", json.dumps(inside, sort_keys=True).encode()), ("settings.env", env.encode())):
                        info = tarfile.TarInfo(member)
                        info.size, info.mode = len(data), 0o600
                        tar.addfile(info, io.BytesIO(data))
                    info = tarfile.TarInfo("postgres.sql")
                    info.size, info.mode = dump.stat().st_size, 0o600
                    with open(dump, "rb") as f:
                        reader = Hashing(f)
                        tar.addfile(info, reader)
                lock.stdin.close()
            except BrokenPipeError:
                pass
            finally:
                if lock.poll() is None and not lock.stdin.closed:
                    lock.kill()
                code = lock.wait()
            target.flush()
            os.fsync(target.fileno())
        if code != 0:
            raise Refused("age could not lock the copy")
        if reader.digest.hexdigest() != digest:
            raise Refused("the backup changed while it was being packed")
        beside = {"name": name, "bytes": part.stat().st_size, "sha256": sha256_of(part), "backup": stamp, "backup_unix": int(server_time(stamp)), "keys": len(keys)}
        os.replace(part, out / name)
        write_whole(out / f"{name}.json", json.dumps(beside, sort_keys=True).encode())  # last: its presence means whole
    finally:
        part.unlink(missing_ok=True)
    mine = sorted(p.name for p in out.iterdir() if NAME_RE.fullmatch(p.name))
    for old in mine[:-keep]:
        (out / f"{old}.json").unlink(missing_ok=True)
        (out / old).unlink()
    say(f"OK: {name}, {beside['bytes']:,} bytes, {sum(rows.values()):,} rows in {len(rows)} tables, opens with {len(keys)} key(s)")


# ---- fetch and check (the other machine) -----------------------------------------------------------------

def beside_of(raw, name):
    try:
        info = json.loads(raw)
        ok = (info["name"] == name and type(info["bytes"]) is int and info["bytes"] > len(AGE_HEADER)
              and re.fullmatch(r"[0-9a-f]{64}", info["sha256"]) and info["backup"] == NAME_RE.fullmatch(name).group(1)
              and type(info["backup_unix"]) is int and abs(info["backup_unix"] - about(name)) < 15 * 3600)
    except (ValueError, KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise Refused(f"the note beside {name} cannot be read")
    return info


def copies(place):
    """Copies whose note arrived too (it is written last), oldest first."""
    return sorted(p.name for p in place.iterdir() if NAME_RE.fullmatch(p.name) and (place / f"{p.name}.json").is_file())


def verify(place, name):
    info = beside_of((place / f"{name}.json").read_bytes(), name)
    path = place / name
    with open(path, "rb") as f:
        head = f.read(len(AGE_HEADER))
    if head != AGE_HEADER or path.stat().st_size != info["bytes"] or sha256_of(path) != info["sha256"]:
        raise Refused(f"{name} is damaged: it is not what the server made")
    return info


def newest_good(place):
    for name in reversed(copies(place)):
        try:
            verify(place, name)
            return name
        except Refused:
            continue
    return None


def remove(place, name):
    (place / f"{name}.json").unlink(missing_ok=True)
    (place / name).unlink(missing_ok=True)


def prune(place, good, incoming=0):
    """Too old, too many or too big: the oldest go first, never the newest good one."""
    keep, days = number("SECOND_COPY_KEEP", 30, 1, 400), number("SECOND_COPY_DAYS", 30, 1, 400)
    limit = number("SECOND_COPY_MAX_GIB", 5, 1, 1000) * GIB
    have = copies(place)
    for name in list(have):
        total = sum((place / n).stat().st_size for n in have) + incoming
        too_old = hours(about(name)) > days * 24
        if name != good and (too_old or len(have) + bool(incoming) > keep or total > limit):
            remove(place, name)
            have.remove(name)
            say(f"removed {name}")
    if sum((place / n).stat().st_size for n in have) + incoming > limit:
        raise Refused("the next copy does not fit in SECOND_COPY_MAX_GIB beside the newest good one")


def remote(*command):
    """SECOND_COPY_FROM is what goes before a command to run it on the server, such as `ssh -o BatchMode=yes backup@host`."""
    return [*shlex.split(os.environ.get("SECOND_COPY_FROM", "")), *command]


def fetch():
    if not os.environ.get("SECOND_COPY_FROM_DIR", "").strip():
        say("OFF: SECOND_COPY_FROM_DIR is not set")
        return
    source, place = folder("SECOND_COPY_FROM_DIR"), private_dir(folder("SECOND_COPY_DIR"))
    for left in place.glob("*.part"):
        left.unlink()
    listing = subprocess.run(remote("ls", "-1", source), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if listing.returncode != 0:
        raise Refused("the server's folder could not be listed")
    offered = sorted(n[:-5] for n in listing.stdout.splitlines() if n.endswith(".json") and NAME_RE.fullmatch(n[:-5]))
    if not offered:
        raise Refused("the server has no copy to fetch")
    name, good = offered[-1], newest_good(place)
    if good is not None and name < good:
        raise Refused(f"the server's newest copy, {name}, is older than ours, {good}")
    if name != good:
        note = subprocess.run(remote("cat", f"{source}/{name}.json"), stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        if note.returncode != 0 or len(note.stdout) > 4096:
            raise Refused(f"the note beside {name} could not be fetched")
        info = beside_of(note.stdout, name)
        if hours(info["backup_unix"]) < -0.1:
            raise Refused(f"{name} is from the future")
        before = (place / good).stat().st_size if good else info["bytes"]
        if not before / 2 <= info["bytes"] <= before * 4 and os.environ.get("SECOND_COPY_ALLOW_SIZE_JUMP") != "1":
            raise Refused(f"{name} has {info['bytes']:,} bytes, the last one had {before:,}. Look at the server first; "
                          "SECOND_COPY_ALLOW_SIZE_JUMP=1 takes it anyway")
        remove(place, name)  # a damaged one of the same name
        prune(place, good, info["bytes"])
        spare = number("SECOND_COPY_MIN_FREE_GIB", 30, 1, 100000) * GIB
        if shutil.disk_usage(place).free - info["bytes"] < spare:
            raise Refused(f"not fetched: this disk would have less than {spare // GIB} GiB free")
        download(remote("cat", f"{source}/{name}"), place, name, info, note.stdout)
        verify(place, name)
        say(f"OK: fetched {name}, {info['bytes']:,} bytes")
        prune(place, name)
    else:
        prune(place, good)
        say(f"OK: {name} is already here")
    second_target(place, name)


def download(command, place, name, info, note):
    part = place / f"{name}.part"
    digest, got = hashlib.sha256(), 0
    source = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    timer = threading.Timer(number("SECOND_COPY_FETCH_TIMEOUT_S", 3600, 10, 86400), source.kill)
    timer.start()
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            while block := source.stdout.read(CHUNK):
                got += len(block)
                if got > info["bytes"]:
                    break
                digest.update(block)
                f.write(block)
            f.flush()
            os.fsync(f.fileno())
        if got > info["bytes"]:
            source.kill()
        if source.wait() != 0 or got != info["bytes"] or digest.hexdigest() != info["sha256"]:
            raise Refused(f"{name} did not arrive whole; nothing was kept")
        os.replace(part, place / name)
        write_whole(place / f"{name}.json", note)
    finally:
        timer.cancel()
        if source.poll() is None:
            source.kill()
            source.wait()
        part.unlink(missing_ok=True)


def second_target(place, name):
    """Optional: the same locked file to a second place through rclone. Off unless SECOND_COPY_RCLONE_TO is set."""
    to = os.environ.get("SECOND_COPY_RCLONE_TO", "").strip()
    if not to:
        return
    if not RCLONE_RE.fullmatch(to) or ".." in to:
        raise Refused("SECOND_COPY_RCLONE_TO must look like remote:folder")
    base = to if to.endswith((":", "/")) else f"{to}/"
    tool = os.environ.get("SECOND_COPY_RCLONE", "rclone")

    def rclone(*args):
        try:
            done = subprocess.run([tool, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=7200)
        except (OSError, subprocess.TimeoutExpired):
            raise Refused("rclone could not run or took too long; the copy on this machine is fine")
        if done.returncode != 0:
            raise Refused(f"rclone {args[0]} failed; the copy on this machine is fine")
        return done.stdout
    for file in (name, f"{name}.json"):  # the note last, as on this machine
        rclone("copyto", "--immutable", str(place / file), base + file)
    there = {f["Path"]: f["Size"] for f in json.loads(rclone("lsjson", "--files-only", base) or "[]")}
    if there.get(name) != (place / name).stat().st_size:
        raise Refused("the second place does not show the whole copy")
    days = number("SECOND_COPY_DAYS", 30, 1, 400)
    for file in sorted(there):
        m = NAME_RE.fullmatch(file.removesuffix(".json"))
        if m and m.group(0) != name and hours(about(m.group(0))) > days * 24:
            rclone("deletefile", base + file)
    say(f"OK: {name} is in the second place too")


def check():
    if not os.environ.get("SECOND_COPY_FROM_DIR", "").strip():
        say("OFF: SECOND_COPY_FROM_DIR is not set")
        return
    place = private_dir(folder("SECOND_COPY_DIR"))
    have = copies(place)
    if not have:
        raise Refused("there is no copy here")
    info = verify(place, have[-1])
    old, most = hours(info["backup_unix"]), number("SECOND_COPY_MAX_AGE_H", 36, 1, 24 * 60)
    if old > most:
        raise Refused(f"the newest copy, {have[-1]}, is {old:.0f} hours old (at most {most})")
    free, spare = shutil.disk_usage(place).free, number("SECOND_COPY_MIN_FREE_GIB", 30, 1, 100000) * GIB
    if free < spare:
        raise Refused(f"this disk has less than {spare // GIB} GiB free, so the next copy will not be fetched")
    say(f"OK: {have[-1]} is whole and {old:.0f} hours old; {len(have)} copies here. This does not prove that it restores")


# ---- at a keyboard ---------------------------------------------------------------------------------------

def at_keyboard():
    try:
        os.close(os.open("/dev/tty", os.O_RDWR))
    except OSError:
        raise Refused("this needs a person at a keyboard")
    if not sys.stdout.isatty():
        raise Refused("this prints to the screen only, not into a file or another program")


def with_pipe(data, run):
    """Hands data to a command as a file it can open, without a file on a disk."""
    r, w = os.pipe()

    def feed():
        with os.fdopen(w, "wb") as f:
            try:
                f.write(data)
            except BrokenPipeError:
                pass
    thread = threading.Thread(target=feed, daemon=True)
    thread.start()
    try:
        return run(f"/dev/fd/{r}", (r,))
    finally:
        os.close(r)
        thread.join(5)


def new_key():
    tool = age()
    at_keyboard()
    say("This makes a new key pair for the encrypted second copy.\n"
        "  - The PUBLIC half goes onto the server. It can only lock.\n"
        "  - The PRIVATE half opens every copy. It is shown here once, locked with a passphrase you choose now.\n"
        "    It is not saved on this computer.\n"
        "Choose a passphrase you can still find in some years.\n")
    made = subprocess.run([tool + "-keygen"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True).stdout
    public = re.search(r"# public key: (age1\S+)", made).group(1)
    locked = subprocess.run([tool, "-p", "-a"], input=made.encode(), stdout=subprocess.PIPE)
    if locked.returncode != 0:
        raise Refused("no key was made: the two passphrases did not match, or it was stopped")
    say("\nNow type the passphrase once more, to be sure it opens:")
    word = secrets.token_hex(16).encode()
    test = subprocess.run([tool, "-r", public], input=word, stdout=subprocess.PIPE, check=True).stdout
    opened = with_pipe(locked.stdout, lambda key, fds: subprocess.run([tool, "-d", "-i", key], input=test, stdout=subprocess.PIPE, pass_fds=fds))
    if opened.returncode != 0 or opened.stdout != word:
        raise Refused("the passphrase did not open the key. Throw this key away and start again")
    say("\nIt opens.\n\n=== PRIVATE half, locked with your passphrase. Copy ALL lines into your password manager, or print them. ===\n")
    say(locked.stdout.decode())
    say("Write the passphrase down as well, in another place than the lines above.\n"
        "IF EITHER OF THEM IS LOST, EVERY COPY IS WORTHLESS. Nobody can help.\n"
        "A spare, on paper in a sealed envelope in another building, is a good idea.\n")
    say(f"=== PUBLIC half. This line goes into the key file on the server: ===\n\n{public}\n")
    say("When both are stored: clear this window (type: clear), and close it.")


def private_half():
    say("Paste the private half: all lines from BEGIN to END, then Enter.")
    lines = []
    with open("/dev/tty", encoding="ascii", errors="replace") as tty:
        for line in tty:
            lines.append(line.strip())
            if "END AGE ENCRYPTED FILE" in line:
                time.sleep(0.3)
                termios.tcflush(tty, termios.TCIFLUSH)  # an extra Enter must not count as the passphrase
                return ("\n".join(lines) + "\n").encode()
            if len(lines) > 100:
                break
    raise Refused("that is not a locked private key")


def key_bytes(args):
    if args.key:
        return Path(args.key).read_bytes()
    at_keyboard()
    return private_half()


class Opened:
    """The parts of a copy, in the order make() packed them. Used once, front to back."""
    def __init__(self, path, key):
        self.path, self.key = path, key

    def read(self, on_dump):
        """on_dump(list, settings, stream) sees the dump as it comes; its answer counts only if everything opened."""
        def run(key_path, fds):
            with open(self.path, "rb") as locked:
                opener = subprocess.Popen([age(), "-d", "-i", key_path], stdin=locked, stdout=subprocess.PIPE, pass_fds=fds)
            try:
                with gzip.GzipFile(fileobj=opener.stdout, mode="rb") as gz, tarfile.open(fileobj=gz, mode="r|") as tar:
                    inside = json.loads(self.part(tar, "list.json").read(CHUNK * 16))
                    settings = self.part(tar, "settings.env").read(CHUNK).decode()
                    stream = Hashing(self.part(tar, "postgres.sql"))
                    answer = on_dump(inside, settings, stream)
                    while stream.read(CHUNK):
                        pass
                    if tar.next() is not None:
                        raise Refused("the copy holds something it should not")
                    while gz.read(CHUNK):
                        pass
                if opener.wait() != 0 or stream.digest.hexdigest() != inside["dump_sha256"]:
                    raise Refused("the copy is damaged")
                return answer
            except (EOFError, OSError, tarfile.TarError, ValueError, KeyError):
                raise Refused("the copy could not be opened: wrong key or passphrase, or a damaged file")
            finally:
                if opener.poll() is None:
                    opener.kill()
                opener.wait()
        return with_pipe(self.key, run)

    @staticmethod
    def part(tar, name):
        member = tar.next()
        if member is None or member.name != name or not member.isfile():
            raise Refused("the copy does not hold what it should")
        return tar.extractfile(member)


def chosen_copy(args):
    if args.copy:
        path = Path(args.copy)
        if not path.is_file():
            raise Refused(f"no such file: {path}")
        return path
    place = Path(folder("SECOND_COPY_DIR"))
    name = newest_good(place)
    if name is None:
        raise Refused("there is no whole copy here")
    return place / name


STATION_KEY_JS = """
const c=require('crypto');let s='';process.stdin.on('data',d=>s+=d).on('end',()=>{const [k,e,i,t]=s.trim().split('\\n');
try{const v=Buffer.from(i,'hex'),d=c.createDecipheriv('aes-256-gcm',Buffer.from(k,'hex'),v);d.setAAD(v);d.setAuthTag(Buffer.from(t,'hex'));
const p=Buffer.concat([d.update(Buffer.from(e,'hex')),d.final()]);process.exit(p.length?0:1)}catch{process.exit(1)}});"""


def restore(args):
    """Into a PostgreSQL without network that exists only for this, then compare every table."""
    path = chosen_copy(args)
    if not shutil.which("docker"):
        raise Refused("this needs docker, for a throwaway database")
    name = f"second-copy-restore-{secrets.token_hex(4)}"

    def psql(*extra, **kw):
        return subprocess.run(["docker", "exec", "-i", name, "psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-U", "wrfcoin", "-d", "wrfcoin", *extra], capture_output=True, text=True, **kw)

    def load(inside, settings, stream):
        image = os.environ.get("SECOND_COPY_PG_IMAGE", f"postgres:{int(inside['postgres_major'])}-alpine")
        start = subprocess.run(["docker", "run", "-d", "--rm", "--pull", "never", "--name", name, "--network", "none", "-e", "POSTGRES_USER=wrfcoin", "-e", "POSTGRES_DB=wrfcoin",
                                "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image], capture_output=True, text=True)
        if start.returncode != 0:
            raise Refused(f"the throwaway database did not start. If the image is missing, get it first: docker pull {image}")
        for _ in range(60):  # the image starts a first server for its setup; only the second one listens on TCP
            if subprocess.run(["docker", "exec", name, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "wrfcoin"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            raise Refused("the throwaway database did not get ready")
        loader = subprocess.Popen(["docker", "exec", "-i", name, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "wrfcoin", "-d", "wrfcoin"],
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            shutil.copyfileobj(stream, loader.stdin, CHUNK)
            loader.stdin.close()
        except BrokenPipeError:
            pass
        if loader.wait() != 0:
            raise Refused("the dump did not load")
        return inside, dict(line.partition("=")[::2] for line in settings.splitlines())

    try:
        inside, settings = Opened(path, key_bytes(args)).read(load)
        wrong = []
        for table, expected in inside["rows"].items():
            if not TABLE_RE.fullmatch(table):
                raise Refused("a table has a name that cannot be checked")
            got = psql("-c", f"SELECT count(*) FROM {table}").stdout.strip()
            if got != str(expected):
                wrong.append(f"{table}: {got or 'missing'} instead of {expected}")
        if wrong:
            raise Refused("rows differ. " + "; ".join(wrong[:5]))
        say(f"OK: {path.name}: {sum(inside['rows'].values()):,} rows in {len(inside['rows'])} tables, as in the backup of {inside['backup']}")
        say(station_key(psql, settings))
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def station_key(psql, settings):
    row = psql("-F", "\n", "-c", "SELECT encrypted_api_key, key_iv, key_tag FROM station_provider_credentials LIMIT 1")
    if row.returncode != 0 or not row.stdout.strip():
        return "NOT CHECKED: the copy holds no station key to try"
    if not shutil.which("node"):
        return "NOT CHECKED: opening a stored station key needs node on this machine"
    done = subprocess.run(["node", "-e", STATION_KEY_JS], input=settings[NEEDED_SECRET] + "\n" + row.stdout, text=True)
    if done.returncode != 0:
        raise Refused("the database is back, but the settings in the copy do not open a stored station key")
    return "OK: the settings in the copy open a stored station key"


def extract(args):
    path, to = chosen_copy(args), Path(args.to)
    to.mkdir(mode=0o700)  # must be new

    def save(inside, settings, stream):
        for name, data in (("list.json", json.dumps(inside, indent=1).encode()), ("settings.env", settings.encode())):
            write_whole(to / name, data)
        fd = os.open(to / "postgres.sql", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            shutil.copyfileobj(stream, f, CHUNK)
    try:
        Opened(path, key_bytes(args)).read(save)
    except BaseException:
        shutil.rmtree(to)
        raise
    say(f"OK: {to} holds postgres.sql, settings.env and list.json, UNLOCKED. Delete the folder when you are done")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="what", required=True)
    for name in ("make", "fetch", "check", "new-key"):
        sub.add_parser(name)
    for name in ("restore", "extract"):
        p = sub.add_parser(name)
        p.add_argument("--copy", help="a locked copy (default: the newest whole one in SECOND_COPY_DIR)")
        p.add_argument("--key", help="a key file; without it you are asked to paste the private half")
        if name == "extract":
            p.add_argument("--to", required=True, help="a folder that does not exist yet")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        {"make": make, "fetch": fetch, "check": check, "new-key": new_key}.get(args.what, lambda: {"restore": restore, "extract": extract}[args.what](args))()
    except Refused as e:
        print(f"PROBLEM: {e}", file=sys.stderr, flush=True)
        return 1
    except (OSError, subprocess.SubprocessError) as e:
        print(f"PROBLEM: {type(e).__name__} during {args.what}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
