"""Independent review regressions using disposable, file-backed SQLite."""
import sqlite3
from datetime import datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError

from app.api.v1 import agent_mail
from app.database import get_db
from app.main import app
from app.models.database import GithubApprovalRequest, GithubWorkItem, GithubWorkspace, MailAgentSession, MailMessage, MailReceipt
from app.models.schemas import MailApprovalRequestCreate
from app.services.github_approval_service import GithubApprovalError, github_approval_service
from app.services.github_initial_approval_recovery import cancel_stranded_initial_approval
from tests.agent_teams.test_initial_approval_atomicity import _approval_database


@pytest_asyncio.fixture
async def review_db(tmp_path, monkeypatch):
    async with _approval_database(tmp_path, monkeypatch) as approval:
        yield approval



async def submit(f, summary="bounded", db=None):
    if db is None:
        async with f.maker() as db:
            return await submit(f, summary, db)
    session = await db.get(MailAgentSession, f.session_id)
    return await agent_mail.request_work_item_approval(MailApprovalRequestCreate(work_item_id=f.item_id, dispatch_nonce=f.nonce, summary=summary), session, db)



async def counts(f):
    async with f.maker() as db:
        return tuple([await db.scalar(select(func.count()).select_from(model)) for model in (GithubApprovalRequest, MailMessage, MailReceipt)])



def busy(code=sqlite3.SQLITE_BUSY):
    original = sqlite3.OperationalError("database is locked")
    original.sqlite_errorcode = code
    original.sqlite_errorname = "SQLITE_BUSY"
    return OperationalError("INSERT INTO mail_messages", {"secret": "private-body"}, original)



async def stranded(f, delivery="missing"):
    if delivery != "missing":
        response = await submit(f)
        request_id = response.id
    async with f.maker() as db:
        item = await db.get(GithubWorkItem, f.item_id)
        if delivery == "missing":
            approval, _ = await github_approval_service.create_initial_request(db, item, authenticated_owner_member_id=f.owner_id, summary="bounded")
            request_id = approval.id
        else:
            approval = await db.get(GithubApprovalRequest, request_id)
            if delivery == "orphan":
                approval.request_message_id = None
        item.dispatch_status = "escalated"
        item.escalation_reason = "plan_blocked"
        await db.commit()
    return request_id



async def cancel(f, request_id, reason="safe recovery"):
    async with f.maker() as db:
        return await cancel_stranded_initial_approval(db, work_item_id=f.item_id, request_id=request_id, dispatch_nonce=f.nonce, reason=reason)



@pytest.mark.invariant
@pytest.mark.asyncio
async def test_cancel_preserves_history_and_supersedes_mail(tmp_path_factory):
    for delivery in ['missing', 'linked', 'orphan']:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _approval_database(tmp_path, monkeypatch) as review_db:
                await _assert_cancel_preserves_history_and_supersedes_mail(review_db, delivery)


async def _assert_cancel_preserves_history_and_supersedes_mail(review_db, delivery):
    f = review_db
    request_id = await stranded(f, delivery)
    first = await cancel(f, request_id)
    second = await cancel(f, request_id)
    assert first.status == second.status == "superseded"
    assert first.superseded_at == second.superseded_at
    assert first.reason == "Operator cancelled initial approval: safe recovery"
    with pytest.raises(GithubApprovalError):
        await cancel(f, request_id, reason="different reason")
    async with f.maker() as db:
        item = await db.get(GithubWorkItem, f.item_id)
        assert item.dispatch_status == "escalated" and item.dispatch_nonce == f.nonce and item.approval_round_count == 1
        messages = (await db.scalars(select(MailMessage))).all()
        assert all(m.request_status == "superseded" for m in messages)
        assert len(messages) == (0 if delivery == "missing" else 1)



@pytest.mark.invariant
@pytest.mark.asyncio
async def test_cancel_refuses_changed_authority(tmp_path_factory):
    for guard in (
        'nonce',
        'round',
        'status',
        'pr',
        'active',
        'ack',
        'lease',
        'orphan_lease',
        'decision',
        'mail_conflict',
    ):
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _approval_database(tmp_path, monkeypatch) as review_db:
                await _assert_cancel_refuses_changed_authority(review_db, guard)


async def _assert_cancel_refuses_changed_authority(review_db, guard):
    f = review_db
    request_id = await stranded(f, "linked")
    async with f.maker() as db:
        item = await db.get(GithubWorkItem, f.item_id)
        approval = await db.get(GithubApprovalRequest, request_id)
        if guard == "nonce": item.dispatch_nonce = "other"
        elif guard == "round": item.approval_round_count = 2
        elif guard == "status": item.dispatch_status = "dispatched"
        elif guard == "pr": item.pr_number = 12
        elif guard == "active": item.active_scope_revision = 1
        elif guard == "ack": item.ack_received_at = datetime.utcnow()
        elif guard == "decision": approval.status = "approved"
        elif guard == "mail_conflict":
            root = await db.get(MailMessage, approval.request_message_id)
            root.body_markdown = "different"
            root.payload = {**root.payload, "summary": "different"}
        else:
            db.add(GithubWorkspace(scope_id=f.scope_id, path="/tmp/review-workspace", kind="worktree", lease_token="held", leased_item_id=f.item_id if guard == "lease" else None))
        await db.commit()
    with pytest.raises(GithubApprovalError):
        await cancel(f, request_id)
    async with f.maker() as db:
        assert (await db.get(GithubApprovalRequest, request_id)).status == ("approved" if guard == "decision" else "pending")
        assert (await db.scalar(select(MailMessage))).request_status == "pending"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_cancellation_requires_operator_and_explicit_confirmation(review_db):
    f = review_db
    request_id = await stranded(f)
    async def override():
        async with f.maker() as db:
            yield db
    app.dependency_overrides[get_db] = override
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://review") as client:
            path = f"/api/v1/agent-teams/github-work-items/{f.item_id}/approval-requests/{request_id}/cancel"
            operator = {"X-Synth-City-Operator-Token": "review-operator"}
            body = {"cancel": True, "dispatch_nonce": f.nonce, "reason": "safe recovery"}
            assert (await client.post(path, json=body)).status_code == 401
            refused = await client.post(path, headers={"X-Synth-City-Session-Token": f.tokens[1]}, json=body)
            assert (refused.status_code, refused.json()["detail"]["code"]) == (
                403, "director_action_not_via_mail",
            )
            assert (await client.post(path, headers=operator, json={**body, "cancel": False})).status_code == 422
            assert (await client.post(path, headers=operator, json={**body, "reason": "  "})).status_code == 400
            response = await client.post(path, headers=operator, json=body)
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "superseded"
    finally:
        app.dependency_overrides.clear()



@pytest.mark.invariant
@pytest.mark.asyncio
async def test_cancel_cas_refuses_changes_after_preflight(tmp_path_factory):
    for race in ['decision', 'lease', 'nonce']:
        tmp_path = tmp_path_factory.mktemp("case")
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _approval_database(tmp_path, monkeypatch) as review_db:
                await _assert_cancel_cas_refuses_changes_after_preflight(review_db, monkeypatch, race)


async def _assert_cancel_cas_refuses_changes_after_preflight(review_db, monkeypatch, race):
    f = review_db
    request_id = await stranded(f, "linked")
    async with f.maker() as db:
        execute = db.execute
        injected = False
        async def inject(statement, *args, **kwargs):
            nonlocal injected
            if not injected and getattr(statement, "is_update", False) and statement.table.name == "github_work_items":
                injected = True
                async with f.maker() as other:
                    if race == "decision":
                        await other.execute(update(GithubApprovalRequest).where(GithubApprovalRequest.id == request_id).values(status="approved", decided_at=datetime.utcnow()))
                    elif race == "lease":
                        other.add(GithubWorkspace(scope_id=f.scope_id, path="/tmp/raced-workspace", kind="worktree", leased_item_id=f.item_id, lease_token="held"))
                    else:
                        await other.execute(update(GithubWorkItem).where(GithubWorkItem.id == f.item_id).values(dispatch_nonce="changed"))
                    await other.commit()
            return await execute(statement, *args, **kwargs)
        monkeypatch.setattr(db, "execute", inject)
        with pytest.raises(GithubApprovalError):
            await cancel_stranded_initial_approval(db, work_item_id=f.item_id, request_id=request_id, dispatch_nonce=f.nonce, reason="safe recovery")
        await db.rollback()
    async with f.maker() as db:
        assert (await db.get(GithubApprovalRequest, request_id)).status == ("approved" if race == "decision" else "pending")
        assert (await db.scalar(select(MailMessage))).request_status == "pending"
