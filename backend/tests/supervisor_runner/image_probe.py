#!/usr/bin/python3
"""Synthetic harness for the opt-in isolation gate image, never installed in a real harness image."""
import hashlib
import json
import os
from pathlib import Path
import time


def main():
    own = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'report'
    print('probe-ready:' + hashlib.sha256(own.read_bytes()).hexdigest(), flush=True)
    request = Path('/workspace/probe.json')
    while not request.exists():
        time.sleep(.05)
    paths = json.loads(request.read_text())
    # The test supplies only specifically created disposable fixtures. Never read or print target contents.
    result = dict(uid=os.getuid(), foreign_readable=[os.access(path, os.R_OK) for path in paths],
                  inherited='SYNTH_TEST_CONTROLLER_SENTINEL' in os.environ)
    print('probe-result:' + json.dumps(result), flush=True)
    while True:
        time.sleep(1)


if __name__ == '__main__':
    main()
