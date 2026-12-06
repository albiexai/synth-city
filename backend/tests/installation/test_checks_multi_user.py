from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.base import Base
from app.models.database import FACTORY_BOOTSTRAP_INDEX, AgentTeamPreset, FactoryUser, TeamDirector
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult

FIRST_ADMIN = "users.first_admin"
TEAM_DIRECTORS = "users.every_team_has_director"


@pytest_asyncio.fixture
async def check_database(tmp_path):
    database = create_async_engine("sqlite+aiosqlite:///:memory:")
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent", shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    ctx = CheckContext(
        LayoutResult(layout, "derived", None, []), settings, datetime.now(UTC),
        async_sessionmaker(database), False,
    )
    try:
        yield database, ctx
    finally:
        await database.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("users", "state"), [
    pytest.param([("admin", True, False), ("member", False, False)], "pass", id="one-bootstrap-admin"),
    pytest.param([], "fail", id="empty"),
    pytest.param([("admin", False, False)], "fail", id="ordinary-admin"),
    pytest.param([("member", True, False)], "fail", id="bootstrap-member"),
    pytest.param([("admin", True, True)], "fail", id="removed-bootstrap-admin"),
    pytest.param([("admin", True, False), ("admin", True, False)], "fail", id="duplicate-bootstrap-admins"),
])
async def test_first_admin_present_passes(check_database, users, state):
    database, ctx = check_database
    async with database.begin() as connection:
        await connection.run_sync(FactoryUser.__table__.create)
        if sum(bootstrap for _, bootstrap, _ in users) > 1:
            await connection.run_sync(FACTORY_BOOTSTRAP_INDEX.drop)
    async with ctx.session_factory() as session:
        session.add_all([
            FactoryUser(
                display_name="Fake user name", role=role, is_bootstrap=bootstrap,
                removed_at=datetime(2026, 12, 1) if removed else None,
            )
            for role, bootstrap, removed in users
        ])
        await session.commit()

    [result] = await run_checks(ctx, ids={FIRST_ADMIN})

    assert result.state == state
    assert "Fake user name" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_team_without_director_fails_with_preset_subjects(check_database):
    database, ctx = check_database
    async with database.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[AgentTeamPreset.__table__, FactoryUser.__table__, TeamDirector.__table__],
        )
    async with ctx.session_factory() as session:
        staffed = AgentTeamPreset(name="Fake staffed team", autonomy_enabled=True)
        unstaffed = AgentTeamPreset(name="Fake unstaffed team", autonomy_enabled=False)
        director = FactoryUser(display_name="Fake Director name", role="member")
        session.add_all([staffed, unstaffed, director])
        await session.flush()
        staffed_id, unstaffed_id = staffed.id, unstaffed.id
        session.add(TeamDirector(preset_id=staffed_id, user_id=director.id))
        await session.commit()

    results = await run_checks(ctx, ids={TEAM_DIRECTORS})

    assert [(result.subject, result.state) for result in results] == [
        (f"preset:{staffed_id}", "pass"),
        (f"preset:{unstaffed_id}", "fail"),
    ]
    for result in results:
        assert "Fake " not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(("missing_tables", "unknown_ids"), [
    pytest.param(
        {"factory_users", "team_directors"}, {FIRST_ADMIN, TEAM_DIRECTORS}, id="pre-step-1",
    ),
    pytest.param({"factory_users"}, {FIRST_ADMIN}, id="missing-users"),
    pytest.param({"team_directors"}, {TEAM_DIRECTORS}, id="missing-assignments"),
    pytest.param({"agent_team_presets"}, {TEAM_DIRECTORS}, id="missing-presets"),
])
async def test_pre_step1_database_is_unknown(check_database, missing_tables, unknown_ids):
    database, ctx = check_database
    tables = [model.__table__ for model in (AgentTeamPreset, FactoryUser, TeamDirector)]
    async with database.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all, tables=[table for table in tables if table.name not in missing_tables],
        )

    results = await run_checks(ctx, ids=unknown_ids)

    assert {(result.id, result.subject, result.state) for result in results} == {
        (check_id, None, "unknown") for check_id in unknown_ids
    }
