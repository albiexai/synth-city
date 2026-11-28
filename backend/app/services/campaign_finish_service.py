"""Durable campaign finish and publication of its first final snapshot."""
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import Campaign, CampaignSnapshot, FactoryContextKey
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit

STAGED = "finishing"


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


async def preview(db: AsyncSession, campaign_id: int, client) -> dict:
    campaign = await _campaign(db, campaign_id)
    if campaign.status != "active":
        return await _recorded_state(db, campaign_id, campaign.status)
    _, open_issues = await _observe(db, campaign, client)
    return _state(campaign_id, "active", [asdict(issue) for issue in open_issues])


async def _record_transition(db, campaign_id, team, now, actor, status):
    preset_id, lifetime = team
    kind = f"campaign_{status}"
    await audit.record_event(
        db, event_kind=kind, source="campaign_finish_service", occurred_at=now, actor=actor,
        team_preset_id=preset_id, team_context_key=lifetime, action_outcome="applied",
        after_values={"status": status}, operation_id=f"{kind}:{campaign_id}",
        correlation_id=f"campaign:{campaign_id}",
    )


async def start(db: AsyncSession, campaign_id: int, client, *, actor: dict,
                expected_open_issues: list[tuple[str, int]]) -> dict:
    _require_director(actor)
    campaign = await _campaign(db, campaign_id)
    if campaign.status != "active":
        return await _recorded_state(db, campaign_id, campaign.status)

    membership, open_issues = await _observe(db, campaign, client)
    expected = {(repo.lower(), number) for repo, number in expected_open_issues}
    if expected != {(issue.repo.lower(), issue.issue_number) for issue in open_issues}:
        raise campaigns.CampaignError("campaign_finish_preview_changed")
    observed = datetime.now(UTC).replace(tzinfo=None)
    snapshot = await snapshots.build_snapshot(db, campaign, client, as_of=observed, cached=False,
                                              membership=membership)
    snapshot.early_open_issues = open_issues
    started_at, lifetime = campaign.started_at, campaign.team_context_key
    payload = snapshot.model_dump(mode="json")
    # End the observation transaction before taking a write lock. The compare-and-set
    # refuses a changed campaign start or lifetime and lets concurrent confirmations replay.
    await db.commit()
    async with db.begin():
        result = await db.execute(update(Campaign).where(
            Campaign.id == campaign_id, Campaign.status == "active", Campaign.started_at == started_at,
            Campaign.team_context_key == lifetime, _current_lifetime(),
        ).values(status="finishing").returning(Campaign.preset_id, Campaign.team_context_key))
        team = result.one_or_none()
        if team is None:
            current = await _campaign(db, campaign_id)
            if current.status == "active":
                raise campaigns.CampaignError("campaign_finish_preview_changed")
            return await _recorded_state(db, campaign_id, current.status)
        staged = CampaignSnapshot(campaign_id=campaign_id, version=0, purpose=STAGED,
                                  payload=payload, calculation_version=snapshot.calculation_version,
                                  created_at=observed, created_by="operator")
        db.add(staged)
        await _record_transition(db, campaign_id, team, observed, actor, "finishing")
        await db.flush()
        return _state(campaign_id, "finishing", payload["early_open_issues"], staged.id)


async def freeze(db: AsyncSession, campaign_id: int, *, actor: dict) -> snapshots.Snapshot:
    """Publish the captured candidate and finished status together; subsequent callers read version one."""
    _require_director(actor)
    if not 0 < campaign_id < 2**63:
        raise campaigns.CampaignError("campaign_not_found")
    now = datetime.now(UTC).replace(tzinfo=None)
    await db.commit()
    async with db.begin():
        result = await db.execute(update(Campaign).where(
            Campaign.id == campaign_id, Campaign.status == "finishing", _current_lifetime(),
        ).values(status="finished", finished_at=now, finished_by=actor["actor_reference"])
            .returning(Campaign.preset_id, Campaign.team_context_key))
        team = result.one_or_none()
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

        staged = await staged_snapshot(db, campaign_id)
        if staged is None:
            raise campaigns.CampaignError("campaign_finish_candidate_missing")
        snapshot = snapshots.Snapshot.model_validate(staged.payload)
        db.add(CampaignSnapshot(campaign_id=campaign_id, version=1, purpose=snapshots.FINAL,
                                payload=staged.payload, calculation_version=staged.calculation_version,
                                created_by="operator", created_at=now))
        await _record_transition(db, campaign_id, team, now, actor, "finished")
        return snapshot
