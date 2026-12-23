# An encrypted second copy of the database

If the server is lost, the database can be brought back from another machine, and nobody who finds a copy can read it.
**Everything here is off until someone sets it up.** One script, `second_copy.py`: Python 3.9 or newer and
[`age`](https://age-encryption.org) (`apt install age`).

| Command | Where | What it does |
|---|---|---|
| `make` | the server | Locks the newest nightly backup to the public keys |
| `fetch` | the other machine | Gets the newest locked copy, checks that it arrived whole, keeps the limits |
| `check` | the other machine | Is the newest copy whole and recent? Needs no key |
| `new-key` | at a keyboard | Makes a key pair. The private half is shown once, locked with a passphrase |
| `restore` | at a keyboard | Opens a copy into a throwaway PostgreSQL and compares every table |
| `extract --to DIR` | at a keyboard | Opens a copy into a new private folder, for a real recovery |

A command prints `OK: ...` and ends with 0, or prints `PROBLEM: ...` and ends with 1. `OFF: ...` means it is not set up.

## What is in a copy

- `postgres.sql` from the newest backup that `testnet/backup.sh` made and checked. `make` reads that file only. It asks the
  database nothing, so it cannot slow it down.
- A list of the tables and how many rows each has.
- Five settings, by name, from the settings file saved with that backup: `API_KEY_ENCRYPTION_KEY`, `ENCRYPTION_KEY`,
  `MFA_ENCRYPTION_KEY` and the two `WEB_PUSH_VAPID_*` keys. Without them, data in the database cannot be opened or used.

Never in a copy: any other password, the chain data, Redis, and producer or signing keys.

The packed data goes straight into `age`, so `make`, `fetch` and `check` never write anything readable to a disk. `restore` and
`extract` do, by their nature. `restore` needs Docker with the image
`postgres:15-alpine` already there (it fetches nothing itself) and deletes its throwaway database afterwards; `extract` leaves its folder to you.

## Keys

The server has only the **public** half. It can lock copies, not open them, and neither can the machine that keeps them.
The key file on the server may hold several public keys, one per line. Each of the private halves then opens every copy made from
that day on. A key added later does not open older copies.

Keep the copies in another building than the server if you can: fire or theft can take both. If the only key is lost, every
copy is worthless, so keep the private half in two places, for example a password manager and paper.

## Settings

| Setting | Default | |
|---|---|---|
| `SECOND_COPY_KEYS` | empty: `make` is off | File with the public keys, one per line |
| `BACKUP_DIR` | `/mnt/tank/backups/testnet` | Where `backup.sh` writes |
| `SECOND_COPY_OUT` | `/var/lib/wrfcoin/second-copy` | Locked copies on the server |
| `SECOND_COPY_SERVER_KEEP` | 3 | How many stay there |
| `SECOND_COPY_MAX_BACKUP_AGE_H` | 26 | `make` refuses an older backup |
| `SECOND_COPY_FROM_DIR` | empty: `fetch` and `check` are off | `SECOND_COPY_OUT` of the server |
| `SECOND_COPY_FROM` | empty: this machine | What goes before a command to run it on the server, such as `ssh -o BatchMode=yes user@server` |
| `SECOND_COPY_DIR` | none | Folder for the copies on this machine, mode 700 |
| `SECOND_COPY_KEEP`, `SECOND_COPY_DAYS`, `SECOND_COPY_MAX_GIB` | 30, 30, 5 | At most this many copies, days and GiB. The oldest go first |
| `SECOND_COPY_MIN_FREE_GIB` | 30 | Nothing is fetched when this disk would have less free |
| `SECOND_COPY_MAX_AGE_H` | 36 | `check` reports an older newest copy |
| `SECOND_COPY_RCLONE_TO` | empty: off | A second place, such as `remote:folder`, sent to by `fetch` through `rclone` |

The newest good copy is never deleted, whatever the limits say. So if new copies stop coming, the last one stays longer than
`SECOND_COPY_DAYS`, and `check` reports it.

## What the checks prove

- `fetch` and `check` prove that a copy is what the server made, and recent. They **do not** prove that it restores, or that
  the server was honest: whoever controls the server can also write the note beside the copy. `fetch` stops when a copy is
  less than half or more than four times the size of the last one, so that a person looks first.
- `restore` proves that a copy opens and loads, that every table has as many rows as in the backup, and that the settings
  open a stored station key. Do it once before relying on the copies, then every three months.
- `.github/workflows/second-copy-restore.yml` does the same every week with a throwaway key and made-up data. It never sees a real copy.

## Deleted data

A record deleted from the database stays in the copies until they are removed: 30 days, or longer if new copies stop coming.
