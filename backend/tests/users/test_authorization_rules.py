"""The rule of every route of the running app, as one line each in ``route_rules.json`` (#2652, SI-C0b).

A route that is new, removed or decided by another rule fails here, so its line is visible in the PR. A line reads:

* a write, or a route of ``ROUTE_AUTHORITY``: the holder, then the targets, the confirmation and each flag that is set;
* a read of ``READ_AUTHORITY``: ``read=`` and its class, then the teams and the Supervisor grant that it checks;
* ``inline``: the route decides in its own code. ``case=`` names the test file that calls it with a refused caller,
  relative to ``backend/``, or ``none-yet``. A person writes this part; the app cannot show it.

The callers and the removal probes of each rule are SI-C0b2 (#2843).
"""
import json
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from starlette.routing import Route

from app.api.v1 import read_authority
from app.api.v1.route_authority import ROUTE_AUTHORITY, iter_route_contexts
from app.config import settings
from app.main import app

pytestmark = pytest.mark.invariant

BACKEND = Path(__file__).resolve().parents[2]
RULES = Path(__file__).with_name("route_rules.json")
_CASE = re.compile(r" case=(\S+)$")


def _targets(targets) -> str:
    return ",".join(f"{kind}:{parameter}" for kind, parameter in targets)


def _running_routes() -> set[tuple[str, str]]:
    found = set()
    for route in iter_route_contexts(app.routes):
        original = getattr(route, "original_route", route)
        if isinstance(original, APIWebSocketRoute):
            found.add(("WEBSOCKET", route.path_format))
        elif isinstance(original, (APIRoute, Route)):
            found.update((method, route.path_format) for method in route.methods)
    # An installed frontend bundle mounts over the API root, so name it on every host.
    return found | {("GET", "/")}


def _write_rule(authority) -> str:
    words = [authority.holder]
    if authority.targets:
        words.append(f"targets={_targets(authority.targets)}")
    if authority.confirm:
        words.append(f"confirm={authority.confirm}")
    words += [flag for flag in ("allow_admin_without_directorship", "allow_user_session", "allow_mail_session")
              if getattr(authority, flag)]
    if authority.refusal_audit:
        words.append(f"refusal_audit={authority.refusal_audit}")
    if authority.inline:
        words.append("inline")
    return " ".join(words)


def _read_rule(method: str, path: str) -> str:
    holder = read_authority.READ_AUTHORITY[(method, path)]
    words = [f"read={holder}"]
    if holder == "admin_or_team_director":
        words.append(f"targets={_targets(read_authority._DIRECTOR_READ_TARGETS[path.removeprefix(settings.api_v1_prefix)])}")
    if holder == "agent_or_user" and path in read_authority._MOUNTED_SHIM_TARGETS:
        words.append(f"agent_teams={_targets(read_authority._MOUNTED_SHIM_TARGETS[path]) or 'own'}")
    if path in read_authority._EXTERNAL_ACTOR_READS:
        words.append("external_actor")
    grant = read_authority.SUPERVISOR_READS.get((method, path))
    if grant is not None:
        words.append(f"supervisor={grant if grant == 'filter' else _targets(grant) or 'any'}")
    return " ".join(words)


def _rule(method: str, path: str) -> str:
    if (method, path) in ROUTE_AUTHORITY:
        return _write_rule(ROUTE_AUTHORITY[(method, path)])
    if (method, path) in read_authority.READ_AUTHORITY:
        return _read_rule(method, path)
    return "NO RULE"


def _mapped() -> dict[str, str]:
    return json.loads(RULES.read_text())


def test_the_route_rules_match_the_running_app():
    actual = {f"{method} {path}": _rule(method, path) for method, path in _running_routes()}
    assert {route: _CASE.sub("", line) for route, line in _mapped().items()} == actual


def test_each_inline_route_names_its_case():
    for route, line in _mapped().items():
        case = _CASE.search(line)
        assert bool(case) == (" inline" in line), route
        if case and case[1] != "none-yet":
            assert (BACKEND / case[1]).is_file(), route
