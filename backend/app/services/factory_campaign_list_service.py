"""#1252: the campaigns list behind Insights > Retrospectives (design section 8).

Read only. It reads the database and the snapshot service's in-memory cache. It never calls GitHub and never builds,
refreshes or freezes a snapshot. A number the factory has not recorded is None with a reason, never zero.

Repository counts come from the latest frozen snapshot, else from the last live snapshot built in this process, else
there are none. The row says which and when (``source``), so the page can show its age.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import and_, func, select, tuple_

from app.models.database import (
    AgentTeamPreset,
    Campaign,
    CampaignSnapshot,
    CampaignUpgradeCoverage,
    FactoryContextKey,
    TeamGithubScope,
)
from app.models.schemas import FactoryMetricSample
from app.services import campaign_snapshot_service as snapshots
from app.services.factory_metrics_service import _naive_utc
from app.services.factory_projection_service import FactoryReadError

STATUSES = ("live", "finished", "all")
LIVE = ("active", "finishing")


class CampaignTeam(BaseModel):
    id: int
    name: str


class CampaignRepositoryCount(BaseModel):
    repo: str
    issues: int | None
    reason: str | None = None


class CampaignCountSource(BaseModel):
    kind: Literal["frozen", "live"]
    as_of: datetime  # the cutoff that the counts describe (the snapshot's own ``as_of``)
    frozen_at: datetime | None = None  # when the frozen version was stored


class CampaignMeasure(BaseModel):
    value: int | None
    reason: str | None = None
    # The snapshot's own coverage of this number (V1 review 114): a value with unknown outcomes stays partial.
    coverage: str | None = None
    unknown_count: int | None = None
    reasons: list[str] = []


class CampaignRow(BaseModel):
    id: int
    team: CampaignTeam | None  # None: the team was retired
    selector: str
    status: Literal["active", "finishing", "finished"]
    started_at: datetime
    finished_at: datetime | None
    merged: CampaignMeasure
    in_scope: CampaignMeasure
    closed_without_delivery: CampaignMeasure
    repositories: list[CampaignRepositoryCount]
    # Why the repositories are not known at all: ``no_snapshot`` (neutral), or ``before_recording`` only when the
    # campaign began before this version started recording.
    repositories_unknown_reason: str | None
    source: CampaignCountSource | None


class CampaignStatusCounts(BaseModel):
    live: int
    finished: int


class CampaignListResponse(BaseModel):
    schema_version: Literal[1] = 1
    generated_at: datetime
    campaigns: list[CampaignRow]
    startable_teams: list[CampaignTeam]
    total: int
    counts: CampaignStatusCounts
    # A repository filter keeps only campaigns whose repositories are known to include it.
    hidden_unknown_repositories: int
    # Finished campaigns that ended before recording began, by the recording marker. Never inferred from a missing snapshot.
    finished_before_recording: int
    # When this factory began recording: the marker the count above uses. None until it exists.
    recording_began_at: datetime | None
    has_more: bool
    next_cursor: str | None


def _metric_index(metrics: Iterable[FactoryMetricSample | dict]) -> dict[str, dict]:
    indexed = {}
    for metric in metrics:
        name = metric.get("name") if isinstance(metric, dict) else metric.name
        if name in ("merged", "issues_in_scope", "closed_without_delivery") and name not in indexed:
            indexed[name] = metric if isinstance(metric, dict) else {
                "value": metric.value, "unknown_reasons": metric.unknown_reasons,
                "coverage": metric.coverage, "unknown_count": metric.unknown_count,
            }
            if len(indexed) == 3:
                break
    return indexed


def _measure(metric: dict | None, missing: str) -> CampaignMeasure:
    if metric is None:
        return CampaignMeasure(value=None, reason=missing)
    reasons = list(metric.get("unknown_reasons") or [])
    value = metric.get("value")
    return CampaignMeasure(
        value=None if value is None else int(value), reason=(reasons[0] if reasons else "unknown") if value is None else None,
        coverage=metric.get("coverage"), unknown_count=metric.get("unknown_count"), reasons=reasons)


def _cutoff(payload: dict, created_at: datetime) -> datetime:
    """The cutoff that a snapshot's counts describe. A payload without one falls back to its storage time."""
    value = payload.get("as_of")
    try:
        return _naive_utc(datetime.fromisoformat(value)) if value else _naive_utc(created_at)
    except (TypeError, ValueError):
        return _naive_utc(created_at)


def _once(names: list[str]) -> list[str]:
    """Each repository once: the spelling of an owner or name is not case-sensitive."""
    seen: dict[str, str] = {}
    for name in names:
        seen.setdefault(name.lower(), name)
    return list(seen.values())


async def _latest_frozen(db, ids: list[int]):
    if not ids:
        return {}
    latest = (select(CampaignSnapshot.campaign_id, func.max(CampaignSnapshot.version).label("version"))
              .where(CampaignSnapshot.campaign_id.in_(ids), CampaignSnapshot.purpose == snapshots.FINAL)
              .group_by(CampaignSnapshot.campaign_id).subquery())
    rows = await db.execute(select(CampaignSnapshot.campaign_id, CampaignSnapshot.payload, CampaignSnapshot.created_at)
                            .join(latest, and_(CampaignSnapshot.campaign_id == latest.c.campaign_id,
                                               CampaignSnapshot.version == latest.c.version)))
    return {row.campaign_id: row for row in rows}


def _snapshot_inputs(campaign, stored):
    if stored is not None:
        payload = stored.payload
        source = CampaignCountSource(kind="frozen", as_of=_cutoff(payload, stored.created_at),
                                     frozen_at=_naive_utc(stored.created_at))
        # A recorded empty list is known; only an absent key is old (#1466).
        return source, payload.get("metrics") or [], payload.get("repositories") or [], "repositories" in payload
    live = snapshots.cached_snapshot(campaign.id)
    if live is not None and live.selector == campaign.selector:
        source = CampaignCountSource(kind="live", as_of=_naive_utc(live.as_of))
        return source, live.metrics, live.repositories, True
    return None, (), (), False


def _repository_counts(items: Iterable[snapshots.SnapshotRepository | dict]) -> dict[str, CampaignRepositoryCount]:
    counted = {}
    for item in items:
        if isinstance(item, dict):
            repo, issues, reason, gaps = item["repo"], item.get("issues"), item.get("reason"), item.get("cutoff_gaps")
        else:
            repo, issues, reason, gaps = item.repo, item.issues, item.reason, item.cutoff_gaps
        reason = None if issues is not None else reason or (gaps or [None])[0] or "incomplete_read"
        counted.setdefault(repo.lower(), CampaignRepositoryCount(repo=repo, issues=issues, reason=reason))
    return counted


def _campaign_row(campaign, team, stored, watched, marker) -> CampaignRow:
    source, samples, items, counts_made = _snapshot_inputs(campaign, stored)
    metrics = _metric_index(samples)
    counted = _repository_counts(items)
    scope_total = metrics.get("issues_in_scope", {})
    recorded_empty = counts_made and scope_total.get("value") == 0 and scope_total.get("coverage") == "full"
    unknown = None
    if watched is not None:
        # The current scopes prove inclusion even when the last snapshot missed a repository or there are no scopes.
        absent = ("not_read_yet" if source is None else
                  "repository_added_after_snapshot" if counts_made else "snapshot_without_repository_counts")
        repositories = [counted.get(name.lower()) or CampaignRepositoryCount(repo=name, issues=None, reason=absent)
                        for name in _once(watched)]
    else:
        repositories = list(counted.values())
    if not repositories:
        if watched is not None or recorded_empty:
            unknown = "no_repositories_watched"
        elif source is not None:
            unknown = "snapshot_without_repository_counts"
        elif marker is not None and _naive_utc(campaign.started_at) < marker:
            unknown = "before_recording"
        else:
            unknown = "no_snapshot"
    missing = "not_read_yet" if campaign.status in LIVE else (unknown or "no_snapshot")
    return CampaignRow(
        id=campaign.id, team=team, selector=campaign.selector, status=campaign.status,
        started_at=_naive_utc(campaign.started_at),
        finished_at=_naive_utc(campaign.finished_at) if campaign.finished_at is not None else None,
        merged=_measure(metrics.get("merged"), missing), in_scope=_measure(metrics.get("issues_in_scope"), missing),
        closed_without_delivery=_measure(metrics.get("closed_without_delivery"), missing),
        repositories=repositories, repositories_unknown_reason=unknown, source=source)


async def campaign_list(db, *, team_id: int | None, scope_id: int | None, status: str, limit: int,
                        cursor: str | None, team_ids: frozenset[int] | None = None) -> CampaignListResponse:
    """team_ids limits every row, including the startable teams, to those teams (a Supervisor's read, S3c)."""
    if status not in STATUSES:
        raise FactoryReadError("invalid_filter", 422)
    try:
        offset = int(cursor) if cursor else 0
    except ValueError:
        raise FactoryReadError("invalid_filter", 422) from None
    if offset < 0:
        raise FactoryReadError("invalid_filter", 422)

    wanted_repository: str | None = None
    if scope_id is not None:
        scope = await db.get(TeamGithubScope, scope_id)
        if scope is None:
            raise FactoryReadError("resource_not_found", 404)
        wanted_repository = f"{scope.repo_owner}/{scope.repo_name}".lower()

    # The current team lifetimes: a campaign of a retired team has no name.
    keys = dict((await db.execute(select(FactoryContextKey.numeric_id, FactoryContextKey.context_key).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.retired_at.is_(None)))).all())
    teams = {team_id: CampaignTeam(id=team_id, name=name)
             for team_id, name in await db.execute(select(AgentTeamPreset.id, AgentTeamPreset.name))}
    open_keys = set(await db.scalars(select(Campaign.team_context_key).where(Campaign.status.in_(LIVE))))
    if team_ids is not None:
        teams = {team: value for team, value in teams.items() if team in team_ids}
    startable_teams = [team for team in sorted(teams.values(), key=lambda team: (team.name.casefold(), team.id))
                       if keys.get(team.id) not in open_keys]
    scopes_by_team: dict[int, list[str]] = {}
    for scope_row in await db.scalars(select(TeamGithubScope).order_by(TeamGithubScope.id)):
        scopes_by_team.setdefault(scope_row.preset_id, []).append(f"{scope_row.repo_owner}/{scope_row.repo_name}")
    marker = await db.scalar(select(CampaignUpgradeCoverage.started_at).where(CampaignUpgradeCoverage.id == 1))
    marker = _naive_utc(marker) if marker is not None else None

    query = select(Campaign).order_by(Campaign.started_at.desc(), Campaign.id.desc())
    if team_id is not None:  # the selected team lifetime only: a retired one with the same id is another team
        query = query.where(Campaign.preset_id == team_id, Campaign.team_context_key == (keys.get(team_id) or ""))
    if team_ids is not None:  # the current lifetime of each allowed team, as for a campaign target
        query = query.where(tuple_(Campaign.preset_id, Campaign.team_context_key).in_(
            [(team, keys[team]) for team in sorted(team_ids) if team in keys]))
    campaigns = list((await db.scalars(query)).all())
    frozen = await _latest_frozen(db, [campaign.id for campaign in campaigns])

    rows: list[CampaignRow] = []
    for campaign in campaigns:
        current = keys.get(campaign.preset_id) == campaign.team_context_key
        team = teams.get(campaign.preset_id) if current else None
        watched = scopes_by_team.get(campaign.preset_id, []) if current and campaign.status in LIVE else None
        rows.append(_campaign_row(campaign, team, frozen.get(campaign.id), watched, marker))
    return _list_response(rows, startable_teams, wanted_repository, status, marker, offset, limit)


def _list_response(rows, startable_teams, wanted_repository, status, marker, offset, limit):
    def shown(row: CampaignRow) -> bool:
        return status == "all" or (row.status in LIVE) == (status == "live")

    unknown_rows: list[CampaignRow] = []
    if wanted_repository is not None:
        kept = []
        for row in rows:
            if any(item.repo.lower() == wanted_repository for item in row.repositories):
                kept.append(row)
            elif not row.repositories and row.repositories_unknown_reason != "no_repositories_watched":
                unknown_rows.append(row)  # only unknown membership is hidden; an empty one is known
        rows = kept
    # The tallies count the campaigns that the repository and team filters keep; the status filter only picks the rows.
    hidden = sum(1 for row in unknown_rows if shown(row))
    counts = CampaignStatusCounts(live=sum(1 for row in rows if row.status in LIVE),
                                  finished=sum(1 for row in rows if row.status == "finished"))
    before = sum(1 for row in rows if row.status == "finished" and marker is not None and row.finished_at is not None
                 and row.finished_at < marker)
    rows = [row for row in rows if shown(row)]
    page = rows[offset:offset + limit]
    more = offset + limit < len(rows)
    return CampaignListResponse(
        generated_at=datetime.now(timezone.utc).replace(tzinfo=None), campaigns=page, startable_teams=startable_teams,
        total=len(rows), counts=counts,
        hidden_unknown_repositories=hidden, finished_before_recording=before, recording_began_at=marker, has_more=more,
        next_cursor=str(offset + limit) if more else None)
