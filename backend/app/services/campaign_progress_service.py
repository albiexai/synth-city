"""Issue progress and delivery evidence shared by campaign reads."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import re

from sqlalchemy import or_, select

from app.models.database import FactoryAuditEvent, FactoryContextKey, GithubWorkItem, TeamGithubScope
from app.services.work_item_states import DONE_STATUSES

IssueKey = tuple[str, int]


@dataclass(frozen=True)
class CampaignProgress:
    done: set[IssueKey]
    remaining: set[IssueKey]
    closed_without_delivery: set[IssueKey]
    uncertain: set[IssueKey]

    @property
    def in_scope(self) -> set[IssueKey]:
        return self.done | self.remaining


def classify_progress(
    states: Mapping[IssueKey, str], delivered: Collection[IssueKey], *,
    state_reasons: Mapping[IssueKey, str | None], unplaced_delivery: bool = False,
) -> CampaignProgress:
    """Keep selected open issues and selected issues with observed delivery."""
    done = states.keys() & delivered
    remaining = {key for key, state in states.items() if state == "open" and key not in done}
    closed = {key for key, state in states.items() if state == "closed" and key not in done}
    # Missing history alone does not create an unknown. A real delivery that cannot
    # be attributed may still belong to a closed issue without a specific reason.
    uncertain = {key for key in closed if state_reasons.get(key) not in ("not_planned", "duplicate")} if unplaced_delivery else set()
    return CampaignProgress(done, remaining, closed - uncertain, uncertain)


def naive_utc(value: datetime) -> datetime:
    """The stored form of a time: UTC without a zone."""
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def team_lifetime(key: str):
    """Restrict live scope references to the current lifetime of this team."""
    return ((FactoryContextKey.key_kind == "team") & (FactoryContextKey.numeric_id == TeamGithubScope.preset_id)
            & (FactoryContextKey.context_key == key) & FactoryContextKey.retired_at.is_(None))


async def earlier_names(db, key: str) -> dict[str, str]:
    """The earlier names of the repositories that this team watches, each with its name now (#3285).

    It reads all watched repositories, also for a view of one of them: so an ambiguous name is ambiguous in every view.
    """
    from app.services.repository_identity import current_names  # it imports this module

    scopes = await db.execute(select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
                              .join(FactoryContextKey, team_lifetime(key)))
    return await current_names(db, {f"{owner}/{name}".lower() for owner, name in scopes})


async def delivery_rows(db, key: str, *, outcomes: tuple[str, ...]) -> list:
    """Read immutable delivery evidence with the legacy live-reference fallback."""
    items = (select(GithubWorkItem.id).join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
             .join(FactoryContextKey, team_lifetime(key)))
    scopes = select(TeamGithubScope.id).join(FactoryContextKey, team_lifetime(key))
    team = select(FactoryContextKey.numeric_id).where(
        FactoryContextKey.key_kind == "team", FactoryContextKey.context_key == key, FactoryContextKey.retired_at.is_(None))
    references = (FactoryAuditEvent.item_id.in_(items), FactoryAuditEvent.scope_id.in_(scopes),
                  FactoryAuditEvent.team_preset_id.in_(team))
    return (await db.execute(
        select(FactoryAuditEvent.delivery_outcome, FactoryAuditEvent.fact_time, FactoryAuditEvent.occurred_at,
               FactoryAuditEvent.context_snapshot, FactoryAuditEvent.fact_source, FactoryAuditEvent.item_context_key,
               FactoryAuditEvent.scope_context_key, GithubWorkItem.issue_number,
               TeamGithubScope.repo_owner, TeamGithubScope.repo_name)
        .outerjoin(GithubWorkItem, GithubWorkItem.id == FactoryAuditEvent.item_id)
        .outerjoin(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .where(FactoryAuditEvent.event_kind == "delivery_evidence", FactoryAuditEvent.delivery_outcome.in_(outcomes),
               or_(FactoryAuditEvent.team_context_key == key,
                   FactoryAuditEvent.team_context_key.is_(None) & or_(*references))))).all()


def delivery_issue(row) -> IssueKey | None:
    recorded = row.context_snapshot or {}
    owner, name, number = (recorded.get("repo_owner"), recorded.get("repo_name"), recorded.get("issue_number"))
    if not (owner and name and isinstance(number, int)):
        owner, name, number = row.repo_owner, row.repo_name, row.issue_number
    if owner and name and isinstance(number, int):
        return f"{owner}/{name}".lower(), number
    return None


def delivery_pull(row) -> int | None:
    """The pull request number of a delivery fact, or None when it names none."""
    recorded = row.context_snapshot or {}
    match = re.search(r"/pull/([1-9][0-9]*)\Z", str(recorded.get("artifact") or ""))
    number = int(match[1]) if match else recorded.get("pr_number")
    return number if isinstance(number, int) and number > 0 else None


def keep_latest(times: dict, key: IssueKey, at: datetime, pull: int | None) -> None:
    """Keep the latest delivery of an issue and its pull request; at one time, the one that names a pull request."""
    held = times.get(key)
    if held is None or (at, pull or 0) > (held[0], held[1] or 0):
        times[key] = (at, pull)


async def delivery_evidence(db, team_key: str, issues: Collection[IssueKey], repositories: Collection[str],
                            until: datetime | None = None, known: dict | None = None):
    """Return recorded delivery times, done Work times, and unplaced delivery for these repositories.

    ``until`` is a finished campaign's end: a later delivery or done Work time does not count. A current campaign
    passes none. ``known`` receives, from the same read, each issue's latest merge whose own time is known.
    A delivery that was recorded under an earlier name of a repository counts for its name now.
    """
    names = await earlier_names(db, team_key)
    until = until and naive_utc(until)
    recorded: dict[IssueKey, datetime] = {}
    unplaced = False
    for fact in await delivery_rows(db, team_key, outcomes=("delivered",)):
        key = delivery_issue(fact)
        if key is not None:
            key = names.get(key[0], key[0]), key[1]
        at = fact.fact_time or fact.occurred_at
        if until and at > until:
            continue
        if key in issues:
            recorded[key] = max(recorded.get(key, datetime.min), at)
            # Only a merge has a merge time: not the time of the record, and not a design acceptance.
            if known is not None and fact.fact_source == "github_pull_request_merged" and fact.fact_time:
                keep_latest(known, key, fact.fact_time, delivery_pull(fact))
        elif key is None:
            evidence = fact.context_snapshot or {}
            owner = evidence.get("repo_owner") or fact.repo_owner
            name = evidence.get("repo_name") or fact.repo_name
            repository = f"{owner}/{name}".lower()
            unplaced |= not (owner and name) or names.get(repository, repository) in repositories
    done = await done_work_times(db, team_key)
    if until:
        done = {key: at for key, at in done.items() if at <= until}
    return recorded, done, unplaced


async def done_work_times(db, team_key: str) -> dict[IssueKey, datetime]:
    """Read done-work timestamps, excluding completed rows that only record closure."""
    item_facts = select(FactoryAuditEvent.id).where(
        FactoryAuditEvent.item_id == GithubWorkItem.id,
        FactoryAuditEvent.event_kind == "delivery_evidence",
    )
    foreign_delivery = item_facts.where(
        FactoryAuditEvent.delivery_outcome == "delivered",
        FactoryAuditEvent.team_context_key != team_key,
    ).exists()
    provisional_closure = item_facts.where(
        FactoryAuditEvent.delivery_outcome.in_(("closed_without_delivery", "unknown")),
        or_(FactoryAuditEvent.team_context_key == team_key, FactoryAuditEvent.team_context_key.is_(None)),
    ).exists()
    done_status = (GithubWorkItem.dispatch_status.in_(DONE_STATUSES) & ~foreign_delivery
                   & ((GithubWorkItem.dispatch_status != "completed") | ~provisional_closure))
    rows = (await db.execute(
        select(TeamGithubScope.repo_owner, TeamGithubScope.repo_name, GithubWorkItem.issue_number,
               GithubWorkItem.auto_merged_at, GithubWorkItem.updated_at)
        .join(TeamGithubScope, TeamGithubScope.id == GithubWorkItem.scope_id)
        .join(FactoryContextKey, team_lifetime(team_key))
        .where(or_(GithubWorkItem.auto_merged_at.is_not(None), done_status)))).all()
    result: dict[IssueKey, datetime] = {}
    for row in rows:
        key = (f"{row.repo_owner}/{row.repo_name}".lower(), row.issue_number)
        at = row.auto_merged_at or row.updated_at
        if key not in result or at < result[key]:
            result[key] = at
    return result
