"""Local two-factory trial with real message handlers and independent disposable databases."""
import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.maintainer_messages import router
from app.config import settings
from app.database import Base, get_db
from app.models.base import configure_sqlite_connection
from app.models.database import AgentTeamPreset, FactoryUser, MailExternalActor, TeamDirector
from app.services.factory_maintainer import end_maintainer, register_maintainer
from app.services.instance_identity import install_factory_instance
from app.services.maintainer_messages import director_attention
from app.services.principal import Principal

ROOT = Path(__file__).resolve().parents[3]
SUPERVISOR = settings.api_v1_prefix + "/external/agent-mail/maintainer-messages"
ADMIN = Principal(31, "admin", "session", "api")
pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]


@asynccontextmanager
async def factory(name, folder):
    engine = create_async_engine(f"sqlite+aiosqlite:///{folder / (name + '.db')}")
    event.listen(engine.sync_engine, "connect", lambda conn, _: configure_sqlite_connection(conn))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    actor_token = f"synthetic-{name}-supervisor"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await install_factory_instance(conn)
        async with maker.begin() as db:
            db.add(FactoryUser(id=31, display_name="Trial owner", role="admin"))
            await db.flush()
            db.add(MailExternalActor(id=41, actor_key=name, display_name="Supervisor",
                                     token_hash=sha256(actor_token.encode()).hexdigest(),
                                     owner_user_id=31, was_bound_as_supervisor=True))
            await db.flush()
            db.add(AgentTeamPreset(id=11, name=name, supervisor_actor_id=41))
            await db.flush()
            db.add(TeamDirector(preset_id=11, user_id=31))
            maintainer, token = await register_maintainer(db, ADMIN, name)
        token_file = folder / f"{name}.token"
        token_file.touch(mode=0o600)
        token_file.write_text(token + "\n")
        app = FastAPI()
        app.include_router(router, prefix=settings.api_v1_prefix)

        async def fixture_db():
            async with maker() as db:
                yield db

        app.dependency_overrides[get_db] = fixture_db
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off",
                                                access_log=False, log_level="critical"))
        server.capture_signals = nullcontext
        task = asyncio.create_task(server.serve())
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            yield SimpleNamespace(name=name, url=f"http://127.0.0.1:{port}", token_file=token_file,
                                  maker=maker, headers={"Authorization": f"Bearer {actor_token}"},
                                  maintainer_id=maintainer.id)
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)
    finally:
        await engine.dispose()


async def cli(folder, action, factories, *args, text=None):
    flags = [part for f in factories for part in ("--factory", f.name, f.url, str(f.token_file))]
    return await asyncio.to_thread(
        subprocess.run, [sys.executable, "-IB", str(ROOT / "scripts/supervisor/maintainer.py"),
                         action, *flags, "--json", *args], input=text, capture_output=True, text=True, timeout=15,
        env={"HOME": str(folder), "PATH": os.defpath, "LANG": "C.UTF-8"},
    )


async def question(f, key, *, urgent=False):
    async with httpx.AsyncClient(base_url=f.url, headers=f.headers, trust_env=False) as client:
        response = await client.post(SUPERVISOR, json={"team_id": 11, "text": "Trial question",
                                                       "idempotency_key": key, "urgent": urgent})
        assert response.status_code == 201
        return response.json()["id"]


async def test_two_factory_trial(tmp_path):
    async with factory("north", tmp_path) as north:
        async with factory("south", tmp_path) as south:
            await question(north, "question")
            answer = await cli(tmp_path, "wait", [north, south], "--timeout", "3")
            assert answer.returncode == 0
            assert [(row["factory"], row["text"]) for row in json.loads(answer.stdout)["messages"]] == [
                ("north", "Trial question")]
            reply = await cli(tmp_path, "send", [north, south], "--to", "north", "--team", "11", text="Trial answer")
            assert reply.returncode == 0
            async with httpx.AsyncClient(base_url=north.url, headers=north.headers, trust_env=False) as client:
                messages = (await client.get(SUPERVISOR)).json()["messages"]
                assert len(messages) == 1 and messages[0]["text"].endswith("\nTrial answer")
            urgent = await question(south, "urgent-question", urgent=True)
            async with south.maker() as db:
                notices, _ = await director_attention(db, 11, now=datetime.utcnow() + timedelta(minutes=31))
                assert notices == [{"kind": "urgent", "key": str(urgent)}]
        # South's temporary HTTP server has stopped. North can still deliver a question.
        offline = await cli(tmp_path, "wait", [north, south], "--timeout", "1")
        assert offline.returncode == 1
        assert [problem["factory"] for problem in json.loads(offline.stdout)["problems"]] == ["south"]
        await question(north, "after-offline")
        answer = await cli(tmp_path, "wait", [north, south], "--timeout", "3")
        assert answer.returncode == 0 and "south" in answer.stderr
        assert [row["factory"] for row in json.loads(answer.stdout)["messages"]] == ["north"]
        async with north.maker.begin() as db:
            await end_maintainer(db, ADMIN, north.maintainer_id)
        ended = await cli(tmp_path, "wait", [north], "--timeout", "1")
        assert ended.returncode == 2 and "token is not accepted" in ended.stderr
