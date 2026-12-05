"""Exercise the Linux per-run console on a disposable PTY, never the system manager."""
import asyncio
import base64
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import pytest

from app.services.supervisor_runner import console


# The harness signals readiness by writing to the PTY and waits for a test-only
# filesystem gate, never for a keystroke. A broken test cannot strand this child.
WAIT_FOR_FILE = """
import time
from pathlib import Path
def wait_for_file(name):
    until = time.monotonic() + 10
    while not Path(name).exists():
        if time.monotonic() >= until:
            raise SystemExit(90)
        time.sleep(0.01)
"""


def _owner(endpoint, run_id, harness, broker_uid):
    os.umask(0o077)
    os.environ['DISPOSABLE_CONTROLLER_KEY'] = 'controller-only'

    async def serve():
        # On assertion failure, close the PTY and reap its child before the
        # fixture returns, including when a deliberately wrong UID can't retire.
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
        try:
            await console.own(
                endpoint, run_id, [sys.executable, '-I', '-c', harness], endpoint.parent,
                {'CREDENTIALS_DIRECTORY': str(endpoint.parent / 'creds')}, broker_uid,
            )
        except asyncio.CancelledError:
            pass
        finally:
            try:
                os.wait()
            except ChildProcessError:
                pass

    asyncio.run(serve())


def _request(endpoint, message):
    # One independent connection per request, including the first after reconnect.
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(2)
        conn.connect(str(endpoint))
        try:
            conn.sendall(message)
            packet = conn.recv(console.PACKET_BYTES)
        except (BrokenPipeError, ConnectionResetError):
            return None
        return json.loads(packet) if packet else None


def _eventually(observe, ready):
    until = time.monotonic() + 5
    while True:
        value = observe()
        if ready(value):
            return value
        if time.monotonic() >= until:
            pytest.fail('disposable console did not reach expected state')
        time.sleep(0.01)


@contextmanager
def _running(harness, *, broker_uid=None):
    run_uuid = uuid4()
    run_id = str(run_uuid)
    # Short enough for sockaddr_un, even with the production-format unit name.
    with tempfile.TemporaryDirectory(prefix='sr-', dir='/tmp') as root:
        endpoint = Path(root) / f'synth-supervisor-{run_uuid.hex}' / 'console'
        endpoint.parent.mkdir(mode=0o700)
        creds = endpoint.parent / 'creds'
        creds.mkdir(mode=0o700)
        (creds / 'report').write_bytes(os.urandom(32).hex().encode('ascii'))
        (creds / 'report').chmod(0o400)
        uid = os.getuid() if broker_uid is None else broker_uid
        process = subprocess.Popen(
            [sys.executable, '-m', 'tests.supervisor_runner.test_console', str(endpoint), run_id, harness, str(uid)],
            cwd=Path(__file__).resolve().parents[2],
        )
        try:
            def listening():
                assert process.poll() is None, 'disposable console failed to start'
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as probe:
                    try:
                        probe.connect(str(endpoint))
                    except (FileNotFoundError, ConnectionRefusedError):
                        return False
                return True

            _eventually(listening, bool)
            yield run_id, endpoint, process
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


def _tail(reply):
    return base64.b64decode(reply['tail'], validate=True)


def test_reconnect_recovers_old_and_fresh_pty_output_without_input():
    harness = WAIT_FOR_FILE + """
from hashlib import sha256
import os, select, sys, tty
assert os.tcgetpgrp(0) == os.getpgrp() and os.getsid(0) == os.getpid()
assert all(os.isatty(fd) for fd in (0, 1, 2))
tty.setcbreak(0)
secret = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'report').read_bytes()
assert 'DISPOSABLE_CONTROLLER_KEY' not in os.environ
assert secret not in Path('/proc/self/environ').read_bytes()
assert secret not in Path('/proc/self/cmdline').read_bytes()
print('before', os.getpid(), sha256(secret).hexdigest(), flush=True)
wait_for_file('emit')
assert not select.select([0], [], [], 0)[0], 'unexpected terminal input'
columns, rows = os.get_terminal_size(0)
print('after', os.getpid(), rows, columns, flush=True)
Path('emitted').touch()
wait_for_file('exit')
sys.exit(37)
"""
    with _running(harness) as (run_id, endpoint, owner):
        secret = (endpoint.parent / 'creds/report').read_bytes()
        first = _eventually(lambda: _request(endpoint, b'tail'), lambda r: b'before ' in _tail(r))
        identity = {key: first[key] for key in ('boot_id', 'start_ticks', 'pid', 'run_id')}
        pid = identity['pid']
        assert identity == dict(run_id=run_id, pid=pid, boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                                start_ticks=console.start_ticks(pid))
        assert f'before {pid} {sha256(secret).hexdigest()}'.encode() in _tail(first)
        assert first['exit_code'] is None
        assert _request(endpoint, b'input yes\n') is None
        assert _request(endpoint, b'credential') is None
        assert _request(endpoint, b'retire') is None  # Cannot release a live run.
        assert _request(endpoint, b'size 51 109')['pid'] == pid
        # All broker connections are closed when the harness writes this update.
        (endpoint.parent / 'emit').touch()
        _eventually((endpoint.parent / 'emitted').exists, bool)
        fresh_marker = f'after {pid} 51 109'.encode()
        second = _eventually(lambda: _request(endpoint, b'tail'), lambda r: fresh_marker in _tail(r))
        assert _tail(second).startswith(_tail(first)) and second['offset'] > first['offset']
        assert secret not in _tail(second)
        assert {k: second[k] for k in identity} == identity
        (endpoint.parent / 'exit').touch()
        exited = _eventually(lambda: _request(endpoint, b'identity'), lambda r: r['exit_code'] is not None)
        assert exited['exit_code'] == 37 and {k: exited[k] for k in identity} == identity
        assert _request(endpoint, b'identity') == exited  # A missed exit report can be retried.
        assert _request(endpoint, b'retire') == {}
        assert owner.wait(timeout=3) == 0 and not endpoint.exists()


def test_bounded_binary_tail_keeps_absolute_offset_across_wrap():
    pattern = b'\xf1\xf2\xf3\xf4'
    payload = pattern * console.TAIL_BYTES + b'END'
    harness = f'import sys; sys.stdout.buffer.write({pattern!r} * {console.TAIL_BYTES} + b"END")'
    with _running(harness) as (_, endpoint, _):
        final = _eventually(lambda: _request(endpoint, b'tail'),
                            lambda r: r['exit_code'] is not None and r['offset'] == len(payload))
        assert final['exit_code'] == 0
        assert _tail(final) == payload[-console.TAIL_BYTES:]
        assert _request(endpoint, b'retire') == {}


def test_untrusted_peer_cannot_observe_or_stop_run():
    harness = WAIT_FOR_FILE + "\nprint('private output', flush=True)\nwait_for_file('exit')\nPath('finished').touch()"
    with _running(harness, broker_uid=os.getuid() + 1) as (_, endpoint, _):
        for command in (b'tail', b'identity', b'stop', b'retire'):
            assert _request(endpoint, command) is None
        (endpoint.parent / 'exit').touch()
        _eventually((endpoint.parent / 'finished').exists, bool)


@pytest.mark.skipif(not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'), reason='Linux pidfd API')
def test_pidfd_stop_refuses_stale_and_unrelated_process_then_reports_signal(monkeypatch):
    from app.services.supervisor_runner import units

    harness = WAIT_FOR_FILE + "\nPath('started').touch()\nwait_for_file('exit')"
    with _running(harness) as (run_id, endpoint, owner):
        _eventually((endpoint.parent / 'started').exists, bool)
        monitor = units.UnitMonitor()
        unit = units.unit_name(run_id)
        cg = '/test.slice/' + unit
        # Substitute only manager-owned metadata and its runtime mount. The
        # peer PID, PPid, start time, boot ID, pidfd and signal are all real.
        monkeypatch.setattr(monitor, '_show', lambda _: {'MainPID': str(owner.pid), 'ControlGroup': cg, 'ActiveState': 'active'})
        monkeypatch.setattr(units, '_cgroup', lambda _: cg)
        monkeypatch.setattr(monitor, 'runtime_root', endpoint.parent.parent)
        identity = monitor.snapshot(run_id).identity
        with subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(10)']) as other:
            try:
                for stale in (replace(identity, start_ticks=identity.start_ticks + 1),
                              replace(identity, pid=other.pid, start_ticks=console.start_ticks(other.pid))):
                    with pytest.raises(units.OwnershipUnknown):
                        monitor.stop(run_id, stale)
                assert other.poll() is None
                assert monitor.snapshot(run_id, identity).exit_code is None
            finally:
                other.terminate()
        monitor.stop(run_id, identity)
        exited = _eventually(lambda: monitor.snapshot(run_id, identity), lambda snap: snap.exit_code is not None)
        assert exited.identity == identity and exited.exit_code == -signal.SIGTERM
        monitor.stop(run_id, identity)  # Retry after positive exit, before retirement.
        monitor.retire(run_id, identity)
        assert owner.wait(timeout=3) == 0


if __name__ == '__main__':
    _owner(Path(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4]))
