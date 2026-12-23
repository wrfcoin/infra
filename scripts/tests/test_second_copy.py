"""The encrypted second copy of the database (testnet/second-copy/second_copy.py): throwaway keys, made-up data.

Needs `age`. The Restore class also needs Docker and node, and runs only with SECOND_COPY_DRILL=1
(.github/workflows/second-copy-restore.yml): a made-up server in a container, a real pg_dump, a real restore.
"""
import hashlib
import io
import json
import os
import pty
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "testnet/second-copy/second_copy.py"
AGE = os.environ.get("SECOND_COPY_AGE", "age")
SECRET = "5e" * 32  # made up
DUMP = """--
-- PostgreSQL database dump
--

\\restrict abc

-- Dumped from database version 15.8
-- Dumped by pg_dump version 15.8

COPY public.stations (id, note) FROM stdin;
1\tCOPY public.fake (a) FROM stdin;
2\ta\\nb
\\.

COPY public."Odd ""name""; (x)" (id, "a b") FROM stdin;
\\.

--
-- PostgreSQL database dump complete
--

\\unrestrict abc

"""


class Base(unittest.TestCase):
    def setUp(self):
        if not shutil.which(AGE):
            self.fail("age is not installed; this test must not be skipped")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.private, self.public = self.keypair()
        self.backups, self.out, self.here = self.tmp / "backups", self.tmp / "out", self.tmp / "here"
        self.backups.mkdir()
        (self.tmp / "keys").write_text(f"# first key\n{self.public}\n")
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "SECOND_COPY_AGE": AGE, "SECOND_COPY_KEYS": str(self.tmp / "keys"),
                    "BACKUP_DIR": str(self.backups), "SECOND_COPY_OUT": str(self.out), "SECOND_COPY_DIR": str(self.here),
                    "SECOND_COPY_FROM_DIR": str(self.out), "SECOND_COPY_MIN_FREE_GIB": "1"}

    def keypair(self):
        text = subprocess.run([AGE + "-keygen"], capture_output=True, text=True, check=True).stdout
        return text, re.search(r"public key: (age1\S+)", text).group(1)

    def backup(self, hours_old=1, dump=DUMP, env=f"POSTGRES_PASSWORD=not-this-one\nAPI_KEY_ENCRYPTION_KEY={SECRET}\nWRFCOIN_MINER_KEY=never\n", checked=True):
        d = self.backups / time.strftime("%Y%m%d_%H%M%S", time.localtime(time.time() - hours_old * 3600))
        d.mkdir()
        (d / "postgres.sql").write_text(dump)
        (d / "env.bak").write_text(env)
        if checked:
            (d / "postgres.dump").write_text("PGDMP")
        return d.name

    def run_tool(self, *args, ok=True, **env):
        p = subprocess.run([sys.executable, str(TOOL), *args], env={**self.env, **env}, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        text = p.stdout + p.stderr
        self.assertEqual(p.returncode, 0 if ok else 1, text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn(SECRET, text)
        return text

    def files(self, d):
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    def copy(self, hours_old=1, **kw):
        self.backup(hours_old, **kw)
        self.run_tool("make", SECOND_COPY_MAX_BACKUP_AGE_H="300")
        return max(n for n in self.files(self.out) if n.endswith(".age"))


class Make(Base):
    def test_off_without_a_key_file(self):
        self.backup()
        self.assertIn("OFF", self.run_tool("make", SECOND_COPY_KEYS=""))
        self.assertFalse(self.out.exists())

    def test_only_locked_files_and_a_harmless_note_leave_it(self):
        name = self.copy()
        self.assertEqual(self.files(self.out), [name, name + ".json"])
        for f in self.out.iterdir():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
            for secret in (SECRET, "stations", "Odd", "not-this-one"):
                self.assertNotIn(secret.encode(), f.read_bytes())
        self.assertEqual(set(json.loads((self.out / f"{name}.json").read_text())), {"name", "bytes", "sha256", "backup", "backup_unix", "keys"})

    def test_holds_the_dump_its_list_and_only_the_named_settings(self):
        name = self.copy()
        (self.tmp / "private").write_text(self.private)
        self.run_tool("extract", "--copy", str(self.out / name), "--key", str(self.tmp / "private"), "--to", str(self.tmp / "open"))
        self.assertEqual((self.tmp / "open/postgres.sql").read_text(), DUMP)
        self.assertEqual((self.tmp / "open/settings.env").read_text(), f"API_KEY_ENCRYPTION_KEY={SECRET}\n")
        self.assertEqual(json.loads((self.tmp / "open/list.json").read_text())["rows"], {"public.stations": 2, 'public."Odd ""name""; (x)"': 0})
        self.assertEqual(stat.S_IMODE((self.tmp / "open").stat().st_mode), 0o700)

    def test_every_key_opens_it_and_a_strange_one_does_not(self):
        spare, public = self.keypair()
        strange, _ = self.keypair()
        (self.tmp / "keys").write_text(f"{self.public}\n# spare\n{public}\n")
        name = self.copy()
        for i, (key, ok) in enumerate(((self.private, True), (spare, True), (strange, False))):
            (self.tmp / "k").write_text(key)
            text = self.run_tool("extract", "--copy", str(self.out / name), "--key", str(self.tmp / "k"), "--to", str(self.tmp / f"o{i}"), ok=ok)
            self.assertEqual((self.tmp / f"o{i}").exists(), ok, text)

    def test_a_copy_with_other_contents_than_its_list_says_is_refused(self):
        def packed(*members):
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w:gz") as tar:
                for name, data in members:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            (self.tmp / "made.age").write_bytes(subprocess.run([AGE, "-r", self.public], input=raw.getvalue(), stdout=subprocess.PIPE, check=True).stdout)
        dump, env = ("postgres.sql", DUMP.encode()), ("settings.env", b"")
        right = ("list.json", json.dumps({"dump_sha256": hashlib.sha256(dump[1]).hexdigest(), "rows": {}}).encode())
        wrong = ("list.json", json.dumps({"dump_sha256": "0" * 64, "rows": {}}).encode())
        (self.tmp / "private").write_text(self.private)
        for i, (members, says) in enumerate((((wrong, env, dump), "damaged"), ((right, dump, env), "does not hold"), ((right, env), "does not hold"),
                                             ((right, env, dump, ("more", b"x")), "should not"), ((right, env, dump), None))):
            packed(*members)
            text = self.run_tool("extract", "--copy", str(self.tmp / "made.age"), "--key", str(self.tmp / "private"), "--to", str(self.tmp / f"m{i}"), ok=says is None)
            self.assertIn(says or "UNLOCKED", text)
            self.assertEqual((self.tmp / f"m{i}").exists(), says is None)

    def test_refuses_a_private_key_or_anything_that_is_not_a_public_key(self):
        self.backup()
        for text, says in ((self.private, "PRIVATE"), ("", "public key"), (self.public[:-1], "public key"), (f"{self.public}\n{self.public}\n", "each once"), ("ssh-ed25519 AAAA\n", "public key")):
            (self.tmp / "keys").write_text(text)
            self.assertIn(says, self.run_tool("make", ok=False))
        self.assertEqual([n for n in self.files(self.out)], [])

    def test_refuses_a_backup_that_is_unchecked_old_cut_off_or_without_the_needed_setting(self):
        for kw, says in (({"checked": False}, "no checked backup"), ({"hours_old": 40}, "too old"), ({"hours_old": -3}, "future"),
                         ({"dump": DUMP.replace("dump complete", "dump")}, "complete dump"), ({"dump": DUMP.replace("\\.\n", "")}, "inside a table"), ({"dump": DUMP.replace("COPY public.stations", "COPY odd")}, "cannot be counted"),
                         ({"env": "POSTGRES_PASSWORD=x\n"}, "API_KEY_ENCRYPTION_KEY"), ({"env": "API_KEY_ENCRYPTION_KEY=\n"}, "API_KEY_ENCRYPTION_KEY")):
            self.backup(**kw)
            self.assertIn(says, self.run_tool("make", ok=False))
            self.assertEqual(self.files(self.out), [])
            shutil.rmtree(self.backups)
            self.backups.mkdir()

    def test_nothing_is_left_when_age_fails(self):
        self.backup()
        fake = self.tmp / "bad-age"
        for body in ("exit 1", "head -c 10 >/dev/null; echo half; exit 1"):
            fake.write_text(f"#!/bin/sh\n{body}\n")
            fake.chmod(0o755)
            shutil.copy(fake, str(fake) + "-keygen")
            self.run_tool("make", ok=False, SECOND_COPY_AGE=str(fake))
            self.assertEqual(self.files(self.out), [])

    def test_a_backup_that_changes_while_it_is_packed_is_refused(self):
        noise = "".join(f"{i}\t{os.urandom(60).hex()}\n" for i in range(20000))  # more than the pipe holds, so packing waits for age
        d = self.backups / self.backup(dump=DUMP.replace("1\tCOPY", noise + "1\tCOPY"))
        slow = self.tmp / "slow-age"
        slow.write_text(f"#!/bin/sh\nsed -i 's/COPY public.fake/COPY public.FAKE/' {d}/postgres.sql.new\ncat {d}/postgres.sql.new > {d}/postgres.sql\nexec {shutil.which(AGE)} \"$@\"\n")
        shutil.copy(d / "postgres.sql", d / "postgres.sql.new")
        slow.chmod(0o755)
        shutil.copy(slow, str(slow) + "-keygen")
        self.assertIn("changed while", self.run_tool("make", ok=False, SECOND_COPY_AGE=str(slow)))
        self.assertEqual(self.files(self.out), [])

    def test_keeps_the_newest_few_and_does_the_same_backup_once(self):
        for h in (80, 60, 40, 20):
            self.copy(h)
        self.assertEqual(len(self.files(self.out)), 6)
        self.assertIn("already there", self.run_tool("make"))

    def test_an_open_folder_or_a_link_is_refused(self):
        self.backup()
        self.out.mkdir(mode=0o755)
        self.out.chmod(0o755)
        self.assertIn("chmod 700", self.run_tool("make", ok=False))


class Fetch(Base):
    def test_off_without_a_source(self):
        for what in ("fetch", "check"):
            self.assertIn("OFF", self.run_tool(what, SECOND_COPY_FROM_DIR=""))
        self.assertFalse(self.here.exists())

    def test_fetches_through_a_remote_shell_and_checks(self):
        name = self.copy()
        ssh = self.tmp / "ssh"  # joins its words for a shell on the other side, as ssh does
        ssh.write_text('#!/bin/sh\nshift 2; exec sh -c "$*"\n')
        ssh.chmod(0o755)
        self.assertIn("fetched", self.run_tool("fetch", SECOND_COPY_FROM=f"{ssh} -o backup@example.invalid"))
        self.assertEqual(self.files(self.here), [name, name + ".json"])
        self.assertIn("is whole and 1 hours old", self.run_tool("check"))
        self.assertIn("already here", self.run_tool("fetch"))

    def test_the_servers_time_zone_does_not_matter(self):
        for zone in ("Pacific/Auckland", "America/Los_Angeles"):
            os.environ["TZ"] = zone
            time.tzset()
            self.addCleanup(lambda: (os.environ.pop("TZ", None), time.tzset()))
            self.backup(2)
            self.run_tool("make", TZ=zone)
            self.run_tool("fetch", TZ="UTC")
            self.assertIn("2 hours old", self.run_tool("check", TZ="UTC"))
            for d in (self.backups, self.out, self.here):
                shutil.rmtree(d)
            self.backups.mkdir()

    def test_a_cut_off_or_swapped_copy_is_not_kept(self):
        name = self.copy()
        whole = (self.out / name).read_bytes()
        for bad in (whole[:-1], whole + b"x", bytes([*whole[:-1], whole[-1] ^ 1]), b""):
            (self.out / name).write_bytes(bad)
            self.assertIn("did not arrive whole", self.run_tool("fetch", ok=False))
            self.assertEqual(self.files(self.here), [])
        (self.out / name).unlink()
        self.run_tool("fetch", ok=False)

    def test_check_notices_damage_age_and_absence(self):
        self.here.mkdir(mode=0o700)
        self.assertIn("no copy", self.run_tool("check", ok=False))
        name = self.copy(50)
        self.run_tool("fetch")
        self.assertIn("50 hours old", self.run_tool("check", ok=False))
        self.run_tool("check", SECOND_COPY_MAX_AGE_H="60")
        raw = bytearray((self.here / name).read_bytes())
        raw[-1] ^= 1
        (self.here / name).write_bytes(raw)
        self.assertIn("damaged", self.run_tool("check", ok=False, SECOND_COPY_MAX_AGE_H="60"))
        self.run_tool("fetch")  # gets it again
        self.run_tool("check", SECOND_COPY_MAX_AGE_H="60")

    def test_a_note_that_does_not_fit_is_refused(self):
        name = self.copy()
        note = json.loads((self.out / f"{name}.json").read_text())
        for change in ({"bytes": "9"}, {"sha256": "x"}, {"name": "other"}, {"backup_unix": note["backup_unix"] + 20 * 3600}, {"backup": "20200101_000000"}):
            (self.out / f"{name}.json").write_text(json.dumps({**note, **change}))
            self.assertIn("cannot be read", self.run_tool("fetch", ok=False))
        (self.out / f"{name}.json").write_text("{")
        self.run_tool("fetch", ok=False)
        self.assertEqual(self.files(self.here), [])

    def test_never_back_to_an_older_copy_and_other_names_are_ignored(self):
        self.copy(30)
        new = self.copy(2)
        (self.out / "wrfcoin-db-99999999_000000.tar.gz.age.sh.json").write_text("{}")
        self.run_tool("fetch")
        for n in (new, new + ".json"):
            (self.out / n).unlink()
        self.assertIn("older than ours", self.run_tool("fetch", ok=False))
        self.assertIn(new, self.files(self.here))

    def test_limits_remove_the_oldest_but_never_the_newest_good_one(self):
        names = []
        for h in (200, 150, 100, 50, 2):
            names.append(self.copy(h))
            self.run_tool("fetch", SECOND_COPY_KEEP="3")
        self.assertEqual([n for n in self.files(self.here) if n.endswith(".age")], names[-3:])
        self.run_tool("fetch", SECOND_COPY_DAYS="3")
        self.assertEqual([n for n in self.files(self.here) if n.endswith(".age")], names[-2:])
        self.run_tool("fetch", SECOND_COPY_KEEP="1")
        self.assertEqual([n for n in self.files(self.here) if n.endswith(".age")], names[-1:])

    def test_the_oldest_go_when_all_together_are_too_big(self):
        self.copy(2)
        self.run_tool("fetch")
        big = []
        for h in (90, 60, 30):  # sparse files: 400 MiB each that take no space
            name = f"wrfcoin-db-{time.strftime('%Y%m%d_%H%M%S', time.gmtime(time.time() - h * 3600))}.tar.gz.age"
            with open(self.here / name, "wb") as f:
                f.truncate(400 * 1024 ** 2)
            (self.here / f"{name}.json").write_text("{}")
            big.append(name)
        self.run_tool("fetch", SECOND_COPY_MAX_GIB="1")
        self.assertEqual([n in self.files(self.here) for n in big], [False, True, True])

    def test_the_last_good_one_stays_even_when_it_is_too_old(self):
        name = self.copy(100)
        self.run_tool("fetch", SECOND_COPY_DAYS="1")
        self.assertIn(name, self.files(self.here))
        self.run_tool("check", ok=False)

    def test_too_little_space_or_too_big_changes_nothing(self):
        first = self.copy(30)
        self.run_tool("fetch")
        self.copy(2)
        self.assertIn("GiB free", self.run_tool("fetch", ok=False, SECOND_COPY_MIN_FREE_GIB="100000"))
        self.assertIn("GiB free", self.run_tool("check", ok=False, SECOND_COPY_MIN_FREE_GIB="100000"))
        self.assertEqual(self.files(self.here), [first, first + ".json"])
        name = max(n for n in self.files(self.out) if n.endswith(".age"))
        note = json.loads((self.out / f"{name}.json").read_text())
        (self.out / f"{name}.json").write_text(json.dumps({**note, "bytes": 6 * 1024 ** 3}))
        self.assertIn("MAX_GIB", self.run_tool("fetch", ok=False, SECOND_COPY_ALLOW_SIZE_JUMP="1"))
        self.assertEqual(self.files(self.here), [first, first + ".json"])

    def test_a_sudden_change_of_size_is_not_taken_silently(self):
        noise = "".join(f"{i}\t{os.urandom(40).hex()}\n" for i in range(400))
        self.copy(30, dump=DUMP.replace("1\tCOPY", noise + "1\tCOPY"))
        self.run_tool("fetch")
        small = self.copy(2)
        self.assertIn("Look at the server first", self.run_tool("fetch", ok=False))
        self.assertNotIn(small, self.files(self.here))
        self.run_tool("fetch", SECOND_COPY_ALLOW_SIZE_JUMP="1")
        self.assertIn(small, self.files(self.here))

    def test_an_unsafe_path_is_refused(self):
        for bad in ("/tmp/$(id)", "/tmp/a b", "relative", "/a/../b"):
            self.assertIn("absolute path", self.run_tool("fetch", ok=False, SECOND_COPY_FROM_DIR=bad))


class SecondPlace(Base):
    def rclone(self, body=""):
        fake, there = self.tmp / "rclone", self.tmp / "there"
        there.mkdir(exist_ok=True)
        fake.write_text(f"""#!/bin/sh
echo "$*" >> {self.tmp}/calls
{body}
p() {{ echo {there}/"${{1#place:db/}}"; }}
case "$1" in
  copyto) cp "$3" "$(p "$4")" ;;
  deletefile) rm "$(p "$2")" ;;
  lsjson) cd {there} && python3 -c 'import json,os;print(json.dumps([{{"Path":n,"Size":os.path.getsize(n)}} for n in os.listdir(".")]))' ;;
esac
""")
        fake.chmod(0o755)
        return there, {"SECOND_COPY_RCLONE": str(fake), "SECOND_COPY_RCLONE_TO": "place:db"}

    def test_off_unless_set(self):
        _, env = self.rclone()
        self.copy()
        self.run_tool("fetch", SECOND_COPY_RCLONE=env["SECOND_COPY_RCLONE"])
        self.assertFalse((self.tmp / "calls").exists())

    def test_sends_the_locked_file_and_removes_only_its_own_old_ones(self):
        there, env = self.rclone()
        old = "wrfcoin-db-20200101_000000.tar.gz.age"
        for n in (old, old + ".json", "holiday.jpg"):
            (there / n).write_text("x")
        name = self.copy()
        self.assertIn("second place too", self.run_tool("fetch", **env))
        self.assertEqual(self.files(there), sorted(["holiday.jpg", name, name + ".json"]))
        self.assertEqual((there / name).read_bytes(), (self.out / name).read_bytes())
        self.assertIn("--immutable", (self.tmp / "calls").read_text())

    def test_the_newest_stays_there_even_when_it_is_too_old(self):
        there, env = self.rclone()
        name = self.copy(100)
        self.run_tool("fetch", SECOND_COPY_DAYS="1", **env)
        self.assertEqual(self.files(there), [name, name + ".json"])

    def test_a_failure_there_is_told_and_leaves_the_copy_here(self):
        for body in ("exit 3", '[ "$1" = lsjson ] && { echo "[]"; exit 0; }'):
            _, env = self.rclone(body)
            name = self.copy() if not self.out.exists() else name  # noqa: F821
            self.run_tool("fetch", ok=False, **env)
            self.assertIn(name, self.files(self.here))
        self.assertIn("remote:folder", self.run_tool("fetch", ok=False, SECOND_COPY_RCLONE_TO="-x"))


def at_a_keyboard(command, answers, env, cwd):
    """Runs a command on a made-up terminal: after each expected text, types the answer."""
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        os.execvpe(command[0], command, env)
    seen, done, end = "", 0, time.time() + 30
    while time.time() < end:
        if not select.select([fd], [], [], 0.2)[0]:
            continue
        try:
            seen += os.read(fd, 65536).decode(errors="replace")
        except OSError:
            break
        if answers and answers[0][0] in seen[done:]:
            done = len(seen)
            time.sleep(0.3)
            os.write(fd, answers.pop(0)[1].encode())
    else:
        os.kill(pid, signal.SIGKILL)  # still waiting for an answer it should not ask for
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), seen.replace("\r\n", "\n")


class NewKey(Base):
    WORDS = "made up words for a test"

    def make_key(self, *words):
        prompts = [("Enter passphrase", words[0] + "\n"), ("Confirm passphrase", words[1] + "\n"), ("Enter passphrase", words[2] + "\n")]
        return at_a_keyboard([sys.executable, str(TOOL), "new-key"], prompts, self.env, self.tmp)

    def test_shows_a_locked_key_once_and_writes_nothing(self):
        before = sorted(self.tmp.rglob("*"))
        code, text = self.make_key(self.WORDS, self.WORDS, self.WORDS)
        self.assertEqual(code, 0, text)
        self.assertNotIn("AGE-SECRET-KEY", text)
        self.assertNotIn(self.WORDS, text)
        self.assertIn("EVERY COPY IS WORTHLESS", text)
        self.assertEqual(sorted(self.tmp.rglob("*")), before)
        # What was shown really opens a copy: paste the private half, type the passphrase.
        locked = re.search(r"-----BEGIN AGE.*?-----END AGE ENCRYPTED FILE-----\n", text, re.S).group(0)
        (self.tmp / "keys").write_text(re.search(r"^age1\S+$", text, re.M).group(0) + "\n")
        name = self.copy()
        command = [sys.executable, str(TOOL), "extract", "--copy", str(self.out / name), "--to", str(self.tmp / "open")]
        code, text = at_a_keyboard(command, [("then Enter", locked + "\n"), ("Enter passphrase", self.WORDS + "\n")], self.env, self.tmp)
        self.assertEqual(code, 0, text)
        self.assertEqual((self.tmp / "open/postgres.sql").read_text(), DUMP)

    def test_a_passphrase_typed_wrong_gives_no_key(self):
        for words in ((self.WORDS, "another", ""), (self.WORDS, self.WORDS, "another")):
            code, text = self.make_key(*words)
            self.assertEqual(code, 1, text)
            self.assertNotIn("BEGIN AGE", text)

    def test_needs_a_person_and_a_screen(self):
        p = subprocess.run([sys.executable, str(TOOL), "new-key"], env=self.env, capture_output=True, text=True, start_new_session=True, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 1)
        self.assertIn("keyboard", p.stderr)
        code, _ = at_a_keyboard(["sh", "-c", f"{sys.executable} {TOOL} new-key > {self.tmp}/saved"], [], self.env, self.tmp)
        self.assertEqual((code, (self.tmp / "saved").read_text()), (1, ""))


@unittest.skipUnless(os.environ.get("SECOND_COPY_DRILL") == "1", "needs Docker; run by second-copy-restore.yml")
class Restore(Base):
    """A made-up server in a container: a real database, a real pg_dump, fetched, opened and restored elsewhere."""
    ROWS = """CREATE TABLE stations (id int PRIMARY KEY, note text);
INSERT INTO stations SELECT i, 'made up ' || i FROM generate_series(1, 5000) i;
INSERT INTO stations VALUES (5001, E'tab\\tline\\nback\\\\slash'), (5002, '\\.'), (5003, 'COPY public.fake (a) FROM stdin;'), (5004, NULL);
CREATE TABLE "Odd ""name""; (x)" (a int); CREATE TABLE no_columns (); CREATE TABLE "Quoted" (a int); INSERT INTO "Quoted" VALUES (1);
CREATE TABLE station_provider_credentials (encrypted_api_key text, key_iv text, key_tag text);"""
    LOCK_JS = ("const c=require('crypto'),k=Buffer.from(process.argv[1],'hex'),v=c.randomBytes(16),e=c.createCipheriv('aes-256-gcm',k,v);e.setAAD(v);"
               "const x=e.update('made-up-station-key','utf8','hex')+e.final('hex');console.log([x,v.toString('hex'),e.getAuthTag().toString('hex')].join(\"','\"))")

    def docker(self, *args, **kw):
        return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, **kw).stdout

    def server(self, secret=SECRET):
        name = f"second-copy-made-up-server-{os.getpid()}-{time.time_ns()}"
        self.docker("run", "-d", "--rm", "--name", name, "--network", "none", "-v", f"{self.tmp}:{self.tmp}", "-e", "POSTGRES_USER=wrfcoin", "-e", "POSTGRES_DB=wrfcoin",
                    "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:15-alpine")
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", "-v", name], capture_output=True)
        for _ in range(60):
            if subprocess.run(["docker", "exec", name, "pg_isready", "-q", "-h", "127.0.0.1"]).returncode == 0:
                break
            time.sleep(1)
        row = subprocess.run(["node", "-e", self.LOCK_JS, secret], check=True, capture_output=True, text=True).stdout.strip()
        self.docker("exec", "-i", name, "psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", "wrfcoin", input=f"{self.ROWS}\nINSERT INTO station_provider_credentials VALUES ('{row}');\n")
        return name, self.docker("exec", name, "pg_dump", "-U", "wrfcoin", "wrfcoin")

    def restored(self, dump, name, ok=True):
        copy = self.copy(dump=dump)
        self.run_tool("fetch", SECOND_COPY_FROM=f"docker exec -i {name}")
        self.assertIn(copy, self.files(self.here))
        (self.tmp / "private").write_text(self.private)
        text = self.run_tool("restore", "--key", str(self.tmp / "private"), ok=ok)
        self.assertEqual(self.docker("ps", "-aq", "--filter", "name=second-copy-restore-"), "")
        return text

    def test_every_row_comes_back_and_the_station_key_opens(self):
        name, dump = self.server()
        text = self.restored(dump, name)
        self.assertRegex(text, r"OK: .*: 5,006 rows in 5 tables")
        self.assertIn("open a stored station key", text)

    def test_settings_that_do_not_fit_the_database_are_told(self):
        name, dump = self.server(secret="77" * 32)
        self.assertIn("do not open a stored station key", self.restored(dump, name, ok=False))

    def test_a_dump_that_does_not_load_is_told(self):
        name, dump = self.server()
        self.assertIn("did not load", self.restored(dump.replace("CREATE TABLE public.stations", "CREATE TABLE public.elsewhere"), name, ok=False))


if __name__ == "__main__":
    unittest.main()
