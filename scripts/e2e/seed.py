#!/usr/bin/env python3
"""Seed the Albiex Synth City E2E database with deterministic, synthetic state.

The ORM creates the schema (``init_db``). Rows are then written with stdlib
``sqlite3``: SQLAlchemy defaults are Python-side, so every NOT NULL column is
filled explicitly, and ``insert()`` refuses a row that omits one.

All timestamps are fixed offsets from ``SEED_NOW``. All names, repositories,
SHAs and tokens are synthetic. ``frontend/e2e/support/time.ts`` reads the
same ``E2E_SEED_NOW`` value.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

def _seed_now() -> datetime:
    """The seed clock: E2E_SEED_NOW, or the start of the current UTC hour.

    playwright.config.ts sets E2E_SEED_NOW once per run, so the instance and
    the journeys share one value. Offsets from it are identical on every run,
    and the data stays inside Albiex Synth City's recent windows (for example Audit's 7 days).
    """
    value = os.environ.get("E2E_SEED_NOW")
    if value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)


SEED_NOW = _seed_now()  # naive UTC, as Albiex Synth City stores it


def at(**delta: float) -> str:
    """A naive UTC timestamp at SEED_NOW minus the given offset."""
    return (SEED_NOW - timedelta(**delta)).isoformat(sep=" ")


def sha(label: str) -> str:
    """A synthetic, stable 40-character Git SHA."""
    return hashlib.sha1(label.encode()).hexdigest()


def digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


class Seeder:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._columns: dict[str, list[tuple[str, bool, bool]]] = {}

    def columns(self, table: str) -> list[tuple[str, bool, bool]]:
        """(name, not_null, primary_key) for each column of ``table``."""
        if table not in self._columns:
            rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            if not rows:
                raise SystemExit(f"seed: unknown table {table}")
            self._columns[table] = [(r[1], bool(r[3]), bool(r[5])) for r in rows]
        return self._columns[table]

    def insert(self, table: str, **values: Any) -> int:
        known = {name for name, _, _ in self.columns(table)}
        unknown = set(values) - known
        if unknown:
            raise SystemExit(f"seed: {table} has no column {sorted(unknown)}")
        missing = [
            name for name, not_null, pk in self.columns(table)
            if not_null and name not in values and not (pk and name == "id")
        ]
        if missing:
            raise SystemExit(f"seed: {table} row omits NOT NULL {missing}")
        encoded = {
            k: json.dumps(v) if isinstance(v, (dict, list)) else v
            for k, v in values.items()
        }
        cols = ", ".join(encoded)
        marks = ", ".join("?" for _ in encoded)
        cur = self.conn.execute(
            f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(encoded.values())
        )
        return int(cur.lastrowid)


async def create_schema() -> None:
    from app.database import init_db

    await init_db()


def make_supervisor_repo(repo: Path) -> None:
    """A Supervisor checkout needs a base commit and the scope's origin. Nothing is fetched."""
    git = ["git", "-C", str(repo), "-c", "user.name=E2E", "-c", "user.email=e2e@example.invalid",
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    for args in (
        ["commit", "-q", "--allow-empty", "-m", "Synthetic base"],
        ["remote", "add", "origin", f"https://github.com/example-org/{repo.name}.git"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run([*git, *args], check=True)


async def seed_signin_users() -> None:
    import httpx

    from app.config import settings
    from app.main import app
    from app.services.user_sessions import signin_enabled
    from fake_github import ADMIN, MEMBER

    if not settings.test_instance or signin_enabled():
        raise SystemExit("seed: sign-in users require an isolated seed with OAuth off")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={"X-Synth-City-Operator-Token": settings.operator_token},
    ) as client:
        users = settings.api_v1_prefix + "/users"
        claim = await client.post(users + "/bootstrap/claim", json={"github_login": ADMIN})
        if claim.status_code != 200:
            raise SystemExit(f"seed: bootstrap claim failed with status {claim.status_code}")
        member = await client.post(users, json={
            "github_login": MEMBER, "display_name": "E2E Member", "role": "member",
        })
        if member.status_code != 201:
            raise SystemExit(f"seed: member creation failed with status {member.status_code}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--signin-users", action="store_true")
    args = parser.parse_args()

    db_path: Path = args.database.resolve()
    if db_path.exists():
        db_path.unlink()
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    asyncio.run(create_schema())

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        from scenarios import seed_all  # noqa: E402  (scripts/e2e on sys.path)

        with conn:
            seed_all(Seeder(conn), root=args.root.resolve())
    finally:
        conn.close()
    if args.signin_users:
        make_supervisor_repo(args.root.resolve() / "repos" / "quiet-lib")
        asyncio.run(seed_signin_users())
    print(f"seed: wrote {db_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
