"""Shared cost-reader cache invariants, using disposable synthetic session logs."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from threading import Event

import pytest

from app.services import claude_cost_reader, codex_cost_reader, cost_reader_core as core
from tests.agent_teams import test_claude_cost_reader as claude, test_codex_cost_reader as codex


pytestmark = pytest.mark.invariant


def _session(provider, root, session_id=claude.SA):
    home = root / "home"
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    if provider == "claude":
        path = claude._session(home, workspace, session_id, [])
        member = claude_cost_reader.ClaudeMember("B1", str(workspace), session_id)
        read = claude._read
    else:
        path = codex._rollout(home, session_id, workspace, [])
        member = codex_cost_reader.CodexMember("B1", str(workspace), session_id)
        read = codex._read

    def append(number):
        if provider == "claude":
            row = claude._row(f"m{number}", claude.START + timedelta(seconds=number), session=session_id)
            row["cwd"] = str(workspace)
        else:
            row = codex._event(codex.START + timedelta(seconds=number),
                               (number * 10, number * 5, number, 0, number * 11))
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def report():
        return read(home, [member])

    return path, append, report


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_fifty_appends_keep_one_cached_version_and_match_the_fresh_totals(tmp_path, provider):
    path, append, report = _session(provider, tmp_path)
    for number in range(1, 51):
        append(number)
        result = report()
        assert result.members[0].messages == number
        assert len(core._FACTS_CACHE) == 1
        assert next(iter(core._FACTS_CACHE))[0] == str(path)

    claude_cost_reader.clear_cache()
    codex_cost_reader.clear_cache()
    assert report() == result


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_over_budget_file_is_reparsed_and_its_previous_entry_is_removed(tmp_path, monkeypatch, provider):
    _, append, report = _session(provider, tmp_path)
    append(1)
    assert report().members[0].messages == 1
    monkeypatch.setattr(core, "_CACHE_BUDGET_BYTES", core._cache_bytes)
    real_loads = json.loads
    calls = []

    def loads(line):
        calls.append(line)
        return real_loads(line)

    monkeypatch.setattr(json, "loads", loads)
    append(2)
    first = report()
    parsed = len(calls)
    assert first.members[0].messages == 2
    assert not core._FACTS_CACHE and core._cache_bytes == 0
    assert report() == first
    assert len(calls) == 2 * parsed


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_two_sessions_keep_two_entries_and_hits_reuse_them(tmp_path, provider):
    first, append_first, report_first = _session(provider, tmp_path / "first")
    second, append_second, report_second = _session(provider, tmp_path / "second", claude.SB)
    append_first(1)
    append_second(1)
    report_first()
    report_second()
    before = dict(core._FACTS_CACHE)
    assert {key[0] for key in before} == {str(first), str(second)}
    report_first()
    assert dict(core._FACTS_CACHE) == before
    assert list(core._FACTS_CACHE)[-1][0] == str(first)


def test_both_providers_share_byte_budget_with_least_recently_used_eviction(tmp_path, monkeypatch):
    files = [_session(provider, tmp_path / name) for name, provider in
             (("first", "claude"), ("other", "codex"), ("third", "claude"))]
    for _, append, report in files:
        append(1)
        report()
    sizes = [entry.size for entry in core._FACTS_CACHE.values()]
    budget = sum(sizes) - min(sizes)  # Every pair can fit, all three cannot.
    assert core._cache_bytes == sum(sizes)
    claude_cost_reader.clear_cache()
    assert len(core._FACTS_CACHE) == 1 and core._cache_bytes == sizes[1]
    codex_cost_reader.clear_cache()
    monkeypatch.setattr(core, "_CACHE_BUDGET_BYTES", budget)

    files[0][2]()
    files[1][2]()
    files[0][2]()  # Refresh the oldest entry before a third session arrives.
    files[2][2]()
    assert [key[0] for key in core._FACTS_CACHE] == [str(files[index][0]) for index in (0, 2)]
    assert core._cache_bytes == sizes[0] + sizes[2] <= budget


def test_late_old_parse_cannot_replace_the_new_entry_or_corrupt_accounting(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text('{"type":"first"}\n')
    old_parsed = Event()
    finish_old = Event()

    def parser(rows, session_id, workspaces):
        facts = tuple(row["type"] for row in rows)
        if len(facts) == 1:
            old_parsed.set()
            assert finish_old.wait(5)
        return facts, None, None

    def read():
        return core.read_facts(path, "session", (tmp_path,), os.getuid(), 8192, parser=parser, file_ops=os,
                               loads=json.loads, writable_by_others=claude_cost_reader.writable_by_others)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(read)
            try:
                assert old_parsed.wait(5)
                with path.open("a", encoding="utf-8") as stream:
                    stream.write('{"type":"second"}\n')
                latest = read()
            finally:
                finish_old.set()
            assert old.result(timeout=5) == (("first",), None, None)
        (entry,) = core._FACTS_CACHE.values()
        assert latest == (("first", "second"), None, None)
        assert entry.facts == latest
        assert entry.size == core._cache_bytes
    finally:
        core.clear_cache(parser)


def test_complete_lines_stop_at_the_observed_byte_boundary(monkeypatch):
    monkeypatch.setattr(core, "_READ_CHUNK_BYTES", 4)
    stream = BytesIO(b"abcdefgh\n\nnext\npartial and appended\n")
    assert list(core._complete_lines(stream, 22)) == [b"abcdefgh", b"", b"next"]
    assert stream.tell() == 22
