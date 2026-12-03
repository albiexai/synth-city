"""Exercise the worker and controller as separate SQLite clients, without a system unit."""
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time

import pytest

from app.services.supervisor_runner import __main__ as worker


BACKEND = Path(__file__).resolve().parents[2]


@pytest.fixture
def controller():
    uid = os.geteuid()
    credentials = {}
    if uid == 0:
        account = pwd.getpwnam('nobody')
        uid = account.pw_uid
        credentials = dict(user=uid, group=account.pw_gid, extra_groups=[])
    # pytest's base temp directory may be private to root. Never elevate a child.
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        home = Path(tmp)
        if credentials:
            os.chown(home, uid, account.pw_gid)
        db = home / 'controller.db'
        kwargs = dict(cwd=home, env={**os.environ, 'PYTHONPATH': str(BACKEND),
                                     'HOME': tmp, 'DATABASE_URL': f'sqlite+aiosqlite:///{db}',
                                     'BRIDGE_ATTACHMENT_DIR': str(home / 'attachments'),
                                     'PYTHONDONTWRITEBYTECODE': '1'}, **credentials)
        yield uid, db, kwargs


def test_worker_recreates_controller_writable_sidecars(controller):
    uid, db, kwargs = controller
    subprocess.run([sys.executable, '-c', '''
import sqlite3, sys
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.schema import CreateTable
from app.models.database import ManagedSupervisorRun
conn = sqlite3.connect(sys.argv[1])
assert conn.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
conn.execute(str(CreateTable(ManagedSupervisorRun.__table__).compile(dialect=dialect())))
conn.execute('CREATE TABLE probe(value TEXT)')
conn.commit()
conn.close()
''', str(db)], check=True, timeout=30, **kwargs)
    sidecars = [Path(f'{db}-{suffix}') for suffix in ('wal', 'shm')]
    assert db.stat().st_uid == uid
    assert not any(path.exists() for path in sidecars)

    proc = subprocess.Popen([sys.executable, '-m', 'app.services.supervisor_runner'], **kwargs)
    try:
        deadline = time.monotonic() + 30
        while not all(path.exists() for path in sidecars):
            assert proc.poll() is None, f'worker exited with {proc.returncode}'
            assert time.monotonic() < deadline, 'worker did not open controller WAL'
            time.sleep(.05)
        assert all(path.stat().st_uid == uid for path in sidecars)
        subprocess.run([sys.executable, '-c', '''
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=2)
conn.execute("INSERT INTO probe VALUES ('reopened')")
conn.commit()
conn.close()
with sqlite3.connect(sys.argv[1]) as reopened:
    assert reopened.execute('SELECT value FROM probe').fetchone() == ('reopened',)
''', str(db)], check=True, timeout=10, **kwargs)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
    assert proc.returncode == 0


def test_root_refused_even_for_root_owned_database(tmp_path, monkeypatch):
    db = tmp_path / 'controller.db'
    db.touch()
    monkeypatch.setenv('DATABASE_URL', f'sqlite+aiosqlite:///{db}')
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    with pytest.raises(SystemExit):
        worker.checked_database_url()


_VALIDATE = '''
from app.services.supervisor_runner.__main__ import checked_database_url
try:
    checked_database_url()
except SystemExit:
    pass
else:
    raise AssertionError('worker accepted an unsafe database configuration')
'''


@pytest.mark.parametrize('bad_url', ['unset', 'relative', 'nonexistent'])
def test_requires_existing_absolute_database(controller, bad_url):
    _, db, kwargs = controller
    env = kwargs['env']
    if bad_url == 'unset':
        del env['DATABASE_URL']
    elif bad_url == 'relative':
        subprocess.run([sys.executable, '-c', "open('controller.db', 'xb').close()"],
                       check=True, timeout=10, **kwargs)
        env['DATABASE_URL'] = 'sqlite+aiosqlite:///controller.db'
    subprocess.run([sys.executable, '-c', _VALIDATE], check=True, timeout=15, **kwargs)
    if bad_url == 'nonexistent':
        assert not db.exists()


def test_refuses_foreign_owned_database_directory(controller):
    uid, _, kwargs = controller
    with tempfile.NamedTemporaryFile(dir='/tmp') as db:
        assert Path(db.name).parent.stat().st_uid != uid
        if os.geteuid() == 0:
            os.fchown(db.fileno(), uid, -1)
        kwargs['env']['DATABASE_URL'] = f'sqlite+aiosqlite:///{db.name}'
        subprocess.run([sys.executable, '-c', _VALIDATE], check=True, timeout=15, **kwargs)


@pytest.mark.skipif(os.geteuid() != 0, reason='needs a file owned by a different account')
def test_refuses_foreign_owned_database_file(controller):
    _, db, kwargs = controller
    db.touch(mode=0o644)
    subprocess.run([sys.executable, '-c', _VALIDATE], check=True, timeout=15, **kwargs)
