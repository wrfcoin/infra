# Daily station archive run

Every six hours this looks for finished UTC days of the last 7 that are not in the public station archive yet, and
makes them, oldest first. Only stations whose owners said yes are in it. **It is off until it is installed and started,
and even then it only rehearses until the settings say `"publish": true`.**

The script is `archive_daily.py` in storage-providers; its header explains each step. It runs on the backend's host,
because the private list of stations must not leave that host. It is never on a disk.

| Step | Command (as root) |
|---|---|
| See what is there | `python3 install.py check` |
| Write the private word list first | `/etc/wrfcoin-station-archive/private-words.json`, mode 0600 |
| Install, make one test run, switch the timer on | `python3 install.py install <storage-providers>/scripts` |
| One run by hand | `systemctl start wrfcoin-station-archive.service` |
| See what it did | `journalctl -u wrfcoin-station-archive.service` |
| Take it away again; the archive stays | `python3 install.py remove` |

`FILES.json` lists every installed file with its place, owner, mode and SHA-256, and the storage-providers commit. For a
new version, remove the old one first. After a change in storage-providers, `python3 install.py pin <checkout>` writes
the list again.

**Before installing:**
- The backend must be a version whose `export-station-archive-approvals.ts` accepts `--out -`, with migrations 0052 and
  0053 applied and `STATION_ARCHIVE_CONSENT_ENABLED=true`. Otherwise the test run fails and everything is taken back.
- node-exporter must already read `/var/lib/node_exporter/textfile_collector` on that host. The installer checks only
  that the folder is there.

A run while the backend's container is being replaced fails cleanly, and the next one goes on.

**Taking one station off this server:** `archive_remove.py`, installed beside the daily run. Its header has the whole
procedure, and it changes nothing without `--apply`.

**To publish for real**, after a good rehearsal and the project owner's yes, and only once `archive_readme.txt` names the
licence of the data (until then the run refuses): set `"firstDay"` to the first day the
archive should have and `"publish"` to `true` in `/etc/wrfcoin-station-archive/settings.json`. Archived days are
permanent.

## Alerts

| Alert | Meaning |
|---|---|
| `StationArchiveDayMissing` | A finished day is not archived after 36 hours. The run keeps trying. |
| `StationArchiveDayAlmostLost` | The same after 5 days. Two days are left. |
| `StationArchiveDayLost` | A day was not archived within 7 days and never will be. Fires for a week. |
| `StationArchiveRunStale` | No run has ended for 26 hours. |
| `StationArchiveRunMissing` | The timer is switched on here, but there is no result of any run. |
| `StationArchiveRehearsalFailing` | Publishing is off and the rehearsal has not worked for 26 hours. |

If a run says that the published archive has lost a day or has no `current` link, do not delete anything: restore
`/var/lib/wrfcoin-archive` from a copy (`archive_keeper.py mirror` makes one) or put the link back.
