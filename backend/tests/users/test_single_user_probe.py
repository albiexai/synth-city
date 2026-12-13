"""The live read-only probe (v4.5 S1-a2, #2077), run against the ASGI app with fake keys only."""

import asyncio
import importlib.util
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "single-user-probe.py"
_CONFIGURED_KEY = "single-user-probe-fake-configured-key"


def _load_probe():
    spec = importlib.util.spec_from_file_location("single_user_probe", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe()


@contextmanager
def _record_external_effects(calls: list):
    # tmux, git and provider CLIs all start through subprocess; outbound HTTP goes through the httpx transports.
    def effect(name):
        def refuse(*_args, **_kwargs):
            calls.append(name)
            raise OSError(f"probe test refused {name}")
        return refuse

    with (
        patch.object(subprocess, "Popen", effect("subprocess")),
        patch.object(httpx.HTTPTransport, "handle_request", effect("httpx")),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", effect("httpx")),
    ):
        yield


async def _row_counts(engine) -> dict[str, int]:
    """Rows in every table that exists in this database (the app's own test database may lack some)."""
    from app.database import Base

    async with engine.connect() as conn:
        present = set((await conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))).scalars())
        return {table.name: (await conn.execute(select(func.count()).select_from(table))).scalar_one()
                for table in Base.metadata.sorted_tables if table.name in present}


async def _run(tmp_path, configured_key: str) -> dict:
    """One probe run with an isolated database; returns its output (or refusal), requests and external calls."""
    from app.config import settings
    from app.database import Base, engine as app_engine, get_db
    from app.main import app
    from app.models.database import AgentTeamPreset

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'probe.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    sent, calls, timeouts, credentials = [], [], [], []

    async def isolated_db():
        async with sessions() as session:
            yield session

    async def remember(request: httpx.Request):
        sent.append((request.method, request.url.path, request.headers.get(probe.OPERATOR_HEADER), request.content))
        timeouts.append((request.url.path, request.extensions.get("timeout")))
        credentials.extend(request.headers.get(name) for name in ("authorization", "cookie", "proxy-authorization"))

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            db.add(AgentTeamPreset(name="Probe fixture team"))
            await db.commit()
        before = (await _row_counts(engine), await _row_counts(app_engine))
        with (
            patch.object(settings, "operator_token", configured_key),
            patch.dict(app.dependency_overrides, {get_db: isolated_db}),
            _record_external_effects(calls),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                         event_hooks={"request": [remember]}) as client:
                try:
                    output, refusal = await probe.run_probe(client), None
                except probe.ProbeRefused as error:
                    output, refusal = None, str(error)
        after = (await _row_counts(engine), await _row_counts(app_engine))
    finally:
        await engine.dispose()
    return {"output": output, "refusal": refusal, "sent": sent, "calls": calls, "timeouts": timeouts,
            "credentials": credentials,
            "before": before, "after": after}


@pytest.mark.asyncio
async def test_probe_changes_no_rows(tmp_path):
    run = await _run(tmp_path, _CONFIGURED_KEY)

    assert run["refusal"] is None and run["calls"] == []
    assert run["after"] == run["before"]
    results = run["output"]["results"]
    reads = [row for row in results if (row["method"], row["path"]) in probe.READ_ALLOWLIST]
    assert len(reads) == len(probe.READ_ALLOWLIST) and run["output"]["coverage"].startswith(f"{len(reads)} of ")
    assert all(row["status"] >= 400 for row in results if row not in reads)  # every write was refused


@pytest.mark.asyncio
async def test_probe_never_sends_a_valid_key(tmp_path):
    run = await _run(tmp_path, _CONFIGURED_KEY)

    assert {key for _method, _path, key, _body in run["sent"]} == {None, probe.WRONG_KEY}
    assert set(run["credentials"]) == {None}  # no Authorization or Cookie on any request (V1 on #2120)
    assert all(body == b"" for *_rest, body in run["sent"])  # no request body, ever


@pytest.mark.asyncio
async def test_probe_output_has_no_secrets(tmp_path):
    run = await _run(tmp_path, _CONFIGURED_KEY)

    text = json.dumps(run["output"])
    assert _CONFIGURED_KEY not in text
    assert {tuple(sorted(row)) for row in run["output"]["results"]} == {
        ("credential", "detail_code", "method", "path", "status")}  # status and detail code only, no bodies


@pytest.mark.asyncio
async def test_probe_aborts_without_configured_key(tmp_path):
    run = await _run(tmp_path, "")

    assert run["output"] is None and "503 operator_token_unconfigured" in run["refusal"]
    assert [(method, path) for method, path, *_rest in run["sent"]] == [probe.PREFLIGHT]  # no write call


@pytest.mark.asyncio
async def test_probe_skips_unprobed_holders(tmp_path):
    run = await _run(tmp_path, _CONFIGURED_KEY)
    authority = probe.load_route_authority()

    never = {probe.concrete(path, frozenset(p for kind, p in entry.targets if kind in {"pane", "pane_session"}))
             for (method, path), entry in authority.items()
             if entry.inline or entry.holder not in probe.PROBED_HOLDERS or probe.excluded(path)}
    requested = {path for _method, path, *_rest in run["sent"]}
    assert never and not never & requested
    skipped = {(row["method"], row["path"]): row["reason"] for row in run["output"]["skipped"]}
    assert {"skipped: not allowlisted", "skipped: holder open is never probed"} <= set(skipped.values())
    assert skipped[("GET", "/api/v1/health")] == "skipped: excluded: the health read sweeps findings"


@pytest.mark.asyncio
async def test_probe_uses_the_safe_pane_target(tmp_path):
    """R1: a pane parameter gets a name no pane can have, never 0, which can be a real tmux session (V2 on #2120)."""
    run = await _run(tmp_path, _CONFIGURED_KEY)
    sent = {(method, path) for method, path, *_rest in run["sent"]}

    checked = set()
    for (method, path), entry in probe.load_route_authority().items():
        panes = {parameter for kind, parameter in entry.targets if kind in {"pane", "pane_session"}}
        if not panes or entry.inline or entry.holder not in probe.PROBED_HOLDERS or probe.excluded(path):
            continue
        safe = re.sub(r"\{([^}:]+)(?::[^}]*)?\}",
                      lambda match: "__probe_no_such_pane__" if match.group(1) in panes else "0", path)
        assert (method, safe) in sent, (method, path)
        assert (method, safe.replace("__probe_no_such_pane__", "0")) not in sent, (method, path)
        checked.add((method, path))
    assert {("DELETE", "/api/v1/cc-bridge/sessions/{target}"),
            ("DELETE", "/api/v1/agent-bridge/sessions/{target}")} <= checked


@pytest.mark.asyncio
async def test_probe_requests_carry_a_ten_second_timeout(tmp_path):
    """R1: every request, the preflight and the schema read included, has a 10 s timeout (V2 on #2120)."""
    run = await _run(tmp_path, _CONFIGURED_KEY)

    paths = {path for path, _timeout in run["timeouts"]}
    assert {probe.PREFLIGHT[1], "/openapi.json"} <= paths
    assert all(timeout == {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}
               for _path, timeout in run["timeouts"]), {path for path, timeout in run["timeouts"]
                                                        if timeout != {"connect": 10.0, "read": 10.0,
                                                                       "write": 10.0, "pool": 10.0}}


def test_read_allowlist_entries_are_real_gets():
    from app.api.v1.route_authority import ROUTE_AUTHORITY, iter_route_contexts
    from app.api.v1.router import router
    from app.config import settings

    mounted = {("GET", settings.api_v1_prefix + route.path_format) for route in iter_route_contexts(router.routes)
               if isinstance(getattr(route, "original_route", route), APIRoute) and "GET" in route.methods}
    assert probe.READ_ALLOWLIST <= mounted
    assert not any(probe.excluded(path) for _method, path in probe.READ_ALLOWLIST)
    assert not probe.READ_ALLOWLIST & ROUTE_AUTHORITY.keys()


def test_probe_refuses_remote_url():
    for url in ("http://example.com", "http://10.0.0.1:8000", "ftp://127.0.0.1"):
        with pytest.raises(probe.ProbeRefused):
            probe.check_base_url(url, allow_remote=False)
    for url in ("http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000"):
        probe.check_base_url(url, allow_remote=False)
    probe.check_base_url("http://example.com", allow_remote=True)
    assert probe.main(["--base-url", "http://example.com"]) == 2  # refused before any connection


def _fake_server(seen: list, *, preflight_detail="operator_token_required", route_detail="operator_token_required"):
    """A stand-in server: it answers the preflight with a cookie and every other call with a refusal."""
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == probe.PREFLIGHT[1]:
            return httpx.Response(401, json={"detail": preflight_detail},
                                  headers={"set-cookie": "session=fake-session-cookie; Path=/"})
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json={"paths": {"/api/v1/factory/overview": {"get": {}}}})
        return httpx.Response(401, json={"detail": route_detail})
    return httpx.MockTransport(handle)


_FAKE_TABLE_ROUTE = ("POST", "/api/v1/probe-fixture/{preset_id}")


def _fake_table():
    from app.api.v1.route_authority import Authority

    return {_FAKE_TABLE_ROUTE: Authority("admin", (("preset", "preset_id"),))}


@pytest.mark.asyncio
async def test_probe_sends_no_implicit_credentials():
    """V1 on #2120: no URL credentials, client auth or response cookie ever reaches a request."""
    for url in ("http://user:secret@127.0.0.1:8000", "http://user@localhost:8000"):
        for allow_remote in (False, True):
            with pytest.raises(probe.ProbeRefused):
                probe.check_base_url(url, allow_remote=allow_remote)
    for client_options in ({"base_url": "http://user:secret@localhost"},
                           {"base_url": "http://localhost", "auth": ("user", "secret")},
                           {"base_url": "http://localhost", "headers": {"Cookie": "session=fake"}}):
        seen = []
        async with httpx.AsyncClient(transport=_fake_server(seen), **client_options) as client:
            with pytest.raises(probe.ProbeRefused):
                await probe.run_probe(client, _fake_table())
        assert seen == []  # refused before the preflight

    seen = []
    async with httpx.AsyncClient(transport=_fake_server(seen), base_url="http://localhost") as client:
        await probe.run_probe(client, _fake_table())
    assert len(seen) == 5  # preflight, schema, one read, the write twice
    assert all("cookie" not in request.headers and "authorization" not in request.headers for request in seen)


def test_probe_output_keeps_codes_only(capsys):
    """V1 on #2120: a server-written sentence never reaches the JSON results or the CLI refusal."""
    marker = "PRIVATE-PROBE-MARKER-7f3a"
    shaped = "private_probe_marker_7f3a"  # looks like a machine code but is not a public one (V1 on #2120)

    async def run(detail):
        async with httpx.AsyncClient(transport=_fake_server([], route_detail=detail),
                                     base_url="http://localhost") as client:
            return await probe.run_probe(client, _fake_table())

    for detail in (f"{marker} leaked a sentence", shaped):
        output = asyncio.run(run(detail))
        assert marker not in json.dumps(output) and shaped not in json.dumps(output)
        assert {row["detail_code"] for row in output["results"]} == {None}
        assert output["preflight"]["detail_code"] == "operator_token_required"  # a recognised code survives

    made, real_client = [], httpx.AsyncClient
    for detail in (f"{marker} refused", shaped):
        def client_factory(**options):
            made.append(options)
            return real_client(transport=_fake_server([], preflight_detail=detail), **options)

        with patch.object(probe.httpx, "AsyncClient", client_factory):
            assert probe.main(["--base-url", "http://127.0.0.1:8000"]) == 2
        printed = capsys.readouterr()
        assert marker not in printed.out + printed.err and shaped not in printed.out + printed.err
        assert "401 None" in printed.err
    assert made and all(options["trust_env"] is False for options in made)  # no .netrc or proxy credentials


def test_probe_loads_the_table_without_settings(tmp_path):
    """Loading the route table must not build the settings (they read the operator key) or touch the database."""
    code = ("import importlib.util, sys; "
            f"spec = importlib.util.spec_from_file_location('p', {str(SCRIPT)!r}); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); table = m.load_route_authority(); "
            "print(len(table), 'app.database' in sys.modules, hasattr(sys.modules['app.config'], 'Settings'))")
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})

    assert result.returncode == 0, result.stderr
    count, database, settings_class = result.stdout.split()
    assert int(count) > 0 and (database, settings_class) == ("False", "False")
