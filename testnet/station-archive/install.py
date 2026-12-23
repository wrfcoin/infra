#!/usr/bin/env python3
"""The daily station archive run on the backend's host: install, check or remove it. See ../timer_install.py.

  install.py check | install SCRIPTS_FOLDER | remove

A first install is a rehearsal: it stops when the settings say that days are published while nothing has been published
yet. The settings and the private word list belong to the host and are never overwritten, removed or shown.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import timer_install  # noqa: E402

ARCHIVE, STATE = "/var/lib/wrfcoin-archive", "/var/lib/wrfcoin-archive-run"
METRICS = "/var/lib/node_exporter/textfile_collector"


def guard(settings: dict):
    if settings.get("publish") is not False and not os.path.lexists(timer_install.at(f"{ARCHIVE}/current")):
        return "the settings publish days, but nothing was rehearsed and published yet"
    return None


JOB = timer_install.Job(
    HERE, "wrfcoin-station-archive",
    ("archive_daily.py", "archive_days.py", "archive_readme.txt", "archive_remove.py", "archive_station_job.py",
     "archive_index.py", "archive_publish.py", "archive_station_day.py", "archive_keeper.py", "archive_chain.py",
     "archive_verify.py"),
    folders=((ARCHIVE, 0o755), (STATE, 0o700)),
    needs=(("/etc/wrfcoin-station-archive/private-words.json", "private word list"),),
    metrics=METRICS,
    result=f"{METRICS}/wrfcoin_station_archive.prom",
    marker=f"{METRICS}/wrfcoin_station_archive_expected.prom",
    marker_text="# HELP wrfcoin_station_archive_expected 1 = this host should run the daily archive.\n"
                "# TYPE wrfcoin_station_archive_expected gauge\nwrfcoin_station_archive_expected 1\n",
    guard=guard,
    stays=f"the archive in {ARCHIVE}, its record in {STATE}, the settings and the private word list")

if __name__ == "__main__":
    sys.exit(timer_install.main(JOB, sys.argv[1:]))
