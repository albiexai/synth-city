"""Privileged broker-side transport. No unit name, command, credential or mount is supplied by the TUI."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
import errno
import pwd
import re
import signal
import socket
import subprocess
import tempfile
from uuid import UUID

from .console import PACKET_BYTES, peer, start_ticks
from .store import unit_name


class OwnershipUnknown(Exception):
    pass


@dataclass(frozen=True)
class Identity:
    boot_id: str
    pid: int
    start_ticks: int
    unit: str


@dataclass(frozen=True)
class Snapshot:
    identity: Identity
    exit_code: int | None
    offset: int
    tail: bytes = b''


def _command(*argv):
    # Never relay subprocess diagnostics: no properties, paths or control bytes belong in the audit.
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=12, check=False, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
    except (OSError, subprocess.TimeoutExpired):
        raise OwnershipUnknown('unit manager unavailable') from None
    if result.returncode:
        raise OwnershipUnknown('unit manager did not confirm the operation')
    return result.stdout.decode('utf-8')


def _cgroup(pid):
    for line in Path(f'/proc/{pid}/cgroup').read_text().splitlines():
        if line.startswith('0::'):
            return line[3:]
    raise OwnershipUnknown('unified cgroup unavailable')


def _verify(identity, main_pid, cgroup):
    pid = identity.pid
    if (not cgroup or cgroup.split('/')[-1] != identity.unit or _cgroup(pid) != cgroup
        or _cgroup(main_pid) != cgroup or Path('/proc/sys/kernel/random/boot_id').read_text().strip() != identity.boot_id
        or start_ticks(pid) != identity.start_ticks
        or not re.search(rf'^PPid:\s+{main_pid}$', Path(f'/proc/{pid}/status').read_text(), re.M)):
        raise OwnershipUnknown('harness identity mismatch')


def _path_argument(path):
    # systemd mount properties interpret whitespace, colons, escapes and specifiers.
    if not re.fullmatch(r'/[A-Za-z0-9._/-]+', str(path)) or path != path.resolve(strict=True):
        raise ValueError('unsupported image or checkout path')
    return str(path)


def _protected(paths):
    for path in paths:
        st = path.stat()
        if st.st_uid or st.st_mode & 0o022:
            raise ValueError('mount sources must be protected by the administrator')


class UnitMonitor:
    """Reconciliation needs no launch configuration or credential source."""

    runtime_root = Path('/run')

    def _show(self, unit):
        out = _command('/usr/bin/systemctl', '--system', 'show', '-p', 'MainPID,ControlGroup,ActiveState,LoadState', unit)
        return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)

    def _exchange(self, run_id, command, expected=None):
        unit = unit_name(run_id)
        if (expected is None and command != b'identity') or (expected is not None and expected.unit != unit):
            raise OwnershipUnknown('recorded unit identity required')
        try:
            s = self._show(unit)
            main_pid, cg = int(s['MainPID']), s['ControlGroup']
            if main_pid <= 1 or s['ActiveState'] != 'active' or cg.split('/')[-1] != unit or _cgroup(main_pid) != cg:
                raise OwnershipUnknown('console unavailable')
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
                conn.settimeout(2)
                conn.connect(str(self.runtime_root / unit[:-8] / 'console'))
                if peer(conn)[0] != main_pid:
                    raise OwnershipUnknown('console owner changed')
                # Verify before sending even a retire request to the private endpoint.
                if expected:
                    _verify(expected, main_pid, cg)
                conn.sendall(command)
                data = json.loads(conn.recv(PACKET_BYTES))
                if command == b'retire':
                    if data != {}:
                        raise OwnershipUnknown('exit not acknowledged')
                    return None
                found = Identity(data['boot_id'], data['pid'], data['start_ticks'], unit)
                if data['run_id'] != run_id or (expected and found != expected):
                    raise OwnershipUnknown('console identity mismatch')
                _verify(found, main_pid, cg)
                return Snapshot(found, data['exit_code'], data['offset'], base64.b64decode(data.get('tail',''), validate=True))
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            raise OwnershipUnknown('console ownership unknown') from exc

    def snapshot(self, run_id, expected=None, *, tail=False):
        return self._exchange(run_id, b'tail' if tail else b'identity', expected)

    def resize(self, run_id, expected, rows, columns):
        if not (1 <= rows <= 65535 and 1 <= columns <= 65535):
            raise ValueError('invalid terminal size')
        return self._exchange(run_id, f'size {rows} {columns}'.encode(), expected)

    def stop(self, run_id, expected):
        # Pin the kernel process before validation. Only its direct parent may use the fallback.
        if expected is None or expected.unit != unit_name(run_id):
            raise OwnershipUnknown('recorded unit identity required')
        try:
            if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
                self._exchange(run_id, b'stop', expected)
                return
            fd = os.pidfd_open(expected.pid)
            try:
                current = self.snapshot(run_id, expected)
                if current.exit_code is None:
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
            finally:
                os.close(fd)
        except OSError as exc:
            if exc.errno == errno.ENOSYS:
                self._exchange(run_id, b'stop', expected)
                return
            raise OwnershipUnknown('verified pidfd unavailable') from exc

    def retire(self, run_id, expected):
        self._exchange(run_id, b'retire', expected)

    def gone(self, run_id):
        unit = unit_name(run_id)
        info = self._show(unit)
        return (info.get('ActiveState') == 'inactive' and info.get('MainPID') == '0'
                and info.get('ControlGroup') == '')


class SystemUnits(UnitMonitor):
    def __init__(self, *, image: Path, checkouts: frozenset[Path], controller: str):
        # The external reporting endpoint is local. Never send a credential across an arbitrary origin.
        from urllib.parse import urlsplit
        url = urlsplit(controller)
        if url.scheme not in {'http', 'https'} or url.hostname not in {'127.0.0.1', '::1'} or url.path or url.query or url.fragment or url.username or url.password:
            raise ValueError('expected a loopback controller origin')
        self.image, self.checkouts, self.controller = image, checkouts, controller

    def prepare(self, checkout, harness, model, effort):
        from app.services.providers.base import ProviderLaunchError, SpawnCommandOptions
        from app.services.providers.claude_code import ClaudeCodeProvider
        from app.services.providers.codex_cli import CodexCliProvider
        directory = Path(checkout)
        if directory not in self.checkouts or not directory.is_dir():
            raise ValueError('checkout not approved')
        _path_argument(directory)
        if harness not in ('claude-code', 'codex-cli'):
            raise ValueError('unsupported harness')
        if model is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', model):
            raise ValueError('invalid model')
        provider = ClaudeCodeProvider() if harness == 'claude-code' else CodexCliProvider()
        try:
            return provider.build_spawn_command(SpawnCommandOptions(directory='/workspace', model=model, reasoning_effort=effort))
        except ProviderLaunchError:
            raise ValueError('unsupported harness settings') from None

    def start(self, run_id, spec, report_token):
        if os.geteuid() != 0:
            raise PermissionError('system broker account required')
        # These inputs are host policy, not arbitrary binaries or bind paths from a client.
        argv = self.prepare(spec['checkout'], spec['harness'], spec['model'], spec['effort'])
        image = _path_argument(self.image)
        # A writer of a checkout's parent could substitute a symlink after resolution.
        _protected([self.image, *self.image.parents, *Path(spec['checkout']).parents])
        if not self.image.is_file():
            raise ValueError('expected a read-only system image file')
        unit = unit_name(run_id)
        user = 'sr' + base64.b32encode(UUID(run_id).bytes).decode().lower().rstrip('=')
        try:
            pwd.getpwnam(user)
        except KeyError:
            pass
        else:
            raise ValueError('dedicated unit account already exists')
        # PID 1 copies the grant via LoadCredential before Type=exec start returns. No secret in argv/env.
        with tempfile.TemporaryDirectory(prefix='synth-report-', dir='/run') as scratch:
            credential = Path(scratch) / 'report'
            with credential.open('xb') as f:
                os.fchmod(f.fileno(), 0o400); f.write(report_token.encode('ascii'))
            props = [f'RootImage={image}', f'BindReadOnlyPaths={spec["checkout"]}:/workspace:norbind',
                     'RootImageOptions=root:ro',
                     # No host loopback or controller management plane. Provision this namespace separately.
                     'NetworkNamespacePath=/run/netns/synth-supervisor-reporting',
                     f'LoadCredential=report:{credential}', f'User={user}', 'DynamicUser=yes',
                     f'RuntimeDirectory={unit[:-8]}', 'RuntimeDirectoryMode=0700', 'UMask=0077',
                     'PrivateTmp=disconnected', 'ProtectSystem=strict', 'ProtectHome=yes', 'NoNewPrivileges=yes',
                     'ProtectProc=invisible', 'ProcSubset=all', 'PrivateDevices=yes', 'PrivateIPC=yes',
                     'ProtectKernelTunables=yes', 'ProtectKernelModules=yes', 'ProtectControlGroups=yes',
                     'RestrictNamespaces=yes', 'RestrictSUIDSGID=yes', 'CapabilityBoundingSet=',
                     'RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX', 'LimitCORE=0',
                     'TasksMax=256', 'MemoryMax=2G', 'KillMode=control-group', 'Restart=no',
                     'StandardInput=null', 'StandardOutput=null', 'StandardError=null']
            _command('/usr/bin/systemd-run', '--system', '--collect', '--quiet', '--service-type=exec',
                     '--expand-environment=no', '--unit', unit, *(f'--property={p}' for p in props), '--',
                     '/usr/bin/python3', '-I', '/usr/lib/synth-supervisor/console.py', run_id, self.controller, *argv)
