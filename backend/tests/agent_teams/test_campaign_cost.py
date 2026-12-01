import os
from dataclasses import replace
from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.database import AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, MailAgentSession, MailTeamMember
from app.services import campaign_cost_service as costs
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import claude_activity_service
from app.services.claude_cost_reader import CostReport, MemberCost, ModelUsage, UnattributedUsage, UnlistedFolder
from app.services.pricing_service import PricingService
from tests.agent_teams.test_campaign_record import FakeGithub, OPERATOR, T0, db, world  # noqa: F401
from tests.agent_teams.test_claude_cost_reader import SA, SZ, _row, _session
from tests.agent_teams.test_codex_cost_reader import SB, S1, MODEL, _event, _rollout

pytestmark = pytest.mark.asyncio
END = T0 + timedelta(hours=6)


@pytest.fixture
def native_proc(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    monkeypatch.setattr(costs.activity, "_PROC", proc)
    monkeypatch.setattr(claude_activity_service, "_PROC", proc)
    monkeypatch.setattr(costs.activity, "_process", lambda _: ("S", "fixture"))

    def record(slot, argv):
        folder = proc / str(slot.id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cmdline").write_bytes(b"\0".join(word.encode() for word in argv) + b"\0")

    return record


async def _slot(db, team, workspace, provider, label, session_id=None, *, bind=True):
    slot = AgentTeamSlot(preset_id=team, display_name=label, provider=provider, repo_id=label,
                         repo_name=label, repo_path=str(workspace), launch_options={"session_id": session_id})
    db.add(slot)
    await db.flush()
    if bind:
        member = MailTeamMember(identity_key=f"slot:{slot.id}", repo_id=label, repo_name=label,
                                repo_path=str(workspace), display_name=label, team_slot_id=slot.id,
                                team_preset_id=team, participant_kind="team_slot")
        db.add(member)
        await db.flush()
        db.add_all([AgentPaneBinding(pane_pid=slot.id, pane_proc_start="fixture", slot_id=slot.id, preset_id=team),
                    MailAgentSession(member_id=member.id, provider=provider, source="mcp", session_key=f"slot:{slot.id}",
                                     team_preset_id=team, team_slot_id=slot.id, bound_pane_pid=slot.id,
                                     bound_pane_proc_start="fixture", cwd=str(workspace), capability_token_hash="test")])
    await db.commit()
    return slot


@pytest.mark.invariant
async def test_real_readers_feed_the_mixed_team_snapshot(db, world, tmp_path, monkeypatch, native_proc):
    home = tmp_path / "agents"
    monkeypatch.setattr(settings, "harness_agent_user", "fixture-agents")

    def passwd(name):
        assert name == "fixture-agents"
        return SimpleNamespace(pw_dir=str(home), pw_uid=os.getuid())

    monkeypatch.setattr("pwd.getpwnam", passwd)
    a, b, outside = (tmp_path / name for name in ("a", "b", "outside"))
    claude = await _slot(db, world.team, a, "claude-code", "Claude", SA)
    codex = await _slot(db, world.team, b, "codex-cli", "Codex", SB)
    native_proc(claude, ["claude", "--session-id", SA])
    native_proc(codex, ["codex", "resume", SB])
    pi = await _slot(db, world.team, tmp_path / "c", "pi-cli", "Pi")
    now = T0.replace(tzinfo=UTC) + timedelta(hours=1)
    _session(home, a, SA, [_row("before-start", T0.replace(tzinfo=UTC) - timedelta(minutes=1)),
                           _row("attributed", now), _row("after-window", END.replace(tzinfo=UTC))])
    _session(home, a, SZ, [_row("unattributed", now)])
    _rollout(home / ".codex", SB, b, [_event(now, (100, 0, 10, 0, 110))])
    _rollout(home / ".codex", S1, outside, [_event(now, (900, 0, 10, 0, 910))])
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    snapshot = await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=END, cached=False)
    cost = snapshot.model_dump(mode="json")["cost"]
    prefix, version = snapshot.calculation_version.rsplit("-v", 1)
    assert prefix == "campaign-snapshot" and int(version) >= 10
    assert (cost["coverage"], cost["members_known"], cost["members_total"]) == ("partial", 1, 3)
    assert cost["value_usd"] == pytest.approx(0.006525)
    assert cost["prices_as_of"] == PricingService.PRICES_AS_OF.isoformat()
    assert cost["unknown_members"] == [{"member": "Codex", "reason": f"price_unknown:{MODEL}"},
                                       {"member": "Pi", "reason": "harness_not_read"}]
    assert "current_session_only" in cost["reasons"]
    rows = {row["member"]: row for row in cost["members"]}
    assert rows["Claude"]["events"] == rows["Codex"]["events"] == 1
    assert rows["Codex"]["models"][0]["input"] == 100
    assert rows["Codex"]["value_usd"] is None
    assert cost["unattributed"]["events"] == 1
    assert cost["unattributed"]["value_usd"] == pytest.approx(cost["value_usd"])
    public = snapshot.model_dump_json()
    assert all(private not in public for private in (SA, SB, SZ, S1, str(tmp_path), "after-window"))

    other = await _slot(db, world.other, a, "claude-code", "Other team's slot")
    mail = await db.scalar(select(MailAgentSession).where(MailAgentSession.team_slot_id == other.id))
    mail.cwd = str(outside)  # overlap visible only through the other team's configured workspace
    await db.commit()
    shared = (await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=END, cached=False)).cost
    assert shared.value_usd == cost["value_usd"]
    assert shared.unattributed.model_dump() == {
        "events": None, "value_usd": None, "reasons": ["unattributed_workspace_shared"],
    }
    other.repo_path, mail.cwd = str(outside), str(a)  # overlap visible only through the bound Mail session
    await db.commit()
    shared_mail = (await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=END, cached=False)).cost
    assert shared_mail.unattributed == shared.unattributed
    native_proc(claude, ["claude", "--resume", SZ])
    changed = (await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=END, cached=False)).cost
    assert changed.value_usd is None
    assert changed.unknown_members[0].reason == "session_mismatch"
    native_proc(claude, ["claude", "--session-id", SA])
    claude.enabled = codex.enabled = pi.enabled = False
    campaign.status = "finished"
    campaign.finished_at = END
    await db.commit()
    finished = (await snapshots.build_snapshot(db, campaign, FakeGithub(),
                                               as_of=END + timedelta(hours=1), cached=False)).cost
    assert (finished.members_total, finished.members_known, finished.coverage) == (3, 1, "partial")
    assert finished.value_usd == cost["value_usd"] and finished.members[0].events == 1
    assert finished.unknown_members == snapshot.cost.unknown_members


@pytest.mark.invariant
async def test_priced_current_session_for_every_member_still_has_partial_coverage(
    db, world, tmp_path, monkeypatch, native_proc,
):
    home = tmp_path / "agents"
    monkeypatch.setattr(settings, "harness_agent_user", "fixture-agents")
    monkeypatch.setattr("pwd.getpwnam", lambda _: SimpleNamespace(pw_dir=str(home), pw_uid=os.getuid()))
    used_at = T0.replace(tzinfo=UTC) + timedelta(hours=1)
    for label, session_id in (("B1", SA), ("B2", SZ)):
        workspace = tmp_path / label
        slot = await _slot(db, world.team, workspace, "claude-code", label, session_id)
        native_proc(slot, ["claude", "--session-id", session_id])
        _session(home, workspace, session_id, [_row(label, used_at)])

    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    cost = await costs.campaign_cost(db, campaign, T0.replace(tzinfo=UTC), END.replace(tzinfo=UTC))

    assert cost.members_known == cost.members_total == 2
    assert cost.coverage == "partial"
    assert "current_session_only" in cost.reasons


@pytest.mark.invariant
async def test_cost_does_not_fall_back_to_the_controllers_home_or_a_retired_roster(db, world, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", None)
    await _slot(db, world.team, tmp_path / "a", "claude-code", "Claude", SA)
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    snapshot = await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=END)
    cost = snapshot.model_dump(mode="json")["cost"]
    assert (cost["coverage"], cost["value_usd"], cost["members_known"]) == ("unavailable", None, 0)
    assert cost["unknown_members"] == [{"member": "Claude", "reason": "agent_user_unavailable"}]
    await db.delete(await db.get(AgentTeamPreset, world.team))
    await db.commit()
    retired = (await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=END)).model_dump(mode="json")["cost"]
    assert retired["reasons"] == ["team_retired"] and retired["members_total"] is None


@pytest.mark.parametrize(("reason", "public_reason"), [
    (reason, reason) for reason in (
        "no_native_session", "native_log_unreadable", "format_unknown", "session_mismatch",
        "session_files_ambiguous", "model_not_recorded", "token_totals_inconsistent", "price_unknown:fixture-model",
    )
] + [
    ("price_unknown:/private/model path", "model_not_recorded"),
])
@pytest.mark.invariant
async def test_preserves_reader_reasons_without_an_invented_amount(
    db, world, tmp_path, monkeypatch, native_proc, reason, public_reason,
):
    monkeypatch.setattr(settings, "harness_agent_user", "fixture")
    monkeypatch.setattr("pwd.getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path), pw_uid=os.getuid()))
    slot = await _slot(db, world.team, tmp_path / "work", "codex-cli", "Codex", SB)
    native_proc(slot, ["codex", "resume", SB])
    models = [ModelUsage(reason.split(":", 1)[1], messages=1, cost_usd=None)] if reason.startswith("price_unknown:") else []
    report = CostReport(PricingService.PRICES_AS_OF, [MemberCost(str(slot.id), messages=len(models), models=models,
                                                               unknown_reasons=[reason])], [],
                        members_priced=0, members_total=1,
                        unlisted=[UnlistedFolder([str(tmp_path / "work")], "native_log_unlisted")])
    monkeypatch.setattr(costs, "read_codex_usage", Mock(return_value=report))
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    cost = await costs.campaign_cost(db, campaign, T0.replace(tzinfo=UTC), END.replace(tzinfo=UTC))
    assert (cost.value_usd, cost.coverage, cost.members_known) == (None, "unavailable", 0)
    assert cost.unknown_members[0].reason == public_reason and cost.members[0].reasons == [public_reason]
    assert cost.members[0].events == (1 if models else None)
    assert "/private/model path" not in cost.model_dump_json()
    assert cost.unattributed.model_dump() == {"events": None, "value_usd": None, "reasons": ["native_log_unlisted"]}


@pytest.mark.parametrize("priced", [True, False])
@pytest.mark.invariant
async def test_the_cost_says_it_covers_the_current_session_and_dates_only_applied_prices(
    db, world, tmp_path, monkeypatch, native_proc, priced,
):
    """#1565 audit K4, K5: a read session covers only the current session, whether or not an amount is known; the
    price date is shown only when a price was applied (the v4.4 page showed it with no member priced)."""
    monkeypatch.setattr(settings, "harness_agent_user", "fixture")
    monkeypatch.setattr("pwd.getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path), pw_uid=os.getuid()))
    slot = await _slot(db, world.team, tmp_path / "work", "codex-cli", "Codex", SB)
    native_proc(slot, ["codex", "resume", SB])
    model = ModelUsage(MODEL, messages=3, input=10, cost_usd=0.25 if priced else None)
    report = CostReport(PricingService.PRICES_AS_OF, [MemberCost(
        str(slot.id), messages=3, models=[model], cost_usd=0.25 if priced else None,
        unknown_reasons=[] if priced else [f"price_unknown:{MODEL}"])], [], members_priced=int(priced), members_total=1)
    monkeypatch.setattr(costs, "read_codex_usage", Mock(return_value=report))
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    cost = await costs.campaign_cost(db, campaign, T0.replace(tzinfo=UTC), END.replace(tzinfo=UTC))
    assert (cost.members[0].events, cost.current_session_only) == (3, True)
    assert cost.prices_as_of == (PricingService.PRICES_AS_OF.isoformat() if priced else None)


@pytest.mark.invariant
async def test_nothing_read_is_not_said_to_cover_the_current_session(db, world, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", None)
    await _slot(db, world.team, tmp_path / "a", "claude-code", "Claude", SA)
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    cost = await costs.campaign_cost(db, campaign, T0.replace(tzinfo=UTC), END.replace(tzinfo=UTC))
    assert (cost.current_session_only, cost.prices_as_of) == (False, None)


@pytest.mark.invariant
async def test_empty_unbound_and_competing_slots_are_unknown(db, world, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "harness_agent_user", "fixture")
    monkeypatch.setattr("pwd.getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path), pw_uid=os.getuid()))
    campaign = await campaigns.start(db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)

    async def read():
        return await costs.campaign_cost(db, campaign, T0.replace(tzinfo=UTC), END.replace(tzinfo=UTC))

    empty = await read()
    assert (empty.members_total, empty.value_usd, empty.reasons) == (0, None, ["no_members"])
    unbound = await _slot(db, world.team, tmp_path / "a", "claude-code", "Unbound", SA, bind=False)
    unbound.enabled = False
    await _slot(db, world.team, tmp_path / "b", "codex-cli", "Conflicting", SB)
    await _slot(db, world.other, tmp_path / "c", "codex-cli", "Other team", SB)
    unknown = await read()
    assert [(r.member, r.reason) for r in unknown.unknown_members] == [
        ("Unbound", "binding_unverified"), ("Conflicting", "competing_binding"),
    ]

    roster = await costs._roster(db, world.team)
    monkeypatch.setattr(costs, "_roster", AsyncMock(side_effect=[roster, [replace(roster[0], name="new")]]))
    changed = await read()
    assert (changed.value_usd, changed.members_total, changed.reasons) == (None, None, ["binding_changed"])


@pytest.mark.parametrize(("case", "expected"), [
    ("stale_pane", "binding_unverified"), ("foreign_uid", "binding_unverified"),
    ("different_session", "session_mismatch"), ("plain_without_rollout", "session_mismatch"),
    ("plain_with_rollout", None),
])
@pytest.mark.invariant
async def test_codex_session_requires_recorded_process_identity(db, world, tmp_path, monkeypatch, native_proc,
                                                               case, expected):
    slot = await _slot(db, world.team, tmp_path / "work", "codex-cli", "Codex", SB)
    if case.startswith("plain_"):
        native_proc(slot, ["codex"])
    else:
        native_proc(slot, ["codex", "resume", S1 if case == "different_session" else SB])
    if case == "stale_pane":
        monkeypatch.setattr(costs.activity, "_process", lambda _: ("S", "other"))
    if case == "plain_with_rollout":
        rollout = _rollout(tmp_path / ".codex", SB, tmp_path / "work", [])
        fds = costs.activity._PROC / str(slot.id) / "fd"
        fds.mkdir()
        (fds / "3").symlink_to(rollout)
    [bound] = await costs._roster(db, world.team)
    verified = costs._verify_session(bound, tmp_path, os.getuid() + int(case == "foreign_uid"))
    assert (verified.reason, verified.session_id) == (expected, SB if expected is None else None)


@pytest.mark.parametrize("case", ["wrong_provider", "two_bindings"])
@pytest.mark.invariant
async def test_roster_requires_one_binding_for_its_own_provider(db, world, tmp_path, monkeypatch, case):
    slot = await _slot(db, world.team, tmp_path / "work", "codex-cli", "Codex", SB)
    bindings = [costs.activity.ActivityBinding(slot.id, "fixture", str(tmp_path / "work"))]
    if case == "two_bindings":
        bindings.append(costs.activity.ActivityBinding(slot.id + 1, "fixture", str(tmp_path / "work")))
    provider = "claude-code" if case == "wrong_provider" else "codex-cli"
    monkeypatch.setattr(costs.activity, "_team_inputs",
                        AsyncMock(return_value=[(slot.id, provider, SB, bindings, False)]))
    [row] = await costs._roster(db, world.team)
    assert (row.workspace, row.session_id, row.reason) == (None, None, "binding_unverified")


@pytest.mark.parametrize("overlap", ["parent", "subfolder"])
@pytest.mark.invariant
async def test_unattributed_rejects_workspaces_overlapping_another_team(tmp_path, overlap):
    workspace = tmp_path / "team" / "work"
    foreign = workspace.parent if overlap == "parent" else workspace / "other"
    usage = UnattributedUsage(str(workspace), SZ, 1, [ModelUsage("test", cost_usd=1.0)])
    report = CostReport(PricingService.PRICES_AS_OF, [], [usage], 0, 0)
    section = costs._unattributed((report, report), [str(foreign)])
    assert section.model_dump() == {"events": None, "value_usd": None, "reasons": ["unattributed_workspace_shared"]}


@pytest.mark.parametrize("unpriced", [False, True])
@pytest.mark.invariant
async def test_unattributed_keeps_unknown_reasons_with_and_without_readable_usage(tmp_path, unpriced):
    reason = f"price_unknown:{MODEL}" if unpriced else "native_log_unreadable"
    models = [ModelUsage(MODEL, messages=1, cost_usd=None)] if unpriced else []
    usage = UnattributedUsage(str(tmp_path), SZ, len(models), models, [reason])
    report = CostReport(PricingService.PRICES_AS_OF, [], [usage], 0, 0)
    empty = CostReport(PricingService.PRICES_AS_OF, [], [], 0, 0)
    section = costs._unattributed((report, empty), [])
    assert section.model_dump() == {"events": 1 if unpriced else None, "value_usd": None, "reasons": [reason]}
