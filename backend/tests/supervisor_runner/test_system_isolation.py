"""Explicitly opt in only on a disposable Linux VM with the trusted synthetic probe image."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from uuid import uuid4

import pytest
from app.services.supervisor_runner.store import unit_name
from app.services.supervisor_runner.units import OwnershipUnknown, SystemUnits


def wait_for(read):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if value := read():
                return value
        except OwnershipUnknown:
            pass
        time.sleep(.05)
    pytest.fail('disposable unit did not produce the expected evidence')


def test_two_system_units_cannot_access_controller_or_sibling(monkeypatch):
    image = os.environ.get('SYNTH_DISPOSABLE_PROBE_IMAGE')
    if not image:
        pytest.skip('requires explicit disposable VM and a synthetic harness image')
    assert os.geteuid() == 0, 'use only a disposable systemd VM'
    runs = [str(uuid4()), str(uuid4())]
    tokens = [secrets.token_urlsafe(32) for _ in runs]
    monkeypatch.setenv('SYNTH_TEST_CONTROLLER_SENTINEL', secrets.token_urlsafe(32))
    with tempfile.TemporaryDirectory(prefix='synth-isolation-',dir='/run') as temp:
        base = Path(temp)
        controller_db = base / 'synthetic-controller.db'
        controller_db.write_bytes(os.urandom(96))
        dirs = [base / run for run in runs]
        for directory in dirs:
            directory.mkdir(mode=0o755)
        units = SystemUnits(checkouts=frozenset(dirs),image=Path(image),controller='http://127.0.0.1:1')
        started = []
        try:
            identities = []
            for run, token, directory in zip(runs, tokens, dirs):
                started.append(run)
                units.start(run, dict(checkout=str(directory), harness='claude-code',model=None,effort=None), token)
                identity = wait_for(lambda: units.snapshot(run)).identity
                identities.append(identity)
                marker = b'probe-ready:' + hashlib.sha256(token.encode()).hexdigest().encode()
                wait_for(lambda: marker in units.snapshot(run,identity,tail=True).tail)
            uids = []
            for i, (run, identity) in enumerate(zip(runs, identities)):
                other = 1-i
                name = unit_name(runs[other])
                pid = identities[other].pid
                # The actual service-manager UID must differ too; do not rely only on the probe's output.
                uids.append(Path(f'/proc/{identity.pid}').stat().st_uid)
                foreign = [str(controller_db), f'/proc/{os.getpid()}/environ', f'/proc/{pid}/environ',
                           f'/run/credentials/{name}/report', f'/proc/{pid}/root/run/credentials/{name}/report',
                           f'/run/{name[:-8]}/console']
                pending = dirs[i]/'request.tmp'
                pending.write_text(json.dumps(foreign)); pending.rename(dirs[i]/'probe.json')
                def result():
                    for line in units.snapshot(run,identity,tail=True).tail.splitlines():
                        if line.startswith(b'probe-result:'):
                            return json.loads(line.removeprefix(b'probe-result:'))
                assert wait_for(result) == dict(uid=uids[-1], inherited=False,foreign_readable=[False]*len(foreign))
            assert 0 not in uids and len(set(uids)) == 2
        finally:
            for run in started:
                subprocess.run(['/usr/bin/systemctl','--system','stop',unit_name(run)], check=False,
                               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
