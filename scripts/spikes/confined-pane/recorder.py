"""Pane program for the S0 spike: puts the tty in raw mode and appends every
input byte to a log file. It writes nothing, so the pane's text never changes."""

import os
import sys
import tty

log = sys.argv[1]
tty.setraw(0)
with open(log, "ab", buffering=0) as f:
    while True:
        data = os.read(0, 65536)
        if not data:
            break
        f.write(data)
