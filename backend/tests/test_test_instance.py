"""A test instance (``settings.test_instance``) is isolated from the host.

It runs no dispatch scheduler, never runs the start-up relay cleanup (which
signals every ``tmux attach-session`` on the host), and never contacts GitHub.
These tests replace the cleanup with a recorder: they never run the real one.
"""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic_settings import BaseSettings
from sqlalchemy.ext.asyncio import create_async_engine
from types import SimpleNamespace

from app import main
from app.config import Settings, settings
from app.services import github_app_auth_service, github_client
from app.services.cc_bridge import pty_relay
from app.services.github_offline import OFFLINE_MESSAGE, OfflineGithubTransport, github_http_client
from app.services.installation.runner import installation_runner
from app.services.operations_health_service import operations_health_service


@pytest.fixture
def startup_calls(monkeypatch):
    """Record the start-up actions instead of running them."""
    calls: list[str] = []

    async def no_db():
        calls.append("init_db")

    async def no_cleanup_expired(_db):
        return None

    async def scheduler_start():
        calls.append("scheduler_start")

    async def scheduler_shutdown():
        calls.append("scheduler_shutdown")

    async def close_relays():
        calls.append("close_all_relays")

    async def campaign_start():
        calls.append("campaign_start")

    async def campaign_shutdown():
        calls.append("campaign_shutdown")

    @asynccontextmanager
    async def reading_poller(name="reading"):
        calls.append(f"{name}_start")
        try:
            yield
        finally:
            calls.append(f"{name}_stop")

    monkeypatch.setattr(main, "campaign_reading_job", SimpleNamespace(poller=reading_poller), raising=False)
    monkeypatch.setattr(main, "host_levels", SimpleNamespace(running=lambda _reader: reading_poller("host")))
    monkeypatch.setattr(main, "time_away", SimpleNamespace(running=lambda: reading_poller("away")))
    # The real installation checks can ask for the host's tmux before the test ends (#3732).
    monkeypatch.setattr(main, "installation_runner_lifespan", nullcontext)
    monkeypatch.setattr(main, "init_db", no_db)
    monkeypatch.setattr(main.agent_bridge_attachment_service, "cleanup_expired", no_cleanup_expired)
    monkeypatch.setattr(main.github_dispatch_scheduler, "start", scheduler_start)
    monkeypatch.setattr(main.github_dispatch_scheduler, "shutdown", scheduler_shutdown)
    monkeypatch.setattr(main, "test_instance_campaign_poller", SimpleNamespace(
        start=campaign_start, shutdown=campaign_shutdown), raising=False)
    monkeypatch.setattr(pty_relay, "cleanup_orphaned_relays", lambda: calls.append("relay_cleanup"))
    monkeypatch.setattr(pty_relay, "close_all_relays", close_relays)
    return calls


@pytest.mark.asyncio
async def test_test_instance_skips_scheduler_and_relay_cleanup(monkeypatch, startup_calls):
    monkeypatch.setattr(settings, "test_instance", True)

    async with main.lifespan(main.app):
        pass

    assert "relay_cleanup" not in startup_calls
    assert "scheduler_start" not in startup_calls
    assert startup_calls == ["init_db", "campaign_start", "campaign_shutdown",
                             "scheduler_shutdown", "close_all_relays"]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance", [False, True])
async def test_only_a_normal_instance_watches_the_database_writes(monkeypatch, startup_calls, tmp_path, test_instance):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'watched.db'}")
    monkeypatch.setattr(main.database_writes, "_engine", engine.sync_engine)
    monkeypatch.setattr(settings, "test_instance", test_instance)

    def watches():
        return "database-writes" in {task.get_name() for task in asyncio.all_tasks()}

    async with main.lifespan(main.app):
        assert watches() is not test_instance
    assert not watches()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [False, True])
async def test_normal_instance_keeps_scheduler_and_relay_cleanup(monkeypatch, startup_calls, identity):
    monkeypatch.setattr(settings, "test_instance", False)
    monkeypatch.setattr(settings, "test_instance_root", "/tmp/synthetic-instance" if identity else "")
    monkeypatch.setattr(settings, "test_instance_token", "synthetic-test-token" if identity else "")
    checks = AsyncMock()
    monkeypatch.setattr(installation_runner, "refresh", checks)

    async with main.lifespan(main.app):
        await asyncio.sleep(0)  # A real runner would start its checks in this turn (#3732).

    checks.assert_not_called()
    assert startup_calls == [
        # The host is read before the scheduler can start new work.
        "init_db", "away_start", "host_start", "scheduler_start", "relay_cleanup", "reading_start", "reading_stop",
        "host_stop", "away_stop",
        "scheduler_shutdown", "close_all_relays",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance", [False, True], ids=["normal", "test-instance"])
@pytest.mark.parametrize("failure", ["startup", "running", "shutdown"])
async def test_lifespan_cleans_up_on_failure(monkeypatch, startup_calls, test_instance, failure):
    monkeypatch.setattr(settings, "test_instance", test_instance)
    service = main.github_rate_limit_service
    previous_observer = service.window_observer

    async def close_history():
        assert service.window_observer is previous_observer
        startup_calls.append("history_close")

    async def dispose_engine():
        startup_calls.append("engine_dispose")

    history = SimpleNamespace(install_on_startup=nullcontext, marker_id=1, observe=object(), close=close_history)
    monkeypatch.setattr(main, "GithubRateLimitHistory", lambda _: history)
    monkeypatch.setattr(main, "engine", SimpleNamespace(dispose=dispose_engine))

    if failure == "startup":
        if test_instance:
            start = main.test_instance_campaign_poller.start

            async def fail_start():
                await start()
                raise RuntimeError("fixture startup")

            monkeypatch.setattr(main.test_instance_campaign_poller, "start", fail_start)
        else:
            def fail_relay_cleanup():
                startup_calls.append("relay_cleanup")
                raise RuntimeError("fixture startup")

            monkeypatch.setattr(pty_relay, "cleanup_orphaned_relays", fail_relay_cleanup)
    elif failure == "shutdown":
        shutdown = main.github_dispatch_scheduler.shutdown

        async def fail_shutdown():
            await shutdown()
            raise RuntimeError("fixture shutdown")

        monkeypatch.setattr(main.github_dispatch_scheduler, "shutdown", fail_shutdown)

    with pytest.raises(RuntimeError, match=f"fixture {failure}"):
        async with main.lifespan(main.app):
            assert service.window_observer is history.observe
            if failure == "running":
                raise RuntimeError("fixture running")

    reading = not test_instance and failure != "startup"
    started = ["campaign_start"] if test_instance else ["away_start", "host_start", "scheduler_start", "relay_cleanup"]
    started += ["reading_start"] if reading else []
    stopped = (["reading_stop"] if reading else []) + (
        ["campaign_shutdown"] if test_instance else ["host_stop", "away_stop"]) + [
        "scheduler_shutdown", "close_all_relays", "history_close", "engine_dispose",
    ]
    assert startup_calls == ["init_db", *started, *stopped]
    assert service.window_observer is previous_observer


def _settings_from_environment() -> Settings:
    # The root conftest builds Settings() from defaults only. The instance
    # script sets TEST_INSTANCE in the environment, so read it the real way.
    built = Settings.__new__(Settings)
    BaseSettings.__init__(built, _env_file=None)
    return built


def test_test_instance_setting_reads_the_environment(monkeypatch):
    monkeypatch.setenv("TEST_INSTANCE", "1")
    assert _settings_from_environment().test_instance is True
    monkeypatch.delenv("TEST_INSTANCE")
    assert _settings_from_environment().test_instance is False


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_offline_transport_refuses_every_request_without_a_socket():
    client = github_http_client("https://api.github.com", Settings(_env_file=None, test_instance=True))
    async with client:
        assert isinstance(client._transport, OfflineGithubTransport)
        with pytest.raises(httpx.ConnectError, match=OFFLINE_MESSAGE):
            await client.get("/repos/example-org/sample-app")


def test_normal_instance_uses_the_network_transport():
    client = github_http_client("https://api.github.com", Settings(_env_file=None, test_instance=False))
    assert not isinstance(client._transport, OfflineGithubTransport)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_github_client_is_offline_on_a_test_instance(monkeypatch):
    monkeypatch.setattr(settings, "test_instance", True)
    client = github_client.GithubClient(token="")
    http = client._client()
    async with http:
        assert isinstance(http._transport, OfflineGithubTransport)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_github_app_auth_is_offline_on_a_test_instance():
    service = github_app_auth_service.GithubAppAuthService(
        config=Settings(_env_file=None, test_instance=True)
    )
    http = service._client()
    async with http:
        assert isinstance(http._transport, OfflineGithubTransport)


@pytest.mark.asyncio
async def test_health_reports_the_run_identity_only_on_a_test_instance(monkeypatch):
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(settings, "test_instance_root", "/tmp/deck-e2e.synthetic")
    monkeypatch.setattr(settings, "test_instance_token", "synthetic-run-token-0001")
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/health")).json()
    assert body["test_instance"] == {
        "root": "/tmp/deck-e2e.synthetic", "token": "synthetic-run-token-0001",
    }


@pytest.mark.asyncio
async def test_health_is_unchanged_on_a_normal_installation(monkeypatch):
    monkeypatch.setattr(settings, "test_instance", False)
    monkeypatch.setattr(settings, "test_instance_root", "/tmp/deck-e2e.synthetic")
    monkeypatch.setattr(settings, "test_instance_token", "synthetic-run-token-0001")
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/health")).json()
    assert body == {"status": "running"}


@pytest.mark.asyncio
@pytest.mark.parametrize("test_instance", [False, True])
async def test_health_tells_only_that_the_controller_runs(monkeypatch, test_instance):
    monkeypatch.setattr(settings, "test_instance", test_instance)
    monkeypatch.setattr(settings, "test_instance_root", "/tmp/deck-e2e.synthetic")
    monkeypatch.setattr(settings, "test_instance_token", "synthetic-run-token-0001")

    async def unexpected_health():
        pytest.fail("Public liveness should not read operations diagnostics ")

    monkeypatch.setattr(operations_health_service, "health", unexpected_health)
    response = await main.health()
    expected = {"status": "running"}
    if test_instance:
        expected["test_instance"] = {
            "root": "/tmp/deck-e2e.synthetic", "token": "synthetic-run-token-0001",
        }
    assert response == expected


@pytest.mark.invariant
def test_run_identity_settings_stay_out_of_repr():
    configured = Settings(_env_file=None, test_instance_root="/tmp/x", test_instance_token="secret-token")
    assert "secret-token" not in repr(configured)
    assert "/tmp/x" not in repr(configured)
