"""#1249: per-member Claude Code token use and API-equivalent cost over a campaign window (design §4).

Follows the #1248 spike's reader rules. Each assistant message counts once, at its first row's time, and only inside
the window. A session counts for a member only when it is the session the product recorded for that member's launch;
every other session in the team's folders is unattributed usage, shown and never dropped. The read is bounded and
fails closed: a file that can't be read safely (anyone but the agent user can write it; group write is safe only under
the agent's own private group, #1565), an unknown format, a missing session or a model without a dated price
reads unknown with a reason, never zero. Codex members are #1250's.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.services._cost_reader_common import (
    MAX_BYTES,
    CostMember,
    CostReport,
    Facts,
    FactsCache,
    MemberCost,
    ModelUsage,
    UnattributedUsage,
    UnlistedFolder,
    Unknown as _Unknown,
    cached_facts,
    canonical as _canonical,
    clear_facts_cache,
    member_cost,
    resolve as _resolve,
    utc as _utc,
)
from app.services.pricing_service import PricingService
from app.utils.path_utils import convert_path_to_folder_name

_FIELDS = ("input", "cache_creation", "cache_read", "output")
_USAGE = {"input": "input_tokens", "cache_creation": "cache_creation_input_tokens",
          "cache_read": "cache_read_input_tokens", "output": "output_tokens"}
_REQUIRED = ("input", "output")  # the cache fields are absent when a request used no cache


@dataclass(frozen=True)
class ClaudeMember(CostMember):
    provider: str = "claude-code"


def read_claude_usage(start: datetime, end: datetime, members: list[ClaudeMember], *, home: Path, uid: int,
                      config_dir: Path | None = None, max_bytes: int = MAX_BYTES) -> CostReport:
    """Read the team's Claude Code sessions over ``[start, end)``. ``home`` and ``uid`` are the agents' user's."""
    start, end = _utc(start), _utc(end)
    root = (config_dir or home / ".claude") / "projects"
    pricing = PricingService()
    # Each transcript folder once, however its workspace is spelled. A Codex member's workspace is listed too: an
    # earlier Claude Code session there is unattributed usage. Two workspaces can encode to one folder
    # (``project.alpha`` and ``project-alpha``): the folder keeps both, and a transcript's own working directory
    # decides which is its workspace (#1410).
    resolved = {member.workspace: _resolve(member.workspace) for member in members}
    candidates: dict[Path, set[Path]] = {}
    for workspace in resolved.values():
        if workspace is not None:
            candidates.setdefault(root / convert_path_to_folder_name(str(workspace)), set()).add(workspace)
    folders = {folder: tuple(sorted(workspaces)) for folder, workspaces in candidates.items()}
    claims: dict[tuple[Path, str], list[str]] = {}
    for member in members:
        if member.provider == "claude-code" and _canonical(member.session_id) and resolved[member.workspace]:
            claims.setdefault((_folder(root, resolved[member.workspace]), member.session_id), []).append(member.member)
    results = []
    reached: set[Path] = set()  # folders a member read found, so a later listing that finds none is a gap
    # Bindings settled on their member: charged, or unknown for a reason the folder can't change. A binding refused as
    # another workspace's (session_mismatch) is classified with the folder's candidates (V1 review 6088836613).
    settled: set[tuple[Path, str]] = set()
    for member in members:
        if member.provider != "claude-code":
            reason = "harness_not_read"
        elif not _canonical(member.session_id) or resolved[member.workspace] is None:
            reason = "binding_unverified"
        elif len(claims[(_folder(root, resolved[member.workspace]), member.session_id)]) > 1:
            reason = "competing_binding"  # the session is shown once, unattributed
        else:
            folder = _folder(root, resolved[member.workspace])
            try:
                models, _ = _read(folder / f"{member.session_id}.jsonl", member.session_id,
                                  (resolved[member.workspace],), uid, max_bytes, start, end, pricing)
            except _Unknown as unknown:
                reason = unknown.reason
                if reason != "no_native_session":
                    reached.add(folder)
                if reason != "session_mismatch":
                    settled.add((folder, member.session_id))
            else:
                reached.add(folder)
                settled.add((folder, member.session_id))
                results.append(_member(member.member, models))
                continue
        results.append(MemberCost(member.member, unknown_reasons=[reason]))
    unattributed, unlisted = [], []
    for folder, workspaces in sorted(folders.items()):
        named = ", ".join(str(workspace) for workspace in workspaces)  # until a transcript says which
        try:
            names = os.listdir(folder)
        except OSError as error:
            if isinstance(error, FileNotFoundError) and folder not in reached:
                names = []  # no session was ever written here
            else:  # permissions, not a directory, a race: the folder's unattributed usage is unknown
                unlisted.append(UnlistedFolder([str(workspace) for workspace in workspaces], "native_log_unlisted"))
                continue
        for path in sorted(folder / name for name in names if name.endswith(".jsonl")):
            claimants = claims.get((folder, path.stem), [])
            if (folder, path.stem) in settled:
                continue
            reasons = ["competing_binding"] if len(claimants) > 1 else []
            try:
                models, workspace = _read(path, path.stem, workspaces, uid, max_bytes, start, end, pricing)
            except _Unknown as unknown:
                unattributed.append(UnattributedUsage(named, path.stem, unknown_reasons=[*reasons, unknown.reason]))
                continue
            if models or claimants:
                unattributed.append(UnattributedUsage(str(workspace) if workspace else named, path.stem,
                                                      sum(m.messages for m in models), models,
                                                      reasons + _price_reasons(models)))
    return CostReport(prices_as_of=PricingService.PRICES_AS_OF, members=results, unattributed=unattributed,
                      unlisted=unlisted)


def _folder(root: Path, workspace: Path) -> Path:
    return root / convert_path_to_folder_name(str(workspace))


def _price_reasons(models: list[ModelUsage]) -> list[str]:
    return sorted(f"price_unknown:{m.model}" for m in models if m.cost_usd is None)


def _member(name: str, models: list[ModelUsage]) -> MemberCost:
    return member_cost(name, models, _price_reasons(models))


_FACTS_CACHE: FactsCache = {}


def clear_cache() -> None:
    clear_facts_cache(_FACTS_CACHE)


def _facts(path: Path, session_id: str, workspaces: tuple[Path, ...], uid: int, max_bytes: int) -> Facts:
    return cached_facts(path, session_id, workspaces, uid, max_bytes, cache=_FACTS_CACHE,
                        parse=_parse_facts, missing_reason="no_native_session")


def _parse_facts(rows: Iterator[dict], session_id: str, workspaces: tuple[Path, ...]) -> tuple[tuple, Path | None]:
    owner: Path | None = None
    seen: set[str] = set()
    messages: list[tuple[str, str, datetime, dict[str, int]]] = []
    for row in rows:
        if row["type"] != "assistant":
            continue  # a user turn, a system notice or a summary carries no usage
        message_id, model, at, tokens = _message(row)
        cwd = row.get("cwd")
        place = _resolve(cwd) if isinstance(cwd, str) and Path(cwd).is_absolute() else None
        # Workspaces sharing a folder are never nested (a nested path encodes longer), so at most one contains it.
        inside = next((w for w in workspaces if place is not None and place.is_relative_to(w)), None)
        if row.get("sessionId") != session_id or inside is None or owner not in (None, inside):
            raise _Unknown("session_mismatch")
        owner = inside
        if message_id in seen:
            continue  # one message is written as one row per content block: count it once, at its first row
        seen.add(message_id)
        messages.append((message_id, model, at, tokens))
    return tuple(messages), owner


def _read(path: Path, session_id: str, workspaces: tuple[Path, ...], uid: int, max_bytes: int, start: datetime,
          end: datetime, pricing: PricingService) -> tuple[list[ModelUsage], Path | None]:
    """One session's window usage by model, from a bounded read of its own file, and the workspace it ran in.

    Every row must be this session's, with a working directory inside one of ``workspaces``, the same one for every
    row: a transcript in a folder two workspaces share is never charged to both, nor to whichever came first.
    """
    messages, owner, reason = _facts(path, session_id, workspaces, uid, max_bytes)
    if reason is not None:
        raise _Unknown(reason)
    by_model: dict[str, ModelUsage] = {}
    for _message_id, model, at, tokens in messages:
        if not start <= at < end:
            continue
        usage = by_model.setdefault(model, ModelUsage(model))
        usage.messages += 1
        usage.input += tokens["input"]
        usage.cache_creation += tokens["cache_creation"]
        usage.cache_read += tokens["cache_read"]
        usage.output += tokens["output"]
        price = pricing.dated_price(model)
        if price is None or usage.cost_usd is None:
            usage.cost_usd = None
        else:  # the request's whole prompt picks its tier, and that tier prices every class, output included
            prompt = tokens["input"] + tokens["cache_creation"] + tokens["cache_read"]
            tier = "_above_200k" if prompt > PricingService.TIERED_THRESHOLD else ""
            usage.cost_usd += sum(tokens[name] * price.get(f"{name}{tier}", price[name]) for name in _FIELDS)
    return sorted(by_model.values(), key=lambda usage: usage.model), owner


def _message(row: dict) -> tuple[str, str, datetime, dict[str, int]]:
    message = row.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    message_id = message.get("id") if isinstance(message, dict) else None
    model = message.get("model") if isinstance(message, dict) else None
    stamp = row.get("timestamp")
    if not (isinstance(usage, dict) and isinstance(message_id, str) and message_id and isinstance(model, str)
            and model and isinstance(stamp, str)):
        raise _Unknown("format_unknown")
    tokens = {}
    for name, key in _USAGE.items():
        value = usage.get(key, None if name in _REQUIRED else 0)
        if type(value) is not int or value < 0:
            raise _Unknown("format_unknown")
        tokens[name] = value
    try:
        at = _utc(datetime.fromisoformat(stamp))
    except ValueError:
        raise _Unknown("format_unknown") from None
    return message_id, model, at, tokens
