"""Delivery and exact-snapshot acceptance for the campaign pace summary."""
from datetime import UTC, datetime, timedelta
import logging

from sqlalchemy import or_, select, update

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, Campaign, CampaignPaceRequest, CampaignSnapshot, MailExternalActor, MailMessage,
    MailTeamMember,
)
from app.models.schemas import MailMessageCreate
from app.services import factory_audit_service as audit
from app.services.agent_mail_service import ActorCredentialChanged, agent_mail_service
from app.services.campaign_pace_catalog import ANCHORS, Submission, figure_failures, quotable_figures
from app.services.operations_health_service import record_uncovered_notice
from app.services.supervisor_ownership import teams_acting

logger = logging.getLogger(__name__)
MAIL_KIND = "campaign_pace_summary"
MAIL_PREFIX = "campaign-pace-summary:"
REQUEST_TIME = timedelta(hours=24)


class PaceError(Exception):
    def __init__(self, code: str, status: int = 409, failures: list[dict] | None = None):
        super().__init__(code)
        self.code, self.status, self.failures = code, status, failures

    def detail(self):
        return {"code": self.code, **({"figures": self.failures} if self.failures is not None else {})}


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def enqueue(db, snapshot: CampaignSnapshot):
    """Stage delivery in the same transaction that publishes final version one."""
    db.add(CampaignPaceRequest(campaign_id=snapshot.campaign_id, snapshot_id=snapshot.id,
                               snapshot_version=snapshot.version, status="due"))


async def _reserve(db, campaign_id):
    # Serialize Ask, poll delivery, expiry, and submission. Reserve before reading their shared state.
    await db.execute(update(Campaign).where(Campaign.id == campaign_id)
                     .values(team_context_key=Campaign.team_context_key).execution_options(synchronize_session=False))


async def _leader(db, preset):
    return await db.scalar(
        select(MailTeamMember).join(AgentTeamSlot, AgentTeamSlot.id == MailTeamMember.team_slot_id)
        .where(MailTeamMember.team_preset_id == preset.id, AgentTeamSlot.preset_id == preset.id,
               AgentTeamSlot.id == preset.leader_slot_id, AgentTeamSlot.enabled.is_not(False))
        .order_by(MailTeamMember.updated_at.desc(), MailTeamMember.id.desc()).limit(1)
    )


async def _team(db, campaign):
    preset = await db.get(AgentTeamPreset, campaign.preset_id)
    if preset is None or await audit.current_context_key(db, "team", preset.id) != campaign.team_context_key:
        return None
    return preset


async def _author(db, campaign, *, record_gap=False):
    preset = await _team(db, campaign)
    if preset is None:
        return None
    if preset.supervisor_actor_id is not None:
        actor = await db.get(MailExternalActor, preset.supervisor_actor_id)
        return ("supervisor", actor.display_name, None, None, actor.id) if actor else None
    leader = await _leader(db, preset)
    if leader:
        return "leader", leader.display_name, leader.id, leader.team_slot_id, None
    if record_gap:
        await record_uncovered_notice(db, preset.id, "campaign_pace_request")
    return None


def _frozen(campaign_id, snapshot_id=None):
    query = select(CampaignSnapshot).where(CampaignSnapshot.campaign_id == campaign_id,
                                           CampaignSnapshot.purpose == "final", CampaignSnapshot.version > 0)
    if snapshot_id is not None:
        return query.where(CampaignSnapshot.id == snapshot_id)
    return query.order_by(CampaignSnapshot.version.desc()).limit(1)


def _request_body(campaign, version, figures):
    lines = []
    for path, figure in figures.items():
        value = "unknown" if figure.value is None else f"{figure.value} {figure.unit}"
        samples = "" if figure.sample_count is None else f", n={figure.sample_count}"
        lines.append(f"- `{path}` = {value} ({figure.coverage}{samples})")
    return (
        f"Write the pace summary for campaign {campaign.id} ({campaign.selector}), pinned to snapshot version "
        f"{version.version}. Read /insights/retrospectives/{campaign.id}?version={version.id}.\n\n"
        "Write 5 to 10 short findings, most important first. Quote at least one path, value and unit per finding. "
        "Disclose partial coverage. Give your reading in Markdown and link to a detail section where helpful. "
        "Never invent a figure or quote an unknown. Quote each input to any calculation you give in prose.\n\n"
        "Submit with synth_city_submit_campaign_summary using request_id from this Mail root, snapshot_version, "
        "and findings. For converted figures, seconds can be minutes or hours and fractions can be percent. "
        "Use decimal strings to preserve the precision you wrote.\n\n"
        f"Detail anchors: {', '.join(sorted(ANCHORS))}.\n\n"
        "Quotable figures\n" + ("\n".join(lines) or "(None recorded.)")
    )


async def _deliver(db, row, campaign, version, author, now):
    role, label, member, slot, actor = author
    payload = {"kind": MAIL_KIND, "campaign_id": campaign.id, "snapshot_version_id": version.id,
               "snapshot_version": version.version}
    key = f"{MAIL_PREFIX}{row.id}"
    subject = f"Campaign {campaign.id}: pace summary requested"
    body = _request_body(campaign, version, quotable_figures(version.payload))
    if actor is not None:
        root = MailMessage(kind="context_request", sender_type="system", audience_type="team_preset",
                           audience_id=str(campaign.preset_id), subject=subject, body_markdown=body, delivery_key=key,
                           request_status="pending", payload=payload | {"supervisor_actor_id": actor})
        db.add(root)
        await db.flush()
    else:
        message = MailMessageCreate(kind="context_request", subject=subject, recipient_member_id=member,
                                    body_markdown=body, payload=payload)
        root = await agent_mail_service.send_message(db, message, delivery_key=key, auto_nudge=False, commit=False)
    row.status, row.sent_at, row.mail_root_id = "open", now, root.id
    row.author_role, row.author_label = role, label
    row.author_member_id, row.author_slot_id, row.author_actor_id = member, slot, actor
    return member, root.id


async def _close(db, row, mail_status="superseded"):
    row.status = "closed"
    if row.mail_root_id is not None:
        await db.execute(update(MailMessage).where(MailMessage.id == row.mail_root_id).values(request_status=mail_status))


async def _nudge(db, member, message_id):
    if member is not None:
        try:
            await agent_mail_service.auto_nudge_members(db, {member}, message_ids=[message_id])
        except Exception as error:
            logger.warning("Pace summary wake failed (%s)", type(error).__name__)


async def poll_once(sessions, *, now=None):
    now = now or _now()
    async with sessions() as db:
        ids = (await db.execute(select(CampaignPaceRequest.id, CampaignPaceRequest.campaign_id).where(
            or_(CampaignPaceRequest.status == "due", (CampaignPaceRequest.status == "open")
                & (CampaignPaceRequest.sent_at <= now - REQUEST_TIME))
        ).order_by(CampaignPaceRequest.id))).all()
    failures = 0
    for row_id, campaign_id in ids:
        try:
            async with sessions() as db:
                wake = None, None
                async with db.begin():
                    await _reserve(db, campaign_id)
                    row = await db.get(CampaignPaceRequest, row_id)
                    if row is not None and row.status == "due":
                        campaign = await db.get(Campaign, campaign_id)
                        version = await db.scalar(_frozen(campaign_id, row.snapshot_id))
                        author = None
                        if campaign and version and campaign.status == "finished":
                            author = await _author(db, campaign, record_gap=True)
                        if author:
                            wake = await _deliver(db, row, campaign, version, author, now)
                        else:
                            row.status = "no_author"
                    elif row is not None and row.status == "open" and row.sent_at <= now - REQUEST_TIME:
                        await _close(db, row)
                await _nudge(db, *wake)
        except Exception as error:
            failures += 1
            logger.warning("Pace summary poll failed for campaign %s (%s)", campaign_id, type(error).__name__)
    return failures


async def ask_again(db, campaign_id, *, now=None):
    now = now or _now()
    await db.commit()
    async with db.begin():
        await _reserve(db, campaign_id)
        campaign = await db.get(Campaign, campaign_id)
        if campaign is None:
            raise PaceError("campaign_not_found", 404)
        version = await db.scalar(_frozen(campaign_id))
        if campaign.status != "finished" or version is None:
            raise PaceError("campaign_summary_not_frozen")
        author = await _author(db, campaign)
        if author is None:
            raise PaceError("campaign_ask_role_unavailable", 404)
        pending = await db.scalar(select(CampaignPaceRequest).where(
            CampaignPaceRequest.campaign_id == campaign_id, CampaignPaceRequest.status.in_(("due", "open"))))
        if pending is not None:
            await _close(db, pending)
            await db.flush()
        row = CampaignPaceRequest(campaign_id=campaign_id, snapshot_id=version.id, snapshot_version=version.version,
                                  status="due")
        db.add(row)
        await db.flush()
        wake = await _deliver(db, row, campaign, version, author, now)
    await _nudge(db, *wake)
    return await read(db, campaign_id, now=now)


def _labels(figures):
    """The catalog's label of each figure (#2037). A path the catalog does not have keeps its path in ``_summary``."""
    return {path: figure.label for path, figure in figures.items()}


def _summary(row, latest, labels):
    return {"snapshot_version_id": row.snapshot_id, "snapshot_version": row.snapshot_version,
            "author_role": row.author_role, "author_label": row.author_label,
            "findings": [finding | {"figures": [figure | {"label": labels.get(figure["path"], figure["path"])} for figure in finding["figures"]]}
                         for finding in row.findings], "created_at": row.answered_at.replace(tzinfo=UTC).isoformat(),
            "stale": latest is not None and latest.version > row.snapshot_version}


def _raw_findings(findings):
    return [finding | {"figures": [{key: figure[key] for key in ("path", "value", "unit")}
                                  for figure in finding["figures"]]} for finding in findings]


async def submit(db, request_id, request: Submission, *, session=None, actor_id=None, credential=None, now=None):
    now = now or _now()
    # The authentication dependencies may already have read the caller in this session.
    campaign_id = select(CampaignPaceRequest.campaign_id).where(
        CampaignPaceRequest.mail_root_id == request_id).scalar_subquery()
    await _reserve(db, campaign_id)
    row = await db.scalar(select(CampaignPaceRequest).where(CampaignPaceRequest.mail_root_id == request_id)
                          .execution_options(populate_existing=True))
    if row is None:
        raise PaceError("campaign_summary_request_not_found", 404)
    if row.status not in {"open", "answered"} or row.status == "open" and row.sent_at <= now - REQUEST_TIME:
        raise PaceError("campaign_summary_request_closed")
    campaign = await db.get(Campaign, row.campaign_id)
    version = await db.scalar(_frozen(row.campaign_id, row.snapshot_id))
    if campaign is None or version is None or campaign.status != "finished" or version.version != row.snapshot_version:
        raise PaceError("campaign_summary_request_not_found", 404)
    if row.author_role == "leader" and session is not None:
        preset = await _team(db, campaign)
        leader = await _leader(db, preset) if preset else None
        allowed = (leader is not None and leader.id == row.author_member_id == session.member_id
                   and row.author_slot_id == session.team_slot_id == preset.leader_slot_id
                   and session.team_preset_id == preset.id)
    else:
        allowed = row.author_role == "supervisor" and actor_id is not None and actor_id == row.author_actor_id
        if allowed:
            # The campaign row comes before the user, the session and the actor. No write takes it after one of them.
            try:
                await agent_mail_service.lock_actor_credential(db, actor_id, credential)
            except ActorCredentialChanged:
                raise PaceError("campaign_summary_wrong_author", 403) from None
            owned_teams = await teams_acting(db, actor_id)
            if owned_teams is not None:
                preset = await _team(db, campaign)
                allowed = preset is not None and preset.id in owned_teams
    if not allowed:
        raise PaceError("campaign_summary_wrong_author", 403)
    if request.snapshot_version != row.snapshot_version:
        raise PaceError("campaign_summary_version_mismatch")
    submitted = [finding.model_dump() for finding in request.findings]
    latest = await db.scalar(_frozen(row.campaign_id))
    if row.status == "answered":
        if submitted != _raw_findings(row.findings):
            raise PaceError("campaign_summary_already_recorded")
        result = _summary(row, latest, _labels(quotable_figures(version.payload)))
        await db.commit()
        return result
    figures = quotable_figures(version.payload)
    failures = figure_failures(request.findings, figures)
    if failures:
        priority = ("campaign_summary_path_unknown", "campaign_summary_figure_unknown", "campaign_summary_figure_mismatch")
        code = next(code for code in priority if any(failure["code"] == code for failure in failures))
        raise PaceError(code, 422, failures)
    if not 1 <= len(request.findings) <= 12 or any(
        not 1 <= len(finding.figures) <= 6 or not finding.title.strip() or len(finding.title) > 80
        or not finding.reading.strip() or len(finding.reading) > 1200 or "\n" in finding.title
        for finding in request.findings
    ):
        raise PaceError("campaign_summary_size_invalid", 422)
    if any(link not in ANCHORS for finding in request.findings for link in finding.links):
        raise PaceError("campaign_summary_anchor_unknown", 422)
    row.findings = [
        finding | {"figures": [quote | {"coverage": figures[quote["path"]].coverage,
                                       "sample_count": figures[quote["path"]].sample_count} for quote in finding["figures"]]}
        for finding in submitted
    ]
    row.status, row.answered_at = "answered", now
    await db.execute(update(MailMessage).where(MailMessage.id == request_id).values(request_status="answered"))
    result = _summary(row, latest, _labels(figures))
    if row.author_role == "supervisor":  # The session can expire while the writes above wait for a lock.
        await db.flush()
        try:
            await agent_mail_service.require_live_session(db, credential)
        except ActorCredentialChanged:
            raise PaceError("campaign_summary_wrong_author", 403) from None
    await db.commit()
    return result


async def read(db, campaign_id, *, version_id=None, now=None):
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None:
        raise PaceError("campaign_not_found", 404)
    rows = (select(CampaignPaceRequest).where(CampaignPaceRequest.campaign_id == campaign_id)
            .execution_options(populate_existing=True))
    latest_query = rows.order_by(CampaignPaceRequest.id.desc()).limit(1)
    current = await db.scalar(latest_query)
    answered = latest_query.where(CampaignPaceRequest.status == "answered")
    if version_id is not None:
        answered = answered.where(CampaignPaceRequest.snapshot_id == version_id)
    summary = await db.scalar(answered)
    latest = await db.scalar(_frozen(campaign_id))
    status = current.status if current else "not_requested"
    if status == "open" and current.sent_at <= (now or _now()) - REQUEST_TIME:
        status = "closed"
    version = await db.scalar(_frozen(campaign_id, summary.snapshot_id)) if summary else None
    labels = _labels(quotable_figures(version.payload)) if version else {}
    return {"status": status, "author_role": current.author_role if current else None,
            "pace_summary": _summary(summary, latest, labels) if summary else None}
