"""DP-D7c (#2696): an unstarted reservation is given back in one transaction, or nothing changes."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.models.database import (
    AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, GithubWorkItem, GithubWorkspace, MailMessage, MailTeamMember,
    TeamGithubScope,
)
from app.services import factory_audit_service, github_coordination_service, github_workspace_service as workspace_module
from app.services.agent_mail_service import agent_mail_service
from app.services.github_app_auth_service import GithubAppAuthService
from app.services.github_dispatch_service import _item_identity, github_dispatch_service
from app.services.github_operator_attention_service import github_operator_attention_service
from app.services.github_workspace_service import GithubWorkspaceCredentialRevokeError, github_workspace_service
from app.services.unstarted_release import Reservation, release_unstarted
from tests.agent_teams.ready_round import claim_start
from tests.agent_teams.test_dispatch_started import ControllerStopped, _fail_first, _locked, factory  # noqa: F401
from tests.agent_teams.test_github_app_auth_service import _key_pair, _settings
from tests.agent_teams.test_github_dispatch_service import (  # noqa: F401  (two autouse fixtures)
    _create_registered_slot_member, _pending_item, host_has_enough_memory, no_discovered_panes,
)

pytestmark = [pytest.mark.invariant, pytest.mark.asyncio]

PENDING = {"dispatch_status": "pending", "pending_reason": "brief_not_stored"}
RESERVED = ("owner_slot_id", "routing_method", "dispatch_nonce", "dispatch_head_ref", "dispatch_base_ref",
            "dispatched_at", "approval_round_count")


@pytest_asyncio.fixture
async def reserved(factory, tmp_path, monkeypatch):  # noqa: F811
    """One claimed and prepared item, with a push token that the real cache minted from a fake GitHub."""
    github = SimpleNamespace(revoked=[], answer=204)

    def answer(request):
        if request.method == "DELETE":
            github.revoked.append(request.headers["Authorization"])
            return httpx.Response(github.answer)
        expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        return httpx.Response(201, json={"token": "fake-push-token", "expires_at": expiry.isoformat()})

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://api.github.com")
    auth = GithubAppAuthService(http, config=_settings(_key_pair(tmp_path)[0]))
    monkeypatch.setattr(workspace_module, "github_app_auth_service", auth)
    async with factory.maker() as db:
        scope = await db.get(TeamGithubScope, factory.ids.scope)
        scope.github_auth_mode, scope.github_app_installation_id = "app", 55
        await db.commit()
        item = await db.get(GithubWorkItem, factory.ids.item)
        slot = await db.scalar(select(AgentTeamSlot).where(AgentTeamSlot.position == 1))
        assert await claim_start(
            db, scope, item, owner_slot_id=slot.id, routing_method="label", require_autonomy=False)
        workspace = await github_workspace_service.acquire(db, scope, item)
        await github_dispatch_service.prepare_attempt(
            db, item, owner_slot_id=slot.id, routing_method="label", base_ref=scope.base_ref)
        await auth.mint_repository_token(55, "o", "r", purpose="push", cache_subject=(
            github_workspace_service.push_token_subject(workspace.id, workspace.lease_token, slot.id)))
        workspace.push_token_expires_at = datetime.utcnow() + timedelta(hours=1)
        await db.commit()
        reservation = Reservation(
            item_id=item.id, identity=_item_identity(item), owner_slot_id=slot.id, mark_event_id=None,
            acquisition=(workspace.id, workspace.leased_at, workspace.lease_token), own_claim=True)

    async def release(reservation=reservation, *, then=PENDING, audit=None):
        async with factory.maker() as db:
            scope = await db.get(TeamGithubScope, factory.ids.scope)
            released = await release_unstarted(
                db, scope, reservation, then=then, audit=(lambda: audit(db)) if audit else None)
            assert scope.repo_name == "r"  # the caller goes on with the rows that it had loaded
            return released

    async def change(model, row_id, **values):
        async with factory.maker() as db:
            await db.execute(update(model).where(model.id == row_id).values(id=row_id, **values))
            await db.commit()

    async def rows():
        state = await factory.seen()
        return ({column.name: getattr(state.item, column.name) for column in GithubWorkItem.__table__.columns},
                state.lease and (state.lease.id, state.lease.leased_at, state.lease.lease_token))

    yield SimpleNamespace(reservation=reservation, release=release, change=change, rows=rows, github=github)
    await http.aclose()


def _assert_released(rows):
    item, lease = rows
    assert lease is None and item["dispatch_status"] == "pending"
    assert [item[field] for field in RESERVED] == [None] * 6 + [0]


async def test_push_credential_is_revoked(reserved):
    assert await reserved.release()
    assert reserved.github.revoked == ["Bearer fake-push-token"]
    _assert_released(await reserved.rows())


async def test_release_frees_the_builder_and_the_workspace(factory, reserved):  # noqa: F811
    async with factory.maker() as db:
        for workspace in (await db.scalars(select(GithubWorkspace).where(
                GithubWorkspace.id != reserved.reservation.acquisition[0]))).all():
            workspace.enabled = False
        scope = await db.get(TeamGithubScope, factory.ids.scope)
        other = await _pending_item(db, scope, 2697)
        assert await github_dispatch_service.slot_is_busy(db, reserved.reservation.owner_slot_id)
        assert await github_workspace_service.acquire(db, scope, other) is None
        assert await release_unstarted(db, scope, reserved.reservation, then=PENDING)
        assert not await github_dispatch_service.slot_is_busy(db, reserved.reservation.owner_slot_id)
        assert (await github_workspace_service.acquire(db, scope, other)).id == reserved.reservation.acquisition[0]


@pytest.mark.parametrize("kept", ["exact", "none"])
async def test_changed_lease_changes_nothing(reserved, kept):
    """The lease was taken again after the caller read it, or the caller saw none."""
    workspace_id, leased_at, _ = reserved.reservation.acquisition
    await reserved.change(GithubWorkspace, workspace_id, lease_token="a-later-lease")
    before = await reserved.rows()
    acquisition = reserved.reservation.acquisition if kept == "exact" else None
    assert not await reserved.release(replace(reserved.reservation, acquisition=acquisition))
    assert await reserved.rows() == before and reserved.github.revoked == []


@pytest.mark.parametrize("values", [
    {"dispatch_nonce": "another-start"}, {"owner_slot_id": 1},
    {"attention_disposition": {"kind": "waiting", "dependency_issue_number": 1, "audit_event_id": 7}},
], ids=["attempt", "owner", "mark"])
async def test_changed_item_changes_nothing(reserved, values):
    await reserved.change(GithubWorkItem, reserved.reservation.item_id, **values)
    before = await reserved.rows()
    assert not await reserved.release()
    assert await reserved.rows() == before and reserved.github.revoked == []


@pytest.mark.parametrize("values, own_claim", [
    ({"first_brief_at": datetime(2026, 12, 24)}, True),
    ({"dispatch_status": "escalated"}, True),
    ({}, False),
], ids=["started", "stopped", "foreign"])
async def test_started_stopped_and_foreign_claims_are_refused(factory, reserved, values, own_claim):  # noqa: F811
    await reserved.change(GithubWorkItem, reserved.reservation.item_id, **values)
    async with factory.maker() as db:  # the caller read exactly this row
        identity = _item_identity(await db.get(GithubWorkItem, reserved.reservation.item_id))
    before = await reserved.rows()
    assert not await reserved.release(replace(reserved.reservation, identity=identity, own_claim=own_claim))
    assert await reserved.rows() == before and reserved.github.revoked == []


@pytest.mark.parametrize("owner, name, after", [
    (github_workspace_service, "revoke_push_token", False),
    (github_workspace_service, "revoke_push_token", True),
    (github_workspace_service, "remove_managed_worktree_config", False),
    (github_workspace_service, "remove_managed_worktree_config", True),
    (factory_audit_service, "record_event", True),
    (None, "audit", True),
    (None, "audit without a lease", True),
])
async def test_stop_at_each_step_leaves_both_or_neither(factory, reserved, monkeypatch, owner, name, after):  # noqa: F811
    stops, reservation = [owner is None], reserved.reservation
    workspace_id = reservation.acquisition[0]
    if name == "audit without a lease":
        await reserved.change(GithubWorkspace, workspace_id, leased_item_id=None)
        reservation = replace(reservation, acquisition=None)

    async def audit(db):
        db.add(FactoryAuditEvent(
            event_kind="reservation_test", source="test", actor_kind="scheduler", occurred_at=datetime.utcnow()))
        await db.flush()
        if stops.pop():
            raise ControllerStopped

    async def events():
        async with factory.maker() as db:
            return len((await db.scalars(select(FactoryAuditEvent).where(
                FactoryAuditEvent.event_kind == "reservation_test"))).all())

    before = await reserved.rows()
    with monkeypatch.context() as patch:
        if owner is not None:
            original = getattr(owner, name)

            async def stop(*args, **kwargs):
                if after:
                    await original(*args, **kwargs)
                raise ControllerStopped

            patch.setattr(owner, name, stop)
        with pytest.raises(ControllerStopped):
            await reserved.release(reservation, audit=audit)
    assert (await reserved.rows(), await events()) == (before, 0)
    # A credential that GitHub revoked before the stop is not in the cache any more: the lease ends when it expires.
    await reserved.change(GithubWorkspace, workspace_id, push_token_expires_at=None)
    stops[:] = [False]  # one entry: a second call of the audit fails
    assert await reserved.release(reservation, audit=audit)
    _assert_released(await reserved.rows())
    assert await events() == 1


def _fail_mail_and_revocation(monkeypatch, *, broken=True):
    github = SimpleNamespace(broken=broken, attempts=0)

    async def revoke(*_args, **_kwargs):
        github.attempts += 1
        if github.broken:
            raise GithubWorkspaceCredentialRevokeError("Unable to revoke the workspace push credential")
        return True

    monkeypatch.setattr(github_workspace_service, "revoke_push_token", revoke)
    _fail_first(monkeypatch, agent_mail_service, "send_message", _locked())
    return github


async def _other_reason(factory):  # noqa: F811
    async with factory.maker() as db:
        return await db.scalar(select(GithubWorkItem.pending_reason).where(GithubWorkItem.issue_number == 2697))


@pytest_asyncio.fixture
async def unreleased(factory, monkeypatch):  # noqa: F811
    """A poll whose Mail failed and whose credential could not be revoked."""
    github = _fail_mail_and_revocation(monkeypatch)
    async with factory.maker() as db:
        await _pending_item(db, await db.get(TeamGithubScope, factory.ids.scope), 2697)
    await factory.poll()
    return github


def _facts(state):
    item = state.item
    return (item.dispatch_status, item.pending_reason, item.status_note, item.owner_slot_id, item.dispatch_nonce,
            item.dispatch_attempt, state.lease.lease_token)


@pytest.mark.parametrize("interruption", ["none", "pause", "no_leader", "hold"])
async def test_failed_revocation_keeps_the_item_reserved_and_is_retried(
    factory, unreleased, monkeypatch, interruption,  # noqa: F811
):
    first = _facts(await factory.seen())
    assert first[:3] == ("pending", "workspace_not_released", "Unable to revoke the workspace push credential")
    assert first[4] is not None and unreleased.attempts == 1

    assert await _other_reason(factory) == "queued_slot_busy"  # the poll went on, and the builder is not free

    async with factory.maker() as db:
        preset = await db.get(AgentTeamPreset, factory.ids.preset)
        leader = preset.leader_slot_id
        preset.dispatch_paused = interruption == "pause"
        preset.leader_slot_id = None if interruption == "no_leader" else leader
        await db.commit()
    with monkeypatch.context() as patch:
        if interruption == "hold":
            patch.setattr(github_coordination_service, "hold_code", lambda: "external_hold")
        await factory.poll()
    assert unreleased.attempts == (1 if interruption == "hold" else 2)
    async with factory.maker() as db:
        preset = await db.get(AgentTeamPreset, factory.ids.preset)
        preset.dispatch_paused, preset.leader_slot_id = False, leader
        await db.execute(update(GithubWorkItem).where(GithubWorkItem.issue_number == 2697).values(
            dispatch_status="cancelled"))  # the builder has no other work
        await db.commit()
    assert _facts(await factory.seen()) == first
    factory.launcher.assert_not_awaited()

    unreleased.broken = False
    await factory.poll()
    state = await factory.seen()
    assert (state.item.dispatch_status, state.item.pending_reason, state.item.status_note) == ("pending", None, None)
    assert (state.lease, state.item.owner_slot_id, state.item.dispatch_nonce, state.mails) == (None, None, None, [])
    factory.launcher.assert_not_awaited()

    await factory.poll()
    state = await factory.seen()
    assert (state.item.dispatch_status, state.item.dispatch_attempt) == ("dispatched", 2)
    assert state.item.dispatch_nonce != first[4] and state.lease.lease_token != first[6]
    factory.launcher.assert_awaited_once()


@pytest.mark.parametrize("revocable", [True, False])
async def test_failed_mail_of_a_started_retry_keeps_its_attempt(factory, monkeypatch, revocable):  # noqa: F811
    """The exception for started work: the same builder gets the same attempt again, with the lease if it was kept."""
    await factory.poll()
    async with factory.maker() as db:
        item = await db.get(GithubWorkItem, factory.ids.item)
        await github_workspace_service.release(db, item.id)
        await github_dispatch_service.reset_for_retry(db, item)
        await _pending_item(db, await db.get(TeamGithubScope, factory.ids.scope), 2697)
    leases, acquire = [], github_workspace_service.acquire

    async def observed_acquire(*args, **kwargs):
        workspace = await acquire(*args, **kwargs)
        leases.append(workspace.lease_token)
        return workspace

    monkeypatch.setattr(github_workspace_service, "acquire", observed_acquire)
    github = _fail_mail_and_revocation(monkeypatch, broken=not revocable)

    await factory.poll()
    state = await factory.seen()
    kept = (state.item.owner_slot_id, state.item.dispatch_nonce, state.item.dispatch_attempt)
    assert None not in kept and state.item.dispatch_attempt == 2
    assert (state.item.dispatch_status, state.item.pending_reason) == ("pending", "brief_not_stored")
    assert (state.lease and state.lease.lease_token) == (None if revocable else leases[0])
    assert len(state.mails) == github.attempts == 1
    factory.launcher.assert_awaited_once()  # only the first attempt
    assert await _other_reason(factory) == "queued_slot_busy"  # the poll went on to the next item

    await factory.poll()
    state = await factory.seen()
    assert (state.item.owner_slot_id, state.item.dispatch_nonce, state.item.dispatch_attempt) == kept
    assert state.item.dispatch_status == "dispatched" and len(state.mails) == 2
    assert (state.lease.lease_token == leases[0]) is not revocable
    assert factory.launcher.await_count == 2


@pytest_asyncio.fixture
async def notices(factory, unreleased):  # noqa: F811
    """The failed release, seen by the reminder and by the operator's attention query."""
    async with factory.maker() as db:
        item = await db.get(GithubWorkItem, factory.ids.item)
        owner = await _create_registered_slot_member(db, await db.get(AgentTeamSlot, item.owner_slot_id))
        await db.commit()
        owner_id = owner.id

    async def remind():
        """The reminders sent now, then every reminder Mail so far."""
        async with factory.maker() as db:
            sent = await github_dispatch_service.remind_held_leases(db, await db.get(TeamGithubScope, factory.ids.scope))
            return sent, list((await db.scalars(select(MailMessage).where(
                MailMessage.subject.like("Release %: issue #2694")).order_by(MailMessage.id))).all())

    async def attention(key="rows"):
        async with factory.maker() as db:
            scope = await db.get(TeamGithubScope, factory.ids.scope)
            return (await github_operator_attention_service.reminder_snapshot(db, [scope]))[key]

    async def change(model, **values):
        key = GithubWorkItem.id if model is GithubWorkItem else GithubWorkspace.leased_item_id
        async with factory.maker() as db:
            await db.execute(update(model).where(key == factory.ids.item).values(**values))
            await db.commit()

    return SimpleNamespace(remind=remind, attention=attention, change=change, owner_id=owner_id)


async def test_failed_release_reminds_the_builder_and_reaches_the_operator(factory, unreleased, notices):  # noqa: F811
    token = (await factory.seen()).lease.lease_token
    sent, mails = await notices.remind()
    assert sent == 1 and [mail.recipient_member_id for mail in mails] == [notices.owner_id]
    assert mails[0].subject == "Release retrying: issue #2694"
    assert agent_mail_service._stored_sender_type(MailMessage(subject=mails[0].subject)) == "system"  # an old row
    text = mails[0].body_markdown
    assert "Reminder 1 of 4" in text and "tries again" in text and "must wait" in text
    for wrong in ("workspace_released", "lease token", "Commit", token):
        assert wrong not in text
    assert (await notices.remind())[0] == 0  # the usual delay
    assert await notices.attention() == []  # the usual limit

    long_ago = datetime.utcnow() - timedelta(days=2)
    await notices.change(GithubWorkspace, lease_release_reminder_count=3, lease_release_reminded_at=long_ago)
    assert (await notices.remind())[0] == 1
    [row] = await notices.attention()
    assert (row.kind, row.issue_number, row.reminder_count, row.reminder_cap) == ("workspace_release", 2694, 4, 4)
    assert row.retries_by_itself and await notices.attention("retries") == []
    await notices.change(GithubWorkspace, lease_release_reminded_at=long_ago)
    assert (await notices.remind())[0] == 0

    unreleased.broken = False
    await factory.poll()
    assert (await factory.seen()).lease is None
    sent, mails = await notices.remind()
    assert (sent, len(mails), await notices.attention()) == (0, 2, [])


async def test_stopped_item_keeps_the_present_subject_and_row(notices):
    await notices.change(GithubWorkItem, dispatch_status="failed", pending_reason=None)
    sent, mails = await notices.remind()
    assert sent == 1 and mails[-1].subject == "Release needed: issue #2694"
    await notices.change(GithubWorkspace, lease_release_reminder_count=4)
    [row] = await notices.attention()
    assert row.retries_by_itself is False and await notices.attention("retries") == []


async def test_builder_without_a_member_reaches_the_operator_after_the_same_delay(factory, notices):  # noqa: F811
    async with factory.maker() as db:
        (await db.get(AgentTeamPreset, factory.ids.preset)).github_nudge_grace_seconds = 600
        await db.commit()
    delay = 600 + 4 * 600 + 15 * 600  # from the first reminder to the fourth

    async def held_for(seconds):
        await notices.change(GithubWorkspace, leased_at=datetime.utcnow() - timedelta(seconds=seconds))
        return await notices.attention("retries")

    assert await held_for(delay + 60) == []  # a builder that can get the reminders
    async with factory.maker() as db:
        slot_id = (await db.get(MailTeamMember, notices.owner_id)).team_slot_id
        await db.execute(delete(MailTeamMember).where(MailTeamMember.team_slot_id == slot_id))
        await db.commit()
    assert await notices.remind() == (0, [])
    assert await held_for(delay - 60) == []
    [row] = await held_for(delay + 60)
    assert (row.kind, row.issue_number, row.reminder_count, row.reminder_cap, row.retries_by_itself) == (
        "workspace_release", 2694, 0, 4, True)
    assert await notices.attention() == []  # the old list keeps its count rule

    await notices.change(GithubWorkspace, lease_release_reminder_count=4)  # one row, never two
    assert len(await notices.attention()) == 1 and await notices.attention("retries") == []
    await notices.change(GithubWorkspace, lease_release_reminder_count=0)
    await notices.change(GithubWorkItem, dispatch_status="failed", pending_reason=None)
    assert await notices.attention("retries") == []  # a stopped item keeps the present rule


@pytest.mark.parametrize("reason", [None, "queued_slot_busy", "dispatch_paused"])
async def test_ordinary_pending_item_with_a_lease_is_in_neither(notices, reason):
    await notices.change(GithubWorkItem, pending_reason=reason)
    assert await notices.remind() == (0, [])
    await notices.change(GithubWorkspace, lease_release_reminder_count=4)
    assert await notices.attention() == []


@pytest.mark.parametrize("moment", ["before_the_fresh_read", "before_the_write"])
async def test_reminder_is_not_sent_when_the_reason_changes_first(factory, notices, monkeypatch, moment):  # noqa: F811
    async with factory.maker() as db:
        scope = await db.get(TeamGithubScope, factory.ids.scope)
        owner, name = (db, "get") if moment == "before_the_fresh_read" else (github_dispatch_service, "_owner_member")
        original, calls = getattr(owner, name), []

        async def change_first(*args, **kwargs):
            calls.append(name)
            if len(calls) == 1:
                await notices.change(GithubWorkItem, pending_reason=None)
            return await original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(owner, name, change_first)
            assert await github_dispatch_service.remind_held_leases(db, scope) == 0
    assert calls
    assert await notices.remind() == (0, [])
    assert (await factory.seen()).lease.lease_release_reminder_count == 0
