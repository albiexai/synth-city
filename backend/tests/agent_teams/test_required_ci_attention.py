"""Unreadable CI is a safe observation, with a fixed grace period."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.services import required_ci_attention as attention
from app.services.github_check_observation import GithubCheckObservationError


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param((
        (-1, False),
        (899, False),
    ), id="before_grace"),
    pytest.param((
        (900, True),
        (901, True),
    ), id="at_or_after_grace"),
])
def test_signal_uses_first_observation_and_utc_grace_boundary(scenarios):
    for aware in (False, True):
        for age, visible in scenarios:
            now = datetime(2026, 10, 13, tzinfo=timezone.utc)
            since = now - timedelta(seconds=age)
            if not aware:
                since = since.replace(tzinfo=None)
            item = SimpleNamespace(checks_unavailable_since=since, checks_unavailable_reason="api_error",
                                   dispatch_status="verifying")
            signal = attention.signal(item, now=now)
            assert (signal is not None) == visible
            if signal is not None:
                assert signal.since == now - timedelta(seconds=age)
                assert signal.reason == "api_error"
                assert signal.label == "Required CI cannot be read"


@pytest.mark.invariant
def test_terminal_item_has_no_attention():
    for state in (
        "merged",
        "completed",
    ):
        item = SimpleNamespace(checks_unavailable_since=datetime.utcnow() - timedelta(hours=1),
                               checks_unavailable_reason="api_error", dispatch_status=state)
        assert attention.signal(item) is None


@pytest.mark.invariant
@pytest.mark.parametrize("scenarios", [
    pytest.param((
        (401, "Bad credentials", "permission_missing"),
        (403, "Resource not accessible by integration", "permission_missing"),
        (403, "Resource not accessible by personal access token", "permission_missing"),
    ), id="permission_denied"),
    pytest.param((
        (403, "API rate limit exceeded", "api_error"),
        (403, {"synthetic": "private-error"}, "api_error"),
        (404, "Not Found", "api_error"),
        (503, "synthetic-private-error", "api_error"),
    ), id="other_http_failure"),
])
def test_http_reasons_use_known_codes_only(scenarios):
    for status, message, reason in scenarios:
        response = httpx.Response(status, json={"message": message}, request=httpx.Request("GET", "https://example.test"))
        error = GithubCheckObservationError("github_checks_unavailable")
        error.__cause__ = httpx.HTTPStatusError("synthetic-private-error", request=response.request, response=response)
        assert attention.error_reason(error) == reason


@pytest.mark.invariant
def test_transport_errors_have_a_fixed_reason():
    for cause in (
        httpx.ConnectError("synthetic-private-error"),
        TimeoutError("synthetic-private-error"),
    ):
        error = GithubCheckObservationError("github_checks_unavailable")
        error.__cause__ = cause
        assert attention.error_reason(error) == "api_error"


@pytest.mark.invariant
def test_unknown_reason_never_exposes_exception_prose():
    for reason in (
        None,
        "synthetic-private-error",
        {},
        "github_checks_unavailable",
    ):
        item = SimpleNamespace(checks_unavailable_since=datetime.utcnow() - timedelta(hours=1),
                               checks_unavailable_reason=reason, dispatch_status="verifying")
        signal = attention.signal(item)
        assert signal.reason == "unknown"
        assert "synthetic-private-error" not in signal.model_dump_json()


def test_known_missing_workflow_reason_is_retained():
    assert attention.error_reason(GithubCheckObservationError("workflow_missing")) == "workflow_missing"


@pytest.mark.invariant
def test_unreadable_since_restarts_only_for_a_different_head():
    first = datetime(2026, 11, 27, 12)
    repeated = first + timedelta(minutes=16)
    next_head = repeated + timedelta(seconds=1)
    item = SimpleNamespace(
        checks_unavailable_since=None, checks_unavailable_reason=None,
        checks_unavailable_head_sha=None, dispatch_status="verifying",
    )
    attention.note_unreadable(item, "api_error", head_sha="a" * 40, now=first)
    attention.note_unreadable(item, "api_error", head_sha="a" * 40, now=repeated)
    assert item.checks_unavailable_since == first
    assert attention.signal(item, now=repeated) is not None

    attention.note_unreadable(item, "permission_missing", head_sha="b" * 40, now=next_head)
    assert item.checks_unavailable_since == next_head
    assert item.checks_unavailable_head_sha == "b" * 40
    assert attention.signal(item, now=next_head) is None
