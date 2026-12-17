"""Keep the Step 1 authority inventory aligned with the mounted API."""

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

PENDING_SWITCH: set[str] = set()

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
    prefix = settings.api_v1_prefix
    assert {key: entry.confirm for key, entry in ROUTE_AUTHORITY.items() if entry.confirm is not None} == {
        ("POST", f"{prefix}/agent-teams/{{preset_id}}/campaign"): "START",
        ("PATCH", f"{prefix}/agent-teams/campaigns/{{campaign_id}}/selector"): "CORRECT",
        ("POST", f"{prefix}/agent-teams/campaigns/{{campaign_id}}/finish"): "FINISH",
        ("POST", f"{prefix}/installation/fixes/{{action_id}}"): "FIX",
    }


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


def test_queue_inbox_check_uses_the_table_guard_with_its_member_team():
    """#2262: the wake route is no longer inline; the guard resolves the member's team and keeps refusals."""
    key = ("POST", f"{settings.api_v1_prefix}/agent-mail/members/{{member_id}}/queue-inbox-check")
    authority = ROUTE_AUTHORITY[key]
    assert (authority.holder, authority.targets, authority.inline, authority.refusal_audit) == (
        "agent_or_team_director", (("member", "member_id"),), False, "mail_wake",
    )
    assert [route for route, entry in ROUTE_AUTHORITY.items() if entry.refusal_audit] == [key]
