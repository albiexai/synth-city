"""Line counts from a merged GitHub pull request and its exact head attributes."""
from __future__ import annotations

import asyncio
import os
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import httpx
from pydantic import BaseModel, ValidationError

from app.services.github_client import GithubClient, GithubClientResponseError, MAX_PULL_FILES

_LOCK_FILES = frozenset({
    "Cargo.lock", "Gemfile.lock", "Pipfile.lock", "bun.lock", "bun.lockb", "composer.lock", "go.sum",
    "package-lock.json", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "yarn.lock",
})
_GENERATED_NAMES = ("*.min.js", "*.min.css", "*.pb.go", "*_pb2.py", "*_pb2_grpc.py")
_EXCLUDED_DIRS = frozenset({"build", "dist", "node_modules", "third_party", "vendor"})
_ATTRIBUTES = ("linguist-generated", "linguist-vendored")
_MAX_ATTRIBUTE_FILES = 32


class PullLineSize(BaseModel):
    all_lines: int | None
    counted_lines: int | None
    excluded_lines: int | None
    filtered: bool
    reason: str | None = None

    def audit_values(self) -> dict:
        return dict(size_all_lines=self.all_lines, size_counted_lines=self.counted_lines,
                    size_excluded_lines=self.excluded_lines, size_filtered=self.filtered,
                    size_filter_reason=self.reason)

    @classmethod
    def from_audit(cls, facts: dict) -> PullLineSize | None:
        if type(facts.get("size_filtered")) is not bool:
            return None
        try:
            return cls(all_lines=facts.get("size_all_lines"), counted_lines=facts.get("size_counted_lines"),
                       excluded_lines=facts.get("size_excluded_lines"), filtered=facts["size_filtered"],
                       reason=facts.get("size_filter_reason"))
        except ValidationError:
            return None


def unfiltered_size(additions: object, deletions: object, reason: str) -> PullLineSize:
    total = additions + deletions if (
        type(additions) is int and additions >= 0 and type(deletions) is int and deletions >= 0
    ) else None
    return PullLineSize(all_lines=total, counted_lines=total, excluded_lines=None, filtered=False, reason=reason)


def _scope_matches(parts: tuple[str, ...], pattern: str) -> bool:
    """A slash-separated repository glob. ** may span any number of directories."""
    if "/" not in pattern and pattern != "**":
        return fnmatchcase(parts[-1], pattern)
    positions = {0}
    for segment in pattern.split("/"):
        if not positions:
            return False
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], segment)}
    return len(parts) in positions


def _path_excluded(path: str, globs: list[str]) -> bool:
    parts = tuple(path.split("/"))
    name = parts[-1]
    return (name in _LOCK_FILES or any(fnmatchcase(name, pattern) for pattern in _GENERATED_NAMES)
            or not _EXCLUDED_DIRS.isdisjoint(parts[:-1]) or any(_scope_matches(parts, pattern) for pattern in globs))


def _attribute_paths(paths: list[str]) -> set[str]:
    return {str(parent / ".gitattributes") for path in paths for parent in PurePosixPath(path).parents}


def _attributes_excluded(paths: list[str], attributes: dict[str, bytes]) -> set[str]:
    """Apply Git's own pattern, macro and nested-file precedence rules to synthetic input."""
    if not attributes:
        return set()
    with TemporaryDirectory(prefix="synth-city-pr-attributes-") as directory:
        root = Path(directory)
        env = {
            "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
        }
        subprocess.run(["git", "init", "--quiet", "--template="], cwd=root, env=env, check=True,
                       capture_output=True, timeout=5)
        for path, data in attributes.items():
            parts = path.split("/")
            # Attribute inputs can never replace the synthetic Git metadata or leave the directory.
            if any(part.lower() in {"", ".", "..", ".git"} for part in parts):
                raise ValueError("Unsafe attribute path")
            destination = root.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        result = subprocess.run(
            ["git", "-c", f"core.attributesFile={os.devnull}", "check-attr", "--stdin", "-z", *_ATTRIBUTES],
            input="\x00".join(paths).encode("utf-8") + b"\x00", cwd=root, env=env, check=True,
            capture_output=True, timeout=5,
        )
    fields = result.stdout.split(b"\x00")
    if len(fields) != 6 * len(paths) + 1 or fields[-1]:
        raise ValueError("Incomplete attribute output")
    return {path.decode("utf-8") for path, _, value in zip(fields[0:-1:3], fields[1:-1:3], fields[2:-1:3])
            if value in {b"set", b"true"}}


async def observe_pull_size(
    client: GithubClient, owner: str, repo: str, pull: dict, globs: list[str], *,
    attribute_cache: dict[tuple[str, str, str], bytes] | None = None,
) -> PullLineSize:
    total = unfiltered_size(pull.get("additions"), pull.get("deletions"), "file_list_unavailable")
    changed = pull.get("changed_files")
    if total.all_lines is None:
        return total.model_copy(update={"reason": "totals_unavailable"})
    if type(changed) is int and changed > MAX_PULL_FILES:
        return total.model_copy(update={"reason": "file_limit"})
    head = (pull.get("head") or {}).get("sha") if isinstance(pull.get("head"), dict) else None
    if not isinstance(head, str):
        return total.model_copy(update={"reason": "head_unavailable"})
    try:
        files = await client.list_pull_files(owner, repo, pull["number"], changed)
    except (httpx.HTTPError, GithubClientResponseError):
        return total
    if sum(file.lines for file in files) != total.all_lines:
        return total.model_copy(update={"reason": "inconsistent_totals"})
    paths = [file.path for file in files if file.lines and not _path_excluded(file.path, globs)]
    if paths:
        try:
            commit = await client.get_commit_snapshot(owner, repo, head, token=None)
            tree = await client.get_recursive_tree(owner, repo, commit.tree_sha, token=None)
            entries = [tree[path] for path in sorted(_attribute_paths(paths))
                       if path in tree and tree[path].mode in {"100644", "100755"}]
            if len(entries) > _MAX_ATTRIBUTE_FILES:
                return total.model_copy(update={"reason": "attributes_unavailable"})
            cache = attribute_cache if attribute_cache is not None else {}
            attributes = {}
            for entry in entries:
                key = (owner.lower(), repo.lower(), entry.sha)
                if key not in cache:
                    cache[key] = await client.get_attribute_blob(owner, repo, entry.sha)
                attributes[entry.path] = cache[key]
            paths = set(paths) - await asyncio.to_thread(_attributes_excluded, paths, attributes)
        except (httpx.HTTPError, GithubClientResponseError, OSError, subprocess.SubprocessError, ValueError):
            return total.model_copy(update={"reason": "attributes_unavailable"})
    counted = sum(file.lines for file in files if file.path in paths)
    return PullLineSize(all_lines=total.all_lines, counted_lines=counted,
                        excluded_lines=total.all_lines - counted, filtered=True)
