"""The dependency gate of a dispatch round: what a poll reads and decides, and the last checks before a start."""
from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AgentTeamSlot, GithubWorkItem, GithubWorkspace, TeamGithubScope
from app.services.campaign_progress_service import IssueKey
from app.services.campaign_record_service import milestone_title
from app.services.dependency_facts import (
    ProofRound, RequestRoom, RoundOver, _CountedClient, load_facts, prove, read_target,
)
from app.services.dependency_hold_service import (
    WaitingItem, _as_read, hold_text, hold_unstarted, load_waiting, release_held, store_decision,
    store_evaluation, unjudged,
)
from app.services.dependency_rules import BaseTarget, Evaluation, evaluate, to_json
from app.services.github_client import GithubClient, GithubClientResponseError
from app.services.github_dispatch_difficulty import difficulty_from_labels, tier_allows_difficulty
from app.services.github_rate_limit_service import GithubRateLimited, github_rate_limit_service
from app.services.github_withdrawal_service import _still_as_read, withdraw_unstarted
from app.services.github_workspace_service import github_workspace_service
from app.services.issue_links_service import Blocker, IssueLinks, blocker_from, read_links, total_blocked_by
from app.services.operations_health_service import operations_health_service
from app.services.other_factory_label_service import OTHER_FACTORY_NOTE, has_other_ready_label
from app.services.ready_list_service import ReadyList, absent_rows, has_ready_label, read_issue, read_ready_list
from app.services.session_recovery import recover_session
from app.services.unstarted_release import release_unstarted
from app.services.work_item_states import disposition_kind

logger = logging.getLogger(__name__)

ROUND_MARKS = 50  # requests for the issues of marks, for one scope in one use of a round


class MarkReader:
    """Reads the issues that marks wait for, each at most once. Make one for each use: a reading gets old."""

    def __init__(self):
        self._room = RequestRoom(ROUND_MARKS)  # many marks must not use up the requests for the proofs
        self._read: dict[int, Blocker | None] = {}

    async def read(
        self, client: GithubClient, scope: TeamGithubScope, target: BaseTarget, number: int,
    ) -> Blocker | None:
        """``None``: the issue could not be read, and that holds."""
        if number not in self._read:
            self._read[number] = None
            repository = f"{scope.repo_owner}/{scope.repo_name}"
            try:
                issue = await read_issue(_CountedClient(client, self._room), repository, number)
                self._read[number] = issue and blocker_from(repository, target.repository_id, issue)
            except (RoundOver, GithubClientResponseError):
                pass
        return self._read[number]


@dataclass(frozen=True)
class GateRound:
    """What the starts of one round share for a scope."""

    ready: ReadyList  # only what the gate has let go in this round starts
    target: BaseTarget  # that the poll of this round has read
    client: GithubClient
    # Not the room of the poll. A poll that used up its own requests must not hold what it has just let go.
    room: RequestRoom = field(default_factory=RequestRoom)
    turns: dict[int, IssueKey] = field(default_factory=dict)
    marks: MarkReader = field(default_factory=MarkReader)  # the poll has read them too early for a start


@dataclass(frozen=True)
class RouteFacts:
    """Where the second reading sends the issue, by the rules of admission and routing."""

    labels: frozenset[str]
    issue_type: Literal["code", "design"]
    difficulty: str | None
    lane: frozenset[int]  # the builders that the area labels name
    milestone: str | None
    teams: frozenset[int]  # whose issue it is by its milestone; more than one: nobody can say
    owner_slot_id: int


@dataclass(frozen=True)
class StartCheck:
    outcome: Literal["start", "held", "withdraw", "rerouted", "unreadable", "other_factory"]
    evaluation: Evaluation | None
    issue: Mapping | None  # the second reading
    route: RouteFacts | None
    read_at: datetime  # naive UTC, before the request
    proofs: ProofRound | None = None  # what ``evaluation`` used; None: it has no facts of a blocker


class DependencyGate:
    async def read_scope(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient,
    ) -> tuple[ReadyList, dict[int, IssueLinks]]:
        """Read the ready list, and the links of its issues. ``db`` must have no pending writes: this commits."""
        await db.commit()  # no request runs in a transaction
        owner, name = scope.repo_owner, scope.repo_name
        ready = await read_ready_list(client, scope, absent=absent_rows(db, scope))
        return ready, await read_links(client, owner, name, {
            number: total_blocked_by(issue) for number, issue in ready.listed.items()})

    async def evaluate_scope(
        self, db: AsyncSession, scope: TeamGithubScope, client: GithubClient, ready: ReadyList,
        links: Mapping[int, IssueLinks],
    ) -> GateRound:
        """Decide for every pending item of the scope, and release what a held one had reserved.

        For a stopped item with a "waiting" mark it only stores what it finds. The result is for the starts of the same
        round.

        ``links``: of the listed issues. The links of another issue are unread, and that holds an item that has not
        started. ``db`` must have no pending writes: this commits. A failure is logged and holds or skips an item; only
        a REST limit of GitHub raises.
        """
        scope_id = scope.id  # a failed release rolls back, and that expires `scope`
        repository = f"{scope.repo_owner}/{scope.repo_name}".lower()
        items = await load_waiting(db, scope)  # this ends the transaction, so the finding has one of its own
        waiting, stopped = ([item for item in items if item.stopped == value] for value in (False, True))
        # Before the requests: a REST limit ends the round, and the finding must open or close in this very poll.
        await operations_health_service.record_unread_links(
            scope_id, _unread(waiting, ready, links), _links_paused_until(client))
        needs = dict.fromkeys(item.reservation.item_id for item in waiting)  # None: this round does not know
        # Links never hold a started item. When its issue was not read, nothing follows, also not that it may start.
        waiting = [item for item in waiting
                   if not (item.started and ready.issue(item.issue_number) is None)]
        target, facts = BaseTarget(repository, None, scope.base_ref, None), None
        items = [*waiting, *stopped]
        if not items:
            await operations_health_service.settle_base_checks(scope_id, needs)
            return GateRound(ready, target, client)
        found, marks = {}, {}
        for item in items:
            issue, read = (repository, item.issue_number), links.get(item.issue_number)
            found[issue] = read if read and read.issue == issue else IssueLinks(issue, "unread", False, None, (), None)
        blockers = {blocker for each in found.values() for blocker in each.blockers}
        room = RequestRoom()  # one for the whole round
        try:
            target = await read_target(db, client, scope, room=room)
            reader = MarkReader()
            marks = {item.mark_issue: await reader.read(client, scope, target, item.mark_issue)
                     for item in items if item.mark_issue is not None}
            blockers |= {mark for mark in marks.values() if mark}
            proofs = await prove(db, client, scope, blockers, target, room=room)
            # Again, after the requests: a merge or new work can have come meanwhile.
            facts = await load_facts(db, blockers, target, proofs)
            await db.commit()
        except GithubRateLimited:
            raise
        except Exception as error:  # noqa: BLE001 - the items without links can still start
            await _failed(db, "The facts", scope_id, error)
        for item in items:
            issue = repository, item.issue_number
            # The time of the oldest reading: a slow round with old links must not replace a later decision.
            options = {"started": item.started, "observed_at": ready.read_started_at,
                       "mark_event_id": None if item.mark_issue is None else item.reservation.mark_event_id}
            links, mark, evaluation = found[issue], marks.get(item.mark_issue), None
            if facts is not None:
                try:
                    evaluation = evaluate(issue, target, links, mark, facts, **options)
                    if not item.stopped and target.head_sha and (item.mark_issue is None or mark) and (
                            item.started or links.status == "read" and links.complete):
                        needs[item.reservation.item_id] = target, evaluation.required_shas
                    evaluation = _still_missing(item.reservation.item_id, evaluation)
                except Exception as error:  # noqa: BLE001 - one bad item must not stop the others
                    await _failed(db, f"Issue {item.issue_number}", scope_id, error)
            if evaluation is None:
                evaluation = _without_facts(issue, target, links, **options)
            try:
                if item.stopped:
                    await store_evaluation(db, item, evaluation)
                elif await store_decision(db, item, evaluation, source="poll"):
                    await release_held(db, scope, item, evaluation)
            except GithubRateLimited:
                raise
            except Exception as error:  # noqa: BLE001 - without a stored decision the item does not start
                await _failed(db, f"The decision for issue {item.issue_number}", scope_id, error)
        await operations_health_service.settle_base_checks(scope_id, needs)
        return GateRound(ready, target, client)


def _unread(waiting: Collection[WaitingItem], ready: ReadyList, links: Mapping[int, IssueLinks]) -> set[int]:
    """The waiting issues whose links this round tried to read and could not.

    It does not ask for the links of an issue that lost its label, so such an issue is not one of them.
    """
    return {number for number in (item.issue_number for item in waiting)
            if number in ready.unreadable
            or number in ready.listed and (number not in links or links[number].status != "read")}


def _links_paused_until(client: GithubClient) -> datetime | None:
    """The end of a known GraphQL cooldown of the credential that reads the links."""
    if isinstance(client, GithubClient):  # the client of the test instance sends nothing
        try:
            github_rate_limit_service.require_available(client._headers().get("Authorization"), resource="graphql")
        except GithubRateLimited as limited:
            return limited.retry_at
    return None


def _without_facts(issue: IssueKey, target: BaseTarget, links: IssueLinks, **options) -> Evaluation:
    """Only a confirmed count of 0 and no mark let the item go. Everything else is unread, and that holds."""
    if links.status != "read" or not links.complete or links.total != 0:
        links = IssueLinks(issue, "unread", False, links.total, (), None)
    return evaluate(issue, target, links, None, {}, **options)


def _without_merges(evaluation: Evaluation, missing: Collection[str]) -> Evaluation:
    return replace(evaluation, results=tuple(
        replace(result, done=False, reason="merge_not_in_base")
        if result.done and result.required_sha in missing else result for result in evaluation.results))


def _still_missing(item_id: int, evaluation: Evaluation) -> Evaluation:
    """GitHub has the merges, but the last workspaces did not: hold the item until the next try."""
    return _without_merges(evaluation, operations_health_service.missing_from_base(
        item_id, evaluation.target, evaluation.required_shas))


async def check_workspace(
    scope_id: int, item: GithubWorkItem, evaluation: Evaluation, workspace: GithubWorkspace, base_ref: str,
) -> Evaluation | None:
    """Prove with git that the workspace has the merges for which the item waited. ``None``: it has them all.

    The branch must have the same name too: two names can be one commit today and differ tomorrow. An item that needs no
    merge has nothing to prove.
    """
    required, prepared = evaluation.required_shas, base_ref.removeprefix("origin/")
    if not required:
        return None
    missing = (required if prepared != evaluation.target.branch
               else await github_workspace_service.missing_merges(workspace, required))
    await operations_health_service.record_base_check(scope_id, item, evaluation.target, missing, prepared)
    return _without_merges(evaluation, missing) if missing else None


async def _evaluate_again(
    db: AsyncSession, scope: TeamGithubScope, gate_round: GateRound, item: GithubWorkItem, issue: Mapping,
    read_at: datetime,
) -> tuple[Evaluation, ProofRound | None]:
    client, target, scope_id = gate_round.client, gate_round.target, scope.id
    key = f"{scope.repo_owner}/{scope.repo_name}".lower(), item.issue_number
    # A confirmed count of 0 sends no request, so an item without links starts also when GraphQL is limited.
    links = (await read_links(client, scope.repo_owner, scope.repo_name, {key[1]: total_blocked_by(issue)}))[key[1]]
    mark = mark_event_id = None
    if disposition_kind(item.dispatch_status, item.attention_disposition) == "waiting":
        mark_event_id = item.attention_disposition["audit_event_id"]
        mark = await gate_round.marks.read(
            client, scope, target, item.attention_disposition["dependency_issue_number"])
    options = {"started": item.first_brief_at is not None, "observed_at": read_at, "mark_event_id": mark_event_id}
    blockers = {*links.blockers, *((mark,) if mark else ())}
    if not blockers:
        return evaluate(key, target, links, None, {}, **options), None
    try:
        proofs = await prove(db, client, scope, blockers, target, room=gate_round.room, turns=gate_round.turns)
        facts = await load_facts(db, blockers, target, proofs)
        await db.commit()
        return evaluate(key, target, links, mark, facts, **options), proofs
    except GithubRateLimited:
        raise
    except Exception as error:  # noqa: BLE001 - what is not known holds, and the next item is tried
        await _failed(db, f"Issue {key[1]}", scope_id, error)
        return _without_facts(key, target, links, **options), None


async def decide_again(db: AsyncSession, check: StartCheck, *, started: bool) -> Evaluation:
    """Judge the blockers of a start check with the current records of the factory.

    It sends no request and does not commit, so it can run under a writer lock.
    """
    before = check.evaluation
    if check.proofs is None:
        return before
    mark = next((result.blocker for result in before.results if result.from_mark), None)
    facts = await load_facts(db, {result.blocker for result in before.results}, before.target, check.proofs)
    return evaluate(before.issue, before.target, before.links, mark, facts, started=started,
                    observed_at=before.observed_at, mark_event_id=before.mark_event_id)


async def check_start(
    db: AsyncSession, scope: TeamGithubScope, gate_round: GateRound, item: GithubWorkItem,
    *, owner_slot_id: int, routing_method: str, slots: Sequence[AgentTeamSlot], leader_slot_id: int | None,
) -> StartCheck:
    """Read the issue again, and say whether the chosen builder may still start it. It changes no item.

    ``db`` must have no pending writes: this commits, so no request runs in a transaction. A REST limit raises.
    """
    from app.services.github_dispatch_service import NO_AREA_LABELS, builders_for, reviewer_roles
    from app.services.github_watcher_service import matches_milestone_route, milestone_routes

    await db.commit()
    client, started, read_at = gate_round.client, item.first_brief_at is not None, datetime.utcnow()
    issue = await read_issue(client, f"{scope.repo_owner}/{scope.repo_name}", item.issue_number)
    # GitHub can answer with an older state than the one that the poll has seen.
    if issue is None or datetime.fromisoformat(issue["updated_at"]).astimezone(timezone.utc).replace(
            tzinfo=None) < item.github_updated_at:
        return StartCheck("unreadable", None, None, None, read_at)
    labels, title = frozenset(label["name"] for label in issue["labels"]), milestone_title(issue)
    routes = await milestone_routes(db, scope)
    await db.commit()
    difficulty = difficulty_from_labels(labels)
    route = RouteFacts(
        labels=labels, issue_type="design" if scope.design_label in labels else "code", difficulty=difficulty,
        lane=frozenset(slot.id for slot in builders_for(
            slots, labels, difficulty, leader_slot_id, reviewer_roles(scope))[2]),
        milestone=title, owner_slot_id=owner_slot_id,
        teams=frozenset({scope.preset_id}) if matches_milestone_route(routes, scope.preset_id, title) else
        frozenset(team for team, configured in routes.items() if configured and configured == title))
    owner = next((slot for slot in slots if slot.id == owner_slot_id), None)
    # A person can choose a builder that no area label names. Only a choice of the dispatcher follows the labels. In a
    # team without area labels it follows that too: a label added meanwhile routes the issue again.
    follows_labels = routing_method in ("label", NO_AREA_LABELS) or routing_method == "classified" and bool(route.lane)
    same_choice = (
        route.issue_type == item.issue_type and owner is not None
        and tier_allows_difficulty(owner.capability_tier, difficulty)
        and (owner_slot_id in route.lane or not follows_labels))
    outcome = None
    if issue["state"] == "closed" and not started:
        outcome = "withdraw"
    elif route.teams != {scope.preset_id}:  # with two teams for one milestone, admission gives it to neither
        outcome = "rerouted"
    elif not has_ready_label(labels, scope.dispatch_label):
        outcome = "withdraw"
    elif not started and has_other_ready_label(scope, labels):
        outcome = "other_factory"
    elif not (same_choice or started):
        outcome = "rerouted"
    if outcome:
        return StartCheck(outcome, None, issue, route, read_at)
    evaluation, proofs = await _evaluate_again(db, scope, gate_round, item, issue, read_at)
    evaluation = _still_missing(item.id, evaluation)
    if isinstance(client, GithubClient):
        client.require_poll_available()  # a limit that a request met on the way ends the round, and holds nothing
    return StartCheck("held" if evaluation.hold else "start", evaluation, issue, route, read_at, proofs)


async def refuse_unstarted(db: AsyncSession, scope: TeamGithubScope, item: WaitingItem, check: StartCheck) -> bool:
    """Write why the item does not start and give back what it had reserved, in one transaction.

    ``item``: as it was before the check. False: it changed meanwhile, or its workspace could not be released.
    ``db`` must have no pending writes: this commits.
    """
    if check.outcome == "withdraw":
        return await withdraw_unstarted(
            db, scope, item.reservation, issue=check.issue, observed_at=check.read_at,
            reason="issue_closed" if check.issue["state"] == "closed" else "label_removed")
    if check.outcome == "held":
        return await hold_unstarted(db, scope, item, check.evaluation, source="start")
    if check.outcome == "other_factory":
        return await release_unstarted(
            db, scope, item.reservation, only_if=_as_read(item),
            then=dict(dispatch_status="pending", pending_reason="other_factory_label", status_note=OTHER_FACTORY_NOTE))
    if check.outcome == "unreadable":
        return await release_unstarted(
            db, scope, item.reservation, only_if=_as_read(item),
            then=dict(dispatch_status="pending", pending_reason="issue_unreadable", status_note=None))
    return await release_unstarted(  # the next poll routes it again
        db, scope, item.reservation, only_if=(*_as_read(item), *_still_as_read(scope, check.issue)),
        then=dict(dispatch_status="pending", pending_reason=None, status_note=None))


async def refuse_assignment(
    db: AsyncSession, scope: TeamGithubScope, item: WaitingItem, identity: tuple, evaluation: Evaluation | None,
    *, source: Literal["assignment", "workspace"] = "assignment",
) -> bool:
    """Give back what the caller's own claim had reserved, with the new hold when there is one.

    ``item``: as it is now, with the lease and the mark that it has now. ``identity``: of the claim. False: the item
    changed meanwhile, or its workspace could not be released.
    """
    item = replace(item, reservation=replace(item.reservation, identity=identity, own_claim=True))
    if evaluation and evaluation.hold and await hold_unstarted(db, scope, item, evaluation, source=source):
        return True
    kept = None
    if source == "workspace":  # the scope has changed, and the workspace can still stay reserved
        unknown = unjudged(scope, evaluation)
        text = await hold_text(db, unknown)
        kept = dict(dependency_hold={**to_json(unknown), "source": source, "status_note": text},
                    dependency_checked_at=evaluation.observed_at)
    return await release_unstarted(  # without a hold, or when a later round has decided
        db, scope, item.reservation, if_kept=kept,
        then=dict(dispatch_status="pending", pending_reason=None, status_note=None))


async def _failed(db: AsyncSession, what: str, scope_id: int, error: Exception) -> None:
    """Log only the type: the text of an error can hold a request or text from GitHub."""
    logger.warning("%s of scope %s could not be evaluated: %s", what, scope_id, type(error).__name__)
    await recover_session(db, error, discard=True)
