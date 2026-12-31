"""Read the chain of a campaign from the database once for all readers (#2713), and answer each reader (#3123).

The reading is not projected. ``chain`` and ``dependencies`` name issues of repositories that a reader may not see, so
only ``chain_response`` shows them, through ``dependency_projection``. The caller decides who may read the campaign.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import factory_schemas as wire
from app.models.database import AgentTeamSlot, Campaign, GithubWorkItem, TeamGithubScope
from app.services.campaign_chain import Chain, ChainIssue, ChainState, _judged, build_chain
from app.services.delivery_records import PullFacts, pull_facts
from app.services.dependency_projection import Reader, project_blocker
from app.services.dependency_rules import BaseTarget, from_json
from app.services.factory_audit_service import current_context_key
from app.services.factory_projection_service import FactoryReadError, campaign_view, repository_query
from app.services.issue_links_service import IssueLinks, load_links
from app.services.ready_list_service import has_ready_label
from app.services.work_dependencies import WorkDependencies, load_dependencies
from app.services.work_item_states import disposition_kind


@dataclass(frozen=True)
class Pull:
    number: int
    state: Literal["open", "merged"]


@dataclass(frozen=True)
class ChainReading:
    campaign_id: int
    selector: str
    status: str
    repositories: tuple[tuple[int, str], ...]  # scope id and "owner/name"
    scope_id: int | None  # None: the team has several and none was chosen, and the rest is empty
    note: str | None = None
    observed_at: datetime | None = None
    links_read_at: datetime | None = None  # the oldest
    chain: Chain | None = None
    # By issue number: all of the campaign, also those that the chain does not place.
    issues: Mapping[int, ChainIssue] = field(default_factory=dict)
    items: Mapping[int, object] = field(default_factory=dict)  # the current work item's columns, for ``dependencies``
    pulls: Mapping[int, Pull] = field(default_factory=dict)
    dependencies: WorkDependencies | None = None  # its reader sees nothing: replace it with the caller's


async def _items(db: AsyncSession, scope_id: int, numbers, until: datetime | None) -> dict:
    """The work item of each issue that was current, at ``until`` for a finished campaign."""
    item = GithubWorkItem
    query = select(
        item.id, item.scope_id, item.issue_number, item.dispatch_status, item.milestone_replaced_at,
        item.first_brief_at, item.dependency_hold, item.pr_number, item.escalation_reason, item.auto_merged_at,
        item.attention_disposition,
        AgentTeamSlot.display_name,
    ).outerjoin(AgentTeamSlot, AgentTeamSlot.id == item.owner_slot_id).where(
        item.scope_id == scope_id, item.issue_number.in_(numbers))
    replaced = item.milestone_replaced_at
    query = query.where(replaced.is_(None)) if until is None else query.where(
        item.created_at <= until, replaced.is_(None) | (replaced > until))
    return {row.issue_number: row for row in await db.execute(query.order_by(item.id))}


def _pull(facts: PullFacts, item) -> Pull | None:
    """The merged pull request that delivered the issue, else the open one of its work item."""
    if facts.records:
        return Pull(facts.records[0].pr_number, "merged")
    if item is None or item.pr_number is None or item.pr_number in facts.closed:
        return None
    if item.escalation_reason == "pr_closed_unmerged":
        return None
    merged = item.pr_number in facts.unlinked or item.auto_merged_at or item.dispatch_status == "merged"
    return Pull(item.pr_number, "merged" if merged else "open")


def _with_states(
    issues: dict, groups: Mapping, scope: TeamGithubScope, items: Mapping, elsewhere: Collection = (),
) -> list[ChainIssue]:
    """``ready`` needs proof: the label, no start, a decision without a hold, and all links read."""
    judged = {key: _judged(issue, issues) for key, issue in issues.items()}
    reopened = {blocker for key, found in judged.items() if not issues[key].done
                for blocker, (_, reason) in found.items() if reason == "blocker_reopened"}
    result = []
    for key, issue in issues.items():
        if issue.done:
            states = {"delivered"} | ({"needs_attention"} if key in reopened else set())
            result.append(replace(issue, states=frozenset(states)))
            continue
        if key in elsewhere:  # this factory does not start it, so it is not ready here and misses no label
            result.append(replace(issue, states=frozenset({"with_another_factory"})))
            continue
        item = items.get(key[1])
        held = any(reason for _, reason in judged[key].values()) or bool(
            item and disposition_kind(item.dispatch_status, item.attention_disposition))
        # The first brief starts an item, also one that is queued again. A withdrawn item is not started work.
        started = item and item.dispatch_status != "cancelled" and item.first_brief_at
        if groups[key] in ("under_way", "attention") or started:
            states = {"needs_attention" if groups[key] == "attention" else "under_way"}
        else:
            labelled = scope.design_label in issue.labels or has_ready_label(issue.labels, scope.dispatch_label)
            states = set() if labelled else {"label_missing"}
            if issue.evaluation is None:  # nobody has decided: the chain says that the links are not read
                issue = replace(issue, links=replace(issue.links, status="unread", complete=False))
            # A pending item is judged as not started, also when the stored decision is from before.
            held = (held or issue.links.status != "read" or not issue.links.complete
                    or bool(replace(issue.evaluation, started=False).hold))
        if held:
            states.add("blocked")
        result.append(replace(issue, states=frozenset(states or {"ready"})))
    return result


async def chain_scopes(db: AsyncSession, campaign_id: int, scope_id: int | None):
    """The campaign and its team's scopes. An unknown campaign, a retired team and another team's scope are refused.

    A caller with a cached reading calls this before the lookup.
    """
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None or await current_context_key(db, "team", campaign.preset_id) != campaign.team_context_key:
        raise FactoryReadError("resource_not_found", 404)
    team = wire.FactoryFilters(team_id=campaign.preset_id)
    scopes = (await db.scalars(repository_query(team).order_by(TeamGithubScope.id))).all()
    if scope_id is not None and scope_id not in {scope.id for scope in scopes}:
        raise FactoryReadError("invalid_filter", 422)
    return campaign, scopes


async def read_chain(db: AsyncSession, campaign_id: int, scope_id: int | None) -> ChainReading:
    campaign, scopes = await chain_scopes(db, campaign_id, scope_id)
    end = campaign.finished_at if campaign.status == "finished" else None
    joined = [scope for scope in scopes if end is None or scope.created_at <= end]
    scope = next((scope for scope in joined if scope.id == scope_id or (scope_id is None and len(joined) == 1)), None)
    reading = ChainReading(
        campaign.id, campaign.selector, campaign.status,
        tuple((each.id, f"{each.repo_owner}/{each.repo_name}") for each in joined), scope and scope.id)
    if scope is None:
        return reading

    filters = wire.WorkFilters(team_id=campaign.preset_id, scope_id=scope.id, campaign_id=campaign.id)
    view = await campaign_view(db, filters, campaign, [scope])
    end = campaign.finished_at if campaign.status == "finished" else None  # it can have finished meanwhile
    # An issue that was closed as completed is done (rule 4), with or without a delivery.
    delivered = {key for key, group in view.groups.items() if group == "done"}
    closed = {key for key, issue in view.issues.items()
              if issue.state == "closed" and issue.state_reason == "completed"} - delivered
    # An open issue of another factory stays in the chain (#2901), so that a blocker is not hidden.
    theirs = {key for key in view.elsewhere if view.issues[key].state != "closed"}
    keys = sorted(view.groups.keys() | closed | theirs)
    repository = f"{scope.repo_owner}/{scope.repo_name}".lower()
    numbers = [number for _, number in keys]
    links = {number: stored.links for number, stored in (await load_links(db, repository, numbers)).items()}
    items = await _items(db, scope.id, numbers, end)
    dependencies = await load_dependencies(db, Reader(frozenset()))
    found = {}
    for key in keys:
        number, item = key[1], items.get(key[1])
        hold = item and item.dispatch_status == "pending" and item.dependency_hold
        found[key] = ChainIssue(
            key, view.issues[key].title, view.issues[key].labels, frozenset(), key in delivered or key in closed,
            "closed_without_delivery" if key in closed - view.elsewhere else None,
            item.display_name.split()[0] if item and (item.display_name or "").split() else None,
            item and item.id, links.get(number) or IssueLinks(key, "unread", False, None, (), None),
            from_json(hold) if hold else dependencies.decisions.get((scope.id, number)))
    issues = _with_states(found, view.groups, scope, items, view.elsewhere)

    slot_labels = await db.scalars(select(AgentTeamSlot.area_labels).where(
        AgentTeamSlot.preset_id == campaign.preset_id).order_by(AgentTeamSlot.position, AgentTeamSlot.id))
    lanes = [label for labels in slot_labels for label in (labels or []) if isinstance(label, str)]
    facts = await pull_facts(db, {key: (repository,) for key in keys})
    pulls = {key[1]: _pull(facts[key], items.get(key[1])) for key in keys}
    read_at = [value.read_at for value in links.values() if value.read_at]
    return replace(
        reading, status=campaign.status, note=view.campaign.note, observed_at=view.campaign.observed_at,
        links_read_at=min(read_at).replace(tzinfo=timezone.utc) if read_at else None,
        chain=build_chain(issues, lanes), issues={issue.key[1]: issue for issue in issues},
        items=items, pulls={number: pull for number, pull in pulls.items() if pull},
        dependencies=dependencies)


_PROBLEM_TEXTS = {"links_unread": "Links not read", "blocker_unknown": "Blocked by an issue that cannot be read"}


def _ordered(states) -> list[ChainState]:
    return sorted(states, key=get_args(ChainState).index)


def _cycle_text(numbers: tuple[int, ...]) -> str:
    names = [f"#{number}" for number in numbers]
    if len(names) == 1:
        return f"{names[0]} waits for itself"
    return f"{', '.join(names[:-1])} and {names[-1]} wait for each other"


def chain_response(reading: ChainReading, generated_at: datetime, reader: Reader) -> wire.CampaignChainResponse:
    """The reading as this reader may see it."""
    head = dict(
        generated_at=generated_at,
        campaign=wire.ChainCampaign(id=reading.campaign_id, selector=reading.selector, status=reading.status),
        repositories=[wire.ChainRepository(scope_id=key, repository=name) for key, name in reading.repositories],
        scope_id=reading.scope_id, note=reading.note, observed_at=reading.observed_at,
        links_read_at=reading.links_read_at)
    chain = reading.chain
    if chain is None:
        return wire.CampaignChainResponse(
            **head, lanes=[], stations=[], links=[], outside=[], problems=[], unplaced=[],
            longest=wire.ChainLongest(issue_numbers=[], length=0, incomplete=False))

    repository = dict(reading.repositories)[reading.scope_id]
    target = BaseTarget(repository, None, "", None)  # of an outside blocker: only the repository counts
    dependencies = replace(reading.dependencies, reader=reader)

    def url(number: int, kind: str = "issues") -> str:
        return f"https://github.com/{repository}/{kind}/{number}"

    def waiting(issue: ChainIssue):
        if issue.done:
            return None
        item = reading.items.get(issue.key[1])
        # As on the Work page. A withdrawn item says nothing, so its issue speaks.
        if item and item.dispatch_status != "cancelled":
            return dependencies.of_item(item)
        return dependencies.of_issue(reading.scope_id, issue.key[1])

    # Visible blockers first. Hidden ones are ordered by what this reader sees of them, so that their order says
    # nothing about their repository or number.
    found = sorted(
        ((each, project_blocker(each.blocker, each.reason, target, reader)) for each in chain.outside),
        key=lambda pair: (True, pair[0].holds, pair[0].reason) if pair[1].hidden else (False, (), ""))
    outside, ids = [], {}
    for index, (each, shown) in enumerate(found, start=1):
        ids[each.blocker.repository, each.blocker.number] = f"outside-{index}"
        outside.append(wire.ChainOutside(
            id=f"outside-{index}", hidden=shown.hidden, repository=shown.repository, issue_number=shown.number,
            title=shown.title, url=shown.url, reason=shown.reason, holds=list(each.holds)))

    stations = []
    for station in chain.stations:
        issue, number = station.issue, station.issue.key[1]
        pull = reading.pulls.get(number)
        stations.append(wire.ChainStation(
            issue_number=number, title=issue.title, url=url(number), column=station.column, lane=station.lane,
            row=station.row, state=station.state, states=_ordered(issue.states), delivery_note=issue.delivery_note,
            owner=issue.owner, work_item_id=issue.work_item_id,
            pull=pull and wire.ChainPull(number=pull.number, url=url(pull.number, "pull"), state=pull.state),
            dependencies=waiting(issue), waits_for=list(station.waits_for),
            outside=[name for key, name in ids.items() if key in station.outside]))

    problems, cycle_of = [], {}
    for index, problem in enumerate(chain.problems):
        blocker = problem.blocker and project_blocker(problem.blocker, "blocker_cancelled", target, reader)
        if problem.reason == "cycle":
            text = _cycle_text(problem.numbers)
            cycle_of.update(dict.fromkeys((*problem.numbers, *problem.behind), index))
        else:
            text = blocker.text if blocker else _PROBLEM_TEXTS[problem.reason]
        problems.append(wire.ChainProblem(
            reason=problem.reason, text=text, issue_numbers=list(problem.numbers), blocker=blocker))

    return wire.CampaignChainResponse(
        **head, lanes=list(chain.lanes), stations=stations, outside=outside, problems=problems,
        links=[wire.ChainLink(from_issue=link.from_number, to_issue=link.to_number, longest=link.longest)
               for link in chain.links],
        longest=wire.ChainLongest(issue_numbers=list(chain.longest.numbers), length=chain.longest.length,
                                  incomplete=chain.longest.incomplete),
        unplaced=[wire.ChainUnplaced(
            issue_number=number, title=reading.issues[number].title, url=url(number),
            state=_ordered(reading.issues[number].states)[-1], states=_ordered(reading.issues[number].states),
            problem=index) for number, index in sorted(cycle_of.items())])
