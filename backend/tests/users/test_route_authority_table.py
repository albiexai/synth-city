"""Keep the Step 1 authority inventory aligned with the mounted API."""

from inspect import getclosurevars

import pytest

from app.api.v1.route_authority import (
    ROUTE_AUTHORITY,
    _director_action_dependencies,
    _registered_route_entries,
    _route_dependencies,
    registered_routes,
)
from app.config import settings

pytestmark = pytest.mark.invariant

# The design assigns these factory-level routes to admins explicitly. An admin
# entry outside this list needs a reason when it has no team-bearing target.
EXPLICIT_ADMIN = {
    ("POST", "/factory/setup-preflight"),
    ("GET", "/cc-bridge/token"),
    ("WEBSOCKET", "/cc-bridge/sessions/{target}/terminal"),
    ("POST", "/cc-bridge/sessions"),
    ("DELETE", "/cc-bridge/sessions/{target}"),
    ("DELETE", "/agent-teams/presets/{preset_id}"),
    *(("POST", f"/external/agent-mail/actors/{{actor_id}}/{action}") for action in ("revoke", "rotate", "restore")),
}


def test_every_route_has_an_authority():
    assert set(registered_routes()) - ROUTE_AUTHORITY.keys() == set()


def test_no_stale_entries():
    routes = registered_routes()
    assert ROUTE_AUTHORITY.keys() - set(routes) == set()
    assert len(routes) == len(set(routes))


def test_targets_name_real_parameters():
    for key, dependant in _registered_route_entries():
        parameters = {
            field.alias
            for dependency in _route_dependencies(dependant)
            for field in (*dependency.path_params, *dependency.query_params)
        }
        for _kind, parameter in ROUTE_AUTHORITY[key].targets:
            assert parameter in parameters, (key, parameter)


def test_reasons_present():
    for (method, path), authority in ROUTE_AUTHORITY.items():
        explicit_admin = (method, path.removeprefix(settings.api_v1_prefix)) in EXPLICIT_ADMIN
        if authority.holder in {"open", "agent"} or (
            authority.holder == "admin" and not authority.targets and not explicit_admin
        ):
            assert authority.reason and authority.reason.strip(), (method, path)


def test_confirm_matches_today():
    for key, dependant in _registered_route_entries():
        guards = _director_action_dependencies(dependant)
        confirmations = {getclosurevars(guard).nonlocals["confirm"] for guard in guards}
        assert (confirmations or {None}) == {ROUTE_AUTHORITY[key].confirm}, key
