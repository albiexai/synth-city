"""#1260: asking the Leader, the Supervisor or a verifier about a campaign, by Agent Mail (design §6).

An ask references an immutable snapshot version: a ``campaign_snapshots`` row, ``ask`` purpose for a live campaign, the
latest ``final`` row for a frozen one (#1244). There is no ask table. The request is a Mail message that carries the
version id; the reply is the answer in its thread, shown with the request's version id. One open request per agent per
campaign: the delivery key ``campaign-ask:CAMPAIGN:AGENT:N`` is unique, so two callers for the same N cannot both win.

An ask is stale when the current version id differs from the referenced one. ``metrics_unchanged`` says whether the
numbers are the same anyway; it never hides staleness. A reading that cannot be made is unknown with a reason.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    AgentTeamPreset,
    AgentTeamSlot,
    Campaign,
    CampaignFinishRun,
    CampaignPaceRequest,
    CampaignSnapshot,
    MailExternalActor,
    MailMessage,
    MailTeamMember,
    TeamGithubScope,
)
from app.models.schemas import (
    CampaignAskLesson,
    CampaignAskReply,
    CampaignAskView,
    MailMessageCreate,
)
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.agent_mail_service import MailDeliveryIntegrityError, agent_mail_service
from app.services.operations_health_service import record_uncovered_notice

logger = logging.getLogger(__name__)

KEY_PREFIX = "campaign-ask:"
LESSON_KEY_PREFIX = "campaign-ask-lesson:"
ROLE_QUESTIONS = {
    "leader": ("Coordination and flow: what did the queue, the assignments and the decisions do, and what held items "
               "up? Answer from the snapshot's numbers."),
    "supervisor": ("The factory and the process: hand merges, quotas and rate limits, merge gates and effects "
                   "across teams. Answer from the snapshot's numbers."),
    "verifier": ("Quality and rework: what was wrong in submissions, why items needed more rounds (missing tests, "
                 "unclear acceptance, scope drift, item size, builder or model patterns), and what would have "
                 "prevented it. Answer from the snapshot's numbers."),
}
LEADER_FINISH_QUESTION = (
    "Use your own records for this campaign, including plan approvals and rejections, assignments and "
    "reassignments, splits, scope amendments, and escalations to the Director or Supervisor. "
    "The snapshot numbers are context.\n\n"
    "1. Which plans did you send back, and why?\n"
    "2. Which items did you reassign or split, and what triggered each change?\n"
    "3. Where did you wait on the Director or Supervisor, and what decision would have removed the wait?\n"
    "4. What one change to the charter or team setup would have saved the most time? Give the item numbers as evidence.\n\n"
    'Cite an item number or PR number for every claim. Say "not recorded" when the evidence is missing.'
)
VERIFIER_WARNING = ("This request takes the verifier from review. Review is often the busiest lane. Ask a verifier "
                    "in a live campaign only when you need the answer now.")
DEFAULT_VERIFIER_ROLES = frozenset({"verifier"})


class AskError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail or code


class PinnedCampaignSnapshot(BaseModel):
    snapshot_version_id: int
    snapshot_version: int
    calculation_version: str
    cutoff: str
    snapshot: dict[str, Any]


async def _verifier_roles(db, preset_id: int) -> frozenset[str]:
    roles = set(DEFAULT_VERIFIER_ROLES)
    for configured in await db.scalars(select(TeamGithubScope.verifier_roles).where(TeamGithubScope.preset_id == preset_id)):
        roles.update(str(role).strip().lower() for role in configured or [])
    return frozenset(roles)


async def _agent(db, preset: AgentTeamPreset, role: str, member_id: int | None):
    """The asked agent as (agent key, label, member id or None, supervisor actor id or None)."""
    if role == "supervisor":
        actor = await db.get(MailExternalActor, preset.supervisor_actor_id) if preset.supervisor_actor_id else None
        if actor is None:
            raise AskError("campaign_ask_role_unavailable", "The team has no Supervisor binding.")
        return f"supervisor:{actor.id}", actor.display_name, None, actor.id
    if role == "leader":
        query = select(MailTeamMember).where(MailTeamMember.team_preset_id == preset.id,
                                             MailTeamMember.team_slot_id == preset.leader_slot_id)
    else:
        if member_id is None:
            raise AskError("campaign_ask_role_unavailable", "Name the verifier's member.")
        query = select(MailTeamMember).join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id).where(
            MailTeamMember.id == member_id, MailTeamMember.team_preset_id == preset.id,
            AgentTeamSlot.enabled.is_not(False))
    member = await db.scalar(query) if (role == "verifier" or preset.leader_slot_id is not None) else None
    if member is None:
        raise AskError("campaign_ask_role_unavailable", f"The team has no {role} to ask.")
    if role == "verifier":
        slot_role = await db.scalar(select(AgentTeamSlot.role).where(AgentTeamSlot.id == member.team_slot_id))
        if (slot_role or "").strip().lower() not in await _verifier_roles(db, preset.id):
            raise AskError("campaign_ask_role_unavailable", "That member is not a verifier.")
    return f"member:{member.id}", member.display_name, member.id, None


def _requests(campaign_id: int):
    return select(MailMessage).where(
        MailMessage.kind.in_(("context_request", "message")), MailMessage.thread_root_id.is_(None),
        MailMessage.sender_type == "system", MailMessage.delivery_key.startswith(KEY_PREFIX),
        MailMessage.indexed_payload_key("kind").as_string() == "campaign_ask",
        MailMessage.indexed_payload_key("campaign_id").as_integer() == campaign_id).order_by(MailMessage.id)


async def read_pinned_snapshot(db: AsyncSession, campaign_id: int, version_id: int) -> PinnedCampaignSnapshot:
    """Read an immutable snapshot referenced by a campaign ask or a sent pace summary request."""
    pin = await db.scalar(_requests(campaign_id).with_only_columns(MailMessage.payload).where(
        MailMessage.payload["snapshot_version_id"].as_integer() == version_id).limit(1))
    pace_pin = None
    if pin is None:
        pace_pin = await db.scalar(select(CampaignPaceRequest.snapshot_version).where(
            CampaignPaceRequest.campaign_id == campaign_id, CampaignPaceRequest.snapshot_id == version_id,
            CampaignPaceRequest.mail_root_id.is_not(None)).limit(1))
        if pace_pin is None:
            raise AskError("campaign_ask_pin_not_found", "No ask in this campaign references this snapshot version.")

    unavailable = AskError("campaign_ask_snapshot_unavailable", "The snapshot stored for this ask is unavailable.")
    try:
        stored = await db.scalar(select(CampaignSnapshot).where(
            CampaignSnapshot.id == version_id, CampaignSnapshot.campaign_id == campaign_id))
        if stored is None:
            raise unavailable
        snapshot = snapshots.Snapshot.model_validate(stored.payload)
    except (json.JSONDecodeError, ValidationError):
        raise unavailable from None
    cutoff = stored.payload["as_of"]
    expected_version = pin["snapshot_version"] if pin is not None and "snapshot_version" in pin else pace_pin
    recorded_calculation = pin.get("calculation_version") if pin is not None else stored.calculation_version
    if (snapshot.campaign_id != campaign_id or stored.version != expected_version
            or snapshot.calculation_version != stored.calculation_version
            or stored.calculation_version != recorded_calculation or not isinstance(cutoff, str)):
        raise unavailable

    return PinnedCampaignSnapshot(snapshot_version_id=stored.id, snapshot_version=stored.version,
                                  calculation_version=stored.calculation_version, cutoff=cutoff,
                                  snapshot=stored.payload)


async def _thread(db, request: MailMessage) -> list[MailMessage]:
    return list((await db.scalars(select(MailMessage).where(MailMessage.thread_root_id == request.id)
                                  .order_by(MailMessage.id))).all())


def _valid_reply(request: MailMessage, thread: list[MailMessage]) -> MailMessage | None:
    """The first reply that the asked agent made: a member's answer, or the bound Supervisor's message. Mail stores
    the request's version id on the reply when it saves it (V1 review 128); a reply without it is not counted."""
    payload = request.payload
    for message in thread:
        if (message.payload or {}).get("snapshot_version_id") != payload["snapshot_version_id"]:
            continue
        if payload["role"] == "supervisor":
            if message.sender_actor_id == payload["supervisor_actor_id"] and message.kind == "message" \
                    and (message.payload or {}).get("kind") != "campaign_ask_lesson":
                return message
        elif message.kind == "answer" and message.sender_member_id == request.recipient_member_id:
            return message
    return None


def _key_number(request: MailMessage) -> int:
    return int((request.delivery_key or "").rsplit(":", 1)[-1])


def _seconds(value) -> str:
    return "unknown" if value is None else f"{round(value)} s"


def _review_lines(payload: dict) -> list[str]:
    """The recorded review and rework measures of a snapshot, each with its sample count and coverage. Review time is
    the time went in the review stage; rework is the attempts beyond the first for each item, and the changes-required
    verdicts, which are most of this factory's rework: a new head inside one attempt (#1565 audit A2). Nothing
    recorded is unknown, never zero."""
    went = payload.get("time_went")
    if not went:
        return ["- Review time: not recorded in this version", "- Rework: not recorded in this version"]
    stages = [row for row in went.get("stages") or [] if row.get("stage") == "review"]
    coverage = (went.get("group_coverage") or {}).get("process") or went.get("coverage")
    if stages:
        share = sum(row.get("share_seconds") or 0 for row in stages)
        wall = sum(row.get("wall_seconds") or 0 for row in stages)
        samples = sum(row.get("attempts") or 0 for row in stages)
        lines = [f"- Review time: {_seconds(share)} of item time, {_seconds(wall)} of its own time "
                 f"(coverage {coverage}, {samples} samples)"]
    else:
        lines = [f"- Review time: unknown, no review recorded (coverage {coverage}, 0 samples)"]
    items, attempts = went.get("items") or 0, went.get("attempts") or 0
    if attempts:
        lines.append(f"- Rework: {max(attempts - items, 0)} attempts beyond the first, {attempts} attempts over "
                     f"{items} items (coverage {went.get('coverage')}, {went.get('unknown_items')} items unknown)")
    else:
        lines.append(f"- Rework: unknown, no attempt recorded (coverage {went.get('coverage')}, 0 samples)")
    verdicts = went.get("changes_required")
    if verdicts is None:
        lines.append("- Changes-required verdicts: not recorded in this version")
    else:
        lines.append(f"- Changes-required verdicts: {verdicts} on {items} items, head and revision reviews "
                     f"(coverage {coverage})")
    return lines


def _flow_lines(payload: dict) -> list[str]:
    """#1565 audit A1: item time per size band, the time-went split and hand merges, with their counts and coverage.
    A section an older version lacks says so."""
    item_time, went = payload.get("item_time"), payload.get("time_went")
    hand = (payload.get("friction") or {}).get("hand_merges")
    lines = []
    if not item_time:
        lines.append("- Item time: not recorded in this version")
    else:
        bands = [f"{row['band']} lines median {_seconds(row.get('median_seconds'))}, p85 "
                 f"{_seconds(row.get('p85_seconds'))}, {row.get('timed')} of {row.get('items')} timed"
                 for row in item_time.get("bands") or [] if row.get("items")]
        lines.append(f"- Item time (first dispatch to merge): {'; '.join(bands) or 'no merged item'} "
                     f"(coverage {item_time.get('coverage')})")
    total = (went or {}).get("total_seconds")
    if not total:
        lines.append("- Where the time went: unknown, no attempt time recorded")
    else:
        parts = [f"{group} {_share((went.get('groups') or {}).get(group), total)}" for group in ("waiting", "process",
                                                                                                "active")]
        parts.append(f"unaccounted {_share(went.get('unaccounted_seconds'), total)}")
        lines.append(f"- Where the time went: {', '.join(parts)} of {_seconds(total)} "
                     f"(coverage {went.get('coverage')})")
    if not hand:
        lines.append("- Hand merges: not recorded in this version")
    else:
        value = "unknown" if hand.get("value") is None else f"{round(hand['value'])}"
        lines.append(f"- Hand merges: {value} of {hand.get('sample_count')} classified merges "
                     f"(coverage {hand.get('coverage')}, {hand.get('unknown_count') or 0} unknown)")
    return lines


def _share(value, total) -> str:
    return "unknown" if value is None else f"{round(100 * value / total)}%"


def _numbers(payload: dict, role: str) -> str:
    lines = []
    if role == "verifier":  # the review and rework numbers first
        lines += _review_lines(payload)
    for metric in payload.get("metrics") or []:
        value = "unknown" if metric.get("value") is None else f"{metric['value']} {metric.get('counting_unit') or ''}".strip()
        lines.append(f"- {metric.get('name')}: {value} (coverage {metric.get('coverage')}, "
                     f"{metric.get('sample_count')} samples)")
    if payload.get("metrics"):
        lines += _flow_lines(payload)
    return "\n".join(lines) or "- No numbers are recorded yet."


def page_link(campaign_id: int, version_id: int) -> str:
    """The campaign page at the version: the immutable id travels with the link (the UI reads ``version``)."""
    return f"/insights/retrospectives/{campaign_id}?version={version_id}"


async def _send_ask(db, preset_id, version, role, agent_key, member, supervisor, number, director_question=None,
                    *, finish=False):
    campaign_id = version.campaign_id
    payload = {"kind": "campaign_ask", "campaign_id": campaign_id, "snapshot_version_id": version.id,
               "snapshot_version": version.version, "calculation_version": version.calculation_version, "role": role,
               "agent_key": agent_key, "request_token": uuid.uuid4().hex}
    question = LEADER_FINISH_QUESTION if finish and role == "leader" else ROLE_QUESTIONS[role]
    body = (f"**Campaign {campaign_id}: a question for you ({role}).**\n\n"
            f"Snapshot version {version.id}, calculated up to {version.payload.get('as_of')}. "
            f"Page: {page_link(campaign_id, version.id)}\n\n**Key numbers**\n{_numbers(version.payload, role)}\n\n"
            f"**Question**\n{question}")
    if director_question:
        body += f"\n\n**The Director also asks**\n{director_question}"
    key = f"{KEY_PREFIX}{campaign_id}:{agent_key}:{number}"
    subject = f"Campaign {campaign_id}: a question"
    if role == "supervisor":
        # This exact payload is recognized by the bound Supervisor's inbox and reply path.
        payload["supervisor_actor_id"] = supervisor
        row = MailMessage(kind="context_request" if finish else "message", sender_type="system",
                          audience_type="team_preset", audience_id=str(preset_id),
                          subject=subject, body_markdown=body, payload=payload, delivery_key=key,
                          request_status="pending" if finish else None)
        async with db.begin_nested():
            db.add(row)
            await db.flush()
        return row.id
    request = MailMessageCreate(kind="context_request", subject=subject, recipient_member_id=member,
                                body_markdown=body, payload=payload)
    return (await agent_mail_service.send_message(db, request, delivery_key=key, auto_nudge=False, commit=False)).id


async def send_finish_batch(db, preset_id: int, version: CampaignSnapshot) -> tuple[list[int], dict[int, int]]:
    """Send the final questions inside the caller's reserved campaign transaction. Also gives each member's message."""
    preset = await db.get(AgentTeamPreset, preset_id)
    roles = await _verifier_roles(db, preset_id)
    members = (await db.execute(select(MailTeamMember.id, AgentTeamSlot.id, AgentTeamSlot.role)
        .join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
        .where(MailTeamMember.team_preset_id == preset_id, AgentTeamSlot.preset_id == preset_id,
               AgentTeamSlot.enabled.is_not(False))
        .order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()))).all()
    agents: dict[str, tuple[str, int | None, int | None]] = {}
    seen_slots = set()
    for member_id, slot_id, role in members:
        if slot_id in seen_slots:
            continue
        seen_slots.add(slot_id)
        if slot_id == preset.leader_slot_id:
            agents[f"member:{member_id}"] = ("leader", member_id, None)
        elif (role or "").strip().lower() in roles:
            agents[f"member:{member_id}"] = ("verifier", member_id, None)
    if preset.supervisor_actor_id is not None:
        agents[f"supervisor:{preset.supervisor_actor_id}"] = ("supervisor", None, preset.supervisor_actor_id)
    else:
        await record_uncovered_notice(db, preset.id, "campaign_finish_ask")

    earlier = list((await db.scalars(_requests(version.campaign_id))).all())
    request_ids, recipients = [], {}
    for key, (role, member, supervisor) in agents.items():
        prior = [root for root in earlier if root.payload.get("agent_key") == key]
        for root in prior:
            if await _unanswered(db, root):
                root.request_status = "superseded"
        number = max((_key_number(root) for root in prior), default=0) + 1
        request_ids.append(await _send_ask(db, preset_id, version, role, key, member, supervisor, number, finish=True))
        if member is not None:
            recipients[member] = request_ids[-1]
    return request_ids, recipients


async def _unanswered(db, root):
    return root.request_status != "superseded" and _valid_reply(root, await _thread(db, root)) is None


async def finish_replies(db, request_ids: list[int], *, seal: bool = False) -> list[int | None]:
    replies = []
    for request_id in request_ids:
        root = await db.get(MailMessage, request_id, populate_existing=True)
        reply = _valid_reply(root, await _thread(db, root)) if root is not None else None
        replies.append(reply.id if reply is not None else None)
        if seal and root is not None and reply is None:
            root.request_status = "superseded"
    return replies


async def finish_views(db, request_ids: list[int]) -> list[dict]:
    """#1530: who was asked at the finish and whether each answered, for the page. Read only: unlike finish_replies,
    it never seals a request or changes its status."""
    views = []
    for request_id in request_ids:
        root = await db.get(MailMessage, request_id)
        if root is None:
            continue
        payload = root.payload
        answered = _valid_reply(root, await _thread(db, root)) is not None
        status = "superseded" if root.request_status == "superseded" else "answered" if answered else "pending"
        # #1659 (DUP-07): the agent_key names the recipient member or the supervisor actor, as _label reads it
        views.append({"role": payload["role"], "name": await _label(db, payload), "answered": answered, "status": status})
    return views


async def frozen_lesson_mail(db, version: CampaignSnapshot, request_ids: list[int],
                             reply_ids: list[int | None], *, cutoff: datetime
                             ) -> tuple[list[snapshots.FrozenLessonSuggestion], list[snapshots.FrozenFinishView]]:
    """Capture recorded-only suggestions and only the verified, sealed views of this finish batch."""
    roots = {root.id: root for root in await db.scalars(_requests(version.campaign_id))}
    replies = {reply.id: reply for reply in await db.scalars(
        select(MailMessage).where(MailMessage.id.in_([reply_id for reply_id in reply_ids if reply_id is not None])))}
    views = []
    for request_id, reply_id in zip(request_ids, reply_ids, strict=True):
        root = roots.get(request_id)
        if root is None or root.payload["snapshot_version_id"] != version.id:
            continue
        reply = replies.get(reply_id) if reply_id is not None else None
        if reply is not None and (reply.thread_root_id != root.id or _valid_reply(root, [reply]) is None):
            reply = None
        views.append(snapshots.FrozenFinishView(
            request_id=request_id, role=root.payload["role"], agent_label=await _label(db, root.payload),
            status="received" if reply is not None else "not_received",
            body=reply.body_markdown if reply is not None else None))

    lessons = await db.scalars(
        select(MailMessage).where(
            MailMessage.thread_root_id.in_(list(roots)), MailMessage.sender_type == "system",
            MailMessage.delivery_key.startswith(LESSON_KEY_PREFIX), MailMessage.created_at <= cutoff,
            MailMessage.indexed_payload_key("kind").as_string() == "campaign_ask_lesson",
            MailMessage.indexed_payload_key("campaign_id").as_integer() == version.campaign_id,
        ).order_by(MailMessage.id))
    suggestions = [snapshots.FrozenLessonSuggestion(id=lesson.id, text=lesson.body_markdown) for lesson in lessons]
    return suggestions, views


async def create_ask(db, campaign: Campaign, *, role: str, member_id: int | None, client,
                     director_question: str | None = None, acknowledge_verifier_warning: bool = False) -> CampaignAskView:
    campaign_id, preset_id = campaign.id, campaign.preset_id
    # Take the write reservation first, so concurrent callers run one after the other (SQLite) and each reads what
    # the one before wrote. The unique delivery key below is the backstop on any database.
    await db.commit()
    try:
        await db.execute(update(Campaign).where(Campaign.id == campaign_id).values(team_context_key=Campaign.team_context_key))
    except OperationalError:
        await db.rollback()
        raise AskError("campaign_ask_open", "Another ask is being made. Read the asks and try again.") from None
    campaign = await db.get(Campaign, campaign_id)
    preset = await db.get(AgentTeamPreset, preset_id)
    if campaign is None or preset is None or await audit.current_context_key(
            db, "team", preset_id) != campaign.team_context_key:
        raise AskError("campaign_ask_not_available", "The campaign's team no longer exists.")
    frozen = await snapshots.latest(db, campaign_id)
    if frozen is None and campaign.status == "finished":
        raise AskError("campaign_ask_not_available", "The campaign has finished and has no frozen version to ask about.")
    agent_key, _, asked_member, supervisor_actor = await _agent(db, preset, role, member_id)
    if role == "verifier" and frozen is None and not acknowledge_verifier_warning:
        raise AskError("campaign_ask_verifier_warning", VERIFIER_WARNING)

    earlier = [r for r in (await db.scalars(_requests(campaign_id))).all() if r.payload.get("agent_key") == agent_key]
    for request in earlier:
        if await _unanswered(db, request):
            raise AskError("campaign_ask_open", "This agent has an open request in this campaign.")
    number = max((_key_number(r) for r in earlier), default=0) + 1

    version = frozen or await snapshots.ask_version(db, campaign, client)
    try:
        sent_id = await _send_ask(db, preset_id, version, role, agent_key, asked_member, supervisor_actor,
                                  number, director_question)
        await db.commit()
    except (MailDeliveryIntegrityError, IntegrityError):
        await db.rollback()
        raise AskError("campaign_ask_open", "This agent has an open request in this campaign.") from None
    except BaseException:
        await db.rollback()
        raise
    if asked_member is not None:
        try:
            await agent_mail_service.auto_nudge_members(db, {asked_member}, message_ids=[sent_id])
        except Exception:  # a missed wakeup never undoes the ask
            logger.warning("campaign ask %s: the wakeup failed", sent_id, exc_info=True)
    return (await _views(db, campaign, [await db.get(MailMessage, sent_id)], client))[0]


async def list_asks(db, campaign: Campaign, client=None, *, cache_membership: bool = False) -> list[CampaignAskView]:
    """Read every ask of the campaign and its reply from Mail, the ones that the finish or the freeze closed too (#1575).
    Polls can reuse a recent GitHub membership observation."""
    requests = (await db.scalars(_requests(campaign.id))).all()
    return await _views(db, campaign, list(requests), client, cache_membership=cache_membership)


async def _views(db, campaign: Campaign, requests: list[MailMessage], client=None, *,
                 cache_membership: bool = False) -> list[CampaignAskView]:
    current, current_reason = (
        await snapshots.current_version(db, campaign, client, cache_membership=cache_membership)
        if requests else (None, None))
    views = []
    # The finish requests are the ones that the campaign's finish run lists. An ask made before the finish has no such mark.
    run = await db.get(CampaignFinishRun, campaign.id) if requests else None
    finish_ids = set(run.request_ids) if run is not None else set()
    for request in requests:
        payload = request.payload
        thread = await _thread(db, request)
        reply = _valid_reply(request, thread)
        lesson = next((m for m in thread if (m.payload or {}).get("kind") == "campaign_ask_lesson"), None)
        referenced = await db.get(CampaignSnapshot, payload["snapshot_version_id"])
        unknown = current_reason or ("version_missing" if referenced is None else
                                     "no_fingerprint" if referenced.purpose == snapshots.ASK
                                     and referenced.fingerprint is None else None)
        changed = None if unknown else (current.id if current is not None else None) != referenced.id
        same = None if unknown or current is None else (
            snapshots.metrics_digest(current.payload) == snapshots.metrics_digest(referenced.payload))
        question = request.body_markdown.partition("**The Director also asks**\n")[2] or None
        views.append(CampaignAskView(
            id=request.id, campaign_id=campaign.id, role=payload["role"], agent_key=payload["agent_key"],
            agent_label=payload["agent_key"] if referenced is None else await _label(db, payload),
            status="superseded" if request.request_status == "superseded" else "answered" if reply is not None else "open",
            kind="finish" if request.id in finish_ids else "director", role_question=_role_question(request.body_markdown),
            director_question=question,
            created_at=request.created_at, referenced_version_id=payload["snapshot_version_id"],
            page_link=page_link(campaign.id, payload["snapshot_version_id"]),
            referenced_version=payload["snapshot_version"], calculation_version=payload["calculation_version"],
            current_version_id=None if unknown or current is None else current.id,
            version_changed=changed, stale=changed, metrics_unchanged=same,
            state="unknown" if unknown else "known", unknown_reason=unknown,
            reply=None if reply is None else CampaignAskReply(
                id=reply.id, body=reply.body_markdown, created_at=reply.created_at,
                snapshot_version_id=reply.payload["snapshot_version_id"]),
            lesson=None if lesson is None else CampaignAskLesson(
                id=lesson.id, text=lesson.body_markdown, created_at=lesson.created_at,
                snapshot_version_id=payload["snapshot_version_id"])))
    return views


def _role_question(body: str) -> str | None:
    """The standard question that the request stored, and nothing else of its body (#1575). The Director's own text is
    appended after it, so the first heading is the standard one. An older body without the heading gives None."""
    _, found, rest = body.partition("**Question**\n")
    question = rest.partition("\n\n**The Director also asks**\n")[0].strip() if found else ""
    return question or None


async def _label(db, payload: dict) -> str:
    kind, _, ident = payload["agent_key"].partition(":")
    if kind == "supervisor":
        actor = await db.get(MailExternalActor, int(ident))
        return actor.display_name if actor is not None else payload["agent_key"]
    member = await db.get(MailTeamMember, int(ident))
    return member.display_name if member is not None else payload["agent_key"]


async def record_lesson(db, campaign: Campaign, request_id: int, *, text: str, actor: dict, client=None) -> CampaignAskView:
    """Record the Director's diagnosis from an answered ask, once. It is a message in the ask's thread."""
    campaign_id = campaign.id
    request = await db.get(MailMessage, request_id)
    if request is None or request.thread_root_id is not None or request.request_status == "superseded" \
            or (request.payload or {}).get("kind") != "campaign_ask" \
            or request.payload.get("campaign_id") != campaign_id:
        raise AskError("campaign_ask_not_found", "No such ask in this campaign.")
    thread = await _thread(db, request)
    if _valid_reply(request, thread) is None:
        raise AskError("campaign_ask_not_answered", "Record a lesson after the agent has answered.")
    if any((m.payload or {}).get("kind") == "campaign_ask_lesson" for m in thread):
        raise AskError("campaign_ask_lesson_recorded", "A lesson is already recorded for this ask.")
    payload = {"kind": "campaign_ask_lesson", "campaign_id": campaign_id, "request_id": request_id,
               "snapshot_version_id": request.payload["snapshot_version_id"], "recorded_by": actor["actor_kind"]}
    try:
        async with db.begin_nested():
            db.add(MailMessage(kind="message", sender_type="system", thread_root_id=request_id,
                               audience_type=request.audience_type, audience_id=request.audience_id,
                               body_markdown=text, payload=payload, delivery_key=f"{LESSON_KEY_PREFIX}{request_id}"))
            await db.flush()
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AskError("campaign_ask_lesson_recorded", "A lesson is already recorded for this ask.") from None
    # #1659 (SIMP-05): only this ask's view, from the row as committed; the request loaded before the commit is expired
    return (await _views(db, campaign, [await db.get(MailMessage, request_id)], client))[0]

