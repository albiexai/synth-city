"""#1253 piece 1: the full snapshot of one campaign, for the live campaign page (design section 8).

Read only. It writes nothing and applies nothing. A finished campaign reads its latest frozen version and builds nothing.
A live or finishing one reads the snapshot that the bottleneck and health routes also use (cached for a short time, so
a polling page does not read GitHub on every call). A stored version from before a section existed reads back with
that section null: an absent section is never shown as an empty or a zero one.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app.models.database import AgentTeamPreset, Campaign, FactoryContextKey
from app.services import campaign_snapshot_service as snapshots
from app.services.campaign_finish_service import finishing_status
from app.services.factory_metrics_service import _naive_utc
from app.services.retro_bottleneck_service import CampaignBottleneckResponse, build_bottlenecks


class CampaignPageTeam(BaseModel):
    id: int
    name: str


class CampaignPageHeader(BaseModel):
    id: int
    selector: str
    status: Literal["active", "finishing", "finished"]
    started_at: datetime
    finished_at: datetime | None
    team: CampaignPageTeam | None  # None: the team was retired


# #1254: what the route accepts as a repository (owner/name, at most 200 characters). The same rule decides which stored
# names can establish that a repository is absent from a frozen snapshot.
REPOSITORY_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
REPOSITORY_MAX = 200
_REPOSITORY = re.compile(REPOSITORY_PATTERN)


def usable_repository(name: str) -> bool:
    return len(name) <= REPOSITORY_MAX and _REPOSITORY.fullmatch(name) is not None


# #1254: the fields that a repository read does not split, because they belong to the team's members and the host,
# not to a repository. The page marks them team-wide.
TEAM_WIDE = ["cost", "size.mail_messages", "size.mail_by_role", "size.team_size", "size.model_changes",
             "size.member_changes", "metrics.rate_limited_seconds", "friction.rate_limited_time"]


class CampaignPageScope(BaseModel):
    kind: Literal["campaign", "repository"] = "campaign"
    repository: str | None = None  # as the campaign names it, for a repository read
    team_wide: list[str] = []  # the field paths that stay team-wide in a repository read


class CampaignFinishingView(BaseModel):
    role: Literal["leader", "supervisor", "verifier"]
    name: str
    answered: bool  # a valid reply to the finish question, by the rule that the freeze uses
    status: Literal["pending", "answered", "superseded"]


class CampaignFinishingStatus(BaseModel):
    """#1530: what the page shows between Finish and the freeze (design section 7)."""
    snapshot_taken_at: datetime
    deadline_at: datetime  # the Director's time limit: the page freezes then at the latest
    views: list[CampaignFinishingView]


_SnapshotSource = Literal["live", "frozen", "building", "unavailable"]


@dataclass(frozen=True)
class _SnapshotRead:
    source: _SnapshotSource
    snapshot: snapshots.Snapshot | None = None
    reason: str | None = None
    frozen_at: datetime | None = None
    version: int | None = None


class CampaignPageResponse(BaseModel):
    schema_version: Literal[1] = 1
    campaign: CampaignPageHeader
    scope: CampaignPageScope = CampaignPageScope()
    source: _SnapshotSource
    frozen_at: datetime | None  # when the frozen version was stored
    snapshot_version: int | None = None
    snapshot: snapshots.Snapshot | None
    reason: str | None  # why there is no snapshot, including a live build that is still in progress
    ready_to_finish: bool | None = None  # None when campaign-wide live readiness is unavailable
    finishing: CampaignFinishingStatus | None = None  # only for a finishing campaign's campaign-wide read


async def _team(db, campaign: Campaign) -> CampaignPageTeam | None:
    """The team, only while the campaign's own team lifetime is current (a retired one has no name)."""
    current = await db.scalar(select(FactoryContextKey.id).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.numeric_id == campaign.preset_id,
        FactoryContextKey.context_key == campaign.team_context_key, FactoryContextKey.retired_at.is_(None)))
    team = await db.get(AgentTeamPreset, campaign.preset_id) if current is not None else None
    return CampaignPageTeam(id=team.id, name=team.name) if team is not None else None


def _valid(stored, campaign: Campaign) -> snapshots.Snapshot | None:
    """The stored version as a snapshot, or None when it is absent, unreadable or another campaign's."""
    if stored is None:
        return None
    try:
        snapshot = snapshots.Snapshot.model_validate(stored.payload)
    except ValidationError:
        return None
    return snapshot if snapshot.campaign_id == campaign.id else None  # a version of another campaign is never shown here


async def _stored(db, campaign: Campaign):
    """#1659 (DUP-09): the latest stored version and its validated snapshot, read once, and whether SQLite could not
    decode it (it decodes the stored JSON while it reads the row; other errors stay errors)."""
    try:
        stored = await snapshots.latest(db, campaign.id)
    except json.JSONDecodeError:
        return None, None, True
    return stored, _valid(stored, campaign), False


async def _read_snapshot(db, campaign: Campaign, client, repository: str | None = None) -> _SnapshotRead:
    if campaign.status != "finished":
        snapshot = await snapshots.read_live_snapshot(db, campaign, client, repository=repository)
        if snapshot is None:
            return _SnapshotRead("building", reason="snapshot_building")
        return _SnapshotRead("live", snapshot=snapshot)

    stored, frozen, unreadable = await _stored(db, campaign)
    if repository is not None:  # Frozen campaigns have only a campaign-wide version.
        # Only a valid snapshot with a complete repository list can prove that a repository is absent.
        if frozen is not None and frozen.repositories and all(row.complete and usable_repository(row.repo) for row in frozen.repositories) \
                and repository.lower() not in {row.repo.lower() for row in frozen.repositories}:
            raise snapshots.RepositoryNotInCampaign(repository)
        return _SnapshotRead("unavailable", reason="repository_view_not_stored")
    if unreadable or (stored is not None and frozen is None):
        return _SnapshotRead("unavailable", reason="snapshot_invalid")
    if stored is None:
        return _SnapshotRead("unavailable", reason="no_snapshot")
    return _SnapshotRead("frozen", snapshot=frozen, frozen_at=_naive_utc(stored.created_at), version=stored.version)


async def campaign_page(db, campaign: Campaign, client, repository: str | None = None) -> CampaignPageResponse:
    header = CampaignPageHeader(
        id=campaign.id, selector=campaign.selector, status=campaign.status, started_at=_naive_utc(campaign.started_at),
        finished_at=_naive_utc(campaign.finished_at) if campaign.finished_at is not None else None,
        team=await _team(db, campaign))
    read = await _read_snapshot(db, campaign, client, repository)
    snapshot = read.snapshot
    scope = CampaignPageScope()
    if repository is not None:
        scope = CampaignPageScope(kind="repository", repository=repository, team_wide=TEAM_WIDE)
        if snapshot is not None:
            if snapshot.repositories:
                scope = scope.model_copy(update={"repository": snapshot.repositories[0].repo})
            if snapshot.size is not None and snapshot.size.harness_changes is not None:
                scope = scope.model_copy(update={"team_wide": [*scope.team_wide, "size.harness_changes"]})
    status = await finishing_status(db, campaign.id) if campaign.status == "finishing" and repository is None else None
    return CampaignPageResponse(
        campaign=header, scope=scope, source=read.source, frozen_at=read.frozen_at,
        snapshot_version=read.version, snapshot=snapshot, reason=read.reason,
        ready_to_finish=snapshot.ready_to_finish if campaign.status == "active" and snapshot is not None else None,
        finishing=CampaignFinishingStatus.model_validate(status) if status is not None else None)


async def read_bottlenecks(db, campaign: Campaign, client, *, previous_top: str | None) -> CampaignBottleneckResponse:
    """Project the campaign-wide snapshot's existing ranking for an external read."""
    read = await _read_snapshot(db, campaign, client)
    snapshot = read.snapshot
    rankings = snapshot.bottlenecks if snapshot is not None else None
    if rankings is None:
        start = snapshot.started_at if snapshot is not None else campaign.started_at
        end = snapshot.as_of if snapshot is not None else campaign.finished_at or start
        rankings = build_bottlenecks([], start=_naive_utc(start), as_of=_naive_utc(end),
                                     group_coverage={"waiting": "unavailable", "process": "unavailable"},
                                     unknown_reasons=[read.reason or "snapshot_without_bottlenecks"])
    # The standalone response has no building source. Its unknown windows give the specific reason.
    source = "unavailable" if read.source == "building" else read.source
    return CampaignBottleneckResponse(campaign_id=campaign.id, source=source,
                                      bottlenecks=rankings.with_previous_top(previous_top))
