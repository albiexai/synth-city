"""Linux ownership checks with disposable children; no system manager or real credentials.

The systemd manager/cgroup membership are simulated. Socket peer credentials, /proc
identity, pidfds, signals, and the staged credential file are real kernel objects.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from uuid import UUID

import pytest

if not sys.platform.startswith('linux'):
    pytest.skip('Linux unit transport', allow_module_level=True)

from app.services.supervisor_runner import units


RUN = '416e68f0-8421-4589-b087-3858acda8a90'
OTHER = '416e68f0-8421-4589-b087-3858acda8a91'
ORIGIN = 'http://127.0.0.1:8000'
UNIT = f'synth-supervisor-{UUID(RUN).hex}.service'
CG = f'/system.slice/{UNIT}'
REPORT = 'disposable-test-actor-grant'
OPERATOR = 'disposable-test-operator-secret'


def unexpected_manager_call(*args, **kwargs):
    pytest.fail('must not contact the system manager')


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    image = tmp_path / 'system.raw'
    image.touch()
    checkout = tmp_path / 'checkouts' / 'workspace'
    checkout.mkdir(parents=True)
    service = units.SystemUnits(image=image, checkouts=frozenset({checkout}), controller=ORIGIN)
    spec = dict(checkout=str(checkout), harness='claude-code', model='claude-sonnet-4-6', effort='high')

    # Model administrator-owned ancestors without chowning anything (including /tmp).
    metadata = {p: (0, 0o755) for p in (image, *image.parents, *checkout.parents)}
    real_stat = Path.stat

    def catalog_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if path not in metadata:
            return st
        uid, mode = metadata[path]
        fields = list(st)
        fields[stat.ST_UID] = uid
        fields[stat.ST_MODE] = stat.S_IFMT(st.st_mode) | mode
        return os.stat_result(fields)

    def no_account(name):
        raise KeyError(name)

    real_scratch = tempfile.TemporaryDirectory

    def scratch(*, prefix, dir):
        assert dir == '/run'
        return real_scratch(prefix=prefix, dir=tmp_path)

    monkeypatch.setattr(Path, 'stat', catalog_stat)
    monkeypatch.setattr(units.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(units.pwd, 'getpwnam', no_account)
    monkeypatch.setattr(units.tempfile, 'TemporaryDirectory', scratch)
    monkeypatch.setattr(units.subprocess, 'run', unexpected_manager_call)
    return service, spec, metadata


def test_argv_sandbox_and_private_credential_for_each_run(catalog, monkeypatch):
    service, spec, _ = catalog
    users, paths = set(), []
    monkeypatch.setenv('OPERATOR_TOKEN', OPERATOR)

    def manager(argv, **kwargs):
        assert argv[0] == '/usr/bin/systemd-run'
        separator = argv.index('--')
        flags = argv[1:separator]
        assert {'--system', '--service-type=exec', '--expand-environment=no'} <= set(flags)
        unit = flags[flags.index('--unit') + 1]
        cmd = argv[separator + 1:]
        assert cmd[:3] == ('/usr/bin/python3', '-I', '/usr/lib/synth-supervisor/console.py')
        run = cmd[3]
        assert unit == f'synth-supervisor-{UUID(run).hex}.service'
        assert cmd[4:] == ((ORIGIN, 'claude', '--model', spec['model'], '--effort', 'high') if run == RUN else
                           (ORIGIN, 'codex', '--cd', '/workspace', '--config', 'model_reasoning_effort="high"',
                            '--model', 'gpt-5.2'))
        props = [s.removeprefix('--property=') for s in flags if s.startswith('--property=')]
        assert [p for p in props if p.startswith('RootImage=')] == [f'RootImage={service.image}']
        assert [p for p in props if p.startswith(('BindPaths=', 'BindReadOnlyPaths='))] == [
            f'BindReadOnlyPaths={spec["checkout"]}:/workspace:norbind']
        assert {'DynamicUser=yes', 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'PrivateTmp=disconnected',
                'ProtectHome=yes', 'PrivateDevices=yes', 'PrivateIPC=yes', 'UMask=0077', 'ProtectProc=invisible',
                'CapabilityBoundingSet=', 'RestrictNamespaces=yes', 'LimitCORE=0', 'Restart=no',
                'StandardOutput=null', 'StandardError=null', f'RuntimeDirectory={unit[:-8]}',
                'RuntimeDirectoryMode=0700'} <= set(props)
        account, = (p[5:] for p in props if p.startswith('User='))
        assert account and account not in {'0', 'root'} and account not in users
        users.add(account)
        source, = (p for p in props if p.startswith('LoadCredential='))
        assert source.startswith('LoadCredential=report:')
        path = Path(source.split(':', 1)[1])
        assert path.parent != service.image.parent  # in a private staging directory
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert path.read_text() == (REPORT if run == RUN else REPORT + '-other')
        paths.append(path)
        assert not any(p.startswith(('Environment=', 'PassEnvironment=', 'SetCredential=')) for p in props)
        assert not kwargs.get('shell') and kwargs['stdin'] == kwargs['stderr'] == subprocess.DEVNULL
        assert kwargs['env'] == {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}
        assert all(REPORT not in s and OPERATOR not in s for s in argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b'')

    monkeypatch.setattr(units.subprocess, 'run', manager)
    service.start(RUN, spec, REPORT)
    service.start(OTHER, {**spec, 'harness': 'codex-cli', 'model': 'gpt-5.2'}, REPORT + '-other')
    assert all(not path.parent.exists() for path in paths)


def test_rejected_manager_cleans_up_without_exposing_diagnostics(catalog, monkeypatch):
    service, spec, _ = catalog
    staged = []

    def reject(argv, **kwargs):
        staged.append(Path(next(s.split(':', 1)[1] for s in argv if s.startswith('--property=LoadCredential='))))
        return subprocess.CompletedProcess(argv, 1, stdout=REPORT.encode(), stderr=OPERATOR.encode())

    monkeypatch.setattr(units.subprocess, 'run', reject)
    with pytest.raises(units.OwnershipUnknown) as exc:
        service.start(RUN, spec, REPORT)
    assert REPORT not in str(exc.value) and OPERATOR not in str(exc.value)
    assert not staged[0].parent.exists()


def test_nonprivileged_caller_cannot_stage_a_credential(catalog, monkeypatch):
    service, spec, _ = catalog
    monkeypatch.setattr(units.os, 'geteuid', lambda: 16242)
    with pytest.raises(PermissionError):
        service.start(RUN, spec, REPORT)


def test_existing_system_account_cannot_be_reused(catalog, monkeypatch):
    service, spec, _ = catalog
    monkeypatch.setattr(units.pwd, 'getpwnam', lambda name: object())
    with pytest.raises(ValueError, match='account'):
        service.start(RUN, spec, REPORT)


@pytest.mark.parametrize('bad_source', ['mutable image', 'mutable checkout parent', 'untrusted image parent'])
def test_mutable_catalog_source_cannot_mount(catalog, bad_source):
    service, spec, metadata = catalog
    if bad_source == 'mutable image':
        metadata[service.image] = (0, 0o664)
    elif bad_source == 'mutable checkout parent':
        metadata[Path(spec['checkout']).parent] = (0, 0o777)
    else:
        metadata[service.image.parent] = (16242, 0o755)
    with pytest.raises(ValueError):
        service.start(RUN, spec, REPORT)


@pytest.mark.parametrize(('field', 'value'), [('harness', '/bin/sh'), ('model', '--version'),
                                             ('effort', 'high;whoami'), ('checkout', '/etc')])
def test_invalid_launch_inputs_never_reach_manager(catalog, field, value):
    service, spec, _ = catalog
    with pytest.raises(ValueError):
        service.start(RUN, {**spec, field: value}, REPORT)


def test_allowlisted_but_indirect_or_property_expanding_checkout_rejected(catalog, tmp_path):
    service, spec, _ = catalog
    alias = tmp_path / 'link'
    alias.symlink_to(spec['checkout'], target_is_directory=True)
    expansion = tmp_path / '%n'
    expansion.mkdir()
    adapter = units.SystemUnits(image=service.image, checkouts=frozenset({alias, expansion}), controller=ORIGIN)
    for path in (alias, expansion):
        with pytest.raises(ValueError):
            adapter.start(RUN, {**spec, 'checkout': str(path)}, REPORT)


@pytest.mark.parametrize('origin', ['https://operator:password@127.0.0.1', 'https://example.invalid',
                                    'http://127.0.0.1:8000/path', 'file:///localhost'])
def test_untrusted_reporting_destination_rejected(tmp_path, origin):
    with pytest.raises(ValueError):
        units.SystemUnits(image=tmp_path/'image', checkouts=frozenset(), controller=origin)


@pytest.fixture
def child():
    # A reply after a refused stop proves the unrelated child still executes, not just that its PID exists.
    script = 'import sys\nfor line in sys.stdin.buffer: sys.stdout.buffer.write(line); sys.stdout.buffer.flush()'
    with subprocess.Popen([sys.executable, '-I', '-S', '-c', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()


def still_alive(proc):
    proc.stdin.write(b'alive?\n')
    proc.stdin.flush()
    assert proc.stdout.readline() == b'alive?\n'


def kernel_identity(proc):
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    fields = Path(f'/proc/{proc.pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
    return units.Identity(boot, proc.pid, int(fields[19]), UNIT)


@contextmanager
def manager_console(monkeypatch, proc, *, wrong_peer=False, child_cgroup=CG, packet_run=RUN, exit_code=None):
    """Simulate the manager and cgroup paths only. Actual listening SO_PEERCRED is pytest's PID."""
    monitor = units.UnitMonitor()
    main_pid = proc.pid if wrong_peer else os.getpid()
    info = dict(MainPID=str(main_pid), ControlGroup=CG, ActiveState='active', LoadState='loaded')
    monkeypatch.setattr(monitor, '_show', lambda unit: info if unit == UNIT else {})
    monkeypatch.setattr(units, '_cgroup', lambda pid: child_cgroup if pid == proc.pid else CG)
    ident = kernel_identity(proc)
    reply = dict(run_id=packet_run, boot_id=ident.boot_id, pid=ident.pid, start_ticks=ident.start_ticks,
                 exit_code=exit_code, offset=0)
    received = []
    # Keep sockaddr_un short regardless of the path used by pytest's tmp_path.
    with tempfile.TemporaryDirectory() as root, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        directory = Path(root) / UNIT[:-8]
        directory.mkdir(mode=0o700)
        addr = str(directory / 'console')
        listener.bind(addr)
        listener.listen(2)
        monkeypatch.setattr(monitor, 'runtime_root', Path(root))

        def serve():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(3)
                cmd = conn.recv(64)
                if cmd:
                    received.append(cmd)
                    conn.sendall(json.dumps(reply).encode())

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(serve)
            try:
                yield monitor, ident, received
            finally:
                # Wake accept when the broker correctly rejects a request before connecting.
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as wake:
                    wake.connect(addr)
                worker.result(timeout=3)


def require_pidfd(proc):
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        pytest.skip('requires kernel pidfds')
    try:
        fd = os.pidfd_open(proc.pid)
    except OSError as exc:
        if exc.errno in (errno.ENOSYS, errno.EPERM):
            pytest.skip('kernel or container does not permit pidfds')
        raise
    try:
        signal.pidfd_send_signal(fd, 0)
    finally:
        os.close(fd)


def test_verified_pidfd_stops_only_its_child(monkeypatch, child):
    require_pidfd(child)
    with manager_console(monkeypatch, child) as (monitor, ident, received):
        monitor.stop(RUN, ident)
        assert child.wait(timeout=3) == -signal.SIGTERM
    assert received == [b'identity']


@pytest.mark.parametrize('mismatch', ['reuse', 'boot', 'unit', 'nested cgroup', 'socket peer', 'foreign reply'])
def test_pidfd_stop_refuses_unrelated_live_child(monkeypatch, child, mismatch):
    require_pidfd(child)
    with manager_console(monkeypatch, child, wrong_peer=mismatch == 'socket peer',
                         child_cgroup=CG + '/nested' if mismatch == 'nested cgroup' else CG,
                         packet_run=OTHER if mismatch == 'foreign reply' else RUN) as (monitor, ident, _):
        if mismatch == 'reuse':
            ident = replace(ident, start_ticks=ident.start_ticks - 1)  # same numeric live PID, stale record
        elif mismatch == 'boot':
            ident = replace(ident, boot_id='previous-boot')
        elif mismatch == 'unit':
            ident = replace(ident, unit=f'synth-supervisor-{UUID(OTHER).hex}.service')
        with pytest.raises(units.OwnershipUnknown):
            monitor.stop(RUN, ident)
        still_alive(child)


@pytest.mark.parametrize('proof', ['verified', 'reused', 'wrong peer'])
def test_without_pidfds_only_verified_parent_receives_stop(monkeypatch, child, proof):
    def unavailable(pid):
        raise OSError(errno.ENOSYS, 'pidfds not supported')

    monkeypatch.setattr(os, 'pidfd_open', unavailable, raising=False)
    with manager_console(monkeypatch, child, wrong_peer=proof == 'wrong peer') as (monitor, ident, received):
        if proof == 'verified':
            monitor.stop(RUN, ident)
        else:
            if proof == 'reused':
                ident = replace(ident, start_ticks=ident.start_ticks - 1)
            with pytest.raises(units.OwnershipUnknown):
                monitor.stop(RUN, ident)
    assert received == ([b'stop'] if proof == 'verified' else [])
    still_alive(child)  # the simulated console just records the stop, never signals by numeric PID


@pytest.mark.parametrize('error', [errno.EPERM, errno.ESRCH])
def test_pidfd_access_error_never_downgrades_to_numeric_signal(monkeypatch, child, error):
    def denied(pid):
        raise OSError(error, 'unavailable')

    monkeypatch.setattr(os, 'pidfd_open', denied, raising=False)
    if not hasattr(signal, 'pidfd_send_signal'):
        pytest.skip('pidfd branch not present')
    with manager_console(monkeypatch, child) as (monitor, ident, received):
        with pytest.raises(units.OwnershipUnknown):
            monitor.stop(RUN, ident)
    assert not received
    still_alive(child)


@pytest.mark.parametrize('bad_identity', ['missing', 'different unit'])
@pytest.mark.parametrize('operation', ['stop', 'resize', 'retire'])
def test_control_requires_recorded_identity_for_this_run(monkeypatch, child, operation, bad_identity):
    # Exercise the parent-only stop path too: an absent pidfd must not relax ownership.
    monkeypatch.delattr(os, 'pidfd_open', raising=False)
    with manager_console(monkeypatch, child) as (monitor, ident, received):
        expected = None if bad_identity == 'missing' else replace(ident, unit=f'synth-supervisor-{UUID(OTHER).hex}.service')
        with pytest.raises(units.OwnershipUnknown):
            getattr(monitor, operation)(RUN, expected, *((24, 80) if operation == 'resize' else ()))
    assert not received
    still_alive(child)


@pytest.mark.parametrize(('info', 'gone'), [
    ({'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': ''}, True),
    ({'ActiveState': 'inactive', 'MainPID': '0'}, False),
    ({'ActiveState': 'inactive', 'ControlGroup': ''}, False),
    ({'ActiveState': 'deactivating', 'MainPID': '0', 'ControlGroup': ''}, False),
    ({'ActiveState': 'inactive', 'MainPID': '10', 'ControlGroup': ''}, False),
    ({'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': CG}, False),
])
def test_drained_unit_requires_explicit_manager_evidence(monkeypatch, info, gone):
    monitor = units.UnitMonitor()
    monkeypatch.setattr(monitor, '_show', lambda unit: info)
    assert monitor.gone(RUN) is gone


@pytest.mark.parametrize('error', [FileNotFoundError(OPERATOR), PermissionError(OPERATOR),
                                   subprocess.TimeoutExpired(cmd=OPERATOR, timeout=1)])
def test_unavailable_manager_reports_unknown_without_command_or_host_diagnostics(monkeypatch, error):
    def unavailable(*args, **kwargs):
        raise error

    monkeypatch.setattr(units.subprocess, 'run', unavailable)
    with pytest.raises(units.OwnershipUnknown) as exc:
        units.UnitMonitor().gone(RUN)
    assert OPERATOR not in str(exc.value)


def test_invalid_effort_error_never_echoes_terminal_controls_or_secret(catalog):
    service, spec, _ = catalog
    with pytest.raises(ValueError) as exc:
        service.start(RUN, {**spec, 'effort': f'{OPERATOR}\x1b[2J'}, REPORT)
    assert OPERATOR not in str(exc.value) and '\x1b' not in str(exc.value)


def test_same_cgroup_process_is_not_its_own_console_parent(monkeypatch, child):
    ident = kernel_identity(child)
    monkeypatch.setattr(units, '_cgroup', lambda pid: CG)
    # Even an attested peer with a PID in the right unit must be the harness's parent.
    with pytest.raises(units.OwnershipUnknown):
        units._verify(ident, child.pid, CG)
    still_alive(child)
