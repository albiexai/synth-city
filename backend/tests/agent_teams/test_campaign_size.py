"""#1454 (#1246 part 3): campaign size in the snapshot (design §3 "Size", §6).

PRs merged are the distinct PR artifacts of the members' sourced merges in the campaign; a merge without its PR or its
time is unknown. Lines (additions plus deletions) and files (``changed_files``) come from each merged PR's R2 facts,
as their median and largest with n; a PR without complete facts is unknown with item time's reason names. Team size is
today's configured slot count, disabled slots included. Slot change counts use recorded events only after the slot
recorder covers the campaign. Agent Mail is team-wide: messages in the campaign sent by a team member or
delivered to one (a receipt, so a broadcast counts only where it reached the team), by the sender's role.
"""
from __future__ import annotations

import inspect
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from app.models.database import (
    AgentTeamSlot,
    CampaignSnapshot,
    CampaignUpgradeCoverage,
    FactoryAuditEvent,
    GithubWorkItem,
    MailExternalActor,
    MailMessage,
    MailReceipt,
    MailTeamMember,
)
from app.services import campaign_page_service as page_service
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from tests.agent_teams.test_campaign_item_time import (
    CREATED,
    FACTS_FROM,
    _dispatch,
    _m,
    _marker,
)
from tests.agent_teams.test_campaign_record import (  # noqa: F401  (fixtures)
    FakeGithub,
    _issue,
    db,
    fresh_world,
    world,
)
from tests.agent_teams.test_campaign_snapshot import AS_OF, OPERATOR, T0

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def fresh_cache():
    snapshots.clear_cache()
    yield
    snapshots.clear_cache()


async def _run_cases(tmp_path, monkeypatch, cases):
    """Run each ``(case, variant)`` of a folded test with its own patches and its own database and world from
    ``fresh_world``, which clears the snapshot cache on entry and exit."""
    for n, (case, variant) in enumerate(cases):
        wanted = set(inspect.signature(case).parameters)
        with monkeypatch.context() as mp:
            async with fresh_world(tmp_path, f"v{n}") as (fresh_db, fresh):
                arguments = dict(variant)
                if "db" in wanted:
                    arguments["db"] = fresh_db
                if "world" in wanted:
                    arguments["world"] = fresh
                if "monkeypatch" in wanted:
                    arguments["monkeypatch"] = mp
                try:
                    await case(**arguments)
                except (AssertionError, pytest.fail.Exception) as failure:  # an assert or an unmet pytest.raises
                    failure.add_note(f"case: {case.__name__}, variant: {variant}")
                    raise


async def _pr(db, world, item_id, number, minutes, *, pr=None, additions=30, deletions=10, files=4, facts=True,
              timed=True, artifact=True, name=None, recorded=None, item_key=None):
    """A sourced merge of PR ``pr`` (default: the issue number) and, when ``facts``, the R2 facts the watcher records.
    It is recorded at ``recorded`` (default: the merge minutes), never the runner's clock (V1 review 480): an untimed
    merge is placed by its record time."""
    pr = number if pr is None else pr
    name = (name or f"o/a1/pull/{pr}") if artifact else None
    event = await audit.record_delivery_fact(
        db, item_id=item_id, delivery_outcome="delivered", completion_kind="merged_code",
        fact_source="github_pull_request_merged", fact_time=_m(minutes) if timed else None, artifact=name,
        attempt=f"item:{item_id}:launch:1:revision:{minutes}:{name}", item_context_key=item_key)
    event.occurred_at = recorded or _m(minutes)
    await db.flush()
    if facts and artifact:
        await audit.record_event(
            db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=_m(minutes), fact_time=_m(minutes),
            actor=audit.derive_actor(actor_kind="system"), scope_id=world.scopes["a1"], team_preset_id=world.team,
            context_snapshot={"artifact": name},
            after_values={"additions": additions, "deletions": deletions, "changed_files": files},
            action_outcome="applied", operation_id=f"pull_facts:{name}")


async def _size(db, world, items, *, facts_from=FACTS_FROM, cached=False, as_of=AS_OF):
    """``items``: (issue number, merge minutes or None, keyword arguments for ``_pr``); a repeated number is another
    delivery on the same issue. ``member=False`` tracks the issue outside the campaign; ``legacy=True`` records the
    merge as the item's ``auto_merged_at`` fallback instead. ``auto=True`` records an automatic merge as production does
    (#1565 audit §0): both an untimed sourced fact of the PR and the item's ``pr_number`` and ``auto_merged_at``."""
    await _marker(db)
    if facts_from is not None:
        db.add(CampaignUpgradeCoverage(id=1, started_at=facts_from))
    labelled, created = [], {}
    for number, merged, kwargs in items:
        kwargs = dict(kwargs)
        member, legacy, auto = kwargs.pop("member", True), kwargs.pop("legacy", False), kwargs.pop("auto", False)
        item = created.get(number)
        if item is None:
            if member:
                labelled.append(_issue("a1", number, state="closed"))
            item = created[number] = GithubWorkItem(
                scope_id=world.scopes["a1"], issue_number=number, issue_title="I", issue_url=f"u/{number}",
                github_updated_at=T0, dispatch_status="merged", created_at=CREATED)
            db.add(item)
            await db.flush()
            await _dispatch(db, item.id, 0)
        if merged is not None and legacy:
            item.auto_merged_at = _m(merged)
        elif merged is not None and auto:
            item.pr_number, item.auto_merged_at = kwargs.get("pr", number), _m(merged)
            await _pr(db, world, item.id, number, merged, timed=False, **kwargs)
        elif merged is not None:
            await _pr(db, world, item.id, number, merged, **kwargs)
    await db.commit()
    campaign = await campaigns.current(db, world.team) or await campaigns.start(
        db, world.team, "label:v4.4", started_at=T0, actor=OPERATOR)
    return (await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": labelled}), as_of=as_of,
                                           cached=cached)).size


async def _slot(db, preset, position):
    slot = AgentTeamSlot(preset_id=preset, position=position, display_name=f"S{position}", provider="codex-cli",
                         repo_id="r", repo_path="/r", repo_name="r", launch_mode="plain", launch_options={})
    db.add(slot)
    await db.flush()
    return slot


async def _member(db, preset, key, role):
    member = MailTeamMember(identity_key=key, repo_id="r", repo_path="/r", repo_name="r", display_name=key,
                            participant_kind="team_slot", team_preset_id=preset, role=role)
    db.add(member)
    await db.flush()
    return member.id


async def _mail(db, minutes, *, sender=None, actor=None, recipient=None, kind="member", audience=(None, None),
                receipts=(), received=None):
    """A message; ``receipts`` are the members it was delivered to (a direct recipient gets one too, as in Mail), at
    ``received`` (default: when it was sent)."""
    message = MailMessage(sender_member_id=sender, sender_actor_id=actor, recipient_member_id=recipient,
                          sender_type=kind, body_markdown="m", created_at=_m(minutes), audience_type=audience[0],
                          audience_id=audience[1], kind="broadcast" if recipient is None and receipts else "message")
    db.add(message)
    await db.flush()
    for member in {*receipts, *([recipient] if recipient is not None else [])}:
        db.add(MailReceipt(message_id=message.id, member_id=member, created_at=received or _m(minutes)))
    await db.flush()
    return message.id


# PRs merged, lines and files
@pytest.mark.invariant
async def test_prs_are_counted_once_each_with_lines_and_files_median_and_largest(db, world):
    size = await _size(db, world, [(10, 60, {"additions": 30, "deletions": 10, "files": 4}),
                                   (11, 70, {"additions": 300, "deletions": 100, "files": 12}),
                                   (12, 80, {"additions": 5, "deletions": 5, "files": 1}),
                                   (13, 90, {"pr": 10, "facts": False})])  # a second issue delivered by PR 10
    assert (size.prs_merged, size.unknown_prs) == (3, 0)
    assert (size.lines.items, size.lines.median, size.lines.largest, size.lines.coverage) == (3, 40, 400, "full")
    assert (size.files.items, size.files.median, size.files.largest) == (3, 4, 12)


@pytest.mark.invariant
async def test_a_merge_without_its_pr_or_time_is_an_unknown_pr(tmp_path, monkeypatch):
    # Scenario: a merge without its PR, one without its time or PR facts, and one without its time or PR, each on its
    # own database and each with its own reason (was 3 parametrized cases).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_a_merge_without_its_pr_or_time_is_an_unknown_pr, {"kwargs": kwargs, "reason": reason})
        for kwargs, reason in [({"artifact": False}, "artifact_not_recorded"),
                               # #1565: no PR facts, else they date it (GitHub's merged_at)
                               ({"timed": False, "facts": False}, "merge_time_not_recorded"),
                               ({"timed": False, "artifact": False}, "merge_time_not_recorded")]])


async def _case_a_merge_without_its_pr_or_time_is_an_unknown_pr(db, world, kwargs, reason):
    size = await _size(db, world, [(10, 60, {}), (11, 70, kwargs)])
    assert (size.prs_merged, size.unknown_prs, size.coverage) == (1, 1, "partial")
    assert reason in size.unknown_reasons


@pytest.mark.parametrize("boundary", ["measured", "size_facts_missing"])
@pytest.mark.invariant
async def test_one_merges_records_count_as_one_merged_pr(tmp_path, monkeypatch, boundary):
    # Scenario: [measured] an untimed merge beside its item's auto-merge, automatic merges recorded as production does
    # with their PR facts, and a same-time record or the item's own auto-merge beside the named merge;
    # [size_facts_missing] automatic merges without PR facts. Each variant on its own database (was
    # test_an_untimed_merge_and_its_items_auto_merge_are_one_merged_pr,
    # test_an_automatic_merge_recorded_as_production_does_counts_once_with_its_size[2 cases] and
    # test_a_same_time_record_or_the_items_own_auto_merge_is_the_named_merge).
    await _run_cases(tmp_path, monkeypatch, {
        "measured": [
            (_case_an_untimed_merge_and_its_items_auto_merge_are_one_merged_pr, {}),
            (_case_an_automatic_merge_recorded_as_production_does_counts_once_with_its_size, {"facts": True}),
            (_case_a_same_time_record_or_the_items_own_auto_merge_is_the_named_merge, {})],
        "size_facts_missing": [
            (_case_an_automatic_merge_recorded_as_production_does_counts_once_with_its_size, {"facts": False})],
    }[boundary])


async def _case_an_untimed_merge_and_its_items_auto_merge_are_one_merged_pr(db, world):
    """#1565 audit Z1: the untimed sourced fact and the item's auto_merged_at are the two records of one automatic
    merge. The PR's facts date it, so it is merged and measured, never two unknown PRs."""
    size = await _size(db, world, [(10, 60, {"pr": 15, "timed": False}), (10, 60, {"legacy": True})])
    assert (size.prs_merged, size.unknown_prs) == (1, 0)
    assert (size.lines.items, size.lines.median, size.lines.coverage) == (1, 40, "full")


async def _case_an_automatic_merge_recorded_as_production_does_counts_once_with_its_size(db, world, facts):
    """#1565: dated by its PR's facts (GitHub's merged_at), else by the same item's auto_merged_at."""
    size = await _size(db, world, [(10, 60, {"auto": True, "facts": facts}), (11, 70, {"auto": True, "facts": facts})])
    assert (size.prs_merged, size.unknown_prs) == (2, 0)
    assert (size.lines.items, size.lines.unknown) == ((2, 0) if facts else (0, 2))
    if not facts:
        assert size.lines.unknown_reasons == ["pull_request_facts_missing"]


@pytest.mark.invariant
async def test_a_merge_outside_the_campaign_is_not_counted(db, world):
    size = await _size(db, world, [(10, -60, {}), (11, 60, {}), (12, -30, {"artifact": False})])  # nor one without
    assert (size.prs_merged, size.unknown_prs, size.lines.items) == (1, 0, 1)  # its PR, placed by its own time


@pytest.mark.invariant
async def test_a_pr_without_complete_facts_is_unknown_with_its_reason(tmp_path, monkeypatch):
    # Scenario: missing facts, incomplete facts, a merge before facts recording began, and recording not installed,
    # each on its own database and each with its own reason (was 4 parametrized cases).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_a_pr_without_complete_facts_is_unknown_with_its_reason, {"case": case, "reason": reason})
        for case, reason in [("missing", "pull_request_facts_missing"),
                             ("incomplete", "pull_request_facts_incomplete"),
                             ("before_recording", "merged_before_pull_facts_recording"),
                             ("not_installed", "pull_facts_recording_not_installed")]])


async def _case_a_pr_without_complete_facts_is_unknown_with_its_reason(db, world, case, reason):
    kwargs = {"missing": {"facts": False}, "incomplete": {"deletions": None, "files": None}}.get(case, {})
    facts_from = {"before_recording": _m(65), "not_installed": None}.get(case, FACTS_FROM)
    size = await _size(db, world, [(10, 60, kwargs)], facts_from=facts_from)
    assert (size.prs_merged, size.lines.items, size.lines.unknown, size.lines.median) == (1, 0, 1, None)
    assert (size.lines.coverage, size.files.unknown) == ("unavailable", 1)
    assert reason in size.lines.unknown_reasons and reason in size.unknown_reasons


@pytest.mark.invariant
async def test_lines_and_files_keep_their_samples_but_carry_an_unresolved_pr(db, world):
    """V1 review 480: a merge without its PR may be the median or the largest, so neither measure is full."""
    size = await _size(db, world, [(10, 60, {}), (11, 70, {"artifact": False})])
    assert (size.prs_merged, size.unknown_prs, size.prs_coverage) == (1, 1, "partial")
    for measure in (size.lines, size.files):
        assert (measure.items, measure.coverage) == (1, "partial")
        assert "artifact_not_recorded" in measure.unknown_reasons


@pytest.mark.invariant
async def test_a_pr_with_lines_but_no_file_count_keeps_its_lines(db, world):
    size = await _size(db, world, [(10, 60, {"files": None})])
    assert (size.lines.items, size.files.items, size.files.unknown) == (1, 0, 1)
    assert size.files.unknown_reasons == ["pull_request_facts_incomplete"]


@pytest.mark.invariant
async def test_a_pr_recorded_in_another_case_counts_once_and_finds_its_facts(db, world):
    size = await _size(db, world, [(10, 60, {"name": "O/A1/pull/10"}),  # facts recorded under this spelling
                                   (13, 90, {"pr": 10, "facts": False})])
    assert (size.prs_merged, size.lines.items, size.lines.coverage) == (1, 1, "full")


@pytest.mark.invariant
async def test_facts_for_the_same_pr_in_another_team_lifetime_are_not_used(db, world):
    await audit.record_event(
        db, event_kind=audit.PULL_FACTS_KIND, source="test", occurred_at=_m(60), fact_time=_m(60),
        actor=audit.derive_actor(actor_kind="system"), scope_id=world.scopes["a1"], team_preset_id=world.team,
        team_context_key="team:replaced-lifetime", context_snapshot={"artifact": "o/a1/pull/10"},
        after_values={"additions": 1, "deletions": 1, "changed_files": 1}, action_outcome="applied",
        operation_id="pull_facts:other-lifetime")
    size = await _size(db, world, [(10, 60, {"facts": False})])
    assert (size.prs_merged, size.lines.items, size.lines.unknown_reasons) == (1, 0, ["pull_request_facts_missing"])


@pytest.mark.parametrize("boundary", ["outside_campaign", "before_recording", "recorded"])
@pytest.mark.invariant
async def test_a_campaign_merge_is_placed_at_its_prs_earliest_known_merge(tmp_path, monkeypatch, boundary):
    # Scenario: the PR's earliest known merge is [outside_campaign] before the campaign, [before_recording] in it before
    # size recording began, or [recorded] in it while size was recorded. Each variant on its own database (was
    # test_a_dated_campaign_merge_is_placed_at_its_prs_earliest_known_merge[3 cases],
    # test_a_pr_dated_twice_by_other_issues_is_placed_at_its_earliest_merge,
    # test_a_pr_merged_twice_is_measured_at_its_earliest_merge and
    # test_a_campaign_merge_dated_after_the_cutoff_counts_at_an_earlier_merge_in_the_campaign).
    await _run_cases(tmp_path, monkeypatch, {
        "outside_campaign": [
            (_case_a_dated_campaign_merge_is_placed_at_its_prs_earliest_known_merge,  # merged before the campaign
             {"other": -60, "facts_from": FACTS_FROM, "expected": (0, 0)}),
            (_case_a_pr_dated_twice_by_other_issues_is_placed_at_its_earliest_merge, {})],
        "before_recording": [
            (_case_a_dated_campaign_merge_is_placed_at_its_prs_earliest_known_merge,  # merged before size recording
             {"other": 15, "facts_from": _m(30), "expected": (1, 0)}),
            (_case_a_pr_merged_twice_is_measured_at_its_earliest_merge, {})],
        "recorded": [
            (_case_a_dated_campaign_merge_is_placed_at_its_prs_earliest_known_merge,  # merged while it was recorded
             {"other": 45, "facts_from": _m(30), "expected": (1, 1)}),
            (_case_a_campaign_merge_dated_after_the_cutoff_counts_at_an_earlier_merge_in_the_campaign, {})],
    }[boundary])


async def _case_a_pr_merged_twice_is_measured_at_its_earliest_merge(db, world):
    # Recording began between the two merges: the first merge predates it, so the PR's facts are not trusted.
    size = await _size(db, world, [(10, 60, {}), (13, 90, {"pr": 10, "facts": False})], facts_from=_m(65))
    assert (size.prs_merged, size.lines.items) == (1, 0)
    assert size.lines.unknown_reasons == ["merged_before_pull_facts_recording"]


@pytest.mark.invariant
async def test_an_unlinked_merge_beside_another_prs_merge_stays_unknown(tmp_path, monkeypatch):
    # Scenario: an untimed merge of another PR on a measured issue, a merge without its PR beside a named one on a
    # shared issue, and an auto-merge beside another item lifetime's merge, each on its own database (was
    # test_an_untimed_merge_of_another_pr_on_a_measured_issue_is_an_unknown_pr,
    # test_a_merge_without_its_pr_beside_a_named_one_is_unknown_unless_a_record_links_them and
    # test_an_auto_merge_beside_another_item_lifetimes_merge_is_unknown).
    await _run_cases(tmp_path, monkeypatch, [
        (_case_an_untimed_merge_of_another_pr_on_a_measured_issue_is_an_unknown_pr, {}),
        (_case_a_merge_without_its_pr_beside_a_named_one_is_unknown_unless_a_record_links_them, {}),
        (_case_an_auto_merge_beside_another_item_lifetimes_merge_is_unknown, {})])


async def _case_an_untimed_merge_of_another_pr_on_a_measured_issue_is_an_unknown_pr(db, world):
    """V1 review 478: issue 10 merged PR 15 at a known time and PR 16 at none; PR 16 must not vanish."""
    size = await _size(db, world, [(10, 60, {"pr": 15}), (10, 70, {"pr": 16, "timed": False, "facts": False})])
    assert (size.prs_merged, size.unknown_prs, size.prs_coverage, size.coverage) == (1, 1, "partial", "partial")
    assert "merge_time_not_recorded" in size.unknown_reasons


@pytest.mark.invariant
async def test_untimed_records_of_a_known_pr_are_not_unknown_and_one_untimed_pr_counts_once(db, world):
    size = await _size(db, world, [(10, 60, {"pr": 15}),
                                   (10, 70, {"pr": 15, "timed": False, "facts": False}),  # the same PR again
                                   (10, 72, {"artifact": False, "timed": False}),  # no PR: unknown even beside a
                                   (11, 75, {"pr": 15, "timed": False, "facts": False,  # PR 15 also delivered 11,
                                             "name": "O/A1/pull/15"}),  # in another case
                                   (12, 80, {"pr": 16, "timed": False, "facts": False}),
                                   (12, 85, {"artifact": False, "timed": False}),  # another merge without a PR
                                   (13, 90, {"pr": 16, "timed": False, "facts": False,  # one PR, two issues,
                                             "name": "O/A1/pull/16"})])  # in two cases
    assert (size.prs_merged, size.unknown_prs) == (1, 3)  # the two without a PR (V1 review 483), and PR 16 once


@pytest.mark.invariant
async def test_an_untimed_record_of_a_pr_merged_outside_the_campaign_is_neither_merged_nor_unknown(db, world):
    """V1 review 480: the PR's known merge time places it, before the campaign window is applied."""
    after = int((AS_OF - T0).total_seconds() // 60) + 60  # an hour after the cutoff
    size = await _size(db, world, [(10, -60, {"pr": 15}),  # merged an hour before the campaign
                                   (11, 70, {"pr": 15, "timed": False, "facts": False}),
                                   (12, after, {"pr": 16}),  # merged after the cutoff
                                   (13, 80, {"pr": 16, "timed": False, "facts": False})])
    assert (size.prs_merged, size.unknown_prs) == (0, 0)
    assert "merge_time_not_recorded" not in size.unknown_reasons


@pytest.mark.invariant
async def test_a_campaign_pr_dated_only_by_another_tracked_issue_is_merged_and_measured(db, world):
    """V1 review 483: issue 10 names PR 15 with no merge time; issue 20, outside the campaign, dates and sizes it."""
    size = await _size(db, world, [(10, 70, {"pr": 15, "timed": False, "facts": False}),
                                   (20, 60, {"pr": 15, "member": False, "name": "O/A1/pull/15"})])  # in any case
    assert (size.prs_merged, size.unknown_prs, size.prs_coverage) == (1, 0, "full")
    assert (size.lines.items, size.lines.median, size.files.largest, size.lines.coverage) == (1, 40, 4, "full")


async def _case_a_dated_campaign_merge_is_placed_at_its_prs_earliest_known_merge(db, world, other, facts_from,
                                                                                expected):
    """V1 review 486: issue 10 merged PR 15 at +60; issue 20, outside the campaign, dates it earlier."""
    size = await _size(db, world, [(10, 60, {"pr": 15}), (20, other, {"pr": 15, "member": False, "facts": False})],
                       facts_from=facts_from)
    assert (size.prs_merged, size.lines.items) == expected
    if expected == (1, 0):
        assert size.lines.unknown_reasons == ["merged_before_pull_facts_recording"]


async def _case_a_campaign_merge_dated_after_the_cutoff_counts_at_an_earlier_merge_in_the_campaign(db, world):
    after = int((AS_OF - T0).total_seconds() // 60) + 60  # an hour after the cutoff
    size = await _size(db, world, [(10, after, {"pr": 15, "facts": False}), (20, 60, {"pr": 15, "member": False})])
    assert (size.prs_merged, size.lines.items) == (1, 1)


async def _case_a_pr_dated_twice_by_other_issues_is_placed_at_its_earliest_merge(db, world):
    size = await _size(db, world, [(10, 70, {"pr": 15, "timed": False, "facts": False}),
                                   (20, -60, {"pr": 15, "member": False}),  # before the campaign: outside it
                                   (21, 60, {"pr": 15, "member": False, "facts": False})])
    assert (size.prs_merged, size.unknown_prs) == (0, 0)


@pytest.mark.invariant
async def test_an_undated_merge_recorded_before_the_campaign_is_not_an_unknown_pr(db, world):
    size = await _size(db, world, [(10, 60, {"pr": 15}),
                                   (11, -30, {"pr": 16, "timed": False, "facts": False, "recorded": _m(-30)})])
    assert (size.prs_merged, size.unknown_prs) == (1, 0)


async def _case_a_merge_without_its_pr_beside_a_named_one_is_unknown_unless_a_record_links_them(db, world):
    """V1 review 483: a shared issue is no link. A same-time record of the merge, or the item's own auto-merge beside
    that item lifetime's sourced merge, is."""
    size = await _size(db, world, [(10, 60, {"pr": 15}), (10, 90, {"artifact": False})])  # two attempts
    assert (size.prs_merged, size.unknown_prs, size.prs_coverage) == (1, 1, "partial")
    assert (size.lines.items, size.lines.coverage) == (1, "partial")
    assert "artifact_not_recorded" in size.lines.unknown_reasons


async def _case_a_same_time_record_or_the_items_own_auto_merge_is_the_named_merge(db, world):
    size = await _size(db, world, [(10, 60, {"pr": 15}), (10, 60, {"artifact": False}),  # one merge, two records
                                   (11, 70, {"pr": 16}), (11, 75, {"legacy": True})])  # auto-merge, same item
    assert (size.prs_merged, size.unknown_prs, size.prs_coverage) == (2, 0, "full")


async def _case_an_auto_merge_beside_another_item_lifetimes_merge_is_unknown(db, world):
    size = await _size(db, world, [(11, 70, {"pr": 16, "item_key": "item:earlier-lifetime"}),
                                   (11, 75, {"legacy": True})])
    assert (size.prs_merged, size.unknown_prs) == (1, 1)


@pytest.mark.invariant
async def test_an_untimed_merge_recorded_after_the_cutoff_is_not_an_unknown_pr(db, world):
    """With no merge time, the record time places the merge, as for item time."""
    size = await _size(db, world, [(10, 60, {"pr": 15}),
                                   (11, 70, {"pr": 16, "timed": False, "facts": False, "recorded": _m(150)})],
                       as_of=_m(100))
    assert (size.prs_merged, size.unknown_prs) == (1, 0)
    assert "merge_time_not_recorded" not in size.unknown_reasons


@pytest.mark.parametrize(("broken", "coverage"), [({"a2"}, "partial"), ({"a1", "a2"}, "unavailable")])
@pytest.mark.invariant
async def test_a_membership_read_gap_makes_the_size_partial_or_unavailable(db, world, broken, coverage):
    await _size(db, world, [(10, 60, {})])
    snapshot = await snapshots.build_snapshot(db, await campaigns.current(db, world.team),
                                              FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]},
                                                         broken=broken), as_of=AS_OF, cached=False)
    size = snapshot.size
    assert size.coverage == coverage
    assert any("a2" in reason for reason in size.unknown_reasons)
    # V1 review 478: the PR count is a lower bound or unknown, never a full zero, and so are lines and files
    assert (size.prs_merged, size.prs_coverage) == ((1, "partial") if coverage == "partial" else (None, "unavailable"))
    for measure in (size.lines, size.files):
        assert measure.coverage == coverage
        assert any("a2" in reason for reason in measure.unknown_reasons)


@pytest.mark.invariant
async def test_a_fully_read_empty_campaign_has_zero_prs_with_full_coverage(db, world):
    size = await _size(db, world, [])
    assert (size.prs_merged, size.prs_coverage, size.lines.items, size.lines.coverage) == (0, "full", 0, "full")


@pytest.mark.invariant
async def test_a_closed_issue_without_delivery_history_makes_the_pr_count_a_lower_bound(db, world):
    size = await _size(db, world, [(10, 60, {}), (11, None, {})])
    assert (size.prs_merged, size.unknown_prs, size.prs_coverage) == (1, 0, "partial")
    assert "delivery_history_missing" in size.unknown_reasons


# Team size, and model and member changes
@pytest.mark.invariant
async def test_team_size_is_todays_configured_slot_count_with_disabled_slots_and_changes_are_unknown(db, world):
    for position in range(3):
        await _slot(db, world.team, position)
    (await _slot(db, world.team, 3)).enabled = False  # configured but disabled: counted, and labelled so
    await _slot(db, world.other, 0)
    size = await _size(db, world, [(10, 60, {})])
    assert (size.team_size, size.team_size_basis) == (4, "current_configured_slots_including_disabled")
    assert (size.model_changes, size.member_changes, size.changes_reason) == (None, None, "slot_history_not_recorded")


@pytest.mark.parametrize("recording_minute", [-1, 1], ids=["full", "before-recording"])
async def test_slot_change_counts_require_coverage_and_keep_the_team_lifetime_and_cutoff(db, world, monkeypatch,
                                                                                       recording_minute):
    event_count = select(func.count()).select_from(FactoryAuditEvent)
    before = await db.scalar(event_count)
    conn = await db.connection()
    await audit.install_slot_change_coverage(conn, installed_at=_m(recording_minute))
    await audit.install_slot_change_coverage(conn, installed_at=_m(90))
    assert await audit.slot_change_recording_start(db) == _m(recording_minute)
    assert await db.scalar(event_count) == before
    empty = await _size(db, world, [], as_of=_m(10))
    if recording_minute < 0:
        assert (empty.model_changes, empty.harness_changes, empty.member_changes, empty.changes_reason) == (0, 0, 0, None)
    else:
        assert (empty.model_changes, empty.harness_changes, empty.member_changes, empty.changes_reason) == (
            None, None, None, "before_recording")
    slot = await _slot(db, world.team, 0)
    other = await _slot(db, world.other, 0)
    for owner_slot, minute, fields in (
        (slot, -1, {"slot_model": "before.start"}),
        (slot, 17, {"slot_model": "model.v2", "provider": "claude-code"}),
        (slot, 20, {"slot_member_id": 42}),
        (slot, 21, {"slot_member_id": 43}),
        (other, 20, {"slot_model": "other.team"}),
    ):
        await audit.record_event(
            db, event_kind=audit.SLOT_CHANGE_KIND, source="test", occurred_at=_m(minute),
            actor=audit.derive_actor(actor_kind="system"), action_outcome="applied",
            team_preset_id=owner_slot.preset_id, team_slot_id=owner_slot.id, after_values=fields,
        )
    await db.commit()
    campaign = await campaigns.current(db, world.team)
    github = FakeGithub(labelled={"a1": [], "a2": []})
    full = await snapshots.build_snapshot(db, campaign, github, as_of=_m(20), cached=False)
    scoped = await snapshots.build_snapshot(db, campaign, github, as_of=_m(20), cached=False, repository="o/a1")
    expected = (1, 1, 1, None) if recording_minute < 0 else (None, None, None, "before_recording")
    for snapshot in (full, scoped):
        size = snapshot.size
        assert (size.model_changes, size.harness_changes, size.member_changes, size.changes_reason) == expected

    async def read_scoped(*args, **kwargs):
        return scoped

    monkeypatch.setattr(snapshots, "read_live_snapshot", read_scoped)
    page = await page_service.campaign_page(db, campaign, github, repository="o/a1")
    assert ("size.harness_changes" in page.scope.team_wide) is (recording_minute < 0)


@pytest.mark.invariant
async def test_a_retired_team_has_unknown_team_size_and_mail(db, world):
    await _slot(db, world.team, 0)
    leader = await _member(db, world.team, "leader", "leader")
    await _mail(db, 30, sender=leader)
    await _size(db, world, [(10, 60, {})])
    campaign = await campaigns.current(db, world.team)
    key = await audit.current_context_key(db, "team", world.team)
    await db.execute(text("UPDATE factory_context_keys SET retired_at = :at WHERE context_key = :key"),
                     {"at": _m(100), "key": key})
    await db.commit()
    snapshots.clear_cache()
    size = (await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                           as_of=AS_OF, cached=False)).size
    assert (size.team_size, size.mail_messages, size.mail_by_role) == (None, None, [])
    assert "team_retired" in size.unknown_reasons


@pytest.mark.invariant
async def test_a_team_retired_after_the_membership_read_still_leaves_team_size_and_mail_unknown(db, world, monkeypatch):
    """The membership read saw the live team; the replacement lands before the size read. The size section's own
    lifetime check, not the membership gap, must mark it."""
    await _slot(db, world.team, 0)
    await _size(db, world, [(10, 60, {})])
    campaign = await campaigns.current(db, world.team)
    key = await audit.current_context_key(db, "team", world.team)
    original = campaigns.members

    async def then_retired(session, *args, **kwargs):
        read = await original(session, *args, **kwargs)
        await session.execute(text("UPDATE factory_context_keys SET retired_at = :at WHERE context_key = :key"),
                              {"at": _m(100), "key": key})
        return read

    monkeypatch.setattr(campaigns, "members", then_retired)
    snapshots.clear_cache()
    snapshot = await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                              as_of=AS_OF, cached=False)
    assert "team_retired" not in snapshot.item_time.unknown_reasons  # the membership read saw the live team
    assert (snapshot.size.team_size, snapshot.size.mail_messages) == (None, None)
    assert "team_retired" in snapshot.size.unknown_reasons


# Agent Mail, team-wide, by sender role
@pytest.mark.invariant
async def test_mail_is_counted_team_wide_by_sender_role(db, world):
    leader = await _member(db, world.team, "leader", "leader")
    builder = await _member(db, world.team, "builder", "implementer")
    verifier = await _member(db, world.team, "verifier", "verifier")
    plain = await _member(db, world.team, "plain", None)
    stranger = await _member(db, world.other, "stranger", "implementer")
    supervisor = MailExternalActor(actor_key="sup", display_name="Supervisor", kind="supervisor", token_hash="h")
    db.add(supervisor)
    await db.flush()
    for minutes, kwargs in ((10, {"sender": leader, "recipient": builder}), (20, {"sender": builder, "recipient": leader}),
                            (30, {"sender": builder, "recipient": verifier}), (40, {"sender": verifier}),
                            (50, {"sender": plain, "recipient": leader}),
                            (60, {"actor": supervisor.id, "recipient": leader, "kind": "external_actor"}),
                            (70, {"recipient": builder, "kind": "system"}),
                            (80, {"sender": stranger, "recipient": builder}),  # to the team: counted
                            (90, {"sender": stranger}),  # another team's own message
                            (-60, {"sender": leader}), (11 * 24 * 60, {"sender": leader})):  # outside the window
        await _mail(db, minutes, **kwargs)
    size = await _size(db, world, [(10, 60, {})])
    assert size.mail_messages == 8
    assert {row.role: row.messages for row in size.mail_by_role} == {
        "leader": 1, "implementer": 3, "verifier": 1, "unknown": 1, "supervisor": 1, "system": 1}
    assert size.mail_scope == "team"


@pytest.mark.invariant
async def test_a_broadcast_counts_once_where_it_reached_a_team_member_and_not_merely_for_its_audience(db, world):
    leader = await _member(db, world.team, "leader", "leader")
    builder = await _member(db, world.team, "builder", "implementer")
    stranger = await _member(db, world.other, "stranger", "implementer")
    supervisor = MailExternalActor(actor_key="sup", display_name="Supervisor", kind="supervisor", token_hash="h")
    db.add(supervisor)
    await db.flush()
    team, other = ("team_preset", str(world.team)), ("team_preset", str(world.other))
    for minutes, kwargs in (
            (10, {"actor": supervisor.id, "kind": "external_actor", "audience": team, "receipts": [leader, builder]}),
            (20, {"kind": "system", "audience": team, "receipts": [leader, builder]}),
            (30, {"kind": "system", "audience": ("work_item", "1"), "receipts": [builder]}),
            (40, {"kind": "system", "audience": ("repository", "r"), "receipts": [leader, stranger]}),
            (50, {"kind": "director", "audience": ("operator_global", "global"), "receipts": [leader, stranger]}),
            (60, {"kind": "system", "audience": team}),  # addressed to the team, delivered to no one: not counted
            (70, {"kind": "system", "audience": other, "receipts": [stranger]}),  # another team's broadcast
            (80, {"kind": "director", "audience": ("operator_global", "global"), "receipts": [stranger]})):
        await _mail(db, minutes, **kwargs)
    message = await _mail(db, 90, kind="system", recipient=builder)  # addressed to a team member, its receipt lost
    await db.execute(text("DELETE FROM mail_receipts WHERE message_id = :id"), {"id": message})
    size = await _size(db, world, [(10, 60, {})])
    assert size.mail_messages == 6
    assert {row.role: row.messages for row in size.mail_by_role} == {"supervisor": 1, "system": 4, "director": 1}


@pytest.mark.parametrize(("after", "counted"), [(timedelta(0), 1), (timedelta(seconds=1), 0)])
@pytest.mark.invariant
async def test_a_broadcast_reaches_the_team_only_by_a_receipt_at_or_before_the_cutoff(db, world, after, counted):
    leader = await _member(db, world.team, "leader", "leader")
    await _mail(db, 30, kind="system", audience=("team_preset", str(world.team)), receipts=[leader],
                received=AS_OF + after)
    size = await _size(db, world, [(10, 60, {})])
    assert size.mail_messages == counted


async def _ask(db, campaign_id, minutes, asked, *, reply=True):
    """A campaign ask (#1260): a context request to ``asked`` and, with ``reply``, its answer in the thread."""
    root = MailMessage(kind="context_request", sender_type="director", recipient_member_id=asked, body_markdown="q",
                       created_at=_m(minutes), payload={"kind": "campaign_ask", "campaign_id": campaign_id})
    db.add(root)
    await db.flush()
    db.add(MailReceipt(message_id=root.id, member_id=asked, created_at=_m(minutes)))
    if reply:
        db.add(MailMessage(kind="answer", sender_type="member", sender_member_id=asked, thread_root_id=root.id,
                           body_markdown="a", created_at=_m(minutes + 5)))
    await db.flush()


@pytest.mark.invariant
async def test_the_campaigns_own_asks_and_replies_are_not_counted_but_another_campaigns_are(db, world):
    """Supervisor decision (31485): asking about a campaign must not change the Mail it measures."""
    leader = await _member(db, world.team, "leader", "leader")
    await _size(db, world, [(10, 60, {})])
    campaign = await campaigns.current(db, world.team)
    await _ask(db, campaign.id, 30, leader)
    await _ask(db, campaign.id + 1000, 50, leader)  # another campaign's ask is ordinary team Mail
    db.add(MailMessage(kind="message", sender_type="system", recipient_member_id=leader, body_markdown="n",
                       created_at=_m(70), payload={"kind": "campaign_notice", "campaign_id": campaign.id}))  # no ask
    await db.commit()
    size = (await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                           as_of=AS_OF, cached=False)).size
    assert size.mail_messages == 3
    assert {row.role: row.messages for row in size.mail_by_role} == {"director": 1, "leader": 1, "system": 1}
    assert size.mail_excludes == "campaign_asks_and_replies"


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.invariant
async def test_an_ask_and_its_answer_leave_the_version_and_the_size_unchanged(db, world, scoped):
    leader = await _member(db, world.team, "leader", "leader")
    builder = await _member(db, world.team, "builder", "implementer")
    await _mail(db, 20, sender=leader)
    first = await _size(db, world, [(10, 60, {})])
    campaign = await campaigns.current(db, world.team)
    before = await snapshots._fingerprint(db, campaign, scoped=scoped)
    await _ask(db, campaign.id, 30, leader, reply=False)
    await db.commit()
    assert await snapshots._fingerprint(db, campaign, scoped=scoped) == before
    message = (await db.scalars(select(MailMessage.id).where(MailMessage.kind == "context_request"))).one()
    db.add(MailMessage(kind="answer", sender_type="member", sender_member_id=leader, thread_root_id=message,
                       body_markdown="a", created_at=_m(40)))
    db.add(MailReceipt(message_id=message, member_id=builder, created_at=_m(45)))  # another member gets the ask
    await db.commit()
    assert await snapshots._fingerprint(db, campaign, scoped=scoped) == before
    snapshots.clear_cache()
    assert (await snapshots.build_snapshot(db, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                           as_of=AS_OF, cached=False)).size == first


# The cache
@pytest.mark.parametrize("change", ["message", "unreceipted", "receipt", "slot", "role", "outside_role", "actor_kind"])
@pytest.mark.invariant
async def test_a_new_message_receipt_slot_or_role_misses_the_cache(db, world, change):
    leader = await _member(db, world.team, "leader", "leader")
    undelivered = await _mail(db, 30, kind="system", audience=("team_preset", str(world.team)))
    await _mail(db, 20, kind="system", recipient=leader)  # system already counts: a receipt adds no new sender
    stranger = await _member(db, world.other, "stranger", "leader")
    await _mail(db, 40, sender=stranger, recipient=leader)  # V1 review 478: inbound from another team
    supervisor = MailExternalActor(actor_key="sup", display_name="Supervisor", kind="supervisor", token_hash="h")
    db.add(supervisor)
    await db.flush()
    await _mail(db, 50, actor=supervisor.id, recipient=leader, kind="external_actor")
    first = await _size(db, world, [(10, 60, {})], cached=True)
    if change == "outside_role":
        await db.execute(text("UPDATE mail_team_members SET role = 'verifier' WHERE id = :id"), {"id": stranger})
    elif change == "actor_kind":
        await db.execute(text("UPDATE mail_external_actors SET kind = 'operator' WHERE id = :id"), {"id": supervisor.id})
    elif change == "message":  # from a sender already counted, so only the message count changes
        await _mail(db, 45, sender=stranger, recipient=leader)
    elif change == "unreceipted":  # addressed to a team member, its receipt lost: only the message count changes
        lost = await _mail(db, 45, sender=stranger, recipient=leader)
        await db.execute(text("DELETE FROM mail_receipts WHERE message_id = :id"), {"id": lost})
    elif change == "receipt":  # an existing broadcast reaches the team: no new message row
        db.add(MailReceipt(message_id=undelivered, member_id=leader, created_at=_m(35)))
    elif change == "slot":
        await _slot(db, world.team, 0)
    else:
        await _mail(db, 30, sender=leader)
        await db.commit()
        first = (await snapshots.build_snapshot(db, await campaigns.current(db, world.team),
                                                FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                                as_of=AS_OF, cached=True)).size
        await db.execute(text("UPDATE mail_team_members SET role = 'verifier' WHERE id = :id"), {"id": leader})
    await db.commit()
    again = (await snapshots.build_snapshot(db, await campaigns.current(db, world.team),
                                            FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                            as_of=AS_OF, cached=True)).size
    assert again != first
    snapshots.clear_cache()
    assert again == (await snapshots.build_snapshot(db, await campaigns.current(db, world.team),
                                                    FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                                    as_of=AS_OF, cached=False)).size  # the cached read is the fresh one


@pytest.mark.invariant
async def test_a_cached_count_follows_a_recipient_leaving_the_team(db, world):
    """V1 review 480: the broadcast's only receipt by the cutoff leaves with its member; a later one stays."""
    early = await _member(db, world.team, "early", "implementer")
    late = await _member(db, world.team, "late", "implementer")
    message = await _mail(db, 30, kind="system", audience=("team_preset", str(world.team)), receipts=[early])
    db.add(MailReceipt(message_id=message, member_id=late, created_at=AS_OF + timedelta(hours=1)))
    assert (await _size(db, world, [(10, 60, {})], cached=True)).mail_messages == 1
    await db.execute(text("UPDATE mail_team_members SET team_preset_id = :other WHERE id = :id"),
                     {"other": world.other, "id": early})
    await db.commit()
    build = snapshots.build_snapshot
    labelled = FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]})
    cached = (await build(db, await campaigns.current(db, world.team), labelled, as_of=AS_OF, cached=True)).size
    snapshots.clear_cache()
    fresh = (await build(db, await campaigns.current(db, world.team), labelled, as_of=AS_OF, cached=False)).size
    assert cached == fresh and fresh.mail_messages == 0


# Frozen snapshots
@pytest.mark.invariant
async def test_a_stored_v6_snapshot_without_the_section_reads_back_unchanged(db, world):
    await _size(db, world, [(10, 60, {})])
    campaign = await campaigns.current(db, world.team)
    snapshot = await snapshots.build_snapshot(db, campaign, FakeGithub(), as_of=AS_OF, cached=False)
    old = snapshot.model_dump(mode="json")
    old.pop("size")
    old["calculation_version"] = "campaign-snapshot-v6"
    db.add(CampaignSnapshot(campaign_id=campaign.id, version=1, calculation_version="campaign-snapshot-v6",
                            payload=old, created_by="operator"))
    await db.commit()
    frozen = await snapshots.freeze(db, campaign, FakeGithub(), actor=OPERATOR)
    assert (frozen.size, frozen.calculation_version) == (None, "campaign-snapshot-v6")
    assert (await snapshots.latest(db, campaign.id)).payload == old


@pytest.mark.invariant
async def test_a_new_freeze_stores_the_current_version_with_the_section(db, world):
    await _size(db, world, [(10, 60, {})])
    campaign = await campaigns.current(db, world.team)
    frozen = await snapshots.freeze(db, campaign, FakeGithub(labelled={"a1": [_issue("a1", 10, state="closed")]}),
                                    actor=OPERATOR, as_of=AS_OF)
    stored = await snapshots.latest(db, campaign.id)
    assert (stored.calculation_version, frozen.calculation_version) == (snapshots.CALCULATION_VERSION,) * 2
    assert stored.payload["size"]["prs_merged"] == 1
