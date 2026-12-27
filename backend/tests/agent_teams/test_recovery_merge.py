"""Recovery merge gates and evidence, with inert GitHub calls."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1 import agent_teams, deps, factory_maintenance
from app.api.v1.router import router
from app.config import settings
from app.database import get_db
from app.models.database import FactoryAuditEvent, GithubMergeAttempt, OperationsFinding, TeamDirector, UserSession
from app.services import github_accepted_delivery_service as delivery, team_directors_service, user_sessions
from app.services.agent_mail_service import agent_mail_service
from app.services.github_client import GithubClient, GithubClientResponseError, GithubMergeUnconfirmed
from app.services.github_dispatch_service import github_dispatch_service
from app.services.github_verification_service import github_verification_service
from app.services.operations_health_service import operations_health_service
from app.services.principal import Principal
from tests.agent_mail.test_api import _dispatch_approval_fixture
from tests.agent_teams.test_github_verification_service import db as db
from tests.agent_teams.test_merged_item_settlement import stopped_accepted_delivery
from tests.agent_teams.test_scope_amendments import green_runs
from tests.signin_required import required_signin as required_signin
from tests.users.test_user_sessions import issue_session, signin_config as signin_config


pytestmark = [pytest.mark.asyncio, pytest.mark.invariant, pytest.mark.usefixtures("required_signin")]
MERGE_SHA = "e" * 40
REASON = "Deliver the independently accepted changes."
FINDING = "recovery_merge_parent_mismatch"
OPERATOR = {"X-Synth-City-Operator-Token": "synthetic-operator"}


async def _route(db, monkeypatch, client):
    """The router over the test's own session, with the PR read replaced by the fake client's pull. #3222 replaces it."""
    async def merged_pull(db_, scope_, item_):
        return dict(client.pull, merge_commit_sha=MERGE_SHA)

    monkeypatch.setattr(factory_maintenance, "read_merged_pull", merged_pull)
    monkeypatch.setattr(settings, "operator_token", "synthetic-operator")
    app = FastAPI()
    app.include_router(router, prefix=settings.api_v1_prefix)

    async def database():
        yield db
    app.dependency_overrides[get_db] = database
    return app


@pytest_asyncio.fixture
async def stopped_merge(db, monkeypatch, tmp_path, signin_config):
    a, _, github, _, _, _ = await stopped_accepted_delivery(db, monkeypatch, tmp_path)
    a.preset.autonomy_enabled = False
    a.preset.dispatch_paused = True
    a.scope.merge_policy = "human"
    a.scope.max_auto_merges_per_day = 1
    github.check_runs = green_runs(a.head, ["required"])
    github.merge_result = {"merged": True, "sha": MERGE_SHA}
    github.pull["merge_commit_sha"] = "7" * 40  # an open pull request names a test merge
    github.get_commit_parents = AsyncMock(return_value=("a" * 40, a.head))
    users = async_sessionmaker(db.bind, expire_on_commit=False)
    await db.commit()
    user_id, session_id, headers = await issue_session(users, "recovery-director")
    admin_id, _, admin = await issue_session(users, "recovery-admin", role="admin")
    db.add_all(TeamDirector(preset_id=a.scope.preset_id, user_id=user) for user in (user_id, admin_id))
    _, _, undirected_admin = await issue_session(users, "undirected-recovery-admin", role="admin")
    await db.commit()
    app = await _route(db, monkeypatch, github)
    monkeypatch.setattr(agent_teams, "github_client", github)
    url = f"/api/v1/agent-teams/presets/{a.scope.preset_id}/work-items/{a.item.id}/recovery-merge"
    return a, github, app, url, (user_id, session_id, headers), (admin_id, admin), undirected_admin


async def submit(app, url, head, headers):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(url, headers=headers, json={"expected_head_sha": head, "reason": REASON})


@pytest.mark.parametrize("parent_check", ["ok", "mismatch", "unavailable"])
async def test_recovery_merge_records_parent_evidence(db, stopped_merge, parent_check):
    a, github, app, url, (user_id, _, headers), *_ = stopped_merge
    if parent_check == "mismatch":
        github.get_commit_parents.return_value = (a.head, "b" * 40)
    elif parent_check == "unavailable":
        github.get_commit_parents.side_effect = GithubClientResponseError("Synthetic observation failure")

    response = await submit(app, url, a.head, headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "merged", "pr_number": 5, "head_sha": a.head,
                               "merge_commit_sha": MERGE_SHA, "parent_check": parent_check}
    assert github.merge_head_shas == [a.head]
    github.get_commit_parents.assert_awaited_once_with(a.scope.repo_owner, a.scope.repo_name, MERGE_SHA)
    await db.refresh(a.item)
    assert a.item.dispatch_status == "merged" and a.item.auto_merged_at
    assert await github_verification_service._auto_merge_budget_exhausted(db, a.scope)
    assert await db.scalar(select(GithubMergeAttempt.status)) == "merged"
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "recovery_merge"))
    assert event.actor_user_id == user_id and event.sanitized_reason == REASON
    assert event.after_values["merge_commit_sha"] == MERGE_SHA
    assert event.after_values["parent_check"] == parent_check
    delivery_fact = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "delivery_evidence"))
    assert delivery_fact.context_snapshot["merge_commit_sha"] == MERGE_SHA  # #2686: whatever the parents show
    findings = (await db.scalars(select(OperationsFinding))).all()
    if parent_check == "ok":
        assert findings == []
    else:
        assert len(findings) == 2
        by_kind = {finding.kind: finding for finding in findings}
        assert set(by_kind) == {FINDING, "supervisor_notice_uncovered"}
        assert by_kind[FINDING].work_item_id == a.item.id and MERGE_SHA in by_kind[FINDING].detail
        assert by_kind["supervisor_notice_uncovered"].subject == f"team:{a.scope.preset_id}:operations_finding"


async def test_recovery_merge_finding_failure_preserves_settlement(db, stopped_merge, monkeypatch):
    a, github, app, url, (_, _, headers), *_ = stopped_merge
    github.get_commit_parents.side_effect = TimeoutError("Synthetic parent timeout")
    publish_notice = operations_health_service._add_operator_notice
    monkeypatch.setattr(operations_health_service, "_add_operator_notice", AsyncMock(
        side_effect=RuntimeError("Synthetic finding publication failure")))
    response = await submit(app, url, a.head, headers)
    assert response.status_code == 200 and response.json()["parent_check"] == "unavailable"
    await db.refresh(a.item)
    await db.refresh(a.scope)
    assert a.item.dispatch_status == "merged" and a.item.auto_merged_at
    assert await github_verification_service._auto_merge_budget_exhausted(db, a.scope)
    audit = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "recovery_merge"))
    assert audit.after_values["parent_check"] == "unavailable" and audit.after_values["merge_commit_sha"] == MERGE_SHA
    assert await db.scalar(select(GithubMergeAttempt.status)) == "merged"
    assert await db.scalar(select(OperationsFinding)) is None

    monkeypatch.setattr(operations_health_service, "_add_operator_notice", publish_notice)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    monkeypatch.setattr(operations_health_service, "_session", sessions)
    await db.commit()
    for _ in range(2):
        await operations_health_service.record_poll_success(a.scope.repo_owner, a.scope.repo_name)
    async with sessions() as view:
        findings = (await view.scalars(select(OperationsFinding))).all()
        assert sorted((finding.kind, finding.work_item_id) for finding in findings) == [
            (FINDING, a.item.id), ("supervisor_notice_uncovered", None),
        ]
        assert all(finding.occurrences == 1 for finding in findings)


async def recovery_at_request_deadline(stopped_merge, monkeypatch, *, remove_settlement_protection=False):
    a, github, app, url, (_, _, headers), *_ = stopped_merge
    timeout_at = asyncio.timeout_at
    budget = None
    original_merge = github.merge_pull

    def track_budget(when):
        nonlocal budget
        budget = timeout_at(when)
        if remove_settlement_protection:
            reschedule = budget.reschedule

            def keep_expiry(deadline):
                if deadline is not None:
                    reschedule(deadline)

            monkeypatch.setattr(budget, "reschedule", keep_expiry)
        return budget

    async def confirm_at_expiry(*args, **kwargs):
        result = await original_merge(*args, **kwargs)
        budget.reschedule(asyncio.get_running_loop().time())
        return result

    async def parent_timeout(*_args):
        await asyncio.sleep(0)
        raise TimeoutError("Synthetic parent timeout")

    monkeypatch.setattr(asyncio, "timeout_at", track_budget)
    monkeypatch.setattr(github, "merge_pull", confirm_at_expiry)
    github.get_commit_parents.side_effect = parent_timeout
    response = await submit(app, url, a.head, headers)
    if github.merge_head_shas != [a.head]:
        pytest.fail("The fake GitHub merge was not confirmed.")
    return response


async def test_recovery_settles_after_confirmation_at_the_merge_deadline(db, stopped_merge, monkeypatch):
    response = await recovery_at_request_deadline(stopped_merge, monkeypatch)
    assert response.status_code == 200 and response.json()["parent_check"] == "unavailable"
    a, *_ = stopped_merge
    await db.refresh(a.item)
    assert a.item.dispatch_status == "merged" and a.item.auto_merged_at


@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The request deadline must not roll back a confirmed merge.")
async def test_confirmed_merge_deadline_guard_removal(stopped_merge, monkeypatch):
    response = await recovery_at_request_deadline(stopped_merge, monkeypatch, remove_settlement_protection=True)
    assert response.status_code == 200


async def prepare_refusal(db, stopped_merge, monkeypatch, case):
    a, github, _, _, (user_id, session_id, headers), (admin_id, _), undirected_admin = stopped_merge
    head = a.head
    if case == "review hold":
        github.issue["labels"] = [{"name": a.scope.review_hold_label}]
    elif case == "operator hold":
        monkeypatch.setattr(delivery, "hold_code", lambda: "hold")
    elif case == "hold after checks":
        original = agent_teams._check_recovery_director

        async def hold_during_final_authority(*args):
            await original(*args)
            monkeypatch.setattr(delivery, "hold_code", lambda: "hold")

        monkeypatch.setattr(agent_teams, "_check_recovery_director", hold_during_final_authority)
    elif case == "wrong head":
        head = "b" * 40
    elif case == "undirected admin":
        headers = undirected_admin
    else:
        async def change_during_checks(*_args):
            if case == "head moved":
                github.pull["head"] = dict(github.pull["head"], sha="b" * 40)
            elif case == "director removed":
                await team_directors_service.remove_director(db, Principal(admin_id, "admin", "session", "api"),
                                                             a.scope.preset_id, user_id)
                await db.commit()
            elif case == "session revoked":
                assert await user_sessions.revoke_session(db, session_id, owner_id=user_id)
                await db.commit()
            return github.check_runs

        monkeypatch.setattr(github, "list_check_runs_for_ref", change_during_checks)
    return head, headers


@pytest.mark.parametrize("case,status,code", [
    ("review hold", 409, "accepted_delivery_pr_ineligible"),
    ("operator hold", 409, "operator_hold"),
    ("hold after checks", 409, "operator_hold"),
    ("wrong head", 409, "current_accepted_review_required"),
    ("head moved", 409, "revision_review_head_changed"),
    ("director removed", 403, "not_team_director"),
    ("session revoked", 401, "user_session_invalid"),
    ("undirected admin", 403, "not_team_director"),
])
async def test_recovery_merge_refuses_when_evidence_or_authority_changes(
    db, stopped_merge, monkeypatch, case, status, code,
):
    _, github, app, url, *_ = stopped_merge
    head, headers = await prepare_refusal(db, stopped_merge, monkeypatch, case)
    response = await submit(app, url, head, headers)
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert (detail["code"] if isinstance(detail, dict) else detail) == code
    assert github.merge_head_shas == []
    github.get_commit_parents.assert_not_awaited()


@pytest.mark.parametrize("case", ["review hold", "hold after checks", "director removed", "session revoked"])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Each removed merge guard must reach the inert boundary.")
async def test_recovery_merge_guard_removal(db, stopped_merge, monkeypatch, case):
    _, github, app, url, *_ = stopped_merge
    head, headers = await prepare_refusal(db, stopped_merge, monkeypatch, case)
    if case == "review hold":
        monkeypatch.setattr(github_verification_service, "_review_hold_note", AsyncMock(return_value=None))
    elif case == "hold after checks":
        checked_authority = agent_teams._check_recovery_director

        async def remove_final_hold(*args):
            await checked_authority(*args)
            monkeypatch.setattr(delivery, "hold_code", lambda: None)

        monkeypatch.setattr(agent_teams, "_check_recovery_director", remove_final_hold)
    elif case == "director removed":
        from app.services import supervisor_ownership
        monkeypatch.setattr(supervisor_ownership, "is_active_team_director", AsyncMock(return_value=True))
    else:
        original_resolver = factory_maintenance.resolve_session_identity
        _, _, original_headers = stopped_merge[4]
        user_and_session = await original_resolver(db, original_headers["X-Synth-City-User-Session"],
                                                   datetime.now(timezone.utc), touch=False)
        if user_and_session is None:
            pytest.fail("The synthetic session was not initially valid.")
        monkeypatch.setattr(factory_maintenance, "resolve_session_identity", AsyncMock(return_value=user_and_session))
    request_merge = AsyncMock(side_effect=GithubMergeUnconfirmed(False))
    monkeypatch.setattr(github, "merge_pull", request_merge)
    response = await submit(app, url, head, headers)
    if request_merge.await_count != 1 or response.json()["detail"] != "accepted_delivery_merge_refused":
        pytest.fail("The inert merge boundary was not reached.")
    assert request_merge.await_count == 0


async def trace_recovery_authority_lock(db, stopped_merge, monkeypatch, lock_kind, *, remove_lock=False):
    a, github, app, url, (_, session_id, headers), *_ = stopped_merge
    trace = []
    inert_merge = AsyncMock(side_effect=GithubMergeUnconfirmed(False))
    monkeypatch.setattr(github, "merge_pull", inert_merge)

    if lock_kind == "team policy":
        policy_lock = delivery.serialize_policy_write
        check_authority = agent_teams._check_recovery_director

        async def take_policy_lock(session):
            if not remove_lock:
                await policy_lock(session)
                trace.append("lock")

        async def read_director(*args):
            trace.append("read")
            await check_authority(*args)

        monkeypatch.setattr(delivery, "serialize_policy_write", take_policy_lock)
        monkeypatch.setattr(agent_teams, "_check_recovery_director", read_director)
    else:
        scalar = db.scalar
        resolve_session = factory_maintenance.resolve_session_identity

        async def observe_session_query(statement, *args, **kwargs):
            columns = getattr(statement, "column_descriptions", ())
            if not any(column["entity"] is UserSession for column in columns):
                return await scalar(statement, *args, **kwargs)
            if remove_lock:
                statement = select(UserSession.id).where(statement.whereclause)
            selected_id = await scalar(statement, *args, **kwargs)
            sql = str(statement.compile(dialect=postgresql.dialect()))
            if selected_id == session_id and sql.endswith("FOR UPDATE"):
                trace.append("lock")
            return selected_id

        async def read_session(*args, **kwargs):
            trace.append("read")
            return await resolve_session(*args, **kwargs)

        monkeypatch.setattr(db, "scalar", observe_session_query)
        monkeypatch.setattr(factory_maintenance, "resolve_session_identity", read_session)

    response = await submit(app, url, a.head, headers)
    if inert_merge.await_count != 1 or response.json()["detail"] != "accepted_delivery_merge_refused":
        pytest.fail("The inert merge boundary was not reached.")
    if trace.count("read") != 1:
        pytest.fail("The caller authority was not re-read exactly once.")
    return trace


@pytest.mark.parametrize("lock_kind", ["team policy", "user session"])
async def test_recovery_authority_lock_precedes_lookup(db, stopped_merge, monkeypatch, lock_kind):
    assert await trace_recovery_authority_lock(db, stopped_merge, monkeypatch, lock_kind) == ["lock", "read"]


@pytest.mark.parametrize("lock_kind", ["team policy", "user session"])
@pytest.mark.removal_probe
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="The final caller read requires its serialization lock.")
async def test_recovery_authority_lock_removal(db, stopped_merge, monkeypatch, lock_kind):
    assert await trace_recovery_authority_lock(
        db, stopped_merge, monkeypatch, lock_kind, remove_lock=True,
    ) == ["lock", "read"]


@pytest.mark.parametrize("caller", ["director", "operator", "leader"])
async def test_retry_records_the_actual_caller(db, monkeypatch, signin_config, caller):
    monkeypatch.setattr(settings, "mail_capability_tokens_required", True)
    monkeypatch.setattr(deps.peer_process, "pane_is_alive", lambda pid, start: (pid, start) == (1000, "start-0"))
    monkeypatch.setattr(agent_mail_service, "auto_nudge_members", AsyncMock())
    item, members, tokens = await _dispatch_approval_fixture(db)
    leader_id = members[0].id
    await github_dispatch_service.escalate(db, item, "abandoned_by_operator")
    await db.commit()
    users = async_sessionmaker(db.bind, expire_on_commit=False)
    user_id, _, director = await issue_session(users, "retry-director")
    db.add(TeamDirector(preset_id=members[0].team_preset_id, user_id=user_id))
    await db.commit()
    app = await _route(db, monkeypatch, None)
    headers = {"director": director, "operator": OPERATOR,
               "leader": {"X-Synth-City-Session-Token": tokens[0]}}[caller]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/v1/agent-teams/github-work-items/{item.id}/retry",
                                     headers=headers, json={"reason": REASON})
    assert response.status_code == 200, response.text
    event = await db.scalar(select(FactoryAuditEvent).where(FactoryAuditEvent.event_kind == "work_item_retry"))
    assert event.sanitized_reason == REASON
    assert event.actor_reference == {
        "director": f"user:{user_id}", "operator": "shared-operator-credential", "leader": f"member:{leader_id}",
    }[caller]


@pytest.mark.parametrize("case", ["ordered", "wrong commit", "invalid parent"])
async def test_github_commit_parents_are_bound_to_the_requested_sha(case):
    payload = {"sha": MERGE_SHA, "parents": [{"sha": "a" * 40}, {"sha": "b" * 40}]}
    if case == "wrong commit":
        payload["sha"] = "c" * 40
    elif case == "invalid parent":
        payload["parents"][1] = {}

    def respond(request):
        assert request.method == "GET"
        assert request.url.path == f"/repos/o/r/git/commits/{MERGE_SHA}"
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="https://api.github.com") as http:
        github = GithubClient(http, token="fixture")
        if case == "ordered":
            assert await github.get_commit_parents("o", "r", MERGE_SHA) == ("a" * 40, "b" * 40)
        else:
            with pytest.raises(GithubClientResponseError):
                await github.get_commit_parents("o", "r", MERGE_SHA)
