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


# Fixed test values, like the Director key of the instance. frontend/e2e/support/person.ts stores them in the page.
ADMIN_SESSION = "e2e-admin-session-000000000000000000000000"
MEMBER_SESSION = "e2e-member-session-00000000000000000000000"


def seed_people(s: Seeder) -> None:
    """An admin who directs every seeded team, a member, and one session for each. Only the digests are stored."""
    from app.services.user_sessions import _token_digest
    from fake_github import ADMIN, MEMBER

    # init_db made the first admin.
    admin_id = s.conn.execute("SELECT id FROM factory_users WHERE is_bootstrap").fetchone()[0]
    s.conn.execute("UPDATE factory_users SET github_login = ? WHERE id = ?", (ADMIN, admin_id))
    member_id = s.insert("factory_users", github_login=MEMBER, display_name="E2E Member", role="member",
                         is_bootstrap=False, created_at=at(), browser_actor_admission=0)
    s.conn.execute("INSERT INTO team_directors (preset_id, user_id, added_at) "
                   "SELECT id, ?, ? FROM agent_team_presets", (admin_id, at()))
    # A session ends by the real clock, also when E2E_SEED_NOW is another time.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for user_id, session in ((admin_id, ADMIN_SESSION), (member_id, MEMBER_SESSION)):
        s.insert("user_sessions", user_id=user_id, token_sha256=_token_digest(session, "github"), client="browser",
                 created_at=now.isoformat(sep=" "), last_used_at=now.isoformat(sep=" "),
                 expires_at=(now + timedelta(days=7)).isoformat(sep=" "), sign_in_method="github", remembered=False,
                 supervisor_control=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--supervisor-repo", action="store_true")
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
            seeder = Seeder(conn)
            seed_all(seeder, root=args.root.resolve())
            seed_people(seeder)
    finally:
        conn.close()
    if args.supervisor_repo:
        make_supervisor_repo(args.root.resolve() / "repos" / "quiet-lib")
    print(f"seed: wrote {db_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
