"""Check a v4.6 factory before it is upgraded to v4.7."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import sys
from pathlib import Path

from app.cli.doctor import _Parser, _read_only_engine
from app.services.installation import upgrade_check as check

OTHER_CHECK = "synth-city dependencies before-upgrade"
RESULTS = {0: "READY for the upgrade.", 1: "NOT YET: something is in the way.", 2: "COULD NOT TELL."}
GROUPS = ("In the way: what must end before the upgrade; the exit code is then 1. Need not stop: what goes on, or stays "
          "stopped, after the upgrade, such as a stopped work item that holds no workspace and no unended scope "
          "revision. Good to know: changes that block nothing.")


async def _run(database: Path | None, env_file: Path | None) -> dict:
    settings = check.read_settings(env_file)
    engine = _read_only_engine(check.database_address(settings, env_file, database))
    try:
        if engine.dialect.name == "sqlite":
            # A file that aiosqlite cannot open leaves its thread behind, which can abort Python at the end.
            sqlite3.connect(f"{engine.url.database}?mode=ro", uri=True).close()
        async with asyncio.timeout(60), engine.connect() as connection:
            rows = await check.read_factory(connection)
    except Exception as exc:
        # The driver's message can hold the address of the database.
        hint = "" if database else " If the factory uses another file, give it with --database."
        raise check.CannotTell(
            f"The database cannot be read as a v4.6 database ({type(exc).__name__}).{hint}") from None
    finally:
        await engine.dispose()
    return check.evaluate(settings, rows)


def _print_report(report: dict, code: int) -> None:
    print(RESULTS[code])
    if "error" in report:
        print(report["error"])
        return
    print(f"Sign-in of v4.6: {report['v46_sign_in']}")
    names = ", ".join(report["from_environment"]) or "none"
    print(f"Settings from the environment of this command: {names}. The others come from the settings file or are "
          "defaults. A setting that only the service has is not seen; run this command with the service's settings.")
    if report["unknown"]:
        print("\nThese cannot be checked. For a process, run this command as the user of the controller.")
        print("\n".join(f"  - {item}" for item in report["unknown"]))
    for title, part in (("In the way", "in_the_way"), ("Need not stop", "need_not_stop"),
                        ("Good to know", "told")):
        for entry in report[part]:
            print(f"\n{title}: {entry['summary']}")
            print("".join(f"  - {item}\n" for item in entry["items"]), end="")
    print(f"\nAlso run `{OTHER_CHECK}`. It lists the issues that v4.7 will hold.")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="synth-city upgrade-check", description=__doc__, epilog=GROUPS)
    parser.add_argument("--json", action="store_true", help="Print the result as JSON.")
    parser.add_argument("--database", type=Path, metavar="PATH", help="The SQLite database of the v4.6 factory.")
    parser.add_argument("--env-file", type=Path, metavar="PATH", help="The .env file of the v4.6 factory.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    if sys.stdout is None:  # closed by the caller, so nobody reads the answer
        return 2
    try:
        report = asyncio.run(_run(args.database, args.env_file)) | {"other_check": OTHER_CHECK}
        code = check.exit_code(report)
    except check.CannotTell as exc:
        report, code = {"error": str(exc)}, 2
    except Exception as exc:
        report, code = {"error": f"The check failed ({type(exc).__name__})."}, 2
    try:
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(errors="backslashreplace")
        if args.json:
            print(json.dumps(report | {"exit_code": code}))
        else:
            _print_report(report, code)
        sys.stdout.flush()
    except OSError:
        # Nobody reads the answer any more. Python would write to the closed pipe again when it ends.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 2
    return code


if __name__ == "__main__":
    raise SystemExit(main())
