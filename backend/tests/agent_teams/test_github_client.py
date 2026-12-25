import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio

from app.config import settings
from app.services.github_check_observation import GithubCheckObservationError
from app.services.github_client import (
    GithubClient,
    GithubClientResponseError,
    GithubGraphqlError,
    GithubTreeEntry,
)
from app.services.github_offline import OfflineGithubTransport
from app.services.github_rate_limit_service import (
    GithubRateLimited,
    GithubRateLimitService,
    Quota,
    github_rate_limit_service,
)


COMMIT_SHA = "a" * 40
TREE_SHA = "b" * 40
BLOB_SHA = "c" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["issues", "login-lookup", "workspace-ref"])
async def test_factory_github_paths_keep_default_host(monkeypatch, operation):
    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(settings, "github_api_base_url", "http://127.0.0.1:3102")
    requests = []

    async def offline(_transport, request):
        requests.append(request)
        if operation == "issues":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    monkeypatch.setattr(OfflineGithubTransport, "handle_async_request", offline)
    client = GithubClient(token="fixture-token")
    if operation == "issues":
        assert await client.list_issues_with_label("o", "r", "ready") == []
    elif operation == "login-lookup":
        assert await client.get_user_profile(login="fixture-login") is None
    else:
        assert await client.get_ref("o", "r", "fixture-branch", token="fixture-token") is None
    [request] = requests
    assert request.url.host == "api.github.com"


@pytest.mark.asyncio
async def test_pull_file_pages_must_cover_the_full_pr_without_duplicates_or_overflow():
    pages = []
    duplicate = False

    def handler(request):
        assert request.url.path == "/repos/o/r/pulls/23/files"
        assert request.url.params["per_page"] == "100"
        page = int(request.url.params["page"])
        pages.append(page)
        paths = range(100) if page == 1 else [0 if duplicate else 100]
        return httpx.Response(200, json=[
            {"filename": f"src/file{index}.c", "additions": index, "deletions": 1} for index in paths])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="fixture-pull-file-pages")
        files = await client.list_pull_files("o", "r", 23, 101)
        assert pages == [1, 2]
        assert len(files) == 101 and sum(row.lines for row in files) == sum(range(1, 102))
        with pytest.raises(GithubClientResponseError, match="above the limit"):
            await client.list_pull_files("o", "r", 23, 3001)
        assert pages == [1, 2]
        duplicate = True
        with pytest.raises(GithubClientResponseError, match="totals were invalid"):
            await client.list_pull_files("o", "r", 23, 101)
        with pytest.raises(GithubClientResponseError, match="incomplete"):
            await client.list_pull_files("o", "r", 23, 102)


@pytest.mark.asyncio
async def test_attribute_blob_validates_the_requested_sha_and_decoded_size():
    attributes = b"*.pb.go linguist-generated=true\n"
    body = {"sha": BLOB_SHA, "size": len(attributes), "encoding": "base64",
            "content": base64.encodebytes(attributes).decode()}

    def handler(request):
        assert request.url.path == f"/repos/o/r/git/blobs/{BLOB_SHA}"
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="fixture-attribute-blob")
        assert await client.get_attribute_blob("o", "r", BLOB_SHA) == attributes
        body["sha"] = TREE_SHA
        with pytest.raises(GithubClientResponseError, match="blob was invalid"):
            await client.get_attribute_blob("o", "r", BLOB_SHA)
        body.update(sha=BLOB_SHA, size=len(attributes) + 1)
        with pytest.raises(GithubClientResponseError, match="blob was invalid"):
            await client.get_attribute_blob("o", "r", BLOB_SHA)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_rate_limit_stops_other_repositories_and_check_reads():
    reset = int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp())
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="quota-test-shared")
        second = GithubClient(http=http, token="quota-test-shared")
        with pytest.raises(httpx.HTTPStatusError):
            await client.list_issues_with_label("o", "one", "ready")
        with pytest.raises(httpx.HTTPStatusError, match="github_rate_limited"):
            await second.get_pull("o", "two", 1)
        with pytest.raises(httpx.HTTPStatusError, match="github_rate_limited"):
            await second.list_check_runs_for_ref("o", "two", COMMIT_SHA)
        assert seen == ["/repos/o/one/issues"]
        assert await GithubClient(http=http, token="quota-test-other").get_pull("o", "two", 1) == {}


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    pytest.param(b'{"message":"Forbidden"}', id="ordinary-denial"),
    pytest.param(b'{"message":"You have exceeded a secondary rate limit."', id="malformed-json"),
    pytest.param(b'{"detail":{"message":"You have exceeded a secondary rate limit."}}', id="nested-message"),
    pytest.param(b'{"message":"See the secondary rate limit documentation."}', id="incidental-reference"),
    pytest.param(b'{"message":"You have exceeded a secondary rate limit.","detail":"' + b"x" * 8192 + b'"}',
                 id="oversized-json"),
])
async def test_permission_403_does_not_pause_the_client(body):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "120", "content-type": "application/json"},
                                  content=body)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="quota-test-permission")
        with pytest.raises(httpx.HTTPStatusError, match="403 Forbidden") as error:
            await client.get_pull("o", "one", 1)
        assert error.value.response.content == body
        assert await client.get_pull("o", "one", 2) == {}
    assert seen == ["/repos/o/one/pulls/1", "/repos/o/one/pulls/2"]


@pytest.mark.asyncio
async def test_secondary_rate_limit_message_pauses_only_the_affected_credential(monkeypatch):
    start = now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    service = GithubRateLimitService(now=lambda: now)
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", service)
    seen = []

    class ErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"message":"You have exceeded a secondary rate limit. Please wait before retrying."}'

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "37", "content-type": "application/json"},
                                  stream=ErrorBody())
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="quota-test-message")
        same_credential = GithubClient(http=http, token="quota-test-message")
        other_credential = GithubClient(http=http, token="quota-test-message-other")
        with pytest.raises(GithubRateLimited) as error:
            await client.get_pull("o", "one", 1)
        assert error.value.retry_at == start + timedelta(minutes=1)
        assert error.value.response.status_code == 403
        assert "secondary rate limit" in error.value.response.json()["message"]
        assert "Please wait" not in str(error.value)

        with pytest.raises(GithubRateLimited):
            await same_credential.get_pull("o", "two", 2)
        assert seen == ["/repos/o/one/pulls/1"]
        assert await other_credential.get_pull("o", "two", 3) == {}

        now = start + timedelta(minutes=1)
        assert await same_credential.get_pull("o", "two", 4) == {}
    assert seen == ["/repos/o/one/pulls/1", "/repos/o/two/pulls/3", "/repos/o/two/pulls/4"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("message", "error_type"), [
    pytest.param("You have exceeded a secondary rate limit.", GithubRateLimited, id="secondary-limit"),
    pytest.param("Resource not accessible by integration", GithubCheckObservationError, id="ordinary-denial"),
])
async def test_check_runs_preserve_message_only_rate_limit_and_ordinary_denial(monkeypatch, message, error_type):
    start = now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    service = GithubRateLimitService(now=lambda: now)
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", service)
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "37"}, json={"message": message})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="quota-test-check-runs")
        with pytest.raises(error_type) as error:
            await client.list_check_runs_for_ref("o", "r", COMMIT_SHA)
        if error_type is GithubRateLimited:
            assert error.value.retry_at == start + timedelta(minutes=1)
            with pytest.raises(GithubRateLimited):
                await client.get_pull("o", "other", 1)
            assert seen == [f"/repos/o/r/commits/{COMMIT_SHA}/check-runs"]
            now = error.value.retry_at
        else:
            assert str(error.value) == "github_checks_unavailable"
            assert error.value.__cause__.response.status_code == 403
        assert await client.get_pull("o", "other", 2) == {}
    assert seen == [f"/repos/o/r/commits/{COMMIT_SHA}/check-runs", "/repos/o/other/pulls/2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("buffered", "body", "headers", "error_type"), [
    pytest.param(False, None, {}, httpx.HTTPStatusError, id="unavailable-error-stream"),
    pytest.param(False, b'{"message":"You have exceeded a secondary rate limit.","detail":"' + b"x" * 8192 + b'"}',
                 {}, httpx.HTTPStatusError, id="oversized-error-stream"),
    pytest.param(False, None, {"retry-after": "30"}, GithubRateLimited, id="header-based-limit"),
    pytest.param(True, None, {}, httpx.ReadTimeout, id="unavailable-buffered-body"),
])
async def test_forbidden_preserves_buffered_and_streaming_error_behavior(monkeypatch, buffered, body, headers, error_type):
    service = GithubRateLimitService()
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", service)
    read = False

    class ErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal read
            read = True
            if body is None:
                raise httpx.ReadTimeout("fixture error body unavailable")
            yield body

    def handler(request):
        return httpx.Response(403, headers=headers, stream=ErrorBody())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token="quota-test-stream-status")
        with pytest.raises(error_type) as error:
            if buffered:
                await client.get_pull("o", "r", 1)
            else:
                await client.get_attribute_blob("o", "r", BLOB_SHA)
        assert type(error.value) is error_type
        assert read is buffered
        if not buffered:
            assert error.value.response.status_code == 403


@pytest.mark.asyncio
async def test_rate_limit_resumes_at_the_later_deadline():
    status_rows = (403, 429)
    for status in status_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                await _check_rate_limit_resumes_at_the_later_deadline(monkeypatch, status)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {status=}")
            raise


async def _check_rate_limit_resumes_at_the_later_deadline(monkeypatch, status):
    now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    start = now
    monkeypatch.setattr(github_rate_limit_service, "_now", lambda: now)
    reset = int((now + timedelta(seconds=30)).timestamp())
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(status, headers={
                "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset), "retry-after": "90",
            })
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http, token=f"quota-test-deadline-{status}")
        with pytest.raises(GithubRateLimited) as first:
            await client.get_pull("o", "r", 1)
        assert first.value.retry_at == start + timedelta(seconds=90)
        now = start + timedelta(seconds=89)
        with pytest.raises(GithubRateLimited):
            await client.get_pull("o", "r", 2)
        assert len(seen) == 1
        now += timedelta(seconds=1)
        assert await client.get_pull("o", "r", 3) == {}
        assert seen == ["/repos/o/r/pulls/1", "/repos/o/r/pulls/3"]


@pytest.mark.asyncio
async def test_active_cooldown_survives_quota_cache_pressure():
    other_limited_rows = (False, True)
    for other_limited in other_limited_rows:
        try:
            with pytest.MonkeyPatch.context() as monkeypatch:
                await _check_active_cooldown_survives_quota_cache_pressure(monkeypatch, other_limited)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {other_limited=}")
            raise


async def _check_active_cooldown_survives_quota_cache_pressure(monkeypatch, other_limited):
    now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    reset = now + timedelta(minutes=10)
    store = GithubRateLimitService(now=lambda: now)
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", store)
    monkeypatch.setattr(settings, "github_token", "quota-test-capacity")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        limited = len(seen) == 1 or other_limited
        return httpx.Response(403 if limited else 200, json={}, headers={
            "x-ratelimit-remaining": "0" if limited else "12", "x-ratelimit-reset": str(int(reset.timestamp())),
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        polling = GithubClient(http=http)
        with pytest.raises(GithubRateLimited):
            await polling.get_pull("o", "r", 1)
        for number in range(128):
            client = GithubClient(http=http, token=f"quota-test-capacity-other-{number}")
            if other_limited:
                with pytest.raises(GithubRateLimited):
                    await client.get_pull("o", "r", 2)
            else:
                await client.get_pull("o", "r", 2)

        quota = store.polling_status()
        assert quota is not None and quota["reason"] == "github_rate_limited"
        assert quota["remaining"] == 0 and quota["retry_at"] == reset.isoformat()
        with pytest.raises(GithubRateLimited):
            await polling.get_pull("o", "r", 3)
        assert len(seen) == 129


LIMIT_NOW = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
LIMIT_RESET = LIMIT_NOW + timedelta(minutes=10)
RESET_HEADER = {"x-ratelimit-reset": str(int(LIMIT_RESET.timestamp()))}
EXHAUSTED = {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "0", **RESET_HEADER}
RATE_LIMITED_BODY = {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}
EARLY_RESET = {**EXHAUSTED, "x-ratelimit-reset": str(int(LIMIT_NOW.timestamp()) + 5)}
SECONDARY_BODY = {"message": "You have exceeded a secondary rate limit. Please wait a few minutes."}
SECONDARY_ERRORS = {"errors": [SECONDARY_BODY]}


class BrokenBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'{"message":'
        raise httpx.ReadError("fixture connection lost")


@pytest_asyncio.fixture
async def limit_api(monkeypatch):
    """One credential with settable REST and GraphQL answers: (status, headers, body)."""
    api = SimpleNamespace(now=LIMIT_NOW, sent=[], rest=(200, {}, {}), graphql=(200, {}, {"data": {}}))
    api.store = GithubRateLimitService(now=lambda: api.now)
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", api.store)
    monkeypatch.setattr(settings, "github_token", "fixture-graphql-limit")

    def handler(request):
        api.sent.append(request.url.path)
        status, headers, body = api.graphql if request.url.path == "/graphql" else api.rest
        if isinstance(body, httpx.AsyncByteStream):
            return httpx.Response(status, headers=headers, stream=body)
        return httpx.Response(status, headers=headers, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http)
        api.read_rest = lambda: client.get_pull("o", "r", 1)
        api.read_graphql = lambda: client._graphql("query { viewer { login } }", {})
        api.client = client
        yield api


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("headers, retry_at", [
    pytest.param(EXHAUSTED, LIMIT_RESET, id="quota-headers"),
    pytest.param(RESET_HEADER, LIMIT_RESET, id="reset-header-only"),
    pytest.param({}, LIMIT_NOW + timedelta(seconds=60), id="no-headers"),
])
async def test_graphql_200_with_rate_limited_error_sets_the_cooldown(limit_api, headers, retry_at):
    limit_api.graphql = (200, headers, RATE_LIMITED_BODY)
    with pytest.raises(GithubRateLimited) as refused:
        await limit_api.read_graphql()
    assert refused.value.retry_at == retry_at
    with pytest.raises(GithubRateLimited) as paused:
        limit_api.store.require_available("Bearer fixture-graphql-limit", resource="graphql")
    assert paused.value.retry_at == retry_at


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_no_graphql_request_during_the_cooldown(limit_api):
    limit_api.graphql = (200, EXHAUSTED, RATE_LIMITED_BODY)
    for _ in range(2):
        with pytest.raises(GithubRateLimited):
            await limit_api.read_graphql()
    with pytest.raises(GithubRateLimited):
        await limit_api.client.mark_pull_ready_for_review("fixture-pull")
    assert limit_api.sent == ["/graphql"]

    limit_api.now, limit_api.graphql = LIMIT_RESET, (200, {}, {"data": {"viewer": None}})
    assert await limit_api.read_graphql() == {"data": {"viewer": None}}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_graphql_200_with_other_errors_raises(limit_api):
    limit_api.graphql = (200, {}, {
        "data": {"nodes": []}, "errors": [{"type": "NOT_FOUND", "message": "fixture private detail"}],
    })
    with pytest.raises(GithubGraphqlError) as failed:
        await limit_api.read_graphql()
    assert "fixture private detail" not in str(failed.value)
    # The status reader skips the batch, and the error starts no cooldown.
    assert await limit_api.client.get_commit_status_requirements("o", "r", COMMIT_SHA, 1, {"node": "ci"}) == {}
    assert limit_api.sent == ["/graphql", "/graphql"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_graphql_limit_does_not_stop_rest(limit_api):
    limit_api.graphql = (200, EXHAUSTED, RATE_LIMITED_BODY)
    with pytest.raises(GithubRateLimited):
        await limit_api.read_graphql()
    limit_api.client.require_poll_available()
    assert await limit_api.read_rest() == {}
    assert limit_api.store.polling_status() is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    pytest.param({"message": "API rate limit exceeded for fixture."}, id="primary-message"),
    pytest.param(BrokenBody(), id="unreadable-body"),
])
async def test_rest_limit_does_not_stop_graphql(limit_api, body):
    limit_api.rest = (403, EXHAUSTED, body)
    with pytest.raises(GithubRateLimited):
        await limit_api.read_rest()
    assert await limit_api.read_graphql() == {"data": {}}
    assert limit_api.store.polling_status()["retry_at"] == LIMIT_RESET.isoformat()


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("source, answer, shared, own", [
    pytest.param("rest", (429, {"retry-after": "120", "x-ratelimit-remaining": "37"}, {}), 120, 120, id="rest-retry-after"),
    pytest.param("rest", (403, {}, SECONDARY_BODY), 60, 60, id="rest-message"),
    pytest.param("rest", (403, EXHAUSTED, SECONDARY_BODY), 60, 600, id="rest-403-exhausted"),
    pytest.param("rest", (429, EXHAUSTED, SECONDARY_BODY), 60, 600, id="rest-429-exhausted"),
    pytest.param("rest", (403, EARLY_RESET, SECONDARY_BODY), 60, 60, id="rest-early-reset"),
    pytest.param("graphql", (403, {}, SECONDARY_BODY), 60, 60, id="graphql-403"),
    pytest.param("graphql", (403, EXHAUSTED, SECONDARY_BODY), 60, 600, id="graphql-403-exhausted"),
    pytest.param("graphql", (429, EXHAUSTED, SECONDARY_ERRORS), 60, 600, id="graphql-429-exhausted"),
    pytest.param("graphql", (403, {"x-ratelimit-remaining": "37"}, SECONDARY_ERRORS), 60, 60, id="graphql-403-errors"),
    pytest.param("graphql", (200, {}, SECONDARY_BODY), 60, 60, id="graphql-200-message"),
    pytest.param("graphql", (200, EARLY_RESET, SECONDARY_ERRORS), 60, 60, id="graphql-200-early-reset"),
    pytest.param("graphql", (200, {"retry-after": "120", "x-ratelimit-remaining": "37"}, SECONDARY_ERRORS), 120, 120,
                 id="graphql-200-retry-after"),
    pytest.param("graphql", (200, {"retry-after": "120", **EXHAUSTED}, RATE_LIMITED_BODY), 120, 600,
                 id="graphql-exhausted-with-retry-after"),
])
async def test_secondary_limit_stops_both(limit_api, source, answer, shared, own):
    setattr(limit_api, source, answer)
    limited, other = limit_api.read_rest, limit_api.read_graphql
    if source == "graphql":
        limited, other = other, limited
    with pytest.raises(GithubRateLimited):
        await limited()
    assert limit_api.store.polling_status()["reason"] == "github_rate_limited"
    limit_api.now = LIMIT_NOW + timedelta(seconds=shared - 1)
    for request, seconds in ((limited, own), (other, shared)):
        with pytest.raises(GithubRateLimited) as refused:
            await request()
        assert refused.value.retry_at == LIMIT_NOW + timedelta(seconds=seconds)
    assert len(limit_api.sent) == 1


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["core", "graphql"])
async def test_quota_is_unknown_after_the_reset(limit_api, resource):
    async def observe(remaining, reset, limit=None):
        headers = {"x-ratelimit-remaining": str(remaining)}
        if reset is not None:
            headers["x-ratelimit-reset"] = str(int(reset.timestamp()))
        if limit is not None:
            headers["x-ratelimit-limit"] = str(limit)
        limit_api.rest = limit_api.graphql = (200, headers, {})
        await (limit_api.read_rest if resource == "core" else limit_api.read_graphql)()
        return limit_api.store.quota("Bearer fixture-graphql-limit", resource=resource)

    current = Quota(5000, 4200, LIMIT_RESET)
    assert await observe(4200, LIMIT_RESET, 5000) == current
    other = "graphql" if resource == "core" else "core"
    assert limit_api.store.quota("Bearer fixture-graphql-limit", resource=other) is None
    # A late answer from an earlier window changes no part of the current one.
    assert await observe(4, LIMIT_NOW + timedelta(seconds=30), 60) == current
    assert await observe(4100, LIMIT_RESET) == Quota(5000, 4100, LIMIT_RESET)
    limit_api.now = LIMIT_RESET
    assert limit_api.store.quota("Bearer fixture-graphql-limit", resource=resource) is None
    # A new window does not inherit the limit of the expired one.
    later = LIMIT_RESET + timedelta(hours=1)
    assert await observe(40, later) is None
    # A late answer without a reset time does not name its window, so it adds nothing to this one.
    for late in (39, 4499):
        assert await observe(late, None, 5000) is None
    assert await observe(41, later, 60) == Quota(60, 40, later)


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_ready_mark_keeps_its_error_type(limit_api):
    errors = [{"type": "FORBIDDEN", "message": "fixture refusal"}]
    limit_api.graphql = (200, {}, {"errors": errors})
    with pytest.raises(httpx.HTTPStatusError) as failed:
        await limit_api.client.mark_pull_ready_for_review("fixture-pull")
    assert not isinstance(failed.value, GithubRateLimited)
    assert str(failed.value) == str(errors)
    assert failed.value.response.status_code == 200


@pytest.mark.asyncio
async def test_reordered_responses_preserve_the_current_window_and_lowest_count(monkeypatch):
    now = datetime(2026, 11, 18, tzinfo=timezone.utc)
    new = int((now + timedelta(minutes=5)).timestamp())
    old = int((now - timedelta(seconds=1)).timestamp())
    store = GithubRateLimitService(now=lambda: now)
    monkeypatch.setattr("app.services.github_client.github_rate_limit_service", store)
    monkeypatch.setattr(settings, "github_token", "quota-test-reordered")
    observations = iter([
        (new, 4999, 5000), (old, 1, 60), (old, 0, 60), (new, 8, 5000), (new, 12, 60), (new + 3600, 4998, 5000),
    ])

    def handler(request):
        reset, remaining, limit = next(observations)
        return httpx.Response(200, json={}, headers={
            "x-ratelimit-limit": str(limit), "x-ratelimit-remaining": str(remaining), "x-ratelimit-reset": str(reset),
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http)
        for expected in (4999, 4999, 4999, 8, 8, 4998):
            await client.get_pull("o", "r", 1)
            reset = datetime.fromtimestamp(new if expected != 4998 else new + 3600, timezone.utc)
            assert store.quota("Bearer quota-test-reordered") == Quota(5000, expected, reset)
            quota = store.polling_status()
            assert quota is not None and quota["remaining"] == expected
            assert quota["reason"] is None


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case_rows", [
    pytest.param(('ahead', 'identical', 'other_spelling'), id="ancestor"),
    pytest.param(('behind', 'diverged', 'wrong_common'), id="not-ancestor"),
    pytest.param((
        'wrong_base',
        'foreign_url',
        'missing_url',
        'malformed_url',
        'user_url',
        'missing_common',
        'malformed_common',
        'unknown_status',
        'malformed_status',
        'foreign_endpoint',
    ), id="invalid-response"),
])
async def test_exact_source_import_ancestry_response(case_rows):
    for case in case_rows:
        try:
            await _check_exact_source_import_ancestry_response(case)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {case=}")
            raise


async def _check_exact_source_import_ancestry_response(case):
    endpoint = f"/repos/owner/repo/compare/{COMMIT_SHA}...{TREE_SHA}"
    seen = []
    def handler(request):
        seen.append(request)
        # The real compare response has no head_commit field.
        body = {"url": "https://api.github.com" + endpoint,
                "base_commit": {"sha": COMMIT_SHA},
                "merge_base_commit": {"sha": COMMIT_SHA}, "status": "ahead"}
        if case in {"identical", "behind", "diverged"}: body["status"] = case
        elif case == "wrong_common": body["merge_base_commit"]["sha"] = BLOB_SHA
        elif case == "wrong_base": body["base_commit"]["sha"] = BLOB_SHA
        elif case == "foreign_url": body["url"] = "https://example.invalid" + endpoint
        elif case == "other_spelling": body["url"] = "https://api.github.com" + endpoint.replace("owner/repo", "Owner/Repo")
        elif case == "missing_url": body.pop("url")
        elif case == "malformed_url": body["url"] = {"url": "invalid"}
        elif case == "user_url": body["url"] = "https://user@api.github.com" + endpoint
        elif case == "missing_common": body.pop("merge_base_commit")
        elif case == "malformed_common": body["merge_base_commit"]["sha"] = "invalid"
        elif case == "unknown_status": body["status"] = "unknown"
        elif case == "malformed_status": body["status"] = []
        return httpx.Response(200, request=request, json=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=(
        "https://example.invalid" if case == "foreign_endpoint" else "https://api.github.com")) as http:
        client = GithubClient(http=http, token="ambient-token")
        if case in {"ahead", "identical", "other_spelling", "behind", "diverged", "wrong_common"}:
            assert await client.is_commit_ancestor("owner", "repo", COMMIT_SHA, TREE_SHA,
                token="explicit-token") is (case in {"ahead", "identical", "other_spelling"})
        else:
            with pytest.raises(GithubClientResponseError):
                await client.is_commit_ancestor("owner", "repo", COMMIT_SHA, TREE_SHA,
                    token="explicit-token")
    assert seen[0].url.path == endpoint and seen[0].method == "GET"
    assert seen[0].headers["Authorization"] == "Bearer explicit-token"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case_rows", [
    pytest.param(('ahead', 'identical', 'behind', 'diverged'), id="merge-base"),
    pytest.param((
        'wrong_base',
        'foreign_url',
        'missing_url',
        'user_url',
        'missing_common',
        'malformed_common',
        'unknown_status',
        'foreign_endpoint',
    ), id="invalid-response"),
])
async def test_exact_merge_base_response(case_rows):
    for case in case_rows:
        try:
            await _check_exact_merge_base_response(case)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {case=}")
            raise


async def _check_exact_merge_base_response(case):
    """#1030: the merge base of a base tip and a head, from a bound comparison response; anything else is refused."""
    endpoint = f"/repos/owner/repo/compare/{COMMIT_SHA}...{TREE_SHA}"
    seen = []
    def handler(request):
        seen.append(request)
        body = {"url": "https://api.github.com" + endpoint, "base_commit": {"sha": COMMIT_SHA},
                "merge_base_commit": {"sha": BLOB_SHA}, "status": "diverged"}
        if case in {"ahead", "identical", "behind"}: body["status"] = case
        elif case == "wrong_base": body["base_commit"]["sha"] = BLOB_SHA
        elif case == "foreign_url": body["url"] = "https://example.invalid" + endpoint
        elif case == "missing_url": body.pop("url")
        elif case == "user_url": body["url"] = "https://user@api.github.com" + endpoint
        elif case == "missing_common": body.pop("merge_base_commit")
        elif case == "malformed_common": body["merge_base_commit"]["sha"] = "invalid"
        elif case == "unknown_status": body["status"] = "unknown"
        return httpx.Response(200, request=request, json=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=(
        "https://example.invalid" if case == "foreign_endpoint" else "https://api.github.com")) as http:
        client = GithubClient(http=http, token="ambient-token")
        if case in {"ahead", "identical", "behind", "diverged"}:
            assert await client.get_merge_base("owner", "repo", COMMIT_SHA, TREE_SHA,
                token="explicit-token") == BLOB_SHA
        else:
            with pytest.raises(GithubClientResponseError):
                await client.get_merge_base("owner", "repo", COMMIT_SHA, TREE_SHA, token="explicit-token")
    assert seen[0].url.path == endpoint and seen[0].method == "GET"
    assert seen[0].headers["Authorization"] == "Bearer explicit-token"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case_rows", [
    pytest.param(('valid', 'other_case'), id="issue-read"),
    pytest.param(('missing',), id="issue-missing"),
    pytest.param((
        'wrong_number',
        'boolean',
        'pull',
        'foreign_url',
        'foreign_endpoint',
        'malformed',
    ), id="invalid-response"),
])
async def test_exact_progress_issue_endpoint(case_rows):
    for case in case_rows:
        try:
            await _check_exact_progress_issue_endpoint(case)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {case=}")
            raise


async def _check_exact_progress_issue_endpoint(case):
    seen = []
    def handler(request):
        seen.append(request)
        payload = {"number": 7, "html_url": "https://github.com/owner/repo/issues/7", "body": "Public issue facts."}
        if case == "missing": return httpx.Response(404, request=request)
        if case == "wrong_number": payload["number"] = 8
        if case == "boolean": payload["number"] = True
        if case == "pull": payload["pull_request"] = {}
        if case == "foreign_url": payload["html_url"] = "https://github.com/other/repo/issues/7"
        if case == "other_case": payload["html_url"] = "https://github.com/Owner/Repo/issues/7"
        if case == "malformed": return httpx.Response(200, request=request, content=b"not JSON")
        return httpx.Response(200, request=request, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://example.invalid" if case == "foreign_endpoint" else "https://api.github.com") as http:
        client = GithubClient(http=http)
        if case not in {"valid", "other_case", "missing"}:
            with pytest.raises(GithubClientResponseError):
                await client.get_issue("owner", "repo", 7, token="explicit-token")
        else:
            result = await client.get_issue("owner", "repo", 7, token="explicit-token")
            assert result is None if case == "missing" else result["number"] == 7
    assert seen[0].method == "GET" and seen[0].url.path == "/repos/owner/repo/issues/7"
    assert seen[0].headers["Authorization"] == "Bearer explicit-token"


@pytest.mark.invariant
@pytest.mark.asyncio
@pytest.mark.parametrize("case_rows", [
    pytest.param(('closed',), id="issue-closed"),
    pytest.param(('open', 'wrong_issue', 'pull', 'foreign_endpoint'), id="issue-close-refused"),
])
async def test_close_issue_uses_exact_issue_and_completed_state(case_rows):
    for case in case_rows:
        try:
            await _check_close_issue_uses_exact_issue_and_completed_state(case)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {case=}")
            raise


async def _check_close_issue_uses_exact_issue_and_completed_state(case):
    def handler(request):
        assert request.method == "PATCH"
        assert request.url.path == "/repos/owner/repo/issues/7"
        assert json.loads(request.content) == {"state": "closed", "state_reason": "completed"}
        assert request.headers["Authorization"] == "Bearer fixture-client"
        issue = {"number": 7, "html_url": "https://github.com/owner/repo/issues/7", "state": "closed"}
        if case == "open":
            issue["state"] = "open"
        if case == "wrong_issue":
            issue["number"] = 8
        if case == "pull":
            issue["pull_request"] = {}
        return httpx.Response(200, json=issue)

    base_url = "https://example.invalid" if case == "foreign_endpoint" else "https://api.github.com"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url) as http:
        client = GithubClient(http=http, token="fixture-client")
        if case == "closed":
            await client.close_issue("owner", "repo", 7)
        else:
            with pytest.raises(GithubClientResponseError):
                await client.close_issue("owner", "repo", 7)


@pytest.mark.asyncio
async def test_issue_comment_search_passes_the_merge_time_filter():
    def handler(request):
        assert request.url.path == "/repos/owner/repo/issues/7/comments"
        assert request.url.params["since"] == "2026-11-26T06:59:59Z"
        return httpx.Response(200, json=[{"id": 1, "body": "A recent comment"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        comments = await GithubClient(http=http).list_issue_comments("owner", "repo", 7,
            since="2026-11-26T06:59:59Z")
    assert len(comments) == 1


@pytest.mark.invariant
def test_explicit_authorization_does_not_mutate_ambient_token():
    client = GithubClient(token="ambient-token")

    assert client._headers()["Authorization"] == "Bearer ambient-token"
    assert client._headers("app-token")["Authorization"] == "Bearer app-token"
    assert client._headers()["Authorization"] == "Bearer ambient-token"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_existing_watcher_call_keeps_ambient_authorization():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, request=request, json=[])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        client = GithubClient(http=http, token="ambient-token")
        assert await client.list_issues_with_label("owner", "repo", "ready") == []

    assert seen[0].headers["Authorization"] == "Bearer ambient-token"


@pytest.mark.asyncio
async def test_repository_labels_follow_safe_pagination_links():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, request=request, json=[{"name": "design"}])
        return httpx.Response(
            200,
            request=request,
            json=[{"name": "dispatch"}],
            headers={"Link": '<https://api.github.com/repos/owner/repo/labels?per_page=100&page=2>; rel="next"'},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        client = GithubClient(http=http)
        labels = await client.list_repo_labels("owner", "repo")

    assert labels == ["dispatch", "design"]
    assert [request.url.params.get("page", "1") for request in seen] == ["1", "2"]


def _numeric_label_pages(repository_id: int, seen: list[str]):
    """GitHub links later label pages by repository id: /repositories/<id>/labels."""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/repos/owner/repo":
            return httpx.Response(200, request=request, json={"id": 12345, "full_name": "owner/repo"})
        if request.url.path == f"/repositories/{repository_id}/labels":
            return httpx.Response(200, request=request, json=[{"name": "design"}])
        return httpx.Response(
            200,
            request=request,
            json=[{"name": "dispatch"}],
            headers={"Link": f'<https://api.github.com/repositories/{repository_id}/labels?per_page=100&page=2>; '
                             'rel="next"'},
        )
    return handler


@pytest.mark.asyncio
async def test_repository_labels_follow_repository_id_pagination_links():
    seen: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_numeric_label_pages(12345, seen)), base_url="https://api.github.com"
    ) as http:
        labels = await GithubClient(http=http).list_repo_labels("owner", "repo")

    assert labels == ["dispatch", "design"]
    assert seen == ["/repos/owner/repo/labels", "/repos/owner/repo", "/repositories/12345/labels"]


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_repository_labels_reject_another_repositorys_id_link():
    seen: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_numeric_label_pages(99999, seen)), base_url="https://api.github.com"
    ) as http:
        with pytest.raises(GithubClientResponseError, match="Unsafe GitHub label pagination"):
            await GithubClient(http=http).list_repo_labels("owner", "repo")

    assert "/repositories/99999/labels" not in seen


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_repository_labels_reject_unsafe_pagination_links():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json=[{"name": "dispatch"}],
            headers={"Link": '<https://attacker.invalid/repos/owner/repo/labels?per_page=100&page=2>; rel="next"'},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        client = GithubClient(http=http)
        with pytest.raises(GithubClientResponseError, match="Unsafe GitHub label pagination"):
            await client.list_repo_labels("owner", "repo")


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_app_transport_uses_explicit_token_and_payloads():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "/git/ref/" in request.url.path:
            return httpx.Response(200, request=request, json={"ref": "refs/heads/deck/x"})
        if request.url.path == "/repos/owner/repo" and request.method == "GET":
            return httpx.Response(200, request=request, json={"default_branch": "main"})
        if request.url.path.endswith("/pulls") and request.method == "POST":
            return httpx.Response(201, request=request, json={"number": 9})
        raise AssertionError(str(request.url))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        client = GithubClient(http=http, token="ambient-token")
        ref = await client.get_ref(
            "owner", "repo", "deck/slot/attempt", token="app-token"
        )
        repository = await client.get_repository(
            "owner", "repo", token="app-token"
        )
        pull = await client.create_pull(
            "owner",
            "repo",
            title="Title",
            head="deck/slot/attempt",
            base="main",
            body="Body",
            draft=True,
            token="app-token",
        )

    assert ref["ref"] == "refs/heads/deck/x"
    assert repository["default_branch"] == "main"
    assert pull["number"] == 9
    assert all(request.headers["Authorization"] == "Bearer app-token" for request in seen)
    assert "heads%2Fdeck%2Fslot%2Fattempt" in str(seen[0].url)
    assert seen[2].read() == (
        b'{"title":"Title","head":"deck/slot/attempt","base":"main",'
        b'"body":"Body","draft":true}'
    )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_pull_pagination_accumulates_later_pages_and_preserves_query():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        page = request.url.params.get("page")
        if page is None:
            next_url = (
                "https://api.github.com/repos/owner/repo/pulls?"
                "head=owner%3Adeck%2Fattempt&base=main&state=all&per_page=100&page=2"
            )
            return httpx.Response(
                200,
                request=request,
                headers={"Link": f'<{next_url}>; rel="next"'},
                json=[{"number": 1, "state": "closed", "merged_at": None}],
            )
        return httpx.Response(
            200,
            request=request,
            json=[{"number": 2, "state": "open", "merged_at": None}],
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        pulls = await GithubClient(http=http).list_pulls_for_head(
            "owner",
            "repo",
            head="owner:deck/attempt",
            base="main",
            state="all",
            token="app-token",
        )

    assert [pull["number"] for pull in pulls] == [1, 2]
    assert len(seen) == 2
    for request in seen:
        assert request.headers["Authorization"] == "Bearer app-token"
        assert request.url.params["head"] == "owner:deck/attempt"
        assert request.url.params["base"] == "main"
        assert request.url.params["state"] == "all"
        assert request.url.params["per_page"] == "100"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_refuses_unsafe_pull_pagination():
    for check in (
        _exercise_pull_pagination_rejects_unsafe_next_links,
        _exercise_pull_pagination_rejects_cycles,
    ):
        await check()


async def _exercise_pull_pagination_rejects_unsafe_next_links():
    next_url_rows = (
        'https://evil.example/repos/owner/repo/pulls?head=owner%3Ax&state=all&per_page=100',
        'https://api.github.com/user?head=owner%3Ax&state=all&per_page=100',
        'https://api.github.com/repos/owner/repo/pulls?head=other%3Ax&state=all&per_page=100',
    )
    for next_url in next_url_rows:
        try:
            await _check_pull_pagination_rejects_unsafe_next_links(next_url)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {next_url=}")
            raise


async def _check_pull_pagination_rejects_unsafe_next_links(next_url):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            request=request,
            headers={"Link": f'<{next_url}>; rel="next"'},
            json=[],
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        with pytest.raises(GithubClientResponseError, match="Unsafe"):
            await GithubClient(http=http).list_pulls_for_head(
                "owner",
                "repo",
                head="owner:x",
                state="all",
                token="do-not-forward",
            )
    assert calls == 1


async def _exercise_pull_pagination_rejects_cycles():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"Link": f'<{request.url}>; rel="next"'},
            json=[],
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        with pytest.raises(GithubClientResponseError, match="cycle"):
            await GithubClient(http=http).list_pulls_for_head(
                "owner", "repo", head="owner:x", token="app-token"
            )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_rejects_malformed_pull_documents():
    for check in (
        _exercise_pull_fetch_rejects_malformed_json_as_an_upstream_response_error,
        _exercise_pull_list_rejects_non_object_members,
    ):
        await check()


async def _exercise_pull_fetch_rejects_malformed_json_as_an_upstream_response_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, content=b"{")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        with pytest.raises(GithubClientResponseError, match="valid JSON"):
            await GithubClient(http=http).get_pull("owner", "repo", 7)


async def _exercise_pull_list_rejects_non_object_members():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json=[{"number": 1}, 2])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        with pytest.raises(GithubClientResponseError, match="non-object"):
            await GithubClient(http=http).list_pulls_for_head(
                "owner",
                "repo",
                head="owner:x",
                token="app-token",
            )


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_commit_and_recursive_tree_use_explicit_token_and_preserve_identity():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "/git/commits/" in request.url.path:
            return httpx.Response(
                200,
                request=request,
                json={"sha": COMMIT_SHA, "tree": {"sha": TREE_SHA}},
            )
        return httpx.Response(
            200,
            request=request,
            json={
                "sha": TREE_SHA,
                "truncated": False,
                "tree": [
                    {
                        "path": "src/a.py",
                        "mode": "100644",
                        "type": "blob",
                        "sha": BLOB_SHA,
                    },
                    {
                        "path": "src/b.py",
                        "mode": "100755",
                        "type": "blob",
                        "sha": BLOB_SHA,
                    },
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    ) as http:
        client = GithubClient(http=http, token="ambient-token")
        commit = await client.get_commit_snapshot(
            "owner", "repo", COMMIT_SHA, token="app-token"
        )
        tree = await client.get_recursive_tree(
            "owner", "repo", commit.tree_sha, token="app-token"
        )

    assert commit.sha == COMMIT_SHA
    assert commit.tree_sha == TREE_SHA
    assert tree == {
        "src/a.py": GithubTreeEntry("src/a.py", "100644", "blob", BLOB_SHA),
        "src/b.py": GithubTreeEntry("src/b.py", "100755", "blob", BLOB_SHA),
    }
    assert all(request.headers["Authorization"] == "Bearer app-token" for request in seen)
    assert seen[1].url.params["recursive"] == "1"


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_commit_snapshot_rejects_inconclusive_payloads():
    rows = (
        ({'sha': 'short', 'tree': {'sha': TREE_SHA}}, 'SHA'),
        ({'sha': COMMIT_SHA}, 'tree metadata'),
        ({'sha': COMMIT_SHA, 'tree': {'sha': 'short'}}, 'SHA'),
        ({'sha': 'd' * 40, 'tree': {'sha': TREE_SHA}}, 'requested SHA'),
    )
    for body, match in rows:
        try:
            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, request=request, json=body)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), base_url="https://api.github.com"
            ) as http:
                with pytest.raises(GithubClientResponseError, match=match):
                    await GithubClient(http=http).get_commit_snapshot(
                        "owner", "repo", COMMIT_SHA, token="app-token"
                    )
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {body=}, {match=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_recursive_tree_rejects_unsafe_or_inconclusive_payloads():
    rows = (
        ({'sha': TREE_SHA, 'truncated': True, 'tree': []}, 'truncated'),
        ({'sha': TREE_SHA, 'truncated': False, 'tree': [1]}, 'non-object'),
        ({'sha': TREE_SHA, 'truncated': False, 'tree': [{'path': '../x', 'mode': '100644', 'type': 'blob', 'sha': BLOB_SHA}]}, 'path'),
        ({'sha': TREE_SHA, 'truncated': False, 'tree': [{'path': 'x', 'mode': '040000', 'type': 'blob', 'sha': BLOB_SHA}]}, 'mode'),
        ({'sha': TREE_SHA, 'truncated': False, 'tree': [{'path': 'x', 'mode': '100644', 'type': 'blob', 'sha': BLOB_SHA}, {'path': 'x', 'mode': '100755', 'type': 'blob', 'sha': BLOB_SHA}]}, 'duplicate'),
    )
    for body, match in rows:
        try:
            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, request=request, json=body)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), base_url="https://api.github.com"
            ) as http:
                with pytest.raises(GithubClientResponseError, match=match):
                    await GithubClient(http=http).get_recursive_tree(
                        "owner", "repo", TREE_SHA, token="app-token"
                    )
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {body=}, {match=}")
            raise


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_git_reads_reject_cross_origin_response_locations():
    kind_rows = ('commit', 'tree')
    for kind in kind_rows:
        try:
            await _check_git_reads_reject_cross_origin_response_locations(kind)
        except (Exception, pytest.fail.Exception) as error:
            error.add_note(f"Case parameters {kind=}")
            raise


async def _check_git_reads_reject_cross_origin_response_locations(kind):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                request=request,
                headers={"Location": f"https://evil.example{request.url.path}"},
            )
        body = (
            {"sha": COMMIT_SHA, "tree": {"sha": TREE_SHA}}
            if kind == "commit"
            else {"sha": TREE_SHA, "truncated": False, "tree": []}
        )
        return httpx.Response(200, request=request, json=body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.github.com",
        follow_redirects=True,
    ) as http:
        with pytest.raises(GithubClientResponseError, match="Unsafe"):
            if kind == "commit":
                await GithubClient(http=http).get_commit_snapshot(
                    "owner", "repo", COMMIT_SHA, token="app-token"
                )
            else:
                await GithubClient(http=http).get_recursive_tree(
                    "owner", "repo", TREE_SHA, token="app-token"
                )


@pytest.mark.asyncio
@pytest.mark.invariant
@pytest.mark.parametrize(("status", "parent_url", "expected"), [
    (200, "https://github.com/o/r/issues/20", "parent"),
    (404, "https://github.com/o/r/issues/20", "absent"),
    (200, "https://github.com/other/r/issues/20", "absent"),
    (200, "https://github.com/o/r/issues/200", "invalid"),
])
async def test_native_parent_read_keeps_the_repository_and_issue_identity(status, parent_url, expected):
    def handler(request):
        assert request.url.path == "/repos/o/r/issues/7/parent"
        return httpx.Response(status, json={"number": 20, "html_url": parent_url, "body": "Reference"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com",
    ) as http:
        client = GithubClient(http=http)
        if expected == "invalid":
            with pytest.raises(GithubClientResponseError, match="parent identity"):
                await client.get_issue_parent("o", "r", 7)
        else:
            parent = await client.get_issue_parent("o", "r", 7)
            assert parent is None if expected == "absent" else parent["number"] == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("name,status,answer,expected", [
    ("Delivery", 200, "delivery", True),
    ("area/x y", 404, None, False),
    ("delivery", 200, "shipping", "invalid"),
])
async def test_label_exists_only_for_the_requested_name(name, status, answer, expected):
    seen = []

    def handler(request):
        seen.append(request.url.raw_path)
        return httpx.Response(status, json={"name": answer})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com",
    ) as http:
        client = GithubClient(http=http)
        if expected == "invalid":
            with pytest.raises(GithubClientResponseError, match="label identity"):
                await client.label_exists("o", "r", name)
        else:
            assert await client.label_exists("o", "r", name) is expected

    assert seen == [f"/repos/o/r/labels/{quote(name, safe='')}".encode()]


def _reopening(*nodes, number=94, repository="o/r"):
    return {"repository": {"nameWithOwner": repository, "issue": {
        "number": number, "timelineItems": {"nodes": list(nodes)}}}}


@pytest.mark.invariant
@pytest.mark.asyncio
async def test_last_reopened_at_reads_one_event_of_the_exact_issue():
    event = {"createdAt": "2026-11-26T07:00:00Z"}
    answer, sent = None, []

    def handler(request):
        sent.append((request.url.path, json.loads(request.content)["variables"]))
        return httpx.Response(200, json={"data": answer})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.github.com") as http:
        client = GithubClient(http=http)
        answer = _reopening(event, repository="O/R")
        assert await client.last_reopened_at("o", "r", 94) == datetime(2026, 11, 26, 7, tzinfo=timezone.utc)
        assert sent == [("/graphql", {"owner": "o", "name": "r", "number": 94})]
        answer = _reopening()
        assert await client.last_reopened_at("o", "r", 94) is None
        for answer in (
            None, {"repository": None}, {"repository": {"nameWithOwner": "o/r", "issue": None}},
            _reopening(event, repository="o/other"), _reopening(event, number=95), _reopening(event, number="94"),
            _reopening(None), _reopening({}), _reopening(event, event),
            _reopening({"createdAt": "yesterday"}), _reopening({"createdAt": "2026-11-26T07:00:00"}),
        ):
            with pytest.raises(GithubClientResponseError):
                await client.last_reopened_at("o", "r", 94)
        for number, asked in ((True, 1), (0, 0)):
            answer = _reopening(event, number=number)
            with pytest.raises(GithubClientResponseError):
                await client.last_reopened_at("o", "r", asked)
