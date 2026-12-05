"""#1250 (part 1 of 2): per-member Codex CLI token use and API-equivalent cost over a campaign window (design §4).

Follows the #1248 spike's reader rules. A session counts for a member only when it is the session the product recorded
for that member's launch, and its rollout's ``session_meta`` names that session and a working directory inside the
member's workspace. Its window usage is the difference of the cumulative ``total_token_usage`` at the window's edges:
each ``token_count`` event in ``[start, end)`` adds its increase over the event before it, and a decrease is a reset, so
its new total is new usage. Every total carries its event count. Usage of a rollout no member claims is unattributed,
shown and never dropped, but only where the rollout's own working directory places it in a team workspace.

The read is bounded and fails closed: a file that isn't the agents' own regular file, is writable by others, or by its
group unless that group is the agent's own private group with no other member (#1565, the Director's decision, which
replaces the Leader's rule for #1250 that read the live rollouts, observed as mode 660 and 664, as unknown), is over
the bound or fails to read; an unknown format; a missing session; or a model without a dated price reads unknown with a reason, never zero.
The report types are #1249's; the cost headline that reads them is #1488.
"""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from app.services import claude_cost_reader
from app.services.claude_cost_reader import (
    MAX_BYTES,
    CostReport,
    MemberCost,
    ModelUsage,
    UnattributedUsage,
    UnlistedFolder,
)
from app.services.pricing_service import PricingService

_TOTALS = {"input": "input_tokens", "cached_input": "cached_input_tokens", "output": "output_tokens"}
_UNRECORDED = "unrecorded"  # the model of usage before any turn context names one


@dataclass(frozen=True)
class CodexMember:
    member: str
    workspace: str
    session_id: str | None  # the session the product recorded for this member's launch
    provider: str = "codex-cli"


class _Unknown(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def read_codex_usage(start: datetime, end: datetime, members: list[CodexMember], *, codex_home: Path, uid: int,
                     max_bytes: int = MAX_BYTES) -> CostReport:
    """Read the team's Codex sessions over ``[start, end)``. ``codex_home`` and ``uid`` are the agents' user's."""
    start, end = _utc(start), _utc(end)
    pricing = PricingService()
    resolved = {member.workspace: _resolve(member.workspace) for member in members}
    workspaces = tuple(sorted({path for path in resolved.values() if path is not None}))
    try:
        rollouts, listed = _rollouts(codex_home / "sessions", end), True
    except _Unknown:
        rollouts, listed = {}, False
    claims: dict[str, list[str]] = {}
    for member in members:
        if member.provider == "codex-cli" and _canonical(member.session_id):
            claims.setdefault(member.session_id, []).append(member.member)
    results = []
    # Sessions settled on their member: charged, or unknown for a reason the file can't change. A failed claim
    # (session_mismatch) or a competing one is classified with the unclaimed sessions (V1 review 494).
    settled: set[str] = set()
    for member in members:
        if member.provider != "codex-cli":
            reason = "harness_not_read"
        elif not _canonical(member.session_id) or resolved[member.workspace] is None:
            reason = "binding_unverified"
        elif len(claims[member.session_id]) > 1:
            reason = "competing_binding"
        elif not listed:
            reason = "native_log_unreadable"
        elif not rollouts.get(member.session_id):
            reason = "no_native_session"
        elif len(rollouts[member.session_id]) > 1:
            reason = "session_files_ambiguous"  # a session in two files: which totals are its own isn't known
            settled.add(member.session_id)
        else:
            try:
                models, _ = _read(rollouts[member.session_id][0], member.session_id, (resolved[member.workspace],),
                                  uid, max_bytes, start, end, pricing)
            except _Unknown as unknown:
                reason = unknown.reason
                if reason != "session_mismatch":
                    settled.add(member.session_id)
            else:
                settled.add(member.session_id)
                results.append(_member(member.member, models))
                continue
        results.append(MemberCost(member.member, unknown_reasons=[reason]))
    unattributed, unlisted = [], []
    if not listed and workspaces:
        unlisted.append(UnlistedFolder([str(path) for path in workspaces], "native_log_unlisted"))
    unread = False  # an unclaimed rollout that couldn't be read may be the team's: its usage is unknown, not none
    for session_id, paths in sorted(rollouts.items()):
        if session_id in settled or not workspaces:
            continue
        reasons = ["competing_binding"] if len(claims.get(session_id, ())) > 1 else []
        read = []
        for path in paths:
            try:
                read.append(_read(path, session_id, workspaces, uid, max_bytes, start, end, pricing))
            except _Unknown as unknown:
                unread = unread or unknown.reason != "session_mismatch"  # a mismatch is another workspace's
        if len(paths) > 1 and read:  # copies of one session: which totals are its own isn't known, so no count
            places = ", ".join(sorted({str(workspace) for _, workspace in read}))  # every candidate, not the first
            unattributed.append(UnattributedUsage(places, session_id, 0, [], [*reasons, "session_files_ambiguous"]))
        elif read and (read[0][0] or reasons):
            models, workspace = read[0]
            unattributed.append(UnattributedUsage(str(workspace), session_id, sum(m.messages for m in models),
                                                  models, reasons + _price_reasons(models)))
    if unread:
        unlisted.append(UnlistedFolder([str(path) for path in workspaces], "native_log_unreadable"))
    return CostReport(prices_as_of=PricingService.PRICES_AS_OF, members=results, unattributed=unattributed,
                      members_priced=sum(1 for m in results if m.cost_usd is not None), members_total=len(results),
                      unlisted=unlisted)


def _rollouts(root: Path, end: datetime) -> dict[str, list[Path]]:
    """Every ``<year>/<month>/<day>/rollout-<time>-<session id>.jsonl`` under ``root`` by session id, skipping the
    days after the window: a rollout begun later has no usage in it. A missing tree has no sessions."""
    found: dict[str, list[Path]] = {}
    try:
        years = sorted(os.listdir(root))
    except FileNotFoundError:
        return found
    except OSError:
        raise _Unknown("native_log_unlisted") from None
    for year in years:
        for month in _listing(root / year):
            for day in _listing(root / year / month):
                if _after(year, month, day, end):
                    continue
                for name in _listing(root / year / month / day):
                    session_id = name[-len(".jsonl") - 36:-len(".jsonl")]
                    if name.startswith("rollout-") and name.endswith(".jsonl") and _canonical(session_id):
                        found.setdefault(session_id, []).append(root / year / month / day / name)
    return found


def _listing(folder: Path) -> list[str]:
    try:
        return sorted(os.listdir(folder))
    except NotADirectoryError:
        return []
    except OSError:
        raise _Unknown("native_log_unlisted") from None


def _after(year: str, month: str, day: str, end: datetime) -> bool:
    try:
        return datetime(int(year), int(month), int(day), tzinfo=UTC).date() > end.date()
    except ValueError:
        return False  # not a day folder Codex names: read it rather than guess


def _canonical(session_id: str | None) -> bool:
    try:
        return isinstance(session_id, str) and str(UUID(session_id)) == session_id
    except ValueError:
        return False


def _resolve(path: str) -> Path | None:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _price_reasons(models: list[ModelUsage]) -> list[str]:
    return sorted({"model_not_recorded" if m.model == _UNRECORDED else f"price_unknown:{m.model}"
                   for m in models if m.cost_usd is None})


def _member(name: str, models: list[ModelUsage]) -> MemberCost:
    unpriced = _price_reasons(models)
    cost = None if unpriced else sum(m.cost_usd for m in models)
    return MemberCost(name, sum(m.messages for m in models), models, cost, unpriced)


# #1565: a rollout is parsed once per version of its file (same device, inode, size and modification time) and kept as
# compact per-event facts; each build only filters them by its window. Before, every snapshot build read every rollout
# whole into memory, kept every row in a list and parsed it again.
_FACTS_CACHE: dict[tuple, tuple] = {}
_FACTS_CACHE_LIMIT = 512


def clear_cache() -> None:
    _FACTS_CACHE.clear()


def _lines(path: Path, uid: int, max_bytes: int):
    """The file's complete lines, streamed, with the identity they were read at. Only the agents' own regular file that
    nobody else can write, within the bound. A final line still being written (no newline yet) is not read."""
    try:
        descriptor: int | None = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _Unknown("native_log_unreadable") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or claude_cost_reader.writable_by_others(info, uid):
            raise _Unknown("native_log_unreadable")
        if info.st_size > max_bytes:
            raise _Unknown("native_log_unreadable")
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        stream = os.fdopen(descriptor, "rb")
        descriptor = None  # the stream closes it now
    except OSError:
        raise _Unknown("native_log_unreadable") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)

    def rows():
        remaining = identity[2]  # never past the size the identity names, so a growing file reads consistently
        with stream:
            for line in stream:
                if remaining <= 0:
                    return
                remaining -= len(line)
                if remaining < 0 or not line.endswith(b"\n"):
                    return  # the line being written now: read on a later build
                if line.strip():
                    try:
                        row = json.loads(line)
                    except ValueError:
                        raise _Unknown("format_unknown") from None
                    if not isinstance(row, dict) or not isinstance(row.get("type"), str):
                        raise _Unknown("format_unknown")
                    yield row
    return identity, rows, stream


def _facts(path: Path, session_id: str, workspaces: tuple[Path, ...], uid: int, max_bytes: int):
    """The rollout's usage events as (at, model, gained totals) and its workspace, or the reason it is unknown.
    Cached per file version, session and workspaces."""
    try:
        identity, rows, stream = _lines(path, uid, max_bytes)
    except _Unknown as unknown:
        return None, None, unknown.reason
    key = (str(path), identity, session_id, workspaces)
    hit = _FACTS_CACHE.get(key)
    if hit is not None:
        try:
            stream.close()
        except OSError:
            return None, None, "native_log_unreadable"
        return hit
    events: list[tuple[datetime, str, dict[str, int]]] = []
    workspace: Path | None = None
    result: tuple
    try:
        iterator = rows()
        first = next(iterator, None)
        meta = first.get("payload") if first is not None and first["type"] == "session_meta" else None
        cwd = meta.get("cwd") if isinstance(meta, dict) else None
        place = _resolve(cwd) if isinstance(cwd, str) and Path(cwd).is_absolute() else None
        workspace = next((w for w in workspaces if place is not None and place.is_relative_to(w)), None)
        if not isinstance(meta, dict) or meta.get("id") != session_id or workspace is None:
            raise _Unknown("session_mismatch")
        model, previous = _UNRECORDED, None
        for row in iterator:
            payload = row.get("payload")
            if row["type"] == "turn_context":  # each turn names its own model (V1 review 494): never the last one's
                name = payload.get("model") if isinstance(payload, dict) else 0
                if name is not None and not isinstance(name, str):
                    raise _Unknown("format_unknown")
                model = name or _UNRECORDED
                continue
            if row["type"] != "event_msg":
                continue  # a response or a tool call carries no usage
            if not isinstance(payload, dict) or not isinstance(payload.get("type"), str) or not payload["type"]:
                raise _Unknown("format_unknown")  # an event of no known kind may have carried usage (V1 review 496)
            if payload["type"] != "token_count":
                continue  # another event kind carries no usage
            if "info" in payload and payload["info"] is None and isinstance(payload.get("rate_limits"), dict):
                continue  # a rate-limit-only count carries no usage; any other row without totals is unknown
            at, totals = _event(row)
            # The increase over the event before; a decrease is a reset, so the new total is new usage.
            if previous is None or any(totals[name] < previous[name] for name in _TOTALS):
                gained = totals
            else:
                gained = {name: totals[name] - previous[name] for name in _TOTALS}
            # Cached input is part of input (V1 review 494). The first total and a reset are their own increase, so
            # this also checks every total.
            if gained["cached_input"] > gained["input"]:
                raise _Unknown("token_totals_inconsistent")
            previous = totals
            events.append((at, model, gained))
        result = (tuple(events), workspace, None)
    except _Unknown as unknown:
        result = (None, None, unknown.reason)
    except OSError:
        result = (None, None, "native_log_unreadable")
    if len(_FACTS_CACHE) >= _FACTS_CACHE_LIMIT:
        _FACTS_CACHE.pop(next(iter(_FACTS_CACHE)))
    _FACTS_CACHE[key] = result
    return result


def _read(path: Path, session_id: str, workspaces: tuple[Path, ...], uid: int, max_bytes: int, start: datetime,
          end: datetime, pricing: PricingService) -> tuple[list[ModelUsage], Path]:
    """One rollout's window usage by model, and the workspace its ``session_meta`` places it in."""
    events, workspace, reason = _facts(path, session_id, workspaces, uid, max_bytes)
    if reason is not None:
        raise _Unknown(reason)
    by_model: dict[str, ModelUsage] = {}
    for at, model, gained in events:
        if not start <= at < end:
            continue
        usage = by_model.setdefault(model, ModelUsage(model))
        usage.messages += 1  # the event count
        uncached = gained["input"] - gained["cached_input"]
        usage.input += uncached
        usage.cache_read += gained["cached_input"]
        usage.output += gained["output"]  # reasoning output is part of output
        price = pricing.dated_price(model) if model != _UNRECORDED else None
        if price is None or usage.cost_usd is None:
            usage.cost_usd = None
        else:  # the event's whole prompt picks the tier, and that tier prices every class, output included
            tier = ("_above_272k" if gained["input"] > PricingService.OPENAI_LONG_CONTEXT_THRESHOLD
                    and "input_above_272k" in price else "")
            usage.cost_usd += (uncached * price[f"input{tier}"] + gained["cached_input"] * price[f"cache_read{tier}"]
                               + gained["output"] * price[f"output{tier}"])
    return sorted(by_model.values(), key=lambda usage: usage.model), workspace


def _event(row: dict) -> tuple[datetime, dict[str, int]]:
    info = row["payload"].get("info")
    usage = info.get("total_token_usage") if isinstance(info, dict) else None
    stamp = row.get("timestamp")
    if not isinstance(usage, dict) or not isinstance(stamp, str):
        raise _Unknown("format_unknown")
    totals = {}
    for name, key in _TOTALS.items():
        value = usage.get(key)
        if type(value) is not int or value < 0:
            raise _Unknown("format_unknown")
        totals[name] = value
    try:
        return _utc(datetime.fromisoformat(stamp)), totals
    except ValueError:
        raise _Unknown("format_unknown") from None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("a window edge needs a time zone")
    return value.astimezone(UTC)
