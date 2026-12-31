#!/usr/bin/env python3
"""Messages between the maintainer of one or several factories and their Supervisors (#3231).

`wait` asks all factories at the same time and ends at the first unread message. It marks a message as read only after
it was printed; the messages that it did not print stay unread for the next `wait`.
Exit code: 0 a message, 1 nothing, 2 no factory gave a usable answer, 3 wrong call, unsafe token file or no output.
`send` writes the text from standard input to the Supervisor of a team.
Exit code: 0 sent, 1 refused, 2 unknown: it may have been sent, so repeat it with the printed --key. 3 as above.
A token is only in its file (yours, mode 600, no link). It is never an argument and never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as common  # noqa: E402

PATH, HEADER = "/api/v1/maintainer/messages", "X-Synth-City-Maintainer-Token"
QUESTION_SECONDS = 30  # The longest wait that a factory accepts.
PAUSE_SECONDS, RETRY_SECONDS, GRACE_SECONDS = 1, 5, 2
FIELDS = {"id": int, "team_id": int, "team_name": str, "text": str, "created_at": str}
REASONS = {
    "maintainer_token_expired": "the token has expired; an admin can renew it",
    "maintainer_token_invalid": "the token is not accepted",
    "team_not_found": "it has no such team",
    "team_without_supervisor": "the team has no Supervisor",
    "maintainer_message_limit": "the team got the most messages for one hour; try again later",
    "maintainer_message_empty": "the text is empty",
    "maintainer_message_too_long": "the text has more than 4,000 characters",
    "maintainer_message_unsafe_characters": "the text has control characters",
    "maintainer_message_key_reused": "another text was sent with this key",
}
NOT_MARKED = "maintainer_token_expired", "maintainer_token_invalid", "maintainer_mixed_credentials", "signin_required"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: invalid arguments\n")


@dataclass(frozen=True)
class Factory:
    name: str
    client: common.Client = field(repr=False)
    headers: dict = field(repr=False)


def _factories(listed):
    """Every name, address and token file is checked before the first request."""
    checked = {}
    for name, address, file in listed:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", name) or name in checked:
            raise common.ConfigError("each factory needs its own name of letters, digits, '.', '_' and '-'")
        try:
            address, token = common.check_base_url(address), common.read_token_file(file, exact=True)
            if not re.fullmatch(r"[A-Za-z0-9_-]+", token):  # Python names a wrong header value in its error.
                raise common.ConfigError("the token file does not hold a maintainer token")
        except common.ConfigError as error:
            raise common.ConfigError(f"factory {name}: {error}") from None
        checked[name] = address, token
    redact = common.Redactor(*(token for _, token in checked.values()))
    return [Factory(name, common.Client(address, redact), {HEADER: token}) for name, (address, token) in checked.items()]


def _problem(error):
    return (REASONS.get(error.reason) if isinstance(error.reason, str) else None) or str(error)


def _fits(row, fields):
    return isinstance(row, dict) and all(type(row.get(key)) is kind for key, kind in fields.items())


def _ask(factory, until, news):
    """Ask one factory until it has a message. It has its own thread, so a slow factory holds up nobody."""
    try:
        last = False
        while not last:
            asked = time.monotonic()
            last = asked >= until  # so a message that came during the last pause is found too
            seconds, pause = min(QUESTION_SECONDS, max(0, int(until - asked))), PAUSE_SECONDS
            try:
                page = factory.client.get(PATH, factory.headers, {"wait_seconds": seconds},
                                          timeout=GRACE_SECONDS if last else seconds + common.TIMEOUT_SECONDS)
                rows = page.get("messages") if isinstance(page, dict) else None
                if not isinstance(rows, list) or not all(_fits(row, FIELDS) for row in rows):
                    raise common.StepError("the answer has an unexpected shape")
                news.put((factory, rows, None))
                if rows:
                    return
            except common.StepError as error:
                news.put((factory, None, _problem(error)))
                if error.status in (401, 403):
                    return
                asked, pause = time.monotonic(), RETRY_SECONDS
            time.sleep(max(0, min(asked + pause, until) - time.monotonic()))
    except Exception as error:  # Its text could hold a value of the request.
        news.put((factory, None, f"the question failed ({type(error).__name__})"))
    finally:
        news.put((factory, None, None))


def wait(factories, args):
    until, news = time.monotonic() + args.timeout, queue.SimpleQueue()
    for factory in factories:
        threading.Thread(target=_ask, args=(factory, until, news), daemon=True).start()
    running, answered, problems, found = {factory.name for factory in factories}, set(), {}, []
    while running or found:
        try:
            # After the first message, only take what is already there.
            factory, rows, problem = news.get(timeout=0 if found else max(0, until + GRACE_SECONDS - time.monotonic()))
        except queue.Empty:
            break
        if problem:
            _tell_once(problems, factory.name, problem)
        elif rows is None:
            running.discard(factory.name)
        else:
            answered.add(factory.name)
            problems.pop(factory.name, None)
            if rows:
                found.append((factory, rows))
    pending = sorted(running - answered - problems.keys()) if found else []
    for name in pending:  # No problem: it can be healthy and hold the question open.
        _tell(f"factory {name}: no answer yet")
    for name in () if found else sorted(running - problems.keys()):
        _tell_once(problems, name, "no answer")
    result = "message" if found else "nothing" if answered else "no_answer"
    if args.json:
        print(json.dumps({
            "result": result, "problems": [{"factory": name, "problem": text} for name, text in problems.items()],
            "pending": pending,
            "messages": [{"factory": factory.name} | {key: row[key] for key in FIELDS}
                         for factory, rows in found for row in rows]}))
    else:
        if not found:
            print("no message" if answered else "no factory answered")
        for factory, rows in found:
            for row in rows:
                print(f"factory {factory.name}, team {common.clean(row['team_name'])} ({row['team_id']}), "
                      f"message {row['id']}, {common.clean(row['created_at'])} UTC")
                print("".join(f"  | {common.printable(line)}\n" for line in row["text"].splitlines()), end="")
    sys.stdout.flush()  # An error here ends the command before a message is marked.
    for factory, rows in found:
        _mark(factory, rows)
    return {"message": 0, "nothing": 1, "no_answer": 2}[result]


def _tell(line):
    try:
        print(line, file=sys.stderr)
    except OSError:  # Nobody can read it, and the result and its exit code count more.
        sys.stderr = open(os.devnull, "w")


def _tell_once(problems, name, problem):
    if problems.get(name) != problem:
        _tell(f"factory {name}: {common.printable(problem)}")
    problems[name] = problem


def _mark(factory, rows):
    for place, row in enumerate(rows, 1):
        try:
            if factory.client.post(f"{PATH}/{row['id']}/read", factory.headers) is not None:
                raise common.StepError("the answer has an unexpected shape")
        except common.StepError as error:
            if error.status == 404 and error.reason == "maintainer_message_not_found":
                continue
            refused = error.status in (400, 401, 403) and error.reason in NOT_MARKED
            again = ("will come again, it is not marked as read" if refused else
                     "may come again, it is not known if it is marked as read")
            later = f" {len(rows) - place} later messages are not marked and will come again." if rows[place:] else ""
            return _tell(f"factory {factory.name}: message {row['id']} {again}: {common.printable(_problem(error))}.{later}")


def send(factories, args):
    if args.to is None and len(factories) > 1:
        raise common.ConfigError("name one of the factories with --to")
    factory = next((one for one in factories if args.to in (None, one.name)), None)
    if factory is None:
        raise common.ConfigError("--to names no factory of the list")
    try:
        text = sys.stdin.buffer.read(100_000).decode().removesuffix("\n")
    except UnicodeDecodeError:
        raise common.ConfigError("the text is not UTF-8") from None
    key, number, problem, code = args.key or uuid.uuid4().hex, None, None, 0
    try:
        answer = factory.client.post(PATH, factory.headers, {"team_id": args.team, "text": text, "idempotency_key": key})
        if not _fits(answer, {"id": int}):
            raise common.StepError("the answer has an unexpected shape")
        number = answer["id"]
    except (common.StepError, KeyboardInterrupt) as error:
        error = error if isinstance(error, common.StepError) else common.StepError("interrupted")
        problem, code = _problem(error), 1 if error.status and error.status < 500 else 2
        repeat = f" It may have been sent. Repeat it with the same text and --key {key}" if code == 2 else ""
        _tell(f"factory {factory.name}: not confirmed: {common.printable(problem)}.{repeat}")
    try:
        if args.json:
            print(json.dumps({"result": ("sent", "refused", "unknown")[code], "factory": factory.name,
                              "team_id": args.team, "id": number, "key": key, "problem": problem}))
        elif not code:
            print(f"factory {factory.name}, team {args.team}: sent as message {number}")
        sys.stdout.flush()
    except OSError:  # The exit code still tells what happened to the message, so that nobody sends it twice.
        _abandon_output()
    return code


def _number(highest):
    def check(value):
        if not re.fullmatch(r"[0-9]{1,10}", value) or not 1 <= int(value) <= highest:
            raise argparse.ArgumentTypeError("out of range")
        return int(value)
    return check


def _abandon_output():
    """Python writes to a closed output again when it ends, so give it another one."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)


def main(argv=None):
    sys.stderr = sys.stderr or open(os.devnull, "w")  # Python would write its lines into the normal output.
    parser = _Parser(prog="synth-city maintainer", description=__doc__, allow_abbrev=False,
                     formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("wait", "send"):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument("--factory", nargs=3, action="append", required=True, metavar=("NAME", "ADDRESS", "TOKEN_FILE"),
                            help="repeat it for each factory; http only for this computer")
        action.add_argument("--json", action="store_true")
        if name == "wait":
            action.add_argument("--timeout", type=_number(86400), default=3600, metavar="SECONDS", help="default: 3600")
        else:
            action.add_argument("--to", metavar="NAME", help="the factory, when there are several")
            action.add_argument("--team", type=_number(2**31 - 1), required=True, metavar="ID")
            action.add_argument("--key", help="only to repeat a message whose result is unknown")
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return int(stop.code or 0)
    if sys.stdout is None:  # closed by the caller, so nobody reads the answer
        return 3
    try:
        sys.stdout.reconfigure(errors="backslashreplace")
        return {"wait": wait, "send": send}[args.action](_factories(args.factory), args)
    except common.ConfigError as error:
        _tell(error)
        return 3
    except OSError as error:
        _tell(f"the output could not be written ({type(error).__name__})")
        _abandon_output()
        return 3
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
