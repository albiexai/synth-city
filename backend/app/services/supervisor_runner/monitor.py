"""One reconciliation request per systemd-accepted SOCK_SEQPACKET connection.

The privileged side has no database configuration or application imports. The controller
can ask about a named run or acknowledge a witnessed exit, never launch, stop, type or read output.
"""
from dataclasses import asdict
import json
import os
import socket
from uuid import UUID

from . import unit_name
from .units import Identity, OwnershipUnknown, Snapshot, UnitMonitor

SOCKET = '/run/synth-supervisor-monitor.sock'
LIMIT = 1024


def _receive(conn):
    packet = conn.recv(LIMIT + 1)
    if not packet or len(packet) > LIMIT:
        raise ValueError('invalid monitor packet')
    return json.loads(packet)


def _dispatch(monitor, request):
    if not isinstance(request, list) or len(request) != 3:
        raise ValueError('invalid request')
    operation, run_id, fields = request
    if not isinstance(run_id, str) or str(UUID(run_id)) != run_id:
        raise ValueError('expected canonical run UUID')
    expected = None
    if fields is not None:
        expected = Identity(**fields)
        if (expected.unit != unit_name(run_id) or not isinstance(expected.boot_id, str)
                or str(UUID(expected.boot_id)) != expected.boot_id or type(expected.pid) is not int
                or not 1 < expected.pid < 2**31 or type(expected.start_ticks) is not int or expected.start_ticks < 0):
            raise ValueError('invalid recorded identity')
    if operation == 'identity':
        snap = monitor.snapshot(run_id, expected)
        return [asdict(snap.identity), snap.exit_code, snap.offset]
    if operation == 'gone' and expected is None:
        return monitor.gone(run_id)
    if operation == 'retire' and expected is not None:
        # The console refuses retirement while its child is alive.
        monitor.retire(run_id, expected)
        return None
    raise ValueError('operation not permitted')


def serve(conn, monitor):
    conn.settimeout(2)
    try:
        result = {'ok': _dispatch(monitor, _receive(conn))}
    except (ValueError, TypeError, RecursionError, OwnershipUnknown, OSError):
        result = {'error': 'ownership_unknown'}
    conn.sendall(json.dumps(result).encode())


class ReconcileMonitor:
    def _call(self, operation, run_id, expected=None):
        request = [operation, run_id, asdict(expected) if expected is not None else None]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
                conn.settimeout(20)  # includes helper activation and the bounded systemctl call
                conn.connect(SOCKET)
                conn.sendall(json.dumps(request).encode())
                return _receive(conn)['ok']
        except (OSError, ValueError, KeyError, TypeError):
            raise OwnershipUnknown('reconciliation helper unavailable') from None

    def snapshot(self, run_id, expected=None):
        fields, code, offset = self._call('identity', run_id, expected)
        return Snapshot(Identity(**fields), code, offset)

    def gone(self, run_id):
        return self._call('gone', run_id) is True

    def retire(self, run_id, expected):
        self._call('retire', run_id, expected)


if __name__ == '__main__':
    if os.geteuid() != 0:
        raise SystemExit('system monitor account required')
    with socket.socket(fileno=0) as accepted:
        serve(accepted, UnitMonitor())
