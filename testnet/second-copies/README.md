# Second copies: one daily job, one alert for each

On the machine that keeps our second copies, this brings both up to date once a day, checks them and tells the monitoring on
the server. **Everything is off until it is installed and set up**, and installing it is a step for the project owner.

| Copy | Tool | Good means |
|---|---|---|
| Public station archive | `archive_mirror.py` in storage-providers | It holds everything the site's newest index names, and every file matches its address |
| Database, locked | [`../second-copy`](../second-copy/README.md) | The newest copy is whole and at most 36 hours old |

The alert is on the server and fires when a copy has had no good check for two days. So it also notices when this machine is
off. Both tools stop before the disk has less than 30 GiB free.

## Setting it up

1. `sudo python3 install.py install <storage-providers>/scripts USER`. USER is the ordinary user whose ssh key reaches the
   server. New settings leave both copies off; the test run then says `OFF` twice.
2. Archive: write `/etc/wrfcoin-second-copies/archive.json` (see the header of `archive_mirror.py`; folder
   `/var/lib/wrfcoin-second-copies/archive`) and put its path into `"archive"` in `settings.json`.
3. Database: set up `../second-copy` on the server first. Then put this machine's `SECOND_COPY_...` settings into
   `"database"`, with `SECOND_COPY_DIR` set to `/var/lib/wrfcoin-second-copies/database`.
4. The sign: `"sign"` is a command that takes a text on its standard input and puts it into the folder that node-exporter
   reads on the server, first beside the file and then in its place:

   ```json
   ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "USER@SERVER",
    "cd /var/lib/node_exporter/textfile_collector && cat > second_copies.tmp && chmod 644 second_copies.tmp && mv second_copies.tmp wrfcoin_second_copies.prom"]
   ```

   A copy cannot be on without it: nobody would notice when it stops.
5. `sudo systemctl start wrfcoin-second-copies@USER.service`, then read `journalctl -u wrfcoin-second-copies@USER.service`.
   The settings belong to USER with mode 0600, because they hold an address. No message ever shows them.

## Alerts

| Alert | Meaning |
|---|---|
| `SecondCopyArchiveStale` | The copy of the station archive has had no good check for two days |
| `SecondCopyDatabaseStale` | The same for the database copy |
| `SecondCopySignMissing` | The report file on the server is gone, so the two others are blind |

**The archive copy stopped because a day changed.** An archived day never changes by itself, so look at the server first.
Only if somebody took a station off on purpose (`archive_remove.py`), allow exactly the days it names, as USER:

`python3 -I /opt/wrfcoin-second-copies/*/archive_mirror.py /etc/wrfcoin-second-copies/archive.json --allow-changed-day YYYY-MM-DD`

**Switching a copy off** for good: set it to `null` and let the job run once, so that its time disappears from the report.
Before `install.py remove USER`, do that for both, then delete `wrfcoin_second_copies.prom` on the server.
