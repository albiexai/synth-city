"""The one-time code of local sign-in: one code makes one session, only on this computer (v4.7 SI-A4a)."""

import asyncio
import json
import logging
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.config import settings
from app.models.database import FactoryAuditEvent, FactoryUser, SigninAttempt, UserSession
from app.services import github_device_signin, local_signin
from app.services.github_signin import SigninError
from app.services.user_bootstrap import bootstrap_user_id
from tests import auth_clients as callers
from tests.test_auth_clients import session_maker as session_maker

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]

COMPLETE = f"{settings.api_v1_prefix}/auth/local/complete"
STATUS = f"{settings.api_v1_prefix}/auth/status"
INVALID = (400, {"detail": "local_code_invalid"})
UNKNOWN = "x" * 32
# Sign-in as in v4.6: GitHub only, with all five settings.
SWITCH_OFF = {
    "signin_required": False, "github_oauth_client_id": "synthetic-client",
    "github_oauth_client_secret": "synthetic-secret", "operator_token": "synthetic-key",
    "synth_city_public_url": "https://factory.invalid", "mail_capability_tokens_required": True,
}


@pytest_asyncio.fixture
async def factory(session_maker):  # noqa: F811
    """A factory with its first admin, and with another admin who has the lower id."""
    async with session_maker.begin() as db:
        db.add(FactoryUser(display_name="Other admin", role="admin", github_login="other"))
        await db.flush()
        await bootstrap_user_id(db)
    return session_maker


async def issue(maker):
    async with maker() as db:
        return await local_signin.issue_local_code(db)


async def redeem(maker, code, client="browser", remember=False):
    async with maker() as db:
        return await local_signin.redeem_local_code(db, code, client, remember, "fixture")


async def refused(redemption):
    with pytest.raises(SigninError) as error:
        await redemption
    return error.value.status, {"detail": error.value.code}


async def sessions(maker):
    async with maker() as db:
        return (await db.scalars(select(UserSession).order_by(UserSession.id))).all()


def here(app, **changes):
    """A browser or a terminal on the factory's own computer, without a credential."""
    return callers._caller(app, **{"base_url": "http://localhost:8000", **changes})


def answer(response):
    assert response.headers["cache-control"] == "no-store"
    return response.status_code, response.json()


class Clock:
    def __init__(self, monkeypatch):
        self.now = local_signin._utc_now()
        monkeypatch.setattr(local_signin, "_utc_now", lambda: self.now)


class LockQueue:
    """Stops the first ``places`` callers that ask for the policy lock, so all have done the look without it."""

    def __init__(self, monkeypatch, places=1):
        self.full, self.open, self.waiting = asyncio.Event(), asyncio.Event(), 0
        take_lock = local_signin.serialize_policy_write

        async def queue(db):
            self.waiting += 1
            if self.waiting <= places:
                if self.waiting == places:
                    self.full.set()
                await self.open.wait()
            await take_lock(db)

        monkeypatch.setattr(local_signin, "serialize_policy_write", queue)

    async def run(self, *redemptions, meanwhile=None):
        tasks = [asyncio.create_task(redemption) for redemption in redemptions]
        await asyncio.wait_for(self.full.wait(), 5)
        result = await meanwhile if meanwhile is not None else None
        self.open.set()
        return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10), result


async def test_code_works_once(factory):
    code = await issue(factory)
    with callers.gated_app(factory) as app:
        async with here(app) as browser:
            first = await browser.post(COMPLETE, json={"code": code, "client": "browser"})
            assert answer(first)[0] == 200
            assert answer(await browser.post(COMPLETE, json={"code": code, "client": "browser"})) == INVALID
            assert answer(await browser.post(COMPLETE, json={"code": UNKNOWN, "client": "browser"})) == INVALID
    assert len(await sessions(factory)) == 1


async def test_two_redemptions_at_once_make_one_session(factory, monkeypatch):
    code = await issue(factory)
    results, _ = await LockQueue(monkeypatch, places=2).run(redeem(factory, code), redeem(factory, code))
    failed = [result for result in results if isinstance(result, SigninError)]
    assert [(error.status, error.code) for error in failed] == [(400, "local_code_invalid")]
    assert len(await sessions(factory)) == 1


async def test_new_code_cancels_the_old_one(factory, monkeypatch):
    old = await issue(factory)
    new = await issue(factory)
    assert await refused(redeem(factory, old)) == INVALID
    # The next code comes after the look at this one, and before its lock.
    (result,), newest = await LockQueue(monkeypatch).run(redeem(factory, new), meanwhile=issue(factory))
    assert isinstance(result, SigninError) and result.code == "local_code_invalid"
    assert await sessions(factory) == []
    await redeem(factory, newest)


async def test_code_expires_after_ten_minutes(factory, monkeypatch):
    clock = Clock(monkeypatch)
    code = await issue(factory)
    clock.now += timedelta(minutes=10)
    assert await refused(redeem(factory, code)) == INVALID
    clock.now -= timedelta(seconds=1)
    await redeem(factory, code)


async def test_code_that_expires_while_waiting_for_the_lock_is_refused(factory, monkeypatch):
    clock = Clock(monkeypatch)
    code = await issue(factory)

    async def ten_minutes_pass():
        clock.now += timedelta(minutes=10)

    (result,), _ = await LockQueue(monkeypatch).run(redeem(factory, code), meanwhile=ten_minutes_pass())
    assert isinstance(result, SigninError) and result.code == "local_code_invalid"
    assert await sessions(factory) == []


async def test_a_failed_sign_in_leaves_the_code_usable(factory, monkeypatch):
    code = await issue(factory)

    async def broken(*args, **fields):
        raise RuntimeError("synthetic audit failure")

    with monkeypatch.context() as patch:
        patch.setattr(local_signin, "record_event", broken)
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            await redeem(factory, code)
    assert await sessions(factory) == []
    await redeem(factory, code)


async def test_local_code_does_not_use_a_device_place(factory):
    now = local_signin._utc_now()
    async with factory.begin() as db:
        db.add_all(SigninAttempt(handle_sha256=f"{n:064}", flow="mobile" if n % 2 else "device", created_at=now,
                                 expires_at=now + timedelta(minutes=5)) for n in range(198))
        # A device row is never a local code, even with the digest of one.
        db.add(SigninAttempt(handle_sha256=local_signin._digest(UNKNOWN), flow="device", created_at=now,
                             expires_at=now + timedelta(minutes=5)))
    await issue(factory)  # keeps the 199 sign-ins that wait for GitHub
    assert await refused(redeem(factory, UNKNOWN)) == INVALID
    async with factory() as db:
        await github_device_signin._reserve_start(db, "a" * 64, "device")
        with pytest.raises(SigninError, match="too_many_signin_attempts"):
            await github_device_signin._reserve_start(db, "b" * 64, "device")


async def test_route_is_404_with_the_switch_off(factory, monkeypatch):
    code = await issue(factory)
    body = {"code": code, "client": "browser"}
    with callers.gated_app(factory) as app:
        async with here(app) as browser, here(app, address="203.0.113.9") as remote:
            with monkeypatch.context() as patch:
                for name, value in SWITCH_OFF.items():
                    patch.setattr(settings, name, value)
                for caller in (browser, remote):
                    assert answer(await caller.post(COMPLETE, json=body)) == (404, {"detail": "signin_not_configured"})
                status = await browser.get(STATUS)
                assert status.json()["signin_enabled"] and "local_signin_available" not in status.json()
                assert "cache-control" not in status.headers
            assert answer(await browser.get(STATUS))[1]["local_signin_available"] is True
            assert answer(await remote.get(STATUS))[1]["local_signin_available"] is False
            assert answer(await browser.post(COMPLETE, json=body))[0] == 200


async def test_remote_request_is_refused_and_does_not_use_up_the_code(factory):
    code = await issue(factory)
    with callers.gated_app(factory) as app:
        async with here(app) as browser, here(app, address="203.0.113.9") as remote:
            for sent in (code, UNKNOWN, None):
                body = {"code": sent, "client": "browser"}
                for response in (
                    await remote.post(COMPLETE, json=body),
                    await browser.post(COMPLETE, json=body, headers={"X-Forwarded-For": "203.0.113.9"}),
                    await browser.post(COMPLETE, json=body, headers={"Origin": "https://page.invalid"}),
                ):
                    assert answer(response) == (403, {"detail": "local_signin_requires_local_request"})
            assert answer(await browser.post(COMPLETE, json={"code": code, "client": "browser"}))[0] == 200


async def test_many_wrong_codes_do_not_block_the_right_one(factory, monkeypatch):
    code = await issue(factory)

    async def lock(db):
        raise AssertionError("a wrong code asked for the factory's write lock")

    with callers.gated_app(factory) as app:
        async with here(app) as browser:
            with monkeypatch.context() as patch:
                patch.setattr(local_signin, "serialize_policy_write", lock)
                for n in range(60):
                    wrong = {"code": f"{n:032}", "client": "browser"}
                    assert answer(await browser.post(COMPLETE, json=wrong)) == INVALID
            assert answer(await browser.post(COMPLETE, json={"code": code, "client": "browser"}))[0] == 200


@pytest.mark.parametrize("linked", [False, True], ids=["before a GitHub login", "after a GitHub login"])
async def test_redeemed_session_is_the_bootstrap_admin(linked, factory):
    async with factory.begin() as db:
        admin = await db.get_one(FactoryUser, await bootstrap_user_id(db))
        if linked:
            admin.github_login, admin.github_user_id = "director", 91
    code = await issue(factory)
    with callers.gated_app(factory) as app:
        async with here(app) as browser:
            status, body = answer(await browser.post(COMPLETE, json={"code": code, "client": "browser"}))
            assert (status, body["user"]["user_id"], body["user"]["role"]) == (200, admin.id, "admin")
            me = await browser.get(f"{settings.api_v1_prefix}/auth/me",
                                   headers={callers.USER_SESSION_HEADER: body["session_token"]})
            assert (me.status_code, me.json()["user_id"]) == (200, admin.id)
            assert me.json()["github_login"] == ("director" if linked else None)
    session, = await sessions(factory)
    assert (session.sign_in_method, session.client) == ("local", "browser")
    async with factory() as db:
        assert (await db.get_one(FactoryUser, admin.id)).last_signed_in_at is not None


async def test_me_says_how_the_person_signed_in(factory, monkeypatch):
    """The web offers the claim card to a local session. The key has no way of signing in, and v4.6 has no field."""
    async def method(caller):
        answered = await caller.get(f"{settings.api_v1_prefix}/auth/me")
        assert answered.status_code == 200
        return answered.json().get("sign_in_method", "left out")

    with callers.gated_app(factory) as app:
        async with factory() as db, callers.local_person(app, db, "admin") as local, callers.admin(app, db) as github, \
                callers.emergency_key(app) as key:
            assert [await method(caller) for caller in (local, github, key)] == ["local", "github", "left out"]
            for name, value in SWITCH_OFF.items():
                monkeypatch.setattr(settings, name, value)
            assert await method(github) == "left out"


async def test_code_is_not_in_the_database_the_audit_or_the_log(factory, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    code = await issue(factory)
    issued = (tmp_path / "callers.db").read_bytes()
    token, admin = await redeem(factory, code)
    redeemed = (tmp_path / "callers.db").read_bytes()
    for secret in (code, token):
        assert secret.encode() not in issued + redeemed
        assert secret not in caplog.text
    async with factory() as db:
        events = (await db.scalars(select(FactoryAuditEvent).order_by(FactoryAuditEvent.id))).all()
    assert [(e.event_kind, e.source, e.actor_kind, e.actor_user_id, e.sanitized_reason) for e in events] == [
        ("local_signin_code_issued", "local_signin", "system", None, None),
        ("user_signin", "local_signin", "user", admin.id, "client=browser"),
    ]


async def test_malformed_body_says_nothing_and_leaves_the_code_usable(factory):
    code = await issue(factory)
    right = {"code": code, "client": "browser"}
    malformed = [
        b"", b"not json", b"[" * 1000, b"[]", b"\xff",
        *(json.dumps(body).encode() for body in (
            {"client": "browser"}, {"code": code}, {**right, "client": "mobile"}, {**right, "client": ["browser"]},
            {**right, "code": [code]}, {**right, "code": code + "x"}, {**right, "code": code[:-1]},
            {**right, "code": code + "\n"}, {**right, "code": "é" * 32}, {**right, "padding": "x" * 1024})),
    ]
    for bad in ("", code[:-1], code + "x", code + "\n", "é" * 32, code[:-1] + "."):
        # Without a session: the format is checked before the database is used.
        assert await refused(local_signin.redeem_local_code(None, bad, "browser", False, None)) == INVALID
    with callers.gated_app(factory) as app:
        async with here(app) as browser:
            for body in malformed:
                assert answer(await browser.post(COMPLETE, content=body)) == INVALID, body[:80]
            for remember in (True, "yes", None):
                body = {"code": code, "client": "device", "remember": remember}
                assert answer(await browser.post(COMPLETE, json=body)) == (422, {"detail": "remember_browser_only"})
            for body in ({"client": "device", "remember": False}, {"client": "browser", "remember": "yes"},
                         {"client": "browser", "remember": True}):
                assert answer(await browser.post(COMPLETE, json={"code": code, **body}))[0] == 200
                code = await issue(factory)
    assert [(row.client, row.remembered) for row in await sessions(factory)] == [
        ("device", False), ("browser", False), ("browser", True)]
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(SigninAttempt)) == 1  # each code replaced the last one
