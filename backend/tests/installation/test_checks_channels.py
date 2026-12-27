"""channels.slack and channels.harness (v4.7 CV-R13), and the live state for the pages."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from app.config import settings
from app.models.database import AgentTeamPreset, ConversationLink, SupervisorSession, TeamGithubScope
from app.services.conversation import channels
from app.services.conversation.channels import ChannelStatus
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult
from tests import auth_clients as callers
from tests.conversation.conftest import ACTOR
from tests.conversation.conftest import sessions as sessions

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
APP_TOKEN, BOT_TOKEN = "xapp-invented-value", "xoxb-invented-value"
CHANNELS = f"{settings.api_v1_prefix}/conversation/channels"


@pytest.fixture(autouse=True)
def slack(monkeypatch):
    """Slack is set up and has reported nothing. The returned function reports a state that began some time ago."""
    monkeypatch.setattr(channels, "_status", {})
    monkeypatch.setattr(settings, "slack_app_token", APP_TOKEN)
    monkeypatch.setattr(settings, "slack_bot_token", BOT_TOKEN)
    monkeypatch.setattr(settings, "_exported_slack_names", ())

    def report(state, code=None, *, ago=timedelta()):
        channels.set_status("slack", ChannelStatus(state, NOW.replace(tzinfo=None) - ago, code))

    return report


@pytest.fixture
def context(tmp_path):
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent", shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    return CheckContext(LayoutResult(layout, "derived", None, []), settings, NOW, None, False)


async def slack_row(context):
    [row] = await run_checks(context, ids={"channels.slack"})
    assert (row.area, row.severity, row.subject) == ("channels", "recommended", None)
    assert not any(token in row.model_dump_json() for token in (APP_TOKEN, BOT_TOKEN))
    return row


@pytest.mark.parametrize("app_token, bot_token", [("", ""), (APP_TOKEN, ""), (" ", BOT_TOKEN)])
async def test_not_set_up_is_not_a_warning(context, monkeypatch, slack, app_token, bot_token):
    monkeypatch.setattr(settings, "slack_app_token", app_token)
    monkeypatch.setattr(settings, "slack_bot_token", bot_token)
    slack("off", ago=timedelta(days=1))
    row = await slack_row(context)
    assert (row.state, row.summary, row.evidence, row.fix) == ("pass", "Slack is not used", {}, None)


async def test_long_disconnect_warns(context, slack):
    for state in ("connecting", "off"):
        for ago, expected in ((timedelta(minutes=5, seconds=-1), "pass"), (timedelta(minutes=5), "warn")):
            slack(state, "no_connection", ago=ago)
            assert (await slack_row(context)).state == expected, (state, ago)


@pytest.mark.parametrize("code", ["invalid_auth", "account_inactive", "token_revoked", "not_allowed_token_type",
                                  "tokens_of_two_apps"])
async def test_refused_token_names_the_setting_not_its_value(context, slack, code):
    slack("refused", code)
    row = await slack_row(context)
    assert (row.state, row.evidence) == ("fail", {"code": code})
    assert "SLACK_APP_TOKEN" in row.fix.text and "SLACK_BOT_TOKEN" in row.fix.text
    assert ("one Slack app" in row.fix.text) == ("different apps" in row.summary) == (code == "tokens_of_two_apps")


async def test_an_exported_token_fails(context, monkeypatch):
    """load_settings empties both settings then, so this must not look like "not used"."""
    monkeypatch.setattr(settings, "slack_app_token", "")
    monkeypatch.setattr(settings, "slack_bot_token", "")
    monkeypatch.setattr(settings, "_exported_slack_names", ("SLACK_BOT_TOKEN",))
    row = await slack_row(context)
    assert (row.state, row.evidence) == ("fail", {"variables": "SLACK_BOT_TOKEN"})
    assert "backend/.env" in row.fix.text


SINCE = {"not_connected_since": "2026-12-27T11:58:00Z"}


@pytest.mark.parametrize("report, state, summary, evidence", [
    (None, "unknown", "No status of the Slack connection yet. Only the running controller has one.", {}),
    (("connected",), "pass", "Slack is connected", {}),
    (("connected", "app_not_confirmed"), "pass", "Slack is connected", {"code": "app_not_confirmed"}),
    (("connecting",), "pass", "Slack is not connected yet. After 5 minutes this is a warning.", SINCE),
    (("off", "connection_lost"), "pass", "Slack is not connected yet. After 5 minutes this is a warning.",
     SINCE | {"code": "connection_lost"}),
])
async def test_rendered_result_of_each_state(context, slack, report, state, summary, evidence):
    if report:
        slack(*report, ago=timedelta(minutes=2))
    row = await slack_row(context)
    assert (row.state, row.summary, row.evidence, row.fix) == (state, summary, evidence, None)


async def supervisor(sessions, provider, **columns):
    """The Supervisor of the fixture's two linked chats."""
    async with sessions.begin() as db:
        db.add(AgentTeamPreset(id=1, name="Team"))
        await db.flush()
        db.add(TeamGithubScope(id=1, preset_id=1, repo_owner="o", repo_name="r", repo_path="/r"))
        await db.flush()
        db.add(SupervisorSession(**{"actor_id": ACTOR, "owner_user_id": 1, "preset_id": 1, "scope_id": 1,
                                    "provider": provider, "state": "running", **columns}))


async def harness_rows(context, sessions):
    context.session_factory = sessions
    rows = await run_checks(context, ids={"channels.harness"})
    assert {(row.area, row.severity) for row in rows} == {("channels", "recommended")}
    return [(row.state, row.subject, row.evidence) for row in rows]


async def test_unsupported_harness_warns(context, sessions):
    await supervisor(sessions, "copilot-cli")
    assert await harness_rows(context, sessions) == [("warn", f"supervisor:{ACTOR}", {"harness": "copilot-cli"})]
    async with sessions.begin() as db:  # one chat is enough
        await db.execute(update(ConversationLink).where(ConversationLink.id == 1).values(removed_at=datetime.utcnow()))
    assert [row[0] for row in await harness_rows(context, sessions)] == ["warn"]
    async with sessions.begin() as db:
        await db.execute(update(ConversationLink).values(removed_at=datetime.utcnow()))
    assert await harness_rows(context, sessions) == [("pass", None, {})]


@pytest.mark.parametrize("provider, columns", [
    ("claude-code", {}), ("codex-cli", {}), ("copilot-cli", {"state": "stopping"}),
    ("copilot-cli", {"state": "stopped", "ended_at": datetime(2026, 12, 27)}),
])
async def test_a_supported_or_ended_supervisor_does_not_warn(context, sessions, provider, columns):
    await supervisor(sessions, provider, **columns)
    assert await harness_rows(context, sessions) == [("pass", None, {})]


async def test_without_a_database_the_harness_is_unknown(context):
    assert [row.state for row in await run_checks(context, ids={"channels.harness"})] == ["unknown"]


async def test_any_user_sees_whether_a_channel_is_connected(sessions, monkeypatch, slack):
    async def seen(caller):
        answer = await caller.get(CHANNELS)
        assert (answer.status_code, answer.headers["cache-control"]) == (200, "no-store"), answer.text
        [row] = answer.json()
        assert row.keys() == {"channel", "set_up", "connected"} and row["channel"] == "slack"
        return row["set_up"], row["connected"]

    with callers.gated_app(sessions) as app:
        async with callers.anonymous(app) as nobody:
            assert (await nobody.get(CHANNELS)).status_code == 401
        async with sessions() as db, callers.member(app, db) as member:
            assert await seen(member) == (True, False)
            for state, connected in (("connecting", False), ("connected", True), ("refused", False), ("off", False)):
                slack(state)
                assert await seen(member) == (True, connected), state
            slack("connected")
            monkeypatch.setattr(settings, "slack_bot_token", "")
            assert await seen(member) == (False, False)
