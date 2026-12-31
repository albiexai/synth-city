"""The way back: v4.7.0 opens a database with maintainer messages, works, and deletes a team that has some (#3229)."""
import io
from pathlib import Path
import subprocess
import sys
import tarfile

BACKEND = Path(__file__).resolve().parents[2]
V470_SOURCE_SHA = "c9b516193c3150a5fe6742dc888af25e66920059"
START = """
import asyncio
from datetime import datetime
from sqlalchemy import select, text
from app.database import AsyncSessionLocal, engine, init_db
from app.models import database as models

async def main():
    await init_db()
    async with AsyncSessionLocal() as db:
        await step(db)
    await engine.dispose()
"""
NOW_WRITES = START + """
async def step(db):
    now = datetime.utcnow()
    db.add_all([models.AgentTeamPreset(id=1, name="Stays"), models.AgentTeamPreset(id=2, name="Goes"),
                models.FactoryMaintainer(id=1, display_name="Fixture", token_sha256="0" * 64, created_at=now,
                                         token_issued_at=now, expires_at=now)])
    await db.flush()
    db.add_all([models.MaintainerMessage(preset_id=team, maintainer_id=1, direction="to_supervisor", text="Hello",
                                         idempotency_key="fixture-key", created_at=now) for team in (1, 2)])
    await db.commit()
asyncio.run(main())
"""
V47_WORKS = START + """
from app.services.agent_team_service import agent_team_service

async def step(db):
    assert not hasattr(models, "MaintainerMessage")
    await agent_team_service.delete_preset(db, 2)
    db.add(models.AgentTeamPreset(id=3, name="Made by v4.7"))
    await db.commit()
asyncio.run(main())
"""
NOW_READS = START + """
async def step(db):
    new = models.MaintainerMessage(preset_id=3, maintainer_id=1, direction="to_supervisor", text="New",
                                   idempotency_key="fixture-key", created_at=datetime.utcnow())
    db.add(new)
    await db.flush()
    assert new.id == 3  # not 2, the number of the message that v4.7 deleted with its team
    print([*await db.scalars(select(models.AgentTeamPreset.name).order_by(models.AgentTeamPreset.id))],
          [*await db.scalars(select(models.MaintainerMessage.preset_id).order_by(models.MaintainerMessage.id))],
          (await db.execute(text("PRAGMA foreign_key_check"))).all())
asyncio.run(main())
"""


def test_v47_works_on_a_database_with_maintainer_messages(tmp_path):
    archive = subprocess.check_output(["git", "archive", V470_SOURCE_SHA, "backend/app", "backend/mcp_shim"],
                                      cwd=BACKEND.parent)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        bundle.extractall(tmp_path / "v4.7.0", filter="data")
    (tmp_path / "work/home").mkdir(parents=True)

    def run(source: Path, program: str) -> str:
        # No inherited environment: no credential, database address or live instance reaches the child.
        result = subprocess.run(
            [sys.executable, "-B", "-c", program], cwd=tmp_path / "work", text=True, capture_output=True, timeout=120,
            env={"HOME": str(tmp_path / "work/home"), "PATH": str(tmp_path / "no-binaries"),
                 "PYTHONPATH": str(source), "LANG": "C.UTF-8"})
        assert result.returncode == 0, result.stderr[-5000:]
        return result.stdout

    run(BACKEND, NOW_WRITES)
    run(tmp_path / "v4.7.0/backend", V47_WORKS)
    assert run(BACKEND, NOW_READS).splitlines()[-1] == "['Stays', 'Made by v4.7'] [1, 3] []"
