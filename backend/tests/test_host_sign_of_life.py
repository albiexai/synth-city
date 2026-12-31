"""No real network calls or callback secrets are used in these tests."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, nullcontext
from importlib import import_module
from types import SimpleNamespace
from ipaddress import ip_address
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app.services import host_sign_of_life as sign
from tests.auth_clients import admin, gated_app
from tests.test_test_instance import startup_calls  # noqa: F401
from tests.users.test_users_api import user_store  # noqa: F401

pytestmark = pytest.mark.asyncio
URL = "https://monitor.example:8443/synthetic-token?test=1"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


@pytest_asyncio.fixture
async def network(monkeypatch):
    resolver = AsyncMock(return_value=[ip_address("10.20.30.40")])
    local = AsyncMock(return_value={ip_address("192.168.10.20"), ip_address("fd12::20")})
    reader = asyncio.StreamReader()
    reader.feed_data(OK)
    reader.feed_eof()
    writer = Mock()
    writer.drain = AsyncMock()
    connect = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(sign, "_resolve", resolver)
    monkeypatch.setattr(sign, "_local_addresses", local)
    monkeypatch.setattr(sign.asyncio, "open_connection", connect)
    return resolver, local, connect, writer


@pytest.mark.parametrize("url", ["http://monitor.example", "https://", "https://u:p@monitor.example",
                                  "https://monitor.example/\r\nX: y", "https://monitor.example#secret",
                                  "https://[fe80::1%25eth0]", "https://monitor.example:0",
                                  "https://monitor.example\\@other.example", 123])
async def test_https_and_safe_syntax_only(network, url):
    assert not await sign.call(url)
    network[0].assert_not_awaited()
    network[2].assert_not_awaited()


@pytest.mark.parametrize("address", [
    "127.0.0.1", "::1", "0.0.0.0", "::", "192.168.10.20", "fd12::20",
    "169.254.1.1", "fe80::1", "169.254.169.254", "100.100.100.200", "168.63.129.16",
    "fd00:ec2::254", "fd20:ce::254", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
    "::ffff:192.168.10.20", "64:ff9b::a9fe:a9fe", "2002:a9fe:a9fe::1",
    "224.0.0.1", "ff02::1",
], ids=str)
async def test_refused_address_even_with_allowed_dns_answer(network, address):
    network[0].return_value = [ip_address("10.20.30.40"), ip_address(address)]
    assert not await sign.call(URL)
    network[2].assert_not_awaited()


@pytest.mark.parametrize("address", ["10.20.30.40", "192.168.1.1", "fd12::40", "::ffff:10.20.30.40"])
async def test_private_network_allowed_and_checked_address_pinned(network, monkeypatch, address):
    resolver, _, connect, writer = network
    # A second DNS resolution would supply a refused address.
    resolver.side_effect = [[ip_address(address)], [ip_address("127.0.0.1")]]
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    assert await sign.call(URL)
    resolver.assert_awaited_once_with("monitor.example", 8443)
    checked = ip_address(address)
    assert connect.await_args.kwargs["host"] == str(getattr(checked, "ipv4_mapped", None) or checked)
    assert connect.await_args.kwargs["flags"] == sign.socket.AI_NUMERICHOST
    assert connect.await_args.kwargs["server_hostname"] == "monitor.example"
    assert connect.await_args.kwargs["ssl"].check_hostname
    assert connect.await_args.kwargs["ssl"].verify_mode == sign.ssl.CERT_REQUIRED
    assert b"GET /synthetic-token?test=1 HTTP/1.1" in writer.write.call_args.args[0]
    assert b"Host: monitor.example:8443" in writer.write.call_args.args[0]


@pytest.mark.parametrize("response", [
    b"HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1/\r\nContent-Length: 0\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n" + b"x" * 1000000,
    b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nx",
    b"not HTTP",
    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n",
], ids=["redirect", "oversized-response", "truncated-response", "invalid-response", "upgrade"])
async def test_refused_response(network, response):
    reader = asyncio.StreamReader()
    reader.feed_data(response)
    reader.feed_eof()
    network[2].return_value = reader, network[3]
    assert not await sign.call(URL)
    network[2].assert_awaited_once()


@pytest.mark.parametrize("stage", ["dns", "interface", "connect", "response"])
async def test_no_response_or_stalled_stage_has_total_deadline(network, monkeypatch, stage):
    monkeypatch.setattr(sign, "CALL_SECONDS", 0.02)

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    if stage == "response":
        network[2].return_value = asyncio.StreamReader(), network[3]
    else:
        network[{"dns": 0, "interface": 1, "connect": 2}[stage]].side_effect = stalled
    assert not await asyncio.wait_for(sign.call(URL), 1)


async def test_interface_failure_and_secret_errors_fail_closed(network, caplog):
    network[1].side_effect = OSError(URL)
    assert not await sign.call(URL)
    network[2].assert_not_awaited()
    network[1].side_effect = None
    network[2].side_effect = OSError(URL)
    assert not await sign.call(URL)
    assert URL not in caplog.text and "synthetic-token" not in caplog.text


async def test_sign_requires_real_completed_rounds_and_off_loop_is_exempt(monkeypatch):
    now = [0.0]
    progress = sign.LoopProgress(clock=lambda: now[0])
    progress.configure({"dispatch": 60, "reader": 60})
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(sign, "call", send)
    assert not await sign.send_if_alive(lambda: URL, progress, lambda: True)
    progress.completed("dispatch")
    progress.completed("reader")
    assert await sign.send_if_alive(lambda: URL, progress, lambda: True)
    now[0] = 61
    progress.completed("dispatch")
    assert not await sign.send_if_alive(lambda: URL, progress, lambda: True)
    assert send.await_count == 1
    progress.configure({"dispatch": 60})  # reader intentionally disabled
    progress.completed("dispatch")
    assert await sign.send_if_alive(lambda: URL, progress, lambda: True)
    assert not await sign.send_if_alive(lambda: URL, progress, lambda: False)
    assert send.await_count == 2


@pytest.mark.parametrize("first_after, expected_sleeps", [(300, [300, 300, 300]), (0, [0, 300, 300])])
async def test_periodic_sign_waits_five_minutes_between_attempts(monkeypatch, first_after, expected_sleeps):
    progress = sign.LoopProgress()
    progress.configure({"idle-round": 60})
    progress.completed("idle-round")
    send = AsyncMock(return_value=True)
    sleeps = []
    now = [0.0]

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 2:
            raise asyncio.CancelledError
        now[0] += seconds

    monkeypatch.setattr(sign, "call", send)
    monkeypatch.setattr(sign.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await sign.run(lambda: URL, progress, lambda: True, clock=lambda: now[0], first_after=first_after)
    assert sleeps == expected_sleeps
    assert send.await_count == 2


async def test_local_interfaces_include_all_aliases_and_fail_closed(monkeypatch):
    process = Mock(returncode=0)
    process.communicate = AsyncMock(return_value=(
        b'[{"addr_info":[{"local":"10.12.0.1"},{"local":"10.12.0.2"},{"local":"fd12::2"}]}]', b""))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(sign.asyncio, "create_subprocess_exec", spawn)
    assert await sign._local_addresses() == {ip_address("10.12.0.1"), ip_address("10.12.0.2"), ip_address("fd12::2")}
    assert spawn.await_args.args == ("ip", "-j", "address", "show")
    process.returncode = 1
    with pytest.raises(OSError):
        await sign._local_addresses()


async def test_time_away_timer_marks_only_after_real_check(monkeypatch):
    from app.services import host_time_away

    fake = sign.LoopProgress()
    fake.configure({"time-away": 90})
    monkeypatch.setattr(host_time_away, "loop_progress", fake)
    monkeypatch.setattr(host_time_away, "INTERVAL_SECONDS", 0.001)
    reader = host_time_away.TimeAway(None)
    started, finish, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stalled_check():
        started.set()
        await finish.wait()
        ended.set()

    monkeypatch.setattr(reader, "check", stalled_check)
    task = asyncio.create_task(reader._run(ended))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not fake.ready()
        finish.set()
        await asyncio.wait_for(task, 1)
        assert fake.ready()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_dispatch_watcher_marks_only_after_round_recorded(monkeypatch):
    from app.services import github_dispatch_scheduler as dispatch
    from app.services.operations_health_service import operations_health_service

    fake = sign.LoopProgress()
    fake.configure({"dispatch-watch": 180})
    monkeypatch.setattr(dispatch, "loop_progress", fake)
    started, finish = asyncio.Event(), asyncio.Event()

    async def record(*args):
        started.set()
        await finish.wait()

    monkeypatch.setattr(operations_health_service, "record_overdue_rounds", record)
    scheduler = dispatch.GithubDispatchScheduler(interval_seconds=60)
    job = asyncio.create_task(scheduler.check_rounds())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not fake.ready()
        finish.set()
        await asyncio.wait_for(job, 1)
        assert fake.ready() and scheduler.rounds_current()  # no active repository
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)


async def test_progress_or_address_change_during_dns_or_tls_prevents_request(network):
    now = [0.0]
    progress = sign.LoopProgress(clock=lambda: now[0])
    progress.configure({"reader": 60})
    progress.completed("reader")
    current = [URL]

    async def resolve(*args):
        now[0] = 61
        return [ip_address("10.20.30.40")]

    network[0].side_effect = resolve
    assert not await sign.send_if_alive(lambda: current[0], progress, lambda: True)
    network[2].assert_not_awaited()

    network[0].side_effect = None
    progress.completed("reader")

    async def connect(**kwargs):
        current[0] = None
        return network[2].return_value

    network[2].side_effect = connect
    assert not await sign.send_if_alive(lambda: current[0], progress, lambda: True)
    network[3].write.assert_not_called()


async def test_sensitive_host_routes_strip_query_from_access_log():
    import logging
    from app.config import settings
    from app.main import CallbackAccessLogFilter

    for route in ("/health/host/settings", "/health/host/sign-of-life/test"):
        path = settings.api_v1_prefix + route
        record = logging.LogRecord("uvicorn.access", logging.INFO, "synthetic.py", 1, "%s %s %s %s %s",
                                   ("client", "POST", path + "?url=" + URL, "1.1", 200), None)
        assert CallbackAccessLogFilter().filter(record)
        assert record.args[2] == path and URL not in record.getMessage()


async def test_memory_round_does_not_refresh_disk_reader_and_off_memory_is_exempt(monkeypatch):
    from app.services import host_levels

    now = [0.0]
    fake = sign.LoopProgress(clock=lambda: now[0])
    fake.configure({"host-reader": 180})
    monkeypatch.setattr(host_levels, "loop_progress", fake)
    levels = host_levels.HostLevels(None, memory_reader=lambda: None)
    observed = asyncio.Event()
    monkeypatch.setattr(levels, "observe_memory", lambda reading: observed.set())
    fake.completed("host-reader")
    assert fake.ready()  # optional memory loop is off
    fake.expect_optional("host-memory", 180)
    assert not fake.ready()
    now[0] = 181
    task = asyncio.create_task(levels._sample_memory())
    try:
        await asyncio.wait_for(observed.wait(), 1)
        assert not fake.ready()  # a completed memory sample cannot renew stale disk evidence
        fake.completed("host-reader")
        assert fake.ready()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_level_writer_marks_only_after_real_store_round(monkeypatch):
    from app.services import host_levels

    fake = sign.LoopProgress()
    fake.configure({"host-levels": 180})
    monkeypatch.setattr(host_levels, "loop_progress", fake)
    levels = host_levels.HostLevels(None)
    started, finish, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def store():
        started.set()
        await finish.wait()
        ended.set()

    monkeypatch.setattr(levels, "store", store)
    levels._new.set()
    task = asyncio.create_task(levels._write(ended))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not fake.ready()
        finish.set()
        await asyncio.wait_for(task, 1)
        assert fake.ready()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_running_waits_on_timer_without_an_extra_shutdown_turn(monkeypatch):
    loop = asyncio.get_running_loop()
    delayed = []
    original = loop.call_later

    def schedule(delay, callback, *args, **kwargs):
        delayed.append(delay)
        return original(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", schedule)
    other_turn = asyncio.Event()
    loop.call_soon(other_turn.set)
    async with sign.running(lambda: None, lambda: True):
        pass
    assert delayed == [300]
    assert not other_turn.is_set()


@pytest.mark.parametrize("test_instance", [False, True])
async def test_lifespan_starts_sign_with_exact_core_rounds(monkeypatch, startup_calls, test_instance):
    from app import main
    from app.config import settings

    fake = sign.LoopProgress()
    monkeypatch.setattr(sign, "progress", fake)
    monkeypatch.setattr(settings, "test_instance", test_instance)
    monkeypatch.setattr(main, "reconcile_supervisor_sessions", lambda *_: nullcontext())
    monkeypatch.setattr(main, "conversation_lifespan", lambda *_: nullcontext())
    monkeypatch.setattr(main, "installation_runner_lifespan", nullcontext)
    monkeypatch.setattr(main, "revocation_sweep", nullcontext)
    monkeypatch.setattr(main.response_times, "running", nullcontext)
    monkeypatch.setattr(main, "campaign_finish_poller", nullcontext)
    monkeypatch.setattr(main.github_dispatch_scheduler, "_rounds", {})
    started = []

    @asynccontextmanager
    async def running(get_url, repo_ready):
        started.append((set(fake._limits), repo_ready()))
        assert not fake.ready()  # starting tasks itself is no completion evidence
        yield

    monkeypatch.setattr(sign, "running", running)
    expected = {"dispatch-watch", "time-away", "host-reader", "host-levels", "supervisor-reconcile",
                "installation", "revocation", "response-delay", "response-minute", "response-writer",
                "campaign-reading", "campaign-finish"}
    async with main.lifespan(main.app):
        assert started == ([] if test_instance else [(expected, True)])


@pytest.mark.parametrize("enabled", [False, True])
async def test_host_memory_expectation_is_registered_only_by_enabled_sampler(monkeypatch, enabled):
    from app.services import host_levels

    fake = sign.LoopProgress()
    fake.configure({"host-reader": 180})
    monkeypatch.setattr(host_levels, "loop_progress", fake)
    levels = host_levels.HostLevels(None, memory_reader=(lambda: None) if enabled else None)

    async def restore(*args):
        levels._restoring = False
        levels._settled.set()
        levels._first.set()

    monkeypatch.setattr(levels, "_restore_at_start", restore)
    monkeypatch.setattr(levels, "store", AsyncMock())
    monkeypatch.setattr(levels, "observe_memory", lambda reading: None)
    reader = SimpleNamespace(on_readings=None, running=lambda **kwargs: nullcontext())
    async with levels.running(reader):
        assert ("host-memory" in fake._limits) is enabled


@pytest.mark.parametrize("fails", [False, True])
async def test_response_writer_marks_after_store_not_while_stalled(monkeypatch, fails):
    from app.services import host_response_times

    fake = sign.LoopProgress()
    fake.configure({"response-minute": 180, "response-writer": 180})
    fake.completed("response-minute")
    monkeypatch.setattr(host_response_times, "loop_progress", fake)
    times = host_response_times.ResponseTimes(None)
    started, finish, ended, ready = (asyncio.Event() for _ in range(4))

    async def store(*args):
        started.set()
        await finish.wait()
        ended.set()
        if fails:
            raise OSError("synthetic store failure")

    monkeypatch.setattr(times, "store", store)
    ready.set()
    task = asyncio.create_task(times._write(ended, ready, deque([(None, None)])))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not fake.ready()
        finish.set()
        await asyncio.wait_for(task, 1)
        assert fake.ready()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _core_loop(monkeypatch, case, fake, rest, work):
    """The real loop of one mark. ``work`` stands for its work, ``rest`` for the time until its next round."""
    name, _, last_part = case.partition(", ")
    module = import_module("app.services." + {
        "host-reader": "host_reader", "supervisor-reconcile": "supervisor_sessions.reconcile",
        "installation": "installation.runner", "revocation": "access_revocation",
        "response-delay": "host_response_times", "response-minute": "host_response_times",
        "campaign-reading": "campaign_reading_job", "campaign-finish": "campaign_finish_service"}[name])

    async def rest_then_work(*args):
        await rest()
        await work()

    stand_in = SimpleNamespace(**vars(asyncio))  # only this module gets the changed functions
    stand_in.sleep = rest_then_work if name == "response-delay" else rest
    monkeypatch.setattr(module, "asyncio", stand_in)
    monkeypatch.setattr(module, "loop_progress", fake)
    first, last = (AsyncMock(return_value=0), work) if last_part else (work, AsyncMock())

    async def inside(running):
        async with running:
            await asyncio.Event().wait()

    if name == "host-reader":
        process = Mock()

        async def process_ends():
            if not process.kill.called:
                await rest()
                raise TimeoutError  # it still runs at the end of the interval

        process.wait = process_ends
        stand_in.create_subprocess_exec = AsyncMock(return_value=process)
        reader = module.HostReader(None)
        monkeypatch.setattr(reader, "_read", work)
        return inside(reader.running())
    if name == "supervisor-reconcile":
        sessions = Mock(side_effect=lambda: nullcontext(AsyncMock()))
        sessions.begin = sessions
        monkeypatch.setattr(module, "load_layout", lambda: SimpleNamespace(errors=["synthetic"]))
        for other in ("forget_cached_summaries", "serialize_policy_write", "lock_registered_actor"):
            monkeypatch.setattr(module, other, AsyncMock())
        monkeypatch.setattr(module, "reconcile_all", first)
        monkeypatch.setattr(module, "sync_factory_supervisor", last)
        return inside(module.reconcile_supervisor_sessions(sessions))
    if name == "installation":
        from app.services.operations_health_service import operations_health_service

        runner = module.InstallationRunner()
        runner.layout = SimpleNamespace(source="file")
        monkeypatch.setattr(module, "load_layout", lambda: runner.layout)
        monkeypatch.setattr(module, "run_checks", work)
        monkeypatch.setattr(module.engine, "check_cache", Mock())
        monkeypatch.setattr(operations_health_service, "record_installation_checks", AsyncMock())
        return runner.run()
    if name == "revocation":
        monkeypatch.setattr(module, "recheck", work)
        return inside(module.revocation_sweep())
    if name == "response-delay":
        return module.ResponseTimes(None)._watch_loop()
    if name == "response-minute":
        times = module.ResponseTimes(None)

        def take():
            assert not fake.ready()
            return {}

        monkeypatch.setattr(times, "take", take)
        return times._end_each_minute(SimpleNamespace(wait=rest_then_work), asyncio.Event(), deque(maxlen=3))
    if name == "campaign-reading":
        monkeypatch.setattr(module.campaign_reading_job, "poll_once", work)
        return inside(module.campaign_reading_job.poller())
    monkeypatch.setattr(module, "poll_once", first)
    monkeypatch.setattr(module, "operations_health_service", SimpleNamespace(record_campaign_finish_poll=last))
    return inside(module.poller())


@pytest.mark.parametrize("case, ends", [
    ("host-reader", (None, OSError())),
    ("supervisor-reconcile", (None, OSError())),
    ("supervisor-reconcile, last part", (None, OSError())),
    ("installation", (None, OSError())),
    ("revocation", (None, OSError())),
    ("response-delay", (None, None)),  # its work is the wait itself
    ("response-minute", (TimeoutError(), TimeoutError())),  # the end of the minute
    ("campaign-reading", (None, OSError())),
    ("campaign-finish", (None, OSError())),
    ("campaign-finish, last part", (None, None)),  # it handles its own errors
], ids=lambda value: value if isinstance(value, str) else "")
async def test_core_loop_marks_each_round_only_after_its_work(monkeypatch, case, ends):
    limits = {case.partition(", ")[0]: 180}
    fake = sign.LoopProgress()
    fake.configure(limits)
    seen, results = asyncio.Queue(), asyncio.Queue()

    async def rest(*args):
        seen.put_nowait(("rest", fake.ready()))
        fake.configure(limits)  # the next round needs a mark of its own
        await asyncio.sleep(0)

    async def work(*args, **kwargs):
        seen.put_nowait(("work", fake.ready()))
        if error := await results.get():
            raise error
        return 0

    async def next_step():
        return await asyncio.wait_for(seen.get(), 5)

    task = asyncio.create_task(_core_loop(monkeypatch, case, fake, rest, work))
    try:
        step = await next_step()
        if step == ("rest", False):  # some loops wait before their first round
            step = await next_step()
        for error in ends:
            assert step == ("work", False)
            await asyncio.sleep(0)
            assert not fake.ready()  # the work still waits
            results.put_nowait(error)
            assert await next_step() == ("rest", True)
            step = await next_step()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_the_admin_report_says_when_a_sign_got_through_to_the_present_address(user_store, monkeypatch):  # noqa: F811
    from app.services import host_settings

    monkeypatch.setattr(host_settings, "_overrides", {})
    monkeypatch.setattr(sign, "_sent", None)
    monkeypatch.setattr(sign, "call", AsyncMock(return_value=True))
    loops = SimpleNamespace(ready=lambda: True)
    first, second = "https://monitor.example/synthetic-secret", "https://other.example/synthetic-secret"
    with gated_app(user_store) as app:
        async with user_store() as db, admin(app, db) as operator:
            async def use(address):
                saved = await operator.patch("/api/v1/health/host/settings", json={"sign_of_life_url": address})
                assert saved.status_code == 200

            async def report():
                reply = await operator.get("/api/v1/health/host")
                assert reply.status_code == 200 and "synthetic-secret" not in reply.text
                return reply.json()["sign_of_life"]

            async def send():
                await sign.send_if_alive(host_settings.sign_of_life_url, loops, lambda: True)

            assert await report() == {"set": False, "sent_at": None}
            await use(first)
            assert await report() == {"set": True, "sent_at": None}
            await send()
            sent_at = (await report())["sent_at"]
            assert sent_at
            sign.call.return_value = False
            await send()
            assert (await report())["sent_at"] == sent_at  # a failed call keeps the last one that got through
            await use(second)
            assert await report() == {"set": True, "sent_at": None}
            await use(first)
            assert (await report())["sent_at"] is None  # a change of the address clears it for good
