"""The key file of the phone notifications, and the route of its public key (#3526). Each test has a home of its own."""
import fcntl
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.database import FactoryUser
from app.services import push_keys
from app.services.instance_identity import install_factory_instance, read_factory_instance_id
from app.services.push_keys import PushKeyError, SealedValueError, key_path, load_keys
from app.services.user_sessions import USER_SESSION_HEADER, create_session
from tests.auth_clients import anonymous, gated_app, member
from tests.test_push_messages import assert_keeps
from tests.users.test_user_sessions import signin_config as signin_config
from tests.users.test_users_api import user_store as user_store

FACTORY, OTHER = UUID(int=1), UUID(int=2)
ROUTE = "/api/v1/phone-notifications/key"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


def secrets_of(path):
    return [value for name, value in json.loads(path.read_text()).items() if name.endswith("_key")]


def test_the_first_use_makes_a_private_file_outside_the_backup(home):
    old = os.umask(0o002)
    try:
        keys = load_keys(FACTORY)
    finally:
        os.umask(old)
    path = key_path(FACTORY)
    assert home / ".albiex-synth-city" not in path.parents  # the guide packs that folder as a backup
    assert (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]
    assert load_keys(FACTORY).public_key == keys.public_key != load_keys(OTHER).public_key
    assert not [secret for secret in secrets_of(path) if secret in repr(keys)]


def test_two_first_uses_at_once_make_one_key(monkeypatch):
    both, lock = Barrier(2), fcntl.flock

    def after_both_found_no_file(*args):
        both.wait(5)
        lock(*args)

    monkeypatch.setattr(push_keys, "fcntl", SimpleNamespace(flock=after_both_found_no_file, LOCK_EX=fcntl.LOCK_EX))
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(load_keys, (FACTORY, FACTORY))
    assert first.public_key == second.public_key == load_keys(FACTORY).public_key


def _rewrite(change):
    def damage(path, monkeypatch):
        path.write_text(change(path.read_text()))
    return damage


def _field(name, value):
    return _rewrite(lambda text: json.dumps(json.loads(text) | {name: value}))


def _link(path, monkeypatch):
    path.symlink_to(path.rename(path.with_name("elsewhere")))


def _other_owner(path, monkeypatch):
    monkeypatch.setattr(push_keys.os, "geteuid", lambda: path.stat().st_uid + 1)


@pytest.mark.parametrize("harm, reason", [
    (_rewrite(lambda text: text[:-20]), "damaged"),
    (_rewrite(lambda text: ""), "damaged"),
    (_rewrite(lambda text: "[" * 3000), "damaged"),
    (_rewrite(lambda text: text + " " * 5000), "damaged"),
    (_field("storage_key", "A" * 43), "damaged"),  # the checksum does not fit
    (_field("version", 2), "damaged"),
    (lambda path, _: path.chmod(0o640), "not private"),
    (lambda path, _: path.chmod(0o604), "not private"),
    (lambda path, _: path.parent.chmod(0o770), "not private"),
    (lambda path, _: os.link(path, path.with_name("second")), "not private"),
    (_other_owner, "not private"),
    (_link, "ELOOP"),
    (lambda path, _: (path.unlink(), path.mkdir()), "not private"),
])
def test_an_unusable_file_is_refused_and_stays(harm, reason, monkeypatch, caplog):
    load_keys(FACTORY)
    path = key_path(FACTORY)
    secrets = secrets_of(path)
    harm(path, monkeypatch)
    before = path.lstat()
    with pytest.raises(PushKeyError, match=reason) as refused:
        load_keys(FACTORY)
    assert_keeps([*secrets, str(path)], refused.value, caplog.text)
    after = path.lstat()
    assert (after.st_ino, after.st_mtime_ns, after.st_mode) == (before.st_ino, before.st_mtime_ns, before.st_mode)


def test_a_sealed_value_opens_only_in_its_place_and_with_its_key():
    keys = load_keys(FACTORY)
    sealed = keys.seal("https://push.example/synthetic-topic", "registration 7: address")
    assert "synthetic-topic" not in sealed != keys.seal("https://push.example/synthetic-topic", "registration 7: address")
    assert load_keys(FACTORY).open(sealed, "registration 7: address") == "https://push.example/synthetic-topic"

    path = key_path(FACTORY)
    secrets = [*secrets_of(path), sealed]
    path.unlink()  # a lost file: the next use makes a new key
    changed = sealed[:-6] + ("A" if sealed[-6] != "A" else "B") + sealed[-5:]
    for opener, value, context in ((keys, sealed, "registration 8: address"), (keys, changed, "registration 7: address"),
                                   (keys, "", "registration 7: address"), (keys, "1.é", "registration 7: address"),
                                   (load_keys(FACTORY), sealed, "registration 7: address")):
        with pytest.raises(SealedValueError) as refused:
            opener.open(value, context)
        assert_keeps(secrets, refused.value)


@pytest.mark.asyncio
@pytest.mark.invariant
async def test_signed_in_people_and_their_phones_read_the_public_key(signin_config, user_store, monkeypatch, caplog):
    monkeypatch.setattr(signin_config, "mobile_session_max_hours", 1, raising=False)
    monkeypatch.setattr(signin_config, "mobile_session_idle_minutes", 60, raising=False)
    async with user_store() as db:
        await install_factory_instance(await db.connection())
        await db.commit()
        factory = await read_factory_instance_id(db)
        with gated_app(user_store) as app:
            async with anonymous(app) as caller:
                assert (await caller.get(ROUTE)).status_code == 401
            assert not key_path(factory).exists()
            async with member(app, db) as caller:
                answer = await caller.get(ROUTE)
                assert (answer.status_code, answer.headers["cache-control"]) == (200, "no-store")
                assert answer.json() == {"public_key": load_keys(factory).public_key}
                owner = await db.scalar(select(FactoryUser.id))
                phone = await create_session(db, owner, "mobile", None)
                await db.commit()
                async with anonymous(app) as device:
                    assert (await device.get(ROUTE, headers={USER_SESSION_HEADER: phone})).json() == answer.json()

                path = key_path(factory)
                path.chmod(0o644)
                answer = await caller.get(ROUTE)
                assert (answer.status_code, answer.headers["cache-control"]) == (503, "no-store")
                assert "Delete it" in answer.json()["detail"] and str(path) not in answer.text
                assert str(path) in caplog.text
                assert not [secret for secret in secrets_of(path) if secret in answer.text + caplog.text]
