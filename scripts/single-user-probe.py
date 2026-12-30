#!/usr/bin/env python3
"""Live read-only probe of route authority (v4.5 S1-a2, #2077).

Plan: docs/superpowers/plans/2026-12-04-multi-user-step1-users-roles.md, Task 1 Step 4b as restricted by R1, and the
Supervisor's read-set decision of 2026-12-06 on #2077 (an explicit READ_ALLOWLIST).

    python3 scripts/single-user-probe.py --base-url URL [--out FILE] [--allow-remote]

It sends no credential or the fixed wrong key below, never a request body, and never reads or sends a real key. It
keeps only each response's status and ``detail`` code. It does not import the application: the write routes come from
``ROUTE_AUTHORITY`` (loaded without the settings, which would read the operator key) and the GET routes from the
server's own ``/openapi.json``.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import re
import sys
import types
from pathlib import Path
from urllib.parse import urlsplit

import httpx

BACKEND = Path(__file__).resolve().parents[1] / "backend"
API_PREFIX = "/api/v1"
OPERATOR_HEADER = "X-Synth-City-Operator-Token"
WRONG_KEY = "probe-wrong-key-not-a-secret"
PANE_TARGET = "__probe_no_such_pane__"
TIMEOUT_SECONDS = 10.0
PREFLIGHT = ("GET", f"{API_PREFIX}/factory/audit-events")
PREFLIGHT_EXPECTED = (401, "operator_token_required")

# R1: write routes are probed only for these holders, and "settings" only after the preflight (the probe never
# continues without it). "open", "agent" and inline entries are never probed.
PROBED_HOLDERS = frozenset({"admin", "team_director", "any_user", "agent_or_team_director", "settings"})

# R1: excluded by name, for writes and reads alike. A pattern ending in "/*" covers everything below it.
EXCLUDED = (
    (f"{API_PREFIX}/agent-mail/members/{{member_id}}/queue-inbox-check", "a refusal writes a mail_wake_attempts row"),
    ("/health", "the health read sweeps findings"),
    (f"{API_PREFIX}/health", "the health read sweeps findings"),
    (f"{API_PREFIX}/mcp/registry/*", "outbound calls to the MCP registry"),
    (f"{API_PREFIX}/agents/skills/registry", "outbound calls to the skills registry"),
    (f"{API_PREFIX}/statusline/check-nodejs", "spawns a process"),
    (f"{API_PREFIX}/usage/*", "a heavy scan"),
)

# Supervisor decision (2026-12-06): an explicit allowlist, not "every GET minus exclusions". Each handler was read at
# the commit this file was added in, with its dependencies and the services it calls: none commits, sweeps findings,
# or calls tmux, subprocess, a provider CLI, GitHub or any outbound HTTP. Every other GET is skipped. Add a route only
# after reading its handler the same way.
READ_ALLOWLIST = frozenset({
    ("GET", f"{API_PREFIX}/factory/audit-events"),  # require_operator: refused before the handler
    ("GET", f"{API_PREFIX}/factory/context-keys"),  # require_operator: refused before the handler
    ("GET", f"{API_PREFIX}/factory/overview"),  # projections.overview: database reads and the scheduler's state
    ("GET", f"{API_PREFIX}/factory/work-items/{{item_id}}"),  # 0 is refused (422); projections.work_detail reads
    ("GET", f"{API_PREFIX}/factory/milestone-states"),  # milestone_state_service: database reads
    ("GET", f"{API_PREFIX}/factory/repositories"),  # projections.repositories: database reads
    ("GET", f"{API_PREFIX}/factory/repositories/{{scope_id}}"),  # 0 is refused (422)
    ("GET", f"{API_PREFIX}/factory/campaigns"),  # campaign list: database and the in-process snapshot cache
    ("GET", f"{API_PREFIX}/agent-teams/presets"),  # agent_team_service.list_presets: database reads
    ("GET", f"{API_PREFIX}/agent-teams/presets/{{preset_id}}"),  # agent_team_service.get_preset: database reads
})

_PARAMETER = re.compile(r"\{([^}:]+)(?::[^}]*)?\}")
# The public detail codes the probe may record: the plan's refusal codes (Global Constraints and step 1's guards) and
# the factory read codes of the allowlisted routes. Any other detail, even one shaped like a code, is dropped.
KNOWN_DETAIL_CODES = frozenset({
    "operator_token_unconfigured", "operator_token_required", "operator_token_invalid",
    "director_action_not_via_mail", "director_confirmation_required", "admin_required", "not_team_director",
    "invalid_filter", "resource_not_found",
})
# Headers that would carry a credential the probe must never send, explicitly or by default.
_CREDENTIAL_HEADERS = ("authorization", "cookie", "proxy-authorization")


class ProbeRefused(Exception):
    """The probe stops before sending anything that could change state."""


def load_route_authority():
    """``ROUTE_AUTHORITY`` without building the application settings, which read the operator key."""
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    if "app.config" not in sys.modules:
        stand_in = types.ModuleType("app.config")
        stand_in.settings = types.SimpleNamespace(api_v1_prefix=API_PREFIX)
        sys.modules["app.config"] = stand_in
    from app.api.v1.route_authority import ROUTE_AUTHORITY

    return ROUTE_AUTHORITY


def excluded(path: str) -> str | None:
    for pattern, reason in EXCLUDED:
        if path == pattern or (pattern.endswith("/*") and path.startswith(pattern[:-1])):
            return reason
    return None


def concrete(path: str, pane_parameters: frozenset[str] = frozenset()) -> str:
    """Fill path parameters with values no real target has: 0, or a pane name that cannot exist."""
    return _PARAMETER.sub(lambda match: PANE_TARGET if match.group(1) in pane_parameters else "0", path)


def check_base_url(base_url: str, allow_remote: bool) -> None:
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ProbeRefused("the base URL must be http(s)://host[:port]")
    if parts.username is not None or parts.password is not None:
        raise ProbeRefused("the base URL must not carry credentials")
    if allow_remote:
        return
    host = parts.hostname
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        raise ProbeRefused(f"{host} is not a loopback address; pass --allow-remote to probe it")


def require_clean_client(client: httpx.AsyncClient) -> None:
    """Refuse a client that would add a credential to the probe's requests on its own."""
    if client.auth is not None or client.base_url.userinfo:
        raise ProbeRefused("the HTTP client must carry no authentication")
    if any(name.lower() in _CREDENTIAL_HEADERS or name.lower().startswith("x-synth-city-") for name in client.headers):
        raise ProbeRefused("the HTTP client must carry no credential headers")


def detail_code(detail) -> str | None:
    if isinstance(detail, dict):
        detail = detail.get("code")
    return detail if isinstance(detail, str) and detail in KNOWN_DETAIL_CODES else None


async def _get(client: httpx.AsyncClient, method: str, url: str, headers: dict) -> httpx.Response:
    client.cookies.clear()  # a cookie set by an earlier response never rides on the next request
    return await client.request(method, url, headers=headers, timeout=TIMEOUT_SECONDS)


async def _call(client: httpx.AsyncClient, method: str, url: str, key: str | None) -> tuple[int, str | None]:
    response = await _get(client, method, url, {OPERATOR_HEADER: key} if key is not None else {})
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return response.status_code, detail_code(detail)


async def run_probe(client: httpx.AsyncClient, route_authority=None) -> dict:
    """Probe the server behind ``client``; raise ProbeRefused when the preflight does not prove a configured key."""
    require_clean_client(client)
    preflight = await _call(client, *PREFLIGHT, None)
    if preflight != PREFLIGHT_EXPECTED:
        raise ProbeRefused(f"preflight {PREFLIGHT[1]} answered {preflight[0]} {preflight[1]}; "
                           f"expected {PREFLIGHT_EXPECTED[0]} {PREFLIGHT_EXPECTED[1]} (an operator key must be configured)")
    route_authority = load_route_authority() if route_authority is None else route_authority
    results, skipped = [], []

    def skip(method: str, path: str, reason: str) -> None:
        skipped.append({"method": method, "path": path, "reason": reason})

    async def record(method: str, path: str, url: str, keys: tuple[str | None, ...]) -> None:
        for key in keys:
            status, detail_code = await _call(client, method, url, key)
            results.append({"method": method, "path": path, "credential": "none" if key is None else "wrong",
                            "status": status, "detail_code": detail_code})

    schema = (await _get(client, "GET", "/openapi.json", {})).json()
    gets = sorted(path for path, operations in schema.get("paths", {}).items()
                  if "get" in operations and ("GET", path) not in route_authority
                  and (path.startswith(f"{API_PREFIX}/") or path == "/health"))
    probed = 0
    for path in gets:
        if reason := excluded(path):
            skip("GET", path, f"skipped: excluded: {reason}")
        elif ("GET", path) not in READ_ALLOWLIST:
            skip("GET", path, "skipped: not allowlisted")
        else:
            await record("GET", path, concrete(path), (None,))
            probed += 1

    for (method, path), authority in sorted(route_authority.items()):
        if method == "WEBSOCKET" or authority.inline:
            skip(method, path, "skipped: inline or WebSocket authority")
        elif authority.holder not in PROBED_HOLDERS:
            skip(method, path, f"skipped: holder {authority.holder} is never probed")
        elif reason := excluded(path):
            skip(method, path, f"skipped: excluded: {reason}")
        else:
            panes = frozenset(parameter for kind, parameter in authority.targets if kind in {"pane", "pane_session"})
            await record(method, path, concrete(path, panes), (None, WRONG_KEY))

    return {
        "preflight": {"method": PREFLIGHT[0], "path": PREFLIGHT[1], "status": preflight[0], "detail_code": preflight[1]},
        "coverage": f"{probed} of {len(gets)} GET routes probed",
        "results": sorted(results, key=lambda row: (row["path"], row["method"], row["credential"])),
        "skipped": sorted(skipped, key=lambda row: (row["path"], row["method"])),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe route authority without changing state.")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--allow-remote", action="store_true")
    args = parser.parse_args(argv)

    async def probe() -> dict:
        # trust_env=False: no .netrc credentials or proxy settings from the environment.
        async with httpx.AsyncClient(base_url=args.base_url, follow_redirects=False, trust_env=False) as client:
            return await run_probe(client)

    try:
        check_base_url(args.base_url, args.allow_remote)
        output = asyncio.run(probe())
    except ProbeRefused as refusal:
        print(f"single-user-probe: refused: {refusal}", file=sys.stderr)
        return 2
    text = json.dumps(output, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    print(f"single-user-probe: {output['coverage']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
