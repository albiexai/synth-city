"""Two independent gated-app processes with disposable databases and the real CLI."""
import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base
from app.models.base import configure_sqlite_connection
from app.models.database import AgentTeamPreset, FactoryUser, MailExternalActor, SupervisorSession, TeamDirector
from app.services.instance_identity import install_factory_instance
from app.services.maintainer_messages import director_attention
from tests import auth_clients as callers
from tests.factory.test_factory_context_keys import add_team

ROOT = Path(__file__).resolve().parents[3]
API = settings.api_v1_prefix
SUPERVISOR = API + "/external/agent-mail/maintainer-messages"
MAINTAINER = API + "/factory/maintainer"
pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


async def question(supervisor, key, urgent=False):
    response = await supervisor.post(SUPERVISOR, json={"team_id": 11, "text": "Trial question",
                                                      "idempotency_key": key, "urgent": urgent})
    assert response.status_code == 201
    return response.json()["id"]


async def serve(name, folder):
    engine = create_async_engine(f"sqlite+aiosqlite:///{folder / (name + '.db')}")
    event.listen(engine.sync_engine, "connect", lambda conn, _: configure_sqlite_connection(conn))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await install_factory_instance(conn)
        await add_team(maker, 11, name, scope=(21, "fixture", name))
        async with maker.begin() as db:
            db.add(FactoryUser(id=31, display_name="Trial owner", role="admin"))
            await db.flush()
            db.add(MailExternalActor(id=41, actor_key=name, display_name="Supervisor",
                                     token_hash="synthetic-unused", owner_user_id=31, was_bound_as_supervisor=True))
            await db.flush()
            (await db.get(AgentTeamPreset, 11)).supervisor_actor_id = 41
            db.add_all([TeamDirector(preset_id=11, user_id=31),
                        SupervisorSession(id=101, actor_id=41, owner_user_id=31, preset_id=11, scope_id=21,
                                          provider="codex-cli", state="running", pane_pid=210,
                                          pane_proc_start="220", boot_id="fixture-boot")])
        with callers.gated_app(maker) as app:
            async with maker() as db, callers.admin(app, db) as admin, callers.supervisor(app, db, session_id=101) as sup:
                registered = await admin.post(MAINTAINER, json={"display_name": name})
                assert registered.status_code == 201
                maintainer = registered.json()
                token_file = folder / f"{name}.token"
                token_file.touch(mode=0o600)
                token_file.write_text(maintainer["token"] + "\n")
                async with callers.anonymous(app) as nobody:
                    assert (await nobody.get(API + "/agent-mail/maintainer-messages")).status_code == 401
                if name == "north":
                    await question(sup, "question")
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off",
                                                        access_log=False, log_level="critical"))
                task = asyncio.create_task(server.serve())
                try:
                    async with asyncio.timeout(10):
                        while not server.started:
                            await asyncio.sleep(0.01)
                    print(server.servers[0].sockets[0].getsockname()[1], flush=True)
                    if await asyncio.to_thread(sys.stdin.readline) == "continue\n":
                        if name == "north":
                            received = (await sup.get(SUPERVISOR)).json()["messages"]
                            assert len(received) == 1 and received[0]["text"].endswith("\nTrial answer")
                            await question(sup, "after-offline")
                        else:
                            urgent = await question(sup, "urgent-question", True)
                            notices, _ = await director_attention(db, 11, now=datetime.utcnow() + timedelta(minutes=31))
                            assert notices == [{"kind": "urgent", "key": str(urgent)}]
                        print("ok", flush=True)
                        if name == "north" and await asyncio.to_thread(sys.stdin.readline) == "continue\n":
                            assert (await admin.post(f"{MAINTAINER}/{maintainer['id']}/end")).status_code == 204
                            print("ok", flush=True)
                            await asyncio.to_thread(sys.stdin.readline)
                        elif name == "south":
                            await asyncio.to_thread(sys.stdin.readline)
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(task, 10)
    finally:
        await engine.dispose()


async def receive(process):
    line = await asyncio.wait_for(process.stdout.readline(), 30)
    assert line, "Test factory did not answer"
    return line.decode().strip()


@asynccontextmanager
async def factory(name, folder):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "tests.users.test_maintainer_trial", name, str(folder),
        cwd=folder, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        env={"HOME": str(folder), "PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONPATH": str(ROOT / "backend")})
    try:
        port = int(await receive(process))
        yield SimpleNamespace(name=name, url=f"http://127.0.0.1:{port}", token_file=folder / f"{name}.token", process=process)
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 15)
        except TimeoutError:
            process.terminate()
            await asyncio.wait_for(process.wait(), 5)
        assert process.returncode == 0


async def advance(factory):
    factory.process.stdin.write(b"continue\n")
    await factory.process.stdin.drain()
    assert await receive(factory.process) == "ok"


async def cli(folder, action, factories, *args, text=None):
    flags = [part for f in factories for part in ("--factory", f.name, f.url, str(f.token_file))]
    return await asyncio.to_thread(
        subprocess.run, [sys.executable, "-IB", str(ROOT / "scripts/supervisor/maintainer.py"),
                         action, *flags, "--json", *args], input=text, capture_output=True, text=True, timeout=15,
        env={"HOME": str(folder), "PATH": os.defpath, "LANG": "C.UTF-8"},
    )


async def test_two_factory_trial(tmp_path):
    async with factory("north", tmp_path) as north:
        async with factory("south", tmp_path) as south:
            answer = await cli(tmp_path, "wait", [north, south], "--timeout", "3")
            assert answer.returncode == 0
            assert [(row["factory"], row["text"]) for row in json.loads(answer.stdout)["messages"]] == [
                ("north", "Trial question")]
            reply = await cli(tmp_path, "send", [north, south], "--to", "north", "--team", "11", text="Trial answer")
            assert reply.returncode == 0
            await advance(north)
            await advance(south)
        answer = await cli(tmp_path, "wait", [north, south], "--timeout", "3")
        assert answer.returncode == 0 and "south" in answer.stderr
        assert [row["factory"] for row in json.loads(answer.stdout)["messages"]] == ["north"]
        await advance(north)
        ended = await cli(tmp_path, "wait", [north], "--timeout", "1")
        assert ended.returncode == 2 and "token is not accepted" in ended.stderr


if __name__ == "__main__":
    asyncio.run(serve(sys.argv[1], Path(sys.argv[2])))
