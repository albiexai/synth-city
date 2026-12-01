"""#1250 (part 1 of 2): the Codex cost reader (design §4, the #1248 spike's reader rules).

A bound Codex session gives window tokens with their event count: the window difference of the cumulative
``total_token_usage``, where a decrease is a reset and the new total is new usage. Each failure gives its reason, never
zero: no recorded session, a session or cwd mismatch, an unsafe or unreadable file (group-writable files included), an
unknown format, or an unpriced model. Unattributed usage counts only where the rollout's own cwd places it in a team
workspace.
"""
from __future__ import annotations

import inspect
import json
import os
from datetime import UTC, date, datetime, timedelta

import pytest

from app.services import claude_cost_reader
from app.services import codex_cost_reader as reader
from app.services.pricing_service import PricingService
from tests.agent_teams.test_claude_cost_reader import _read_with_closed_descriptors

START = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
END = START + timedelta(days=1)
MODEL = "gpt-test-1"  # no dated price, like every Codex model today
SA, SB, SZ, S1 = (f"{n}{n}{n}{n}{n}{n}{n}{n}-{n}{n}{n}{n}-4{n}{n}{n}-8{n}{n}{n}-{n * 12}" for n in "1234")


def _stamp(at):
    return at.isoformat().replace("+00:00", "Z")


def _event(at, totals):
    """A ``token_count`` event with the cumulative totals (input, cached input, output, reasoning output, total)."""
    inp, cached, out, reasoning, total = totals
    return {"type": "event_msg", "timestamp": _stamp(at), "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
                              "reasoning_output_tokens": reasoning, "total_tokens": total},
        "last_token_usage": {}}}}


def _model(name, at=START - timedelta(hours=1)):
    return {"type": "turn_context", "timestamp": _stamp(at), "payload": {"model": name, "cwd": "ignored"}}


def _rollout(home, session_id, cwd, rows, *, day=date(2026, 11, 20), mode=0o600, meta=None, model=MODEL):
    """A rollout as Codex writes it: ``session_meta`` first, then a turn context naming the model, then ``rows``."""
    folder = home / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-{day.isoformat()}T08-00-00-{session_id}.jsonl"
    first = meta if meta is not None else {"type": "session_meta", "timestamp": _stamp(START - timedelta(hours=2)),
                                           "payload": {"id": session_id, "cwd": str(cwd)}}
    lines = [json.dumps(first)] + ([json.dumps(_model(model))] if model else [])
    lines += [json.dumps(row) if isinstance(row, dict) else row for row in rows]
    path.write_text("\n".join(lines) + "\n")
    path.chmod(mode)
    return path


@pytest.fixture
def team(tmp_path):
    return _team(tmp_path)


def _team(tmp_path):
    home = tmp_path / "codex"
    a, b = tmp_path / "work" / "build-1", tmp_path / "work" / "build-2"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    return home, a, b


def _run_cases(tmp_path, monkeypatch, cases):
    """Run each ``(case, variant)`` of a folded test with its own directory, patches and parse cache, and the ``team``
    its original fixture gave it."""
    for n, (case, variant) in enumerate(cases):
        base = tmp_path / f"v{n}"
        base.mkdir()
        wanted = set(inspect.signature(case).parameters)
        with monkeypatch.context() as mp:
            reader.clear_cache()  # the autouse conftest clear runs once per test, not per variant
            arguments = dict(variant)
            if "tmp_path" in wanted:
                arguments["tmp_path"] = base
            if "monkeypatch" in wanted:
                arguments["monkeypatch"] = mp
            if "team" in wanted:
                arguments["team"] = _team(base)
            try:
                case(**arguments)
            except (AssertionError, pytest.fail.Exception) as failure:  # an assert or an unmet pytest.raises
                failure.add_note(f"case: {case.__name__}, variant: {variant}")
                raise


def _read(home, members, **kwargs):
    return reader.read_codex_usage(START, END, members, codex_home=home, uid=os.getuid(), **kwargs)


def _member(report, name):
    return next(member for member in report.members if member.member == name)


# A bound session's window tokens
@pytest.mark.invariant
def test_window_tokens_are_the_difference_of_cumulative_totals_with_the_event_count(team):
    home, a, _ = team
    _rollout(home, SA, a, [
        _event(START - timedelta(minutes=10), (1000, 800, 100, 20, 1100)),  # the baseline at the window start
        _event(START + timedelta(hours=1), (3000, 2500, 300, 50, 3300)),
        _event(START + timedelta(hours=2), (5000, 4000, 400, 60, 5400)),
        {**_event(START + timedelta(hours=3), (70000, 0, 7000, 0, 77000)),  # another event type carries no usage
         "payload": {**_event(START, (70000, 0, 7000, 0, 77000))["payload"], "type": "agent_message"}},
        _event(END + timedelta(minutes=1), (90000, 80000, 9000, 900, 99000))])  # after the window
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    [usage] = member.models
    assert (usage.model, usage.messages, usage.input, usage.cache_read, usage.cache_creation, usage.output) == (
        MODEL, 2, 4000 - 3200, 3200, 0, 300)  # uncached input, cached input, output (reasoning is part of output)
    assert member.messages == 2
    assert (member.cost_usd, member.unknown_reasons) == (None, [f"price_unknown:{MODEL}"])  # tokens shown, cost not


@pytest.mark.invariant
def test_an_event_at_the_window_start_is_inside_it_and_one_at_the_end_is_not(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START, (100, 0, 10, 0, 110)), _event(END, (900, 0, 90, 0, 990))])
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert (usage.messages, usage.input, usage.output) == (1, 100, 10)


@pytest.mark.invariant
def test_a_decreasing_total_is_a_reset_and_the_new_total_is_new_usage(team):
    home, a, _ = team
    _rollout(home, SA, a, [
        _event(START + timedelta(hours=1), (1000, 0, 100, 0, 1100)),  # no earlier total: from zero
        _event(START + timedelta(hours=2), (2000, 0, 200, 0, 2200)),
        _event(START + timedelta(hours=3), (500, 0, 50, 0, 550))])  # a reset
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert (usage.messages, usage.input, usage.output) == (3, 2500, 250)


@pytest.mark.invariant
def test_a_window_without_events_is_a_known_zero_with_its_count(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START - timedelta(hours=1), (1000, 0, 100, 0, 1100))])
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    assert (member.messages, member.models, member.cost_usd, member.unknown_reasons) == (0, [], 0.0, [])


@pytest.mark.invariant
def test_an_event_without_totals_carries_no_usage(team):
    home, a, _ = team
    empty = {"type": "event_msg", "timestamp": _stamp(START + timedelta(hours=1)),
             "payload": {"type": "token_count", "info": None, "rate_limits": {}}}
    _rollout(home, SA, a, [empty, _event(START + timedelta(hours=2), (100, 0, 10, 0, 110))])
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert (usage.messages, usage.input) == (1, 100)


@pytest.mark.invariant
def test_usage_is_split_by_the_model_of_the_latest_turn_context(team):
    home, a, _ = team
    _rollout(home, SA, a, [
        _event(START + timedelta(hours=1), (1000, 0, 100, 0, 1100)),
        _model("gpt-test-2", START + timedelta(hours=2)),
        _event(START + timedelta(hours=3), (1500, 0, 160, 0, 1660))])
    models = {usage.model: (usage.messages, usage.input, usage.output)
              for usage in _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models}
    assert models == {MODEL: (1, 1000, 100), "gpt-test-2": (1, 500, 60)}


@pytest.mark.invariant
def test_usage_without_a_recorded_model_is_unknown_cost(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1000, 0, 100, 0, 1100))], model=None)
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    assert (member.cost_usd, member.unknown_reasons) == (None, ["model_not_recorded"])
    assert [(usage.messages, usage.input) for usage in member.models] == [(1, 1000)]


@pytest.mark.invariant
def test_a_dated_price_prices_uncached_input_cached_input_and_output(team, monkeypatch):
    home, a, _ = team
    monkeypatch.setitem(PricingService.MODEL_PRICING, MODEL, {"input": 2e-6, "cache_read": 1e-7, "output": 1e-5,
                                                             "cache_creation": 9.0})  # Codex writes no cache creation
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (5000, 4000, 300, 100, 5300))])
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    assert member.cost_usd == pytest.approx(1000 * 2e-6 + 4000 * 1e-7 + 300 * 1e-5)
    assert member.unknown_reasons == []
    report = _read(home, [reader.CodexMember("B1", str(a), SA)])
    assert (report.members_priced, report.members_total, report.prices_as_of) == (1, 1, PricingService.PRICES_AS_OF)



# V1 head review 494
@pytest.mark.invariant
def test_a_token_row_without_totals_that_is_not_rate_limit_only_is_format_unknown(tmp_path, monkeypatch):
    # Scenario: each token row without usable totals, with its own team and directory (was 4 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_token_row_without_totals_that_is_not_rate_limit_only_is_format_unknown, {"payload": payload})
        for payload in [{"type": "token_count"}, {"type": "token_count", "info": None},
                        {"type": "token_count", "info": "totals"}, {"type": "token_count", "info": []}]])


def _case_a_token_row_without_totals_that_is_not_rate_limit_only_is_format_unknown(team, payload):
    home, a, _ = team
    _rollout(home, SA, a, [{"type": "event_msg", "timestamp": _stamp(START + timedelta(hours=1)), "payload": payload},
                           _event(START + timedelta(hours=2), (100, 0, 10, 0, 110))])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["format_unknown"]


@pytest.mark.invariant
def test_a_turn_context_without_a_model_resets_it_and_its_usage_is_not_priced_as_the_last(tmp_path, monkeypatch):
    # Scenario: a turn context without a model key, then with a null model, each with its own team and price patch
    # (was 2 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_turn_context_without_a_model_resets_it_and_its_usage_is_not_priced_as_the_last, {"context": context})
        for context in [{}, {"model": None}]])


def _case_a_turn_context_without_a_model_resets_it_and_its_usage_is_not_priced_as_the_last(team, context, monkeypatch):
    home, a, _ = team
    monkeypatch.setitem(PricingService.MODEL_PRICING, MODEL, {"input": 1e-6, "cache_read": 1e-7, "output": 1e-5})
    _rollout(home, SA, a, [
        _event(START + timedelta(hours=1), (100, 0, 10, 0, 110)),
        {"type": "turn_context", "timestamp": _stamp(START + timedelta(hours=2)), "payload": context},
        _event(START + timedelta(hours=3), (300, 0, 30, 0, 330))])
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    assert {u.model: (u.messages, u.input) for u in member.models} == {MODEL: (1, 100), "unrecorded": (1, 200)}
    assert (member.cost_usd, member.unknown_reasons) == (None, ["model_not_recorded"])


@pytest.mark.invariant
def test_a_malformed_turn_context_is_format_unknown(tmp_path, monkeypatch):
    # Scenario: a numeric model, then a text payload, each with its own team (was 2 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_malformed_turn_context_is_format_unknown, {"context": context})
        for context in [{"type": "turn_context", "payload": {"model": 7}}, {"type": "turn_context", "payload": "gpt"}]])


def _case_a_malformed_turn_context_is_format_unknown(team, context):
    home, a, _ = team
    _rollout(home, SA, a, [context, _event(START + timedelta(hours=1), (100, 0, 10, 0, 110))])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["format_unknown"]


@pytest.mark.invariant
def test_cached_input_beyond_input_is_token_totals_inconsistent(tmp_path, monkeypatch):
    # Scenario: more cached than input in one observation, then cached growing more than input, each with its own team
    # (was 2 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_cached_input_beyond_input_is_token_totals_inconsistent, {"events": events})
        for events in [[(100, 120, 10, 0, 110)], [(100, 0, 10, 0, 110), (110, 30, 12, 0, 122)]]])


def _case_cached_input_beyond_input_is_token_totals_inconsistent(team, events):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1 + i), totals) for i, totals in enumerate(events)])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["token_totals_inconsistent"]


@pytest.mark.invariant
def test_a_reset_is_checked_as_a_new_observation(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1000, 900, 100, 0, 1100)),
                           _event(START + timedelta(hours=2), (50, 40, 5, 0, 55))])  # a valid reset: 40 of 50 cached
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert (usage.input, usage.cache_read) == (100 + 10, 900 + 40)


@pytest.mark.invariant
def test_a_failed_claim_whose_rollout_is_another_team_workspace_s_stays_visible_once(team):
    home, a, b = team
    _rollout(home, SA, b, [_event(START + timedelta(hours=1), (40, 10, 4, 0, 44))])  # B1's session, run in build-2
    report = _read(home, [reader.CodexMember("B1", str(a), SA), reader.CodexMember("B2", str(b), None)])
    assert _reason(report, "B1") == ["session_mismatch"]
    assert [(u.workspace, u.session_id, u.messages, u.unknown_reasons) for u in report.unattributed] == [
        (str(b.resolve()), SA, 1, [f"price_unknown:{MODEL}"])]


@pytest.mark.invariant
def test_competing_claims_leave_the_verified_usage_visible_once(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (40, 10, 4, 0, 44))])
    report = _read(home, [reader.CodexMember("B1", str(a), SA), reader.CodexMember("B2", str(a), SA)])
    assert [(u.session_id, u.messages, u.unknown_reasons) for u in report.unattributed] == [
        (SA, 1, ["competing_binding", f"price_unknown:{MODEL}"])]


@pytest.mark.invariant
def test_a_charged_or_unreadable_claimed_session_is_not_unattributed_again(team):
    home, a, b = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (40, 10, 4, 0, 44))])
    _rollout(home, SB, b, ["not json"])
    report = _read(home, [reader.CodexMember("B1", str(a), SA), reader.CodexMember("B2", str(b), SB)])
    assert (report.unattributed, report.unlisted) == ([], [])  # charged once; the unreadable one is B2's unknown


@pytest.mark.invariant
def test_two_copies_of_an_unclaimed_session_are_one_ambiguous_entry_without_usage(team):
    home, a, _ = team
    rows = [_event(START + timedelta(hours=1), (40, 10, 4, 0, 44))]
    _rollout(home, S1, a, rows)
    _rollout(home, S1, a, rows, day=date(2026, 11, 21))
    report = _read(home, [reader.CodexMember("B1", str(a), None)])
    assert [(u.workspace, u.session_id, u.messages, u.models, u.unknown_reasons) for u in report.unattributed] == [
        (str(a.resolve()), S1, 0, [], ["session_files_ambiguous"])]


@pytest.mark.invariant
def test_copies_of_an_unclaimed_session_outside_the_team_are_not_listed(team, tmp_path):
    home, a, _ = team
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    rows = [_event(START + timedelta(hours=1), (40, 10, 4, 0, 44))]
    _rollout(home, S1, elsewhere, rows)
    _rollout(home, S1, elsewhere, rows, day=date(2026, 11, 21))
    report = _read(home, [reader.CodexMember("B1", str(a), None)])
    assert (report.unattributed, report.unlisted) == ([], [])



# V1 head review 496
@pytest.mark.invariant
def test_an_event_without_a_kind_is_format_unknown(tmp_path, monkeypatch):
    # Scenario: each event payload without a usable kind, with its own team (was 5 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_an_event_without_a_kind_is_format_unknown, {"payload": payload})
        for payload in [{}, {"type": ""}, {"type": 7}, "agent_message", None]])


def _case_an_event_without_a_kind_is_format_unknown(team, payload):
    home, a, _ = team
    _rollout(home, SA, a, [{"type": "event_msg", "timestamp": _stamp(START + timedelta(hours=1)), "payload": payload},
                           _event(START + timedelta(hours=2), (100, 0, 10, 0, 110))])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["format_unknown"]


@pytest.mark.invariant
def test_a_known_event_without_usage_is_still_skipped(team):
    home, a, _ = team
    _rollout(home, SA, a, [{"type": "event_msg", "timestamp": _stamp(START + timedelta(hours=1)),
                            "payload": {"type": "agent_message", "message": "x"}},
                           _event(START + timedelta(hours=2), (100, 0, 10, 0, 110))])
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert (usage.messages, usage.input) == (1, 100)


@pytest.mark.invariant
def test_copies_naming_different_workspaces_name_every_candidate_whatever_the_file_order(tmp_path, monkeypatch):
    # Scenario: the copies in one file order, then the other, each with its own team (was 2 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_copies_naming_different_workspaces_name_every_candidate_whatever_the_file_order, {"swap": swap})
        for swap in [False, True]])


def _case_copies_naming_different_workspaces_name_every_candidate_whatever_the_file_order(team, swap):
    home, a, b = team
    rows = [_event(START + timedelta(hours=1), (40, 10, 4, 0, 44))]
    first, second = (b, a) if swap else (a, b)
    _rollout(home, S1, first, rows)
    _rollout(home, S1, second, rows, day=date(2026, 11, 21))
    report = _read(home, [reader.CodexMember("B1", str(a), None), reader.CodexMember("B2", str(b), None)])
    assert [(u.workspace, u.session_id, u.messages, u.unknown_reasons) for u in report.unattributed] == [
        (", ".join(sorted([str(a.resolve()), str(b.resolve())])), S1, 0, ["session_files_ambiguous"])]


# Each failure gives its reason, never zero
def _reason(report, name="B1"):
    member = _member(report, name)
    assert member.cost_usd is None and member.models == []  # unknown is never zero
    return member.unknown_reasons


@pytest.mark.invariant
def test_a_member_without_a_canonical_recorded_session_is_binding_unverified(tmp_path, monkeypatch):
    # Scenario: no recorded session, a non-UUID and a braced UUID, each with its own team (was 3 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_member_without_a_canonical_recorded_session_is_binding_unverified, {"session": session})
        for session in [None, "not-a-uuid", "{" + SA + "}"]])


def _case_a_member_without_a_canonical_recorded_session_is_binding_unverified(team, session):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), session)])) == ["binding_unverified"]


@pytest.mark.invariant
def test_a_member_whose_workspace_cannot_be_resolved_is_binding_unverified(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))])
    assert _reason(_read(home, [reader.CodexMember("B1", "bad\0path", SA)])) == ["binding_unverified"]


@pytest.mark.invariant
def test_a_missing_or_misnamed_rollout_is_no_native_session(tmp_path, monkeypatch):
    # Scenario: an empty sessions tree, no tree yet, then a file that is not a rollout, each with its own team (was
    # test_a_missing_rollout_is_no_native_session[2 cases] and test_a_file_that_is_not_a_rollout_is_not_the_session).
    _run_cases(tmp_path, monkeypatch, [
        *[(_case_a_missing_rollout_is_no_native_session, {"tree": tree}) for tree in [True, False]],
        (_case_a_file_that_is_not_a_rollout_is_not_the_session, {})])


def _case_a_missing_rollout_is_no_native_session(team, tree):
    home, a, _ = team
    if tree:
        (home / "sessions").mkdir(parents=True)
    report = _read(home, [reader.CodexMember("B1", str(a), SA)])
    assert (_reason(report), report.unlisted) == (["no_native_session"], [])


def _case_a_file_that_is_not_a_rollout_is_not_the_session(team):
    home, a, _ = team
    folder = home / "sessions" / "2026" / "11" / "20"
    folder.mkdir(parents=True)
    path = folder / f"notes-{SA}.jsonl"  # ends in the session id, but Codex names rollouts rollout-<time>-<id>
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": SA, "cwd": str(a)}}) + "\n")
    path.chmod(0o600)
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["no_native_session"]


@pytest.mark.invariant
def test_a_session_or_cwd_mismatch_is_session_mismatch(tmp_path, monkeypatch):
    # Scenario: another session id, a cwd outside, no cwd, and a first row that is not the session meta, each with its
    # own team (was 4 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_session_or_cwd_mismatch_is_session_mismatch, {"case": case})
        for case in ["other_id", "outside_cwd", "no_cwd", "not_meta"]])


def _case_a_session_or_cwd_mismatch_is_session_mismatch(team, case):
    home, a, b = team
    meta = {"other_id": {"type": "session_meta", "payload": {"id": SB, "cwd": str(a)}},
            "outside_cwd": {"type": "session_meta", "payload": {"id": SA, "cwd": str(b)}},
            "no_cwd": {"type": "session_meta", "payload": {"id": SA}},
            "not_meta": {"type": "turn_context", "payload": {"id": SA, "cwd": str(a), "model": MODEL}}}[case]
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))], meta=meta)
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["session_mismatch"]


@pytest.mark.invariant
def test_a_cwd_inside_the_workspace_matches(team):
    home, a, _ = team
    (a / "backend").mkdir()
    _rollout(home, SA, a / "backend", [_event(START + timedelta(hours=1), (7, 0, 1, 0, 8))])
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert usage.input == 7


@pytest.mark.invariant
def test_an_unsafe_or_unreadable_file_is_native_log_unreadable(tmp_path, monkeypatch):
    # Scenario: each unsafe or unreadable rollout, with its own team and private-group patch (was 7 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_an_unsafe_or_unreadable_file_is_native_log_unreadable, {"case": case})
        for case in ["group_writable", "world_writable", "link", "other_owner", "over_bound", "directory", "fifo"]])


def _case_an_unsafe_or_unreadable_file_is_native_log_unreadable(team, case, monkeypatch):
    # #1565: group write is refused unless the group is the agent's own empty primary group; here it is shared
    monkeypatch.setattr(claude_cost_reader, "_private_group", lambda gid, uid: False)
    home, a, _ = team
    rows = [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))]
    kwargs, uid = {}, os.getuid()
    if case in ("group_writable", "world_writable"):
        _rollout(home, SA, a, rows, mode=0o660 if case == "group_writable" else 0o602)  # 660 as observed live
    elif case == "link":
        target = _rollout(home, SZ, a, rows)
        target.with_name(f"rollout-2026-11-20T08-00-00-{SA}.jsonl").symlink_to(target)
    elif case == "directory":
        (home / "sessions" / "2026" / "11" / "20" / f"rollout-2026-11-20T08-00-00-{SA}.jsonl").mkdir(parents=True)
    elif case == "fifo":  # opens without blocking and reads empty: not a regular file
        folder = home / "sessions" / "2026" / "11" / "20"
        folder.mkdir(parents=True)
        os.mkfifo(folder / f"rollout-2026-11-20T08-00-00-{SA}.jsonl", 0o600)
    else:
        _rollout(home, SA, a, rows)
        uid, kwargs = (uid + 1, {}) if case == "other_owner" else (uid, {"max_bytes": 64})
    report = reader.read_codex_usage(START, END, [reader.CodexMember("B1", str(a), SA)], codex_home=home, uid=uid,
                                     **kwargs)
    assert _reason(report) == ["native_log_unreadable"]


@pytest.mark.invariant
def test_a_rollout_writable_only_by_the_agents_own_private_group_is_read(tmp_path, monkeypatch):
    # Scenario: modes 660 then 664, each with its own team and private-group patch (was 2 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_rollout_writable_only_by_the_agents_own_private_group_is_read, {"mode": mode})
        for mode in [0o660, 0o664]])


def _case_a_rollout_writable_only_by_the_agents_own_private_group_is_read(team, monkeypatch, mode):
    """#1565 (Director decision): live rollouts are 660 or 664 under the agent's user-private group, which has no other
    member, so group write grants nobody else anything. The file's own group is the one checked; write by others
    stays refused (above)."""
    home, a, _ = team
    path = _rollout(home, SA, a, [_event(START + timedelta(hours=1), (7, 0, 1, 0, 8))], mode=mode)
    asked = []
    monkeypatch.setattr(claude_cost_reader, "_private_group", lambda gid, uid: asked.append((gid, uid)) or True)
    [usage] = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1").models
    assert usage.input == 7
    assert (path.stat().st_gid, os.getuid()) in asked


@pytest.mark.invariant
def test_a_row_in_an_unknown_format_is_format_unknown(tmp_path, monkeypatch):
    # Scenario: each row in an unknown format, with its own team (was 5 parametrized cases).
    _run_cases(tmp_path, monkeypatch, [(_case_a_row_in_an_unknown_format_is_format_unknown, {"row": row}) for row in [
        "not json", '["a list"]', '{"no": "type"}',
        json.dumps({k: v for k, v in _event(START, (1, 0, 1, 0, 2)).items() if k != "timestamp"}),
        json.dumps({"type": "event_msg", "timestamp": "yesterday",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {}}}})]])


def _case_a_row_in_an_unknown_format_is_format_unknown(team, row):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2)), row])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["format_unknown"]


@pytest.mark.invariant
def test_a_total_that_is_missing_or_not_a_count_is_format_unknown(tmp_path, monkeypatch):
    # Scenario: each of three totals missing or set to -1, "12", 1.5 or True, each with its own team (was 15
    # parametrized cases).
    _run_cases(tmp_path, monkeypatch, [
        (_case_a_total_that_is_missing_or_not_a_count_is_format_unknown, {"field": field, "value": value})
        for value in [None, -1, "12", 1.5, True]
        for field in ["input_tokens", "cached_input_tokens", "output_tokens"]])


def _case_a_total_that_is_missing_or_not_a_count_is_format_unknown(team, field, value):
    home, a, _ = team
    event = _event(START + timedelta(hours=1), (10, 5, 3, 0, 13))
    if value is None:
        del event["payload"]["info"]["total_token_usage"][field]
    else:
        event["payload"]["info"]["total_token_usage"][field] = value
    _rollout(home, SA, a, [event])
    assert _reason(_read(home, [reader.CodexMember("B1", str(a), SA)])) == ["format_unknown"]


@pytest.mark.invariant
def test_a_session_two_members_claim_is_competing_binding(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))])
    report = _read(home, [reader.CodexMember("B1", str(a), SA), reader.CodexMember("B2", str(a), SA)])
    assert _reason(report, "B1") == _reason(report, "B2") == ["competing_binding"]


@pytest.mark.invariant
def test_two_rollouts_for_one_session_are_ambiguous(team):
    home, a, _ = team
    rows = [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))]
    _rollout(home, SA, a, rows)
    _rollout(home, SA, a, rows, day=date(2026, 11, 21))
    report = _read(home, [reader.CodexMember("B1", str(a), SA)])
    assert _reason(report) == ["session_files_ambiguous"]
    assert report.unattributed == []  # reported once, on its member


@pytest.mark.invariant
def test_a_sessions_tree_that_cannot_be_listed_is_unreadable_and_unlisted(team):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))])
    (home / "sessions").chmod(0o000)
    try:
        report = _read(home, [reader.CodexMember("B1", str(a), SA)])
    finally:
        (home / "sessions").chmod(0o700)
    assert _reason(report) == ["native_log_unreadable"]
    assert [(gap.workspaces, gap.reason) for gap in report.unlisted] == [([str(a.resolve())], "native_log_unlisted")]


# Unattributed usage
@pytest.mark.invariant
def test_an_unbound_rollout_counts_as_unattributed_only_where_its_cwd_is_a_team_workspace(team, tmp_path):
    home, a, b = team
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (1, 0, 1, 0, 2))])
    _rollout(home, S1, b, [_event(START + timedelta(hours=2), (40, 10, 4, 0, 44))])  # an earlier launch in build-2
    _rollout(home, SZ, elsewhere, [_event(START + timedelta(hours=2), (999, 0, 9, 0, 1008))])  # not the team's
    report = _read(home, [reader.CodexMember("B1", str(a), SA), reader.CodexMember("B2", str(b), None)])
    assert [(u.workspace, u.session_id, u.messages, [(m.input, m.cache_read) for m in u.models], u.unknown_reasons)
            for u in report.unattributed] == [(str(b.resolve()), S1, 1, [(30, 10)], [f"price_unknown:{MODEL}"])]
    assert report.unlisted == []


@pytest.mark.invariant
def test_an_unbound_rollout_without_window_usage_is_not_listed(team):
    home, a, _ = team
    _rollout(home, S1, a, [_event(START - timedelta(hours=1), (40, 0, 4, 0, 44))])
    assert _read(home, [reader.CodexMember("B1", str(a), None)]).unattributed == []


@pytest.mark.invariant
def test_an_unbound_rollout_that_cannot_be_read_leaves_the_team_s_unattributed_usage_unknown(team, monkeypatch):
    monkeypatch.setattr(claude_cost_reader, "_private_group", lambda gid, uid: False)  # #1565: a shared group
    home, a, _ = team
    _rollout(home, S1, a, [_event(START + timedelta(hours=1), (40, 0, 4, 0, 44))], mode=0o660)
    report = _read(home, [reader.CodexMember("B1", str(a), None)])
    assert report.unattributed == []
    assert [(gap.workspaces, gap.reason) for gap in report.unlisted] == [([str(a.resolve())], "native_log_unreadable")]


@pytest.mark.invariant
def test_a_rollout_begun_after_the_window_is_not_read(team):
    home, a, _ = team
    _rollout(home, S1, a, [_event(END + timedelta(hours=1), (40, 0, 4, 0, 44))], day=date(2026, 11, 22), mode=0o660)
    report = _read(home, [reader.CodexMember("B1", str(a), None)])
    assert (report.unattributed, report.unlisted) == ([], [])  # its day folder is after the window: no gap


# A mixed team: each member is read through its own harness
@pytest.mark.invariant
def test_a_claude_code_member_and_a_codex_member_are_each_read_by_their_own_harness(team, tmp_path):
    home, a, b = team
    _rollout(home, SB, b, [_event(START + timedelta(hours=1), (100, 0, 10, 0, 110))])
    claude, codex = (reader.CodexMember("C1", str(a), SA, provider="claude-code"),
                     reader.CodexMember("X1", str(b), SB))
    report = _read(home, [claude, codex])
    assert _reason(report, "C1") == ["harness_not_read"]
    assert _member(report, "X1").models[0].input == 100
    assert (report.members_total, report.members_priced) == (2, 0)
    claude_side = claude_cost_reader.read_claude_usage(
        START, END, [claude_cost_reader.ClaudeMember("C1", str(a), SA),
                     claude_cost_reader.ClaudeMember("X1", str(b), SB, provider="codex-cli")],
        home=tmp_path / "agent", uid=os.getuid())
    assert [m.unknown_reasons for m in claude_side.members if m.member == "X1"] == [["harness_not_read"]]


@pytest.mark.invariant
def test_a_window_edge_without_a_time_zone_is_refused(team):
    home, _, _ = team
    with pytest.raises(ValueError):
        reader.read_codex_usage(START.replace(tzinfo=None), END, [], codex_home=home, uid=os.getuid())


# #1565: each rollout version is parsed once; builds only filter the cached events by their window
@pytest.mark.invariant
def test_an_unchanged_rollout_is_parsed_once_and_an_appended_event_is_counted(team, monkeypatch):
    home, a, _ = team
    path = _rollout(home, SA, a, [_event(START + timedelta(hours=1), (3000, 2500, 300, 50, 3300))])
    calls = {"n": 0}
    real = reader.json.loads

    def loads(line, *args, **kwargs):
        calls["n"] += 1
        return real(line, *args, **kwargs)
    monkeypatch.setattr(reader.json, "loads", loads)
    members = [reader.CodexMember("B1", str(a), SA)]
    first = _member(_read(home, members), "B1")
    parsed = calls["n"]
    assert parsed > 0 and first.messages == 1
    second = _read_with_closed_descriptors(monkeypatch, reader, lambda: _read(home, members))
    assert _member(second, "B1").messages == 1
    assert calls["n"] == parsed  # nothing parsed again
    with path.open("a") as stream:
        stream.write(json.dumps(_event(START + timedelta(hours=2), (5000, 4000, 400, 60, 5400))) + "\n")
    assert _member(_read(home, members), "B1").messages == 2  # the new version is read


@pytest.mark.invariant
def test_a_rollout_line_still_being_written_is_not_read_yet(team):
    home, a, _ = team
    path = _rollout(home, SA, a, [_event(START + timedelta(hours=1), (3000, 2500, 300, 50, 3300))])
    with path.open("a") as stream:
        stream.write('{"type": "event_msg", "payload": {"type": "tok')
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    assert (member.messages, [r for r in member.unknown_reasons if r == "format_unknown"]) == (1, [])


# v4.4.1: a dated GPT price, with OpenAI's long-context tier above 272K input tokens
@pytest.mark.invariant
@pytest.mark.parametrize("inp, cached, out, tier", [(100_000, 60_000, 2_000, ""), (300_000, 100_000, 5_000, "_above_272k")])
def test_a_priced_codex_model_is_charged_at_the_tier_its_prompt_falls_in(team, inp, cached, out, tier):
    home, a, _ = team
    _rollout(home, SA, a, [_event(START + timedelta(hours=1), (inp, cached, out, 0, inp + out))], model="gpt-6.2-sol")
    member = _member(_read(home, [reader.CodexMember("B1", str(a), SA)]), "B1")
    price = reader.PricingService.MODEL_PRICING["gpt-6.2-sol"]
    expected = ((inp - cached) * price[f"input{tier}"] + cached * price[f"cache_read{tier}"]
                + out * price[f"output{tier}"])
    assert member.unknown_reasons == []
    assert member.cost_usd == pytest.approx(expected)
