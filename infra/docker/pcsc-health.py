#!/usr/bin/python3 -I
"""Exercise the local daemon without opening a card or logging reader names."""

import ctypes as c
import sys


def healthy(lib, expected):
    context = c.c_long()
    if lib.SCardEstablishContext(2, None, None, c.byref(context)):
        return False
    try:
        # PC/SC returns a double-NUL terminated multi-string. Insufficient
        # buffer, no readers and daemon errors must all fail closed.
        names = c.create_string_buffer(4096)
        size = c.c_ulong(len(names))
        if lib.SCardListReaders(context, None, names, c.byref(size)):
            return False
        data = names.raw[: size.value]
        readers = data[:-2].split(b"\0")
        return data.endswith(b"\0\0") and all(readers) and len(readers) == expected
    finally:
        lib.SCardReleaseContext(context)


if __name__ == "__main__":
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    sys.exit(0 if healthy(c.CDLL("libpcsclite.so.1"), count) else 1)
