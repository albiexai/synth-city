"""Exercise the worker/helper boundary with a real local packet socket; no privileged units."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import subprocess
import sys
from uuid import uuid4

import pytest
from app.services.supervisor_runner import monitor, unit_name
from app.services.supervisor_runner.units import Identity, OwnershipUnknown, Snapshot


def test_root_helper_runs_without_application_or_database_dependencies():
    # No site-packages: an import of the DB bootstrap, models or SQLAlchemy would fail.
    code = 'from app.services.supervisor_runner.monitor import serve; import sys; assert "app.database" not in sys.modules'
    subprocess.run([sys.executable, '-S', '-c', code], cwd=Path(__file__).resolve().parents[2], check=True,
                   env={}, timeout=5)


def test_observe_then_retire_only_the_verified_exit(tmp_path, monkeypatch):
    path = str(tmp_path / 'helper.sock')
    monkeypatch.setattr(monitor, 'SOCKET', path)
    run = str(uuid4())
    original = Identity(str(uuid4()), 123, 12345, unit_name(run))
    class ExitedUnit:
        retired = False
        def snapshot(self, run_id, expected):
            assert run_id == run and expected is None
            return Snapshot(original, 37, 5, b'not forwarded')
        def retire(self, run_id, expected):
            assert run_id == run and expected == original
            self.retired = True
        def gone(self, run_id):
            return run_id == run and self.retired
    unit = ExitedUnit()
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.bind(path)
        listener.listen(1)
        listener.settimeout(4)
        def three_requests():
            for _ in range(3):
                conn, _ = listener.accept()
                with conn:
                    monitor.serve(conn, unit)
        server = pool.submit(three_requests)
        client = monitor.ReconcileMonitor()
        snap = client.snapshot(run)
        assert snap == Snapshot(original, 37, 5) and not snap.tail
        client.retire(run, snap.identity)
        assert client.gone(run)
        server.result(timeout=5)
    with pytest.raises(OwnershipUnknown):
        client.snapshot(run)


@pytest.mark.parametrize('operation,fields', [('launch', None), ('stop', None), ('tail', None), ('size', None),
    ('retire', None), ('identity', {'pid': '../self'}), ('retire', {'unit': 'some-other.service', 'pid': 12,
      'start_ticks': 1, 'boot_id': 'e1f2264e-9ef7-4707-a914-3c014afd60af'})])
def test_unpermitted_request_does_not_touch_the_manager(operation, fields):
    caller, helper = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with caller, helper:
        caller.sendall(json.dumps([operation, str(uuid4()), fields]).encode())
        monitor.serve(helper, object())  # Has no manager operations; an accidental call fails this test.
        assert json.loads(caller.recv(1024)) == {'error': 'ownership_unknown'}
