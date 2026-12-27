"""Do the chat channels work, and can the linked Supervisors receive chat? (v4.7, #2761)

The Slack check sends nothing to Slack. It reads the last report of the connection in this process. Another process,
such as `synth-city doctor`, has none and says so.
"""
from __future__ import annotations

from datetime import UTC, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import slack_set_up
from app.models.database import ConversationLink, SupervisorSession
from app.services.conversation import channels
from app.services.installation.engine import CheckContext, Fix
from app.services.supervisor_sessions.chat_screen import CHAT_HARNESSES

from . import DATABASE_UNAVAILABLE, RECOMMENDED, MachineCheck, Reading, read_database

RECONNECT_GRACE = timedelta(minutes=5)


def _info(text: str) -> Fix:
    return Fix(kind="info", text=text)


_EXPORTED = _info(
    "Remove the listed variables from the controller environment, then replace these tokens in Slack. Keep both tokens "
    "only in backend/.env, and restart the controller.")
_REFUSED = _info(
    "Check SLACK_APP_TOKEN and SLACK_BOT_TOKEN in backend/.env against the Slack app. Then restart the controller.")
_TWO_APPS = _info(
    "Set SLACK_APP_TOKEN and SLACK_BOT_TOKEN in backend/.env to the two tokens of one Slack app. Then restart the "
    "controller.")
_NOT_CONNECTED = _info(
    "Check that the controller can reach slack.com. If the code names a scope or a permission, change the Slack app.")
_HARNESS = _info(
    f"Start this Supervisor in a harness that can receive chat ({', '.join(sorted(CHAT_HARNESSES))}), or remove its "
    "linked chats.")


async def _slack(ctx: CheckContext) -> Reading:
    if ctx.settings.exported_slack_names:  # they are taken out of the settings, so this comes before "not used"
        return Reading("fail", "Slack is off: one of its tokens is exported",
                       {"variables": ", ".join(ctx.settings.exported_slack_names)}, _EXPORTED)
    if not slack_set_up(ctx.settings):
        return Reading("pass", "Slack is not used")
    status = channels.status("slack")
    if status is None:
        return Reading("unknown", "No status of the Slack connection yet. Only the running controller has one.")
    evidence = {"code": status.last_error_code} if status.last_error_code else {}
    if status.state == "connected":
        return Reading("pass", "Slack is connected", evidence)
    if status.state == "refused":
        if status.last_error_code == "tokens_of_two_apps":
            return Reading("fail", "Slack is off: its two tokens belong to different apps", evidence, _TWO_APPS)
        return Reading("fail", "Slack is off: Slack refused a token", evidence, _REFUSED)
    evidence["not_connected_since"] = f"{status.since.isoformat(timespec='seconds')}Z"
    if ctx.now - status.since.replace(tzinfo=UTC) < RECONNECT_GRACE:
        return Reading("pass", "Slack is not connected yet. After 5 minutes this is a warning.", evidence)
    return Reading("warn", "Slack is not connected", evidence, _NOT_CONNECTED)


async def _linked_supervisors(db: AsyncSession) -> list[tuple[int, str]]:
    session, link = SupervisorSession, ConversationLink
    rows = await db.execute(
        select(session.actor_id, session.provider).join(link, link.actor_id == session.actor_id)
        .where(session.state == "running", session.ended_at.is_(None), link.removed_at.is_(None))
        .distinct().order_by(session.actor_id))
    return [(actor_id, provider) for actor_id, provider in rows]


async def _harness(ctx: CheckContext) -> Reading | list[Reading]:
    linked = await read_database(ctx, _linked_supervisors)
    if linked is None:
        return Reading("unknown", DATABASE_UNAVAILABLE)
    return [
        Reading("warn", "The harness of this Supervisor cannot receive chat messages", {"harness": provider}, _HARNESS,
                f"supervisor:{actor_id}")
        for actor_id, provider in linked if provider not in CHAT_HARNESSES
    ] or Reading("pass", "No running Supervisor with a linked chat uses a harness without chat")


CHECKS = (
    MachineCheck("channels.slack", _slack, required_modes=RECOMMENDED),
    MachineCheck("channels.harness", _harness, required_modes=RECOMMENDED),
)
