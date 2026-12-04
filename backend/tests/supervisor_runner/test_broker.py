"""Exercise the full lifecycle with a disposable user manager. No root unit, real credentials or harness."""
import asyncio
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.database import ManagedSupervisorRun as Run, SupervisorRunEvent as Event
from app.services.supervisor_runner.broker import Broker
from app.services.supervisor_runner import unit_name
from app.services.supervisor_runner.store import Conflict
from app.services.supervisor_runner.units import SystemUnits, UnitMonitor, OwnershipUnknown
from tests.supervisor_runner.test_reservation import sessions  # noqa: F401 (fixture)


class UserUnits(SystemUnits):
    """Use the production peer/PID/cgroup verification, but only the caller's disposable systemd units."""
    def __init__(self, root):
        super().__init__(image=root/'unused', checkouts=frozenset({root}), controller='http://127.0.0.1:8000')
        self.runtime_root = root
        self.starts = []

    def _show(self, unit):
        info = subprocess.check_output(['systemctl', '--user', 'show', '-p', 'MainPID,ControlGroup,ActiveState,LoadState', unit], text=True)
        return dict(line.split('=', 1) for line in info.splitlines() if '=' in line)

    def start(self, run_id, spec, report_token):
        self.starts.append(run_id)
        directory = self.runtime_root / unit_name(run_id)[:-8]
        directory.mkdir(mode=0o700)
        # Two markers from one PTY; the second is impossible until the old broker is gone.
        child = "import os,sys,time; print('before-restart',flush=True)\nwhile not os.path.exists(sys.argv[1]): time.sleep(.025)\nprint('after-restart',flush=True);time.sleep(30)"
        code = ('import asyncio,os,sys; from pathlib import Path; from app.services.supervisor_runner.console import own; '
                'asyncio.run(own(Path(sys.argv[1]),sys.argv[2],[sys.executable,"-c",sys.argv[3],sys.argv[4]],"/",{},os.getuid()))')
        subprocess.run(['systemd-run','--user','--quiet','--collect','--unit',unit_name(run_id),
                        '--property=RuntimeMaxSec=45s','--service-type=exec','--expand-environment=no',
                        '--working-directory',str(Path(__file__).resolve().parents[2]), '--', sys.executable,
                        '-c',code,str(directory/'console'),run_id,child,str(self.runtime_root/'continue')],check=True)


async def until(check):
    async with asyncio.timeout(12):
        while not (value := await check()):
            await asyncio.sleep(.075)
        return value


@pytest.mark.asyncio
async def test_real_unit_survives_two_brokers_and_one_launch_wins(sessions):
    if not shutil.which('systemd-run') or subprocess.run(['systemctl','--user','show','-p','Version'],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
        pytest.skip('no disposable user service manager')
    with tempfile.TemporaryDirectory(prefix='supervisor-') as scratch:
        root = Path(scratch)
        units = UserUnits(root)
        request = dict(actor_id=1,request_key=uuid4(),checkout=root,harness='codex-cli',
                       bindings={11:('team-11',3),12:('team-12',3)})
        initial = Broker(sessions, units)
        try:
            ids = await asyncio.gather(*(initial.launch(**request) for _ in range(20)))
            run_id, = set(ids)
            assert units.starts == [run_id]
            async def observed(broker, marker):
                await broker.reconcile(run_id)
                try:
                    snap = await broker.console(run_id)
                except OwnershipUnknown:
                    return None
                return snap if marker in snap.tail else None
            before = await until(lambda: observed(initial, b'before-restart'))
            # Fresh broker and manager client, no connection or process object carried over.
            restarted = Broker(sessions, UserUnits(root))
            assert await restarted.launch(**request) == run_id and not restarted.units.starts
            with pytest.raises(Conflict,match='run_active'):
                await restarted.launch(**{**request,'request_key':uuid4()})
            (root/'continue').touch()
            after = await until(lambda: observed(restarted, b'after-restart'))
            assert before.identity == after.identity and b'before-restart' in after.tail and after.offset > before.offset
            await restarted.stop(run_id)
            async def ended():
                await restarted.reconcile_all()
                async with sessions() as db:
                    return (await db.get(Run,run_id)).state == 'exited'
            await until(ended)
            async with sessions() as db:
                row = await db.get(Run,run_id)
                assert row.exit_code == -15 and row.ended_at is not None
                events = (await db.scalars(select(Event.event).where(Event.run_id==run_id).order_by(Event.id))).all()
                assert events[0]=='reserved' and events[-2:]==['draining','exited'] and 'stop_requested' in events
        finally:
            for run_id in units.starts:
                subprocess.run(['systemctl','--user','stop',unit_name(run_id)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)


@pytest.mark.asyncio
async def test_recovery_worker_cannot_launch_and_uncertain_spawn_is_not_repeated(sessions, tmp_path):
    request = dict(request_key=uuid4(),actor_id=1,bindings={11:('team-11',3),12:('team-12',3)},
                   checkout=tmp_path,harness='claude-code')
    with pytest.raises(PermissionError,match='managed_launch_disabled'):
        await Broker(sessions,UnitMonitor()).launch(**request)
    class LostReply(UserUnits):
        def start(self, run_id, spec, token):
            self.starts.append(run_id)
            raise OwnershipUnknown('launch reply lost')
        def snapshot(self,*args,**kwargs):
            raise OwnershipUnknown('unit not observable')
    units=LostReply(tmp_path)
    broker=Broker(sessions, units)
    with pytest.raises(OwnershipUnknown,match='launch reply lost'):
        await broker.launch(**request)
    run_id=await broker.launch(**request)
    assert units.starts==[run_id]
    with pytest.raises(OwnershipUnknown):
        await broker.stop(run_id)
    async with sessions() as db:
        row=await db.get(Run,run_id)
        assert row.state=='ownership_unknown' and row.ended_at is None
