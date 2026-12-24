"""signin.local_not_public (v4.7 SI-A15): does the public address accept local sign-in?"""
import asyncio
import json
from datetime import UTC, datetime

import httpcore
import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cli import doctor
from app.config import settings
from app.models.database import FactoryInstance
from app.services.installation import checks
from app.services.installation.checks import local_signin
from app.services.installation.engine import CheckContext, run_checks
from app.services.installation.layout import InstallationLayout, LayoutResult
from app.services.instance_identity import install_factory_instance, read_factory_instance_id
from tests.auth_clients import gated_app

CHECK = "signin.local_not_public"
ADDRESS = "https://factory.invalid/deck"
OTHER_FACTORY = "00000000-0000-4000-8000-000000000001"
HIDDEN = "The public address accepts local sign-in. Make the proxy forward the original address."
NOT_SEEN = "This check cannot see whether the proxy forwards the original address"


class Body(httpx.AsyncByteStream):
    def __init__(self, *chunks, delay=0):
        self.chunks, self.delay = chunks, delay

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(self.delay)
            yield chunk


@pytest_asyncio.fixture
async def factory(tmp_path, monkeypatch):
    """A factory with required sign-in and a public address: its check context and its instance id."""
    monkeypatch.setattr(settings, "signin_required", True)
    monkeypatch.setattr(settings, "synth_city_public_url", ADDRESS + "/")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'factory.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(FactoryInstance.__table__.create)
        await install_factory_instance(connection)
    sessions = async_sessionmaker(engine)
    layout = InstallationLayout(
        mode="quick_start", controller_user="controller", agent_user="agent", shared_group=None,
        install_root=tmp_path, state_dir=tmp_path, work_root=tmp_path,
        controller_unit=None, tmux_unit=None, wsl=False,
    )
    async with sessions() as db:
        instance_id = str(await read_factory_instance_id(db))
    layout_result = LayoutResult(layout, "derived", None, [])
    yield CheckContext(layout_result, settings, datetime.now(UTC), sessions, True), instance_id
    await engine.dispose()


@pytest.fixture
def public_endpoint(monkeypatch):
    """Put ``answer(request)`` behind every address. The check's own client and its settings stay real."""
    calls = []

    def serve(answer):
        async def handle(transport, request):
            calls.append((request, transport._pool))
            response = answer(request)
            return await response if asyncio.iscoroutine(response) else response

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
        return calls

    return serve


def status(code=200, **fields):
    body = Body(json.dumps(fields).encode())
    return httpx.Response(code, stream=body, headers={"Location": "https://elsewhere.invalid/"})


def unreachable():
    raise httpx.ConnectError("fake unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "state"), [
    pytest.param(lambda own: status(instance_id=own, local_signin_available=True), "warn", id="hidden-proxy"),
    pytest.param(lambda own: status(instance_id=own), "unknown", id="no-answer-about-local"),
    pytest.param(lambda own: status(instance_id=OTHER_FACTORY, local_signin_available=True), "unknown", id="other"),
    pytest.param(lambda own: status(302, instance_id=own, local_signin_available=True), "unknown", id="redirect"),
    pytest.param(lambda own: status(503, instance_id=own, local_signin_available=True), "unknown", id="error"),
    pytest.param(lambda own: httpx.Response(200, stream=Body(b"<html>private page</html>")), "unknown", id="not-json"),
    pytest.param(lambda own: httpx.Response(200, stream=Body(b"[]")), "unknown", id="not-an-object"),
    pytest.param(lambda own: unreachable(), "unknown", id="unreachable"),
])
async def test_the_public_address_must_not_accept_local_sign_in(factory, public_endpoint, answer, state):
    context, own = factory
    calls = public_endpoint(lambda request: answer(own))

    [result] = await run_checks(context, ids={CHECK})

    assert (result.state, result.severity) == (state, "recommended")
    assert (result.summary == HIDDEN) is (state == "warn")
    assert result.observation_failed is (state == "unknown")
    assert [str(request.url) for request, _ in calls] == [f"{ADDRESS}/api/v1/auth/status"]
    for private in (own, OTHER_FACTORY, "private page", "elsewhere.invalid"):
        assert private not in result.model_dump_json()


@pytest.mark.asyncio
async def test_no_local_sign_in_for_this_request_says_nothing_about_the_proxy(factory, public_endpoint):
    context, own = factory
    calls = public_endpoint(lambda request: status(instance_id=own, local_signin_available=False))

    [result] = await run_checks(context, ids={CHECK})

    assert (result.state, result.summary, result.observation_failed) == ("unknown", NOT_SEEN, False)
    assert "X-Forwarded-For" in result.fix.text
    assert [(str(request.url), request.headers["host"]) for request, _ in calls] == [
        (f"{ADDRESS}/api/v1/auth/status", "factory.invalid")]


@pytest.mark.asyncio
async def test_the_request_carries_no_credential_and_uses_no_inherited_proxy(
    factory, public_endpoint, monkeypatch, tmp_path,
):
    context, own = factory
    (tmp_path / "netrc").write_text("machine factory.invalid login fake-login password fake-password\n")
    monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))
    monkeypatch.setenv("HTTPS_PROXY", "http://fake-login:fake-password@proxy.invalid:3128")
    monkeypatch.setattr(settings, "operator_token", "fake-operator-key")
    calls = public_endpoint(lambda request: status(instance_id=own, local_signin_available=False))

    [result] = await run_checks(context, ids={CHECK})

    [(request, pool)] = calls
    assert result.summary == NOT_SEEN
    assert set(request.headers) == {"host", "accept", "accept-encoding", "connection", "user-agent"}
    assert (request.method, request.content) == ("GET", b"")
    assert not isinstance(pool, httpcore.AsyncHTTPProxy)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["slow answer", "slow body", "large body"])
async def test_a_slow_or_endless_answer_is_unknown(factory, public_endpoint, monkeypatch, kind):
    context, own = factory
    # Without its limit, the check would read a complete answer that warns.
    whole = json.dumps({"instance_id": own, "local_signin_available": True}).encode()
    if kind != "large body":
        monkeypatch.setattr(local_signin, "TIME_LIMIT_SECONDS", 0.05)

    async def answer(request):
        if kind == "slow answer":
            await asyncio.sleep(1)
        padding = [b" " * 1024] * 100 if kind == "large body" else []
        return httpx.Response(200, stream=Body(whole, *padding, delay=1 if kind == "slow body" else 0))

    public_endpoint(answer)
    [result] = await asyncio.wait_for(run_checks(context, ids={CHECK}), 10)

    assert result.state == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(("proxy_headers", "summary"), [
    pytest.param({"Host": "localhost:8000"}, HIDDEN, id="proxy-hides-itself"),
    pytest.param({"Host": "factory.invalid"}, NOT_SEEN, id="keeps-the-public-host"),
    pytest.param({"Host": "localhost:8000", "X-Forwarded-For": "192.0.2.7"}, NOT_SEEN, id="forwards-the-address"),
])
async def test_the_real_status_route_behind_a_proxy_on_this_computer(factory, public_endpoint, proxy_headers, summary):
    context, _ = factory
    with gated_app(context.session_factory) as app:
        controller = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))

        async def proxy(request):
            async with httpx.AsyncClient(transport=controller, base_url="http://localhost:8000") as client:
                answer = await client.get("/api/v1/auth/status", headers=proxy_headers)
            return httpx.Response(answer.status_code, stream=Body(answer.content))

        public_endpoint(proxy)
        [result] = await run_checks(context, ids={CHECK})

    assert result.summary == summary


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"signin_required": False}, {"synth_city_public_url": ""}, {"synth_city_public_url": "http://factory.invalid"},
])
async def test_no_row_and_no_request_without_the_switch_or_a_public_address(factory, public_endpoint, change):
    context, _ = factory
    context.settings = settings.model_copy(update=change)
    calls = public_endpoint(lambda request: unreachable())

    assert (await run_checks(context, ids={CHECK}), calls) == ([], [])


def test_doctor_lists_the_check(monkeypatch, tmp_path, capsys, public_endpoint):
    monkeypatch.setattr(settings, "signin_required", True)
    monkeypatch.setattr(settings, "synth_city_public_url", ADDRESS)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path / 'absent.db'}")
    monkeypatch.setattr("app.services.installation.layout.DEDICATED_LAYOUT_PATH", tmp_path / "absent.toml")
    calls = public_endpoint(lambda request: unreachable())
    others = checks.EXPECTED_CHECK_IDS - {CHECK}

    doctor.main(["--json"], registry=[check for check in checks.registered_checks() if check.id == CHECK])

    report = json.loads(capsys.readouterr().out)
    assert [(row["id"], row["state"]) for row in report["results"]] == [(CHECK, "unknown")]
    assert set(report["missing_check_ids"]) == others
    assert calls == []  # Without this factory's id there is nothing to compare.
