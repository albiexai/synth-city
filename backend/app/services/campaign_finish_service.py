"""Durable campaign finish and publication of its first final snapshot."""
import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.database import (
    Campaign, CampaignFinishRun, CampaignSnapshot, FactoryContextKey, MailAgentSession, MailTeamMember,
)
from app.services import campaign_ask_service as asks
from app.services import campaign_design_review_service as design_reviews
from app.services import campaign_pace_service as pace
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.host_sign_of_life import progress as loop_progress
from app.services.agent_activity_service import observe_team
from app.services.agent_mail_service import agent_mail_service
from app.services.operations_health_service import operations_health_service
from app.services.other_factory_label_service import issues_elsewhere

STAGED = "finishing"
DEFAULT_DURATION_SECONDS = 7200
POLL_INTERVAL_SECONDS = 5
logger = logging.getLogger(__name__)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _require_director(actor: dict) -> None:
    if actor.get("actor_kind") != "operator" or actor.get("via") == "mail_tool":
        raise campaigns.CampaignError("campaign_finish_director_only")


def _current_lifetime():
    return Campaign.team_context_key == select(FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "team",
        FactoryContextKey.numeric_id == Campaign.preset_id,
        FactoryContextKey.retired_at.is_(None),
    ).correlate(Campaign).scalar_subquery()


async def _campaign(db: AsyncSession, campaign_id: int) -> Campaign:
    row = await db.scalar(select(Campaign).where(Campaign.id == campaign_id, _current_lifetime())
                          .execution_options(populate_existing=True)) if 0 < campaign_id < 2**63 else None
    if row is None:
        raise campaigns.CampaignError("campaign_not_found")
    return row


async def _observe(db, campaign, client):
    membership = await campaigns.members(db, campaign, client)
    if not membership.complete:
        raise campaigns.CampaignError("campaign_finish_membership_incomplete")
    open_issues = {(issue.repo.lower(), issue.issue_number): issue
                   for issue in membership.members if issue.state == "open"}
    return membership, [open_issues[key] for key in sorted(open_issues)]


async def _elsewhere(db, campaign, membership) -> set[tuple[str, int]]:
    """The issues that another factory has, by the evidence that the scope counts use (#2901)."""
    theirs = await issues_elsewhere(
        db, campaign.preset_id, {key: details.labels for key, details in membership.issue_details.items()})
    return set(theirs - await snapshots.delivered_issues(db, campaign))


def _identities(issues) -> set[tuple[str, int]]:
    return {(repo.lower(), number) for repo, number in issues}


async def staged_snapshot(db: AsyncSession, campaign_id: int) -> CampaignSnapshot | None:
    """Version zero is reserved for the immutable candidate; Ask versions are negative."""
    return await db.scalar(select(CampaignSnapshot).where(
        CampaignSnapshot.campaign_id == campaign_id, CampaignSnapshot.version == 0,
        CampaignSnapshot.purpose == STAGED,
    ))


def _state(campaign_id, status, open_issues, staged_id=None):
    return {"campaign_id": campaign_id, "status": status, "open_issues": open_issues,
            "staged_snapshot_id": staged_id}


async def _recorded_state(db, campaign_id, status):
    staged = await staged_snapshot(db, campaign_id)
    if staged is None:
        raise campaigns.CampaignError("campaign_finish_candidate_missing")
    return _state(campaign_id, status, staged.payload["early_open_issues"], staged.id)


async def finishing_status(db: AsyncSession, campaign_id: int) -> dict | None:
    """#1530: while finishing, when the final snapshot was taken, when the page freezes and who has answered."""
    staged = await staged_snapshot(db, campaign_id)
    run = await db.get(CampaignFinishRun, campaign_id)
    if staged is None or run is None:
        return None
    return {"snapshot_taken_at": staged.created_at, "deadline_at": run.deadline_at,
            "views": await asks.finish_views(db, run.request_ids)}


async def preview(db: AsyncSession, campaign_id: int, client) -> dict:
    campaign = await _campaign(db, campaign_id)
    if campaign.status != "active":
        return await _recorded_state(db, campaign_id, campaign.status)
    membership, open_issues = await _observe(db, campaign, client)
    theirs = await _elsewhere(db, campaign, membership)
    # #2901: the confirmation says how many stay open with another factory. It still names every open issue.
    state = _state(campaign_id, "active", [
        asdict(issue) | ({"other_factory": True} if (issue.repo.lower(), issue.issue_number) in theirs else {})
        for issue in open_issues])
    design = await design_reviews.finish_design_state(db, campaign, membership)
    blockers = await design_reviews.finish_design_blockers(design, membership, client)
    if blockers:
        state["design_blockers"] = blockers
    if design.notes:
        state["design_review_notes"] = design.notes
    return state


async def _record_transition(db, campaign_id, team, now, actor, status):
    preset_id, lifetime = team
    kind = f"campaign_{status}"
    await audit.record_event(
        db, event_kind=kind, source="campaign_finish_service", occurred_at=now, actor=actor,
        team_preset_id=preset_id, team_context_key=lifetime, action_outcome="applied",
        after_values={"status": status}, operation_id=f"{kind}:{campaign_id}",
        correlation_id=f"campaign:{campaign_id}",
    )


async def _enroll(db, preset_id, staged):
    run = await db.get(CampaignFinishRun, staged.campaign_id, populate_existing=True)
    if run is not None:
        return run, {}
    ids, recipients = await asks.send_finish_batch(db, preset_id, staged)
    run = CampaignFinishRun(campaign_id=staged.campaign_id, request_ids=ids,
                            deadline_at=staged.created_at + timedelta(seconds=DEFAULT_DURATION_SECONDS))
    db.add(run)
    return run, recipients


async def _stage(db, campaign_id):
    staged = await staged_snapshot(db, campaign_id)
    if staged is None:
        raise campaigns.CampaignError("campaign_finish_candidate_missing")
    return staged


async def _reserve_finishing(db, campaign_id):
    # The deadline writer, old-campaign enrollment and publication share the same write reservation.
    result = await db.execute(update(Campaign).where(
        Campaign.id == campaign_id, Campaign.status == "finishing", _current_lifetime(),
    ).values(status="finishing").returning(Campaign.preset_id, Campaign.team_context_key))
    return result.one_or_none()


async def _nudge(db, recipients):
    if not recipients or settings.test_instance:
        return
    try:
        await agent_mail_service.auto_nudge_members(db, set(recipients), message_ids=list(recipients.values()))
    except Exception:
        await db.rollback()
        logger.warning("Campaign finish Mail wake unavailable")


async def start(db: AsyncSession, campaign_id: int, client, *, actor: dict,
                expected_open_issues: list[tuple[str, int]],
                expected_other_factory_issues: list[tuple[str, int]] = ()) -> dict:
    _require_director(actor)
    campaign = await _campaign(db, campaign_id)
    if campaign.status != "active":
        return await _recorded_state(db, campaign_id, campaign.status)

    membership, open_issues = await _observe(db, campaign, client)
    still_open = _identities((issue.repo, issue.issue_number) for issue in open_issues)
    theirs = await _elsewhere(db, campaign, membership)
    # The Director confirmed which issues are open and which of them are another factory's (#2901).
    if (_identities(expected_open_issues) != still_open
            or _identities(expected_other_factory_issues) != theirs & still_open):
        raise campaigns.CampaignError("campaign_finish_preview_changed")
    design = await design_reviews.finish_design_state(db, campaign, membership)
    if await design_reviews.finish_design_blockers(design, membership, client):
        raise campaigns.CampaignError("campaign_finish_design_blocked")
    observed = _now()
    snapshot = await snapshots.build_snapshot(db, campaign, client, as_of=observed, cached=False,
                                              membership=membership)
    snapshot.early_open_issues = open_issues
    snapshot.design_reviews = design.snapshot_evidence() or None
    snapshot.design_review_notes = design.notes or None
    started_at, lifetime, selector = campaign.started_at, campaign.team_context_key, campaign.selector
    payload = snapshot.model_dump(mode="json")
    # End the observation transaction before taking a write lock. The compare-and-set
    # refuses a changed start, selector or lifetime and lets concurrent confirmations replay.
    await db.commit()
    async with db.begin():
        result = await db.execute(update(Campaign).where(
            Campaign.id == campaign_id, Campaign.status == "active", Campaign.started_at == started_at,
            Campaign.selector == selector, Campaign.team_context_key == lifetime, _current_lifetime(),
        ).values(status="finishing").returning(Campaign.preset_id, Campaign.team_context_key))
        team = result.one_or_none()
        if team is None:
            current = await _campaign(db, campaign_id)
            if current.status == "active":
                raise campaigns.CampaignError("campaign_finish_preview_changed")
            return await _recorded_state(db, campaign_id, current.status)
        # The write reservation serializes the final local check with verdict and acceptance writes.
        if (await design_reviews.finish_design_state(db, campaign, membership) != design
                or await _elsewhere(db, campaign, membership) != theirs):
            raise campaigns.CampaignError("campaign_finish_preview_changed")
        staged = CampaignSnapshot(campaign_id=campaign_id, version=0, purpose=STAGED,
                                  payload=payload, calculation_version=snapshot.calculation_version,
                                  created_at=observed, created_by="operator")
        db.add(staged)
        await _record_transition(db, campaign_id, team, observed, actor, "finishing")
        await db.flush()
        _, recipients = await _enroll(db, team.preset_id, staged)
        state = _state(campaign_id, "finishing", payload["early_open_issues"], staged.id)
    await advance(db, campaign_id)
    state["status"] = (await _campaign(db, campaign_id)).status
    if state["status"] == "finishing":
        await _nudge(db, recipients)
    return state


async def no_live_sessions(db, preset_id: int) -> bool:
    rows = (await db.scalars(select(MailAgentSession).join(
        MailTeamMember, MailTeamMember.id == MailAgentSession.member_id,
    ).where(MailTeamMember.team_preset_id == preset_id, MailAgentSession.closed_at.is_(None)))).all()
    now = _now()
    if any(agent_mail_service._effective_status(row, now) != "offline" for row in rows):
        return False
    try:
        async with asyncio.timeout(3):
            view = await observe_team(db, preset_id, include_agent_status=False, persist_identities=False,
                                      max_input_rows=256, record_input_waits=False)
    except (TimeoutError, OSError, ValueError, SQLAlchemyError):
        await db.rollback()
        return False
    # No binding or a confirmed end indicates absence. A stopped-but-existing process,
    # an inaccessible process and a changed binding do not prove absence.
    return all(slot.reason in {"no_current_binding", "process_ended"} for slot in view.slots)


async def advance(db: AsyncSession, campaign_id: int, *, now: datetime | None = None) -> snapshots.Snapshot | None:
    """Check durable finishing evidence. Only the confirmed finish record authorizes automatic publication."""
    campaign = await _campaign(db, campaign_id)
    if campaign.status != "finishing":
        return None
    preset_id = campaign.preset_id
    run = await db.get(CampaignFinishRun, campaign_id, populate_existing=True)
    recipients: dict[int, int] = {}
    if run is None:
        # A campaign could already be finishing when this version was installed.
        await db.commit()
        async with db.begin():
            team = await _reserve_finishing(db, campaign_id)
            if team is None:
                return None
            run, recipients = await _enroll(db, preset_id, await _stage(db, campaign_id))
    current = now or _now()
    actor = audit.derive_actor(actor_kind="scheduler", scheduler="campaign_finish")
    replies = await asks.finish_replies(db, run.request_ids)
    if replies and all(reply is not None for reply in replies):
        return await _publish(db, campaign_id, actor=actor, now=current)
    if run.deadline_at <= current:
        return await _publish(db, campaign_id, actor=actor, now=current, due_at=current)
    if await no_live_sessions(db, preset_id):
        return await _publish(db, campaign_id, actor=actor, now=current)
    await _nudge(db, recipients)
    return None


async def set_time_limit(db: AsyncSession, campaign_id: int, *, duration_seconds: int, actor: dict) -> dict:
    _require_director(actor)
    if not 0 < campaign_id < 2**63:
        raise campaigns.CampaignError("campaign_not_found")
    if duration_seconds <= 0:
        raise campaigns.CampaignError("campaign_finish_deadline_invalid")
    await db.commit()
    async with db.begin():
        team = await _reserve_finishing(db, campaign_id)
        if team is None:
            await _campaign(db, campaign_id)
            raise campaigns.CampaignError("campaign_not_finishing")
        staged = await _stage(db, campaign_id)
        try:
            deadline = staged.created_at + timedelta(seconds=duration_seconds)
        except OverflowError:
            raise campaigns.CampaignError("campaign_finish_deadline_invalid") from None
        run, recipients = await _enroll(db, team.preset_id, staged)
        run.deadline_at = deadline
    await _nudge(db, recipients)
    return {"campaign_id": campaign_id, "deadline_at": deadline}


async def freeze(db: AsyncSession, campaign_id: int, *, actor: dict) -> snapshots.Snapshot:
    """Publish the captured candidate and finished status together; subsequent callers read version one."""
    _require_director(actor)
    if not 0 < campaign_id < 2**63:
        raise campaigns.CampaignError("campaign_not_found")
    snapshot = await _publish(db, campaign_id, actor=actor, now=_now())
    assert snapshot is not None  # only a deadline-triggered attempt can defer publication
    return snapshot


async def _publish(db, campaign_id, *, actor, now, due_at=None):
    await db.commit()
    async with db.begin():
        team = await _reserve_finishing(db, campaign_id)
        if team is None:
            campaign = await _campaign(db, campaign_id)
            if campaign.status != "finished":
                raise campaigns.CampaignError("campaign_not_finishing")
            final = await db.scalar(select(CampaignSnapshot).where(
                CampaignSnapshot.campaign_id == campaign_id, CampaignSnapshot.version == 1,
                CampaignSnapshot.purpose == snapshots.FINAL,
            ))
            if final is None:
                raise campaigns.CampaignError("campaign_snapshot_not_frozen")
            return snapshots.Snapshot.model_validate(final.payload)

        staged = await _stage(db, campaign_id)
        run, _ = await _enroll(db, team.preset_id, staged)
        if due_at is not None and run.deadline_at > due_at:
            return None
        reply_ids = await asks.finish_replies(db, run.request_ids, seal=True)
        run.reply_ids = reply_ids
        suggestions, views = await asks.frozen_lesson_mail(db, staged, run.request_ids, reply_ids, cutoff=now)
        snapshot = snapshots.Snapshot.model_validate(staged.payload)
        flow = snapshot.flow
        lessons = snapshots.CampaignLessons(
            changes=flow.markers if flow is not None else None,
            change_coverage=flow.marker_coverage if flow is not None else "unavailable",
            timing_coverage=flow.coverage if flow is not None else "unavailable",
            timing_unknown_reasons=flow.unknown_reasons if flow is not None else ["change_comparison_not_recorded"],
            unacted_suggestions=suggestions, views=views)
        snapshot.lessons = lessons
        await db.execute(update(Campaign).where(Campaign.id == campaign_id).values(
            status="finished", finished_at=now, finished_by=actor["actor_reference"],
        ))
        final = CampaignSnapshot(campaign_id=campaign_id, version=1, purpose=snapshots.FINAL,
                                 payload=staged.payload | {"lessons": lessons.model_dump(mode="json")},
                                 calculation_version=staged.calculation_version,
                                 created_by=actor["actor_kind"], created_at=now)
        db.add(final)
        await db.flush()
        pace.enqueue(db, final)
        await _record_transition(db, campaign_id, team, now, actor, "finished")
        return snapshot


async def poll_once(sessions=AsyncSessionLocal) -> int:
    async with sessions() as db:
        ids = list(await db.scalars(select(Campaign.id).where(Campaign.status == "finishing", _current_lifetime())))
    failed = 0
    for campaign_id in ids:
        try:
            async with sessions() as db:
                await advance(db, campaign_id)
        except Exception as error:
            failed += 1
            logger.warning("Campaign finish poll failed for campaign %s (%s)", campaign_id, type(error).__name__)
    return failed + await pace.poll_once(sessions)


@asynccontextmanager
async def poller():
    async def run():
        while True:
            try:
                failed = await poll_once()
            except Exception as error:  # noqa: BLE001  (the next tick must still run)
                failure = f"Campaign finish poll unavailable ({type(error).__name__})."
                logger.warning("%s", failure)
            else:
                failure = f"Campaign finish poll failed to advance {failed} campaign(s)." if failed else None
            await operations_health_service.record_campaign_finish_poll(failure)
            loop_progress.completed("campaign-finish")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    task = asyncio.create_task(run())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
