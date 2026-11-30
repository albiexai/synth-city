"""Allowlisted file access for the routes that read or write a caller-supplied path.

Codebase audit 2026-11-30 (WS-3 CRIT-1): the config viewer and the memory editor took any path. The API process can
read every file on the machine (it runs with CAP_DAC_READ_SEARCH so that the cost readers can read the agents' session
logs), so an open read route exposed the backend's .env, the Director key and every user's secrets. A path is now
accepted only when its real path (symlinks resolved) is one of the files or under one of the roots the caller names,
and it is never a credential file.
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

# File names and suffixes that hold credentials. Refused everywhere, even inside an allowed root (for example
# ~/.claude/.credentials.json or ~/.codex/auth.json).
SECRET_NAMES = frozenset({
    ".credentials.json", "credentials.json", "auth.json", ".env", ".netrc", ".git-credentials", ".pgpass",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
})
SECRET_PREFIXES = (".env.", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
SECRET_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".kdbx")
# Directories whose content is credentials by convention.
SECRET_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".docker"})


class PathNotAllowed(ValueError):
    """The path is outside the allowed files and roots, or it is a credential file."""

    def __init__(self) -> None:
        super().__init__("path_not_allowed")


def real_path(value: str | os.PathLike[str]) -> Path:
    """The path with ~ expanded and every symlink resolved (the file the OS would open)."""
    return Path(os.path.realpath(os.path.expanduser(os.fspath(value))))


def is_secret(path: Path) -> bool:
    name = path.name.lower()
    return (name in SECRET_NAMES or name.startswith(SECRET_PREFIXES) or name.endswith(SECRET_SUFFIXES)
            or any(part.lower() in SECRET_DIRS for part in path.parts))


def allowed_path(candidate: str, *, files: Iterable[str | os.PathLike[str]] = (),
                 roots: Iterable[str | os.PathLike[str]] = (), suffixes: tuple[str, ...] | None = None) -> Path:
    """The real path of ``candidate`` when it is one of ``files`` or under one of ``roots``; else PathNotAllowed.

    The comparison uses real paths on both sides, so neither ``..`` nor a symlink can leave an allowed root.
    """
    if not candidate or "\x00" in candidate:
        raise PathNotAllowed()
    path = real_path(candidate)
    if is_secret(path) or (suffixes is not None and path.suffix.lower() not in suffixes):
        raise PathNotAllowed()
    if any(path == real_path(item) for item in files):
        return path
    for root in roots:
        base = real_path(root)
        if path == base or base in path.parents:
            return path
    raise PathNotAllowed()
