"""Validate one supervisor-owned Linux Unix listener before starting the worker."""

import os
from pathlib import Path
import socket
import stat
import sys


def main():
    if len(sys.argv) != 4 or sys.platform != "linux":
        return 1
    node, endpoint, key = sys.argv[1:]
    if not all(os.path.isabs(p) for p in (node, endpoint, key)):
        return 1
    if (os.getenv("LISTEN_PID") != str(os.getpid())
            or os.getenv("LISTEN_FDS") != "1"
            or os.getenv("LISTEN_FDNAMES") != "pressure"):
        return 1

    with socket.socket(fileno=3) as listener:
        if (listener.family != socket.AF_UNIX
                or listener.type != socket.SOCK_STREAM
                or listener.getsockname() != endpoint
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            return 1
        st = os.lstat(endpoint)
        if not stat.S_ISSOCK(st.st_mode) or st.st_mode & 0o007:
            return 1
        # Let the supervisor retain ownership. Never replace, unlink, or change
        # permissions on a path supplied through the runtime environment.
        script = str(Path(__file__).resolve().with_name("worker.cjs"))
        listener.set_inheritable(True)
        os.execve(node, [node, script, "--supervised", key],
                  {"WRF_PRESSURE_FD_PID": str(os.getpid())})


if __name__ == "__main__":
    try:
        code = main()
    except (OSError, ValueError):
        code = 1
    sys.exit(code)
