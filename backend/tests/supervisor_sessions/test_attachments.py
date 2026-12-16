"""Supervisor attachment routes with isolated storage, identities, and panes."""

from pathlib import Path

import pytest
from sqlalchemy import text

from app.config import settings
from app.database import _run_sqlite_compat_migrations
from app.models.database import SupervisorSession
from app.services.agent_bridge import terminal_access
from app.services.agent_bridge.attachments import AttachmentNotFound, agent_bridge_attachment_service
from app.services.bridge_terminal_tokens import TicketPrincipal
from tests.supervisor_sessions.test_terminal_authority import ADMIN, BOTH, env, signin_config
from tests.supervisor_sessions.test_terminal_route import PATH, headers, mobile_config, terminal_client
from tests.test_agent_bridge_attachments import PNG_BYTES

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
ATTACHMENTS = f"{PATH}/1/attachments"


@pytest.fixture
def attachment_root(tmp_path, monkeypatch):
    root = tmp_path / "attachments"
    monkeypatch.setattr(settings, "bridge_attachment_dir", str(root))
    monkeypatch.setattr(settings, "bridge_attachment_agent_root", None)
    monkeypatch.setattr(settings, "bridge_attachment_max_bytes", 1024)
    monkeypatch.setattr(settings, "bridge_attachment_max_per_session_per_day", 10)

    def unexpected_discovery():
        pytest.fail("Supervisor attachments must use the recorded session")

    monkeypatch.setattr("app.services.agent_bridge.attachments.discover_agent_sessions", unexpected_discovery)
    return root


def upload(client, identity, path=ATTACHMENTS, **form):
    return client.post(path, headers=identity, files={"file": ("screen.png", PNG_BYTES, "image/png")}, data=form)


@pytest.mark.parametrize("emergency", [False, True])
async def test_attachment_lifecycle(env, terminal_client, attachment_root, emergency):
    client, _ = terminal_client
    identity = {"X-Synth-City-Operator-Token": env.signin.operator_token} if emergency else headers(env)
    response = upload(client, identity)
    assert response.status_code == 200
    item = response.json()
    path = Path(item["agent_path"])
    assert path.is_relative_to(attachment_root)
    assert path.read_bytes() == PNG_BYTES
    assert client.get(ATTACHMENTS, headers=identity).json() == {"attachments": [item]}
    second = upload(client, identity).json()
    assert second["agent_path"] != item["agent_path"]
    assert client.delete(f"{ATTACHMENTS}/{item['id']}", headers=identity).json()["deleted"]
    assert not path.exists()
    assert Path(second["agent_path"]).read_bytes() == PNG_BYTES


@pytest.mark.parametrize("watcher", [ADMIN, BOTH])
async def test_watchers_cannot_manage_attachments(env, terminal_client, attachment_root, watcher):
    client, _ = terminal_client
    item = upload(client, headers(env)).json()
    identity = headers(env, watcher)
    for response in (
        upload(client, identity),
        client.get(ATTACHMENTS, headers=identity),
        client.delete(f"{ATTACHMENTS}/{item['id']}", headers=identity),
    ):
        assert response.status_code == 403
        assert response.json() == {"detail": "supervisor_session_not_owner"}
    assert client.get(ATTACHMENTS, headers=headers(env)).json() == {"attachments": [item]}


async def test_restart_has_separate_attachments_and_daily_limit(env, terminal_client, attachment_root, monkeypatch):
    client, _ = terminal_client
    identity = headers(env)
    monkeypatch.setattr(settings, "bridge_attachment_max_per_session_per_day", 1)
    item = upload(client, identity).json()
    assert upload(client, identity).status_code == 400
    async with env.sessions() as db:
        old = await db.get(SupervisorSession, 1)
        old.ended_at = old.created_at
        old.state = "ended"
        db.add(SupervisorSession(id=2, actor_id=old.actor_id, owner_user_id=old.owner_user_id,
                                 preset_id=old.preset_id, scope_id=old.scope_id, provider=old.provider, state="running"))
        await db.commit()
    new_path = f"{PATH}/2/attachments"
    assert client.get(new_path, headers=identity).json() == {"attachments": []}
    assert client.delete(f"{new_path}/{item['id']}", headers=identity).status_code == 404
    assert upload(client, identity, new_path).status_code == 200
    assert upload(client, identity, new_path).status_code == 400
    assert client.get(ATTACHMENTS, headers=identity).json() == {"attachments": [item]}


async def test_legacy_attachment_access_stays_fenced(env, terminal_client, attachment_root, monkeypatch):
    from app.api.v1.agent_bridge.router import _terminal_tokens

    client, _ = terminal_client
    item = upload(client, headers(env)).json()
    async with env.sessions() as db:
        assert await agent_bridge_attachment_service.list_attachments(db, target=item["target"]) == []
        with pytest.raises(AttachmentNotFound):
            await agent_bridge_attachment_service.delete_attachment(
                db, target=item["target"], attachment_id=item["id"],
            )

    monkeypatch.setattr(terminal_access, "_resolve_legacy_session", lambda _: "synth-supervisor-1")
    target = "synth-supervisor-1:0.0"
    base = f"/api/v1/agent-bridge/sessions/{target}/attachments"
    for method, path, body in (
        ("POST", base, {"files": {"file": ("screen.png", PNG_BYTES, "image/png")}}),
        ("GET", base, {}),
        ("DELETE", f"{base}/{item['id']}", {}),
        ("POST", f"{base}/{item['id']}/paste", {"json": {}}),
    ):
        token = _terminal_tokens.issue(target, "attachment", principal=TicketPrincipal(ADMIN, None, True))
        response = client.request(method, path, headers={
            "X-Synth-City-Terminal-Token": token,
            "X-Synth-City-Operator-Token": env.signin.operator_token,
        }, **body)
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "supervisor_pane_fenced"
    assert Path(item["agent_path"]).is_file()


async def test_sqlite_upgrade_preserves_legacy_attachment(env):
    async with env.sessions() as db:
        conn = await db.connection()
        await conn.execute(text("DROP TABLE bridge_session_attachments"))
        await conn.execute(text("CREATE TABLE bridge_session_attachments (id INTEGER PRIMARY KEY, target TEXT)"))
        await conn.execute(text("INSERT INTO bridge_session_attachments (id, target) VALUES (9, 'legacy')"))
        await _run_sqlite_compat_migrations(conn)
        await _run_sqlite_compat_migrations(conn)
        rows = (await conn.execute(text("SELECT id, target, supervisor_session_id FROM bridge_session_attachments"))).all()
        assert rows == [(9, "legacy", None)]
        foreign_keys = (await conn.execute(text("PRAGMA foreign_key_list(bridge_session_attachments)"))).all()
        assert [(key[2], key[3], key[4]) for key in foreign_keys] == [
            ("supervisor_sessions", "supervisor_session_id", "id"),
        ]
