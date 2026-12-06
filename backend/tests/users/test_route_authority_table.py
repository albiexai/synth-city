"""Keep the Step 1 authority inventory aligned with the mounted API."""

from inspect import getclosurevars

import pytest

from app.api.v1.agent_mail import require_mail_director
from app.api.v1.deps import (
    require_mail_session_or_operator,
    require_operator,
    require_operator_for_file_access,
    require_operator_for_writes,
    require_route_authority,
)
from app.api.v1.route_authority import (
    ROUTE_AUTHORITY,
    _director_action_dependencies,
    _registered_route_entries,
    _route_dependencies,
    registered_routes,
)
from app.config import settings

pytestmark = pytest.mark.invariant

# Remove a module when all of its applicable routes switch to the table guard.
# The two bridge DELETE routes with pane targets require the deferred resolver.
PENDING_SWITCH = {
    "app.api.v1.agent_bridge.router",
    "app.api.v1.agent_mail",
    "app.api.v1.agent_teams",
    "app.api.v1.agents",
    "app.api.v1.backup",
    "app.api.v1.campaign_asks",
    "app.api.v1.campaigns",
    "app.api.v1.cc_bridge.router",
    "app.api.v1.codex_config",
    "app.api.v1.commands",
    "app.api.v1.config",
    "app.api.v1.external_agent_mail",
    "app.api.v1.factory",
    "app.api.v1.factory_delivery",
    "app.api.v1.factory_maintenance",
    "app.api.v1.github_coordination",
    "app.api.v1.hooks",
    "app.api.v1.installation",
    "app.api.v1.mcp",
    "app.api.v1.memory",
    "app.api.v1.output_styles",
    "app.api.v1.permissions",
    "app.api.v1.plugins",
    "app.api.v1.projects",
    "app.api.v1.providers",
    "app.api.v1.statusline",
    "app.api.v1.usage",
}

LEGACY_USER_GUARDS = {
    require_mail_director,
    require_mail_session_or_operator,
    require_operator,
    require_operator_for_file_access,
    require_operator_for_writes,
}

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


def test_route_guard_matches_table():
    pending = set()
    for key, dependant in _registered_route_entries():
        authority = ROUTE_AUTHORITY[key]
        if authority.inline or authority.holder in {"agent", "open"}:
            continue
        dependencies = list(_route_dependencies(dependant))
        table_guards = sum(dependency.call is require_route_authority for dependency in dependencies)
        module = dependant.call.__module__
        if module in PENDING_SWITCH:
            assert table_guards == 0, (key, module)
            pending.add(module)
            continue
        assert table_guards == 1, (key, module)
        assert not any(dependency.call in LEGACY_USER_GUARDS for dependency in dependencies), (key, module)
        assert not _director_action_dependencies(dependant), (key, module)
    assert pending == PENDING_SWITCH
