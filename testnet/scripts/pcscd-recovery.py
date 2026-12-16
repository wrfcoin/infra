#!/usr/bin/env python3
"""Reopen both signing sessions after a broker restart. Run once per project on the host."""

import argparse
import json
import re
import subprocess
import sys
import time
from typing import NamedTuple


class Snapshot(NamedTuple):
    broker: str
    started: str
    healthy: bool
    attester: str
    node: str
    stale: bool
    attester_healthy: bool = False
    attester_stale: bool = True


def recover(snapshot, restart, previous, guard=lambda: True):
    """Recheck generation, client identity and the host window before each restart."""
    current = snapshot()
    generation = current[:2]
    if not current.healthy:
        print(
            "Broker unhealthy. Check USB mappings and reader availability.",
            file=sys.stderr,
            flush=True,
        )
        return previous
    if generation == previous or (previous is None and not current.stale):
        return generation

    def checked():
        fresh = snapshot()
        if not fresh.healthy or fresh[:2] != generation or fresh[3:5] != current[3:5]:
            raise RuntimeError("broker or client changed during recovery")
        return fresh

    # If recovery was interrupted after the first restart, leave the newer
    # attester running while waiting for its health and the next safe window.
    if current.attester_stale or previous == ():
        if not guard():
            raise RuntimeError("restart window closed")
        restart(checked().attester)
    for _ in range(31):
        if checked().attester_healthy:
            if not guard() or not checked().attester_healthy:
                raise RuntimeError("attester or restart window no longer ready")
            restart(current.node)
            return generation
        time.sleep(2)
    raise RuntimeError("attester health timeout")


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.PIPE, timeout=90
    ).strip()


def started_at(value):
    # Engine timestamps are UTC RFC3339Nano with trailing zeroes removed.
    date, _, frac = value.removesuffix("Z").partition(".")
    return date + "." + frac.ljust(9, "0")


def inspect(project, service, readonly):
    prefix = "label=com.docker.compose."
    ids = docker(
        "ps",
        "-aq",
        "--no-trunc",
        "--filter",
        prefix + "project=" + project,
        "--filter",
        prefix + "service=" + service,
    ).splitlines()
    if len(ids) != 1:
        raise RuntimeError("expected exactly one container for " + service)
    state, mounts = json.loads(
        docker(
            "inspect",
            "--format",
            '[{"running":{{json .State.Running}},"started":{{json .State.StartedAt}},'
            '"ready":{{if .State.Health}}{{json .State.Health.Status}}{{else}}"none"{{end}}},'
            "{{json .Mounts}}]",
            ids[0],
        )
    )
    names = [
        m["Name"]
        for m in mounts
        if m["Destination"] == "/run/pcscd"
        and m["Type"] == "volume"
        and m["RW"] != readonly
    ]
    if not state["running"] or len(names) != 1:
        raise RuntimeError("service stopped or wrong socket mount: " + service)
    return ids[0], started_at(state["started"]), state["ready"], names[0]


def snapshot(project, node):
    broker = inspect(project, "pcscd-broker", False)
    oracle = inspect(project, "oracle-attester", True)
    producer = inspect(project, node, True)
    if not broker[3] or not broker[3] == oracle[3] == producer[3]:
        raise RuntimeError("socket volumes differ")
    return Snapshot(
        broker[0],
        broker[1],
        broker[2] == "healthy",
        oracle[0],
        producer[0],
        min(oracle[1], producer[1]) < broker[1],
        oracle[2] == "healthy",
        oracle[1] < broker[1],
    )


def restart(cid):
    docker("restart", "--time", "30", cid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument(
        "--node", choices=["wrfcoin-node", "node"], default="wrfcoin-node"
    )
    parser.add_argument(
        "--guard", help="Host executable that exits zero only in a safe restart window"
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--watch", action="store_true")
    action.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("invalid project")
    previous = () if args.recover else None

    def read():
        return snapshot(args.project, args.node)

    def restart_client(cid):
        restart(cid)
        print("Restarted signing client", cid[:12], flush=True)

    def guard():
        if not args.guard:
            return True
        return (
            subprocess.run(
                [args.guard],
                timeout=60,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )

    while True:
        try:
            previous = recover(read, restart_client, previous, guard)
            if args.recover:
                if not previous:
                    raise RuntimeError("broker is not healthy")
                print("Both clients restarted in order. Check signing and peer health.")
                return 0
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as exc:
            # Never start an intentionally stopped container. Re-check on the next poll.
            print("Recovery held:", type(exc).__name__, file=sys.stderr, flush=True)
            if args.recover:
                return 1
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
