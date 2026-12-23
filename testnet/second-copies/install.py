#!/usr/bin/env python3
"""The daily job for our second copies: install, check or remove it. See ../timer_install.py.

  install.py check USER | install SCRIPTS_FOLDER USER | remove USER

USER is the ordinary user whose ssh key reaches the server. With new settings both copies are off and nothing is sent.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import timer_install  # noqa: E402

DATA = "/var/lib/wrfcoin-second-copies"
JOB = timer_install.Job(
    HERE, "wrfcoin-second-copies",
    ("archive_mirror.py", "archive_days.py", "archive_station_day.py", "archive_keeper.py", "archive_chain.py", "archive_verify.py"),
    local={"second_copies.py": "second_copies.py", "second_copy.py": "../second-copy/second_copy.py"},
    folders=((DATA, 0o700),),
    per_user=True,
    stays=f"the copies in {DATA} and the settings")

if __name__ == "__main__":
    sys.exit(timer_install.main(JOB, sys.argv[1:]))
