"""Run installation checks without starting the controller."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

if TYPE_CHECKING:
    from app.services.installation.engine import Check


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: invalid arguments\n")


def _read_only_engine(database_url: str):
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return create_async_engine(url, hide_parameters=True)

    database = url.database
    if database and database != ":memory:" and url.query.get("mode") != "memory":
        if not (database.startswith("file:") and url.query.get("uri") == "true"):
            database = Path(database).absolute().as_uri()
        url = url.set(database=database, query={**url.query, "mode": "ro", "uri": "true"})
    engine = create_async_engine(url, hide_parameters=True)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_query_only(connection, record):
        connection.execute("PRAGMA query_only = ON")

    return engine


async def _run_doctor(registry: Sequence[Check] | None, scope: int | None) -> tuple[dict, int]:
    # Keep registry imports inside the invocation so a registration failure
    # can be reported with the same unknown exit code as missing checks.
    from app.config import settings
    from app.services import host_settings
    from app.services.installation import checks
    from app.services.installation.engine import CheckContext, _run_checks
    from app.services.installation.layout import load_layout
    from app.services.installation.readiness import readiness_section

    available = checks.registered_checks() if registry is None else registry
    missing_ids = sorted(checks.EXPECTED_CHECK_IDS - {check.id for check in available})
    layout, dotenv_readable = await asyncio.wait_for(
        asyncio.gather(asyncio.to_thread(load_layout), asyncio.to_thread(os.access, ".env", os.R_OK)),
        timeout=10,
    )
    engine = _read_only_engine(settings.database_url)
    sessions = async_sessionmaker(engine, autoflush=False)

    @asynccontextmanager
    async def read_only_session():
        async with sessions() as session:
            if engine.dialect.name != "sqlite":
                await session.execute(text("SET TRANSACTION READ ONLY"))
            yield session

    acknowledgements = None
    try:
        # #3686: an admin can store host settings. This process does not start the database, so it reads them here.
        try:
            async with asyncio.timeout(10), read_only_session() as session:
                host_policy_unknown = not await host_settings.load(session)
        except Exception:
            host_policy_unknown = True
        rows = await _run_checks(
            CheckContext(layout, settings, datetime.now(UTC), read_only_session, dotenv_readable,
                         host_policy_unknown=host_policy_unknown),
            available,
        )
        if scope is not None:
            # #2073 (H3): the doctor reads the same acknowledgements as activation readiness, so the two agree.
            from app.services.installation.acknowledgements import load_acknowledgements

            try:
                async with read_only_session() as session:
                    acknowledgements = await load_acknowledgements(session, scope)
            except Exception:
                acknowledgements = None
    finally:
        await engine.dispose()

    if scope is not None:
        rows = [
            row for row in rows
            if not (row.subject or "").startswith("scope:") or row.subject == f"scope:{scope}"
        ]
    required = [row for row in rows if row.severity == "required"]
    layout_unavailable = any(error.startswith(("layout:", "mode:")) for error in layout.errors)
    if layout_unavailable or missing_ids or any(row.observation_failed for row in required):
        exit_code = 2
    else:
        exit_code = 1 if any(row.state == "fail" for row in required) else 0
    report = {
        "mode": layout.layout.mode,
        "layout": {
            "source": layout.source,
            "path": str(layout.path) if layout.path is not None else None,
            "errors": layout.errors,
        },
        "results": [row.model_dump(mode="json") for row in rows],
        "missing_check_ids": missing_ids,
    }
    if scope is not None:
        report["readiness"] = readiness_section(scope, rows, "fresh", acknowledgements)
    return report, exit_code


def _print_report(report: dict) -> None:
    if "error" in report:
        print(f'UNKNOWN  Installation checks unavailable ({report["error"]})')
        return
    layout = report["layout"]
    path = f' ({layout["path"]})' if layout["path"] is not None else ""
    print(f'{report["mode"]} layout: {layout["source"]}{path}')
    for error in layout["errors"]:
        print(f"UNKNOWN  {error}")
    for check_id in report["missing_check_ids"]:
        print(f"UNKNOWN  {check_id}: expected check is unavailable")
    for row in report["results"]:
        subject = f' [{row["subject"]}]' if row["subject"] is not None else ""
        print(f'{row["state"].upper():7}  {row["id"]}{subject}: {row["summary"]}')
        for label, value in row["evidence"].items():
            print(f"         {label}: {value}")
        if row["fix"] is not None:
            print(row["fix"]["text"])

    if "readiness" in report:
        readiness = report["readiness"]
        print("\nActivation readiness (display only)")
        for label, key in (("Would block", "would_block"), ("Warnings", "warnings")):
            print(label)
            for entry in readiness[key]:
                print(f'  {entry["state"].upper():7}  {entry["code"]}: {entry["summary"]}')


def main(argv: list[str] | None = None, *, registry: Sequence[Check] | None = None) -> int:
    parser = _Parser(prog="synth-city doctor", description="Check this installation.")
    parser.add_argument("--json", action="store_true", help="Print the check results as JSON.")
    parser.add_argument("--scope", type=int, metavar="N", help="Show results for scope N and shared checks.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    if args.scope is not None and args.scope < 1:
        parser.print_usage(sys.stderr)
        return 3

    try:
        report, exit_code = asyncio.run(_run_doctor(registry, args.scope))
    except Exception as exc:
        report = {"error": type(exc).__name__, "results": []}
        exit_code = 2
    if args.json:
        print(json.dumps(report))
    else:
        _print_report(report)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
