"""Chat images: a row that is complete or not ready, and a file that is complete or not there (v4.7, #3395)."""
import asyncio
import errno
import grp
import hashlib
import os
import pwd
import stat
from dataclasses import replace
from datetime import UTC, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models.database import ConversationImage, ConversationMessage, ConversationPart
from app.services.conversation import images
from app.services.installation.layout import InstallationLayout
from tests.conversation.conftest import ACTOR, NOW, link
from tests.conversation.test_retention import ago, image, message, store

pytestmark = pytest.mark.asyncio

ADDRESS = "sqlite+aiosqlite:////srv/factory/synth.db"
KEY = hashlib.sha256(b"/srv/factory/synth.db").hexdigest()[:16]
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic picture " * 20
TYPES = {
    "png": ("image/png", PNG), "jpg": ("image/jpeg", b"\xff\xd8\xff" + b"j" * 40),
    "gif": ("image/gif", b"GIF89a" + b"g" * 40), "webp": ("image/webp", b"RIFF\x10\0\0\0WEBPVP8 "),
}


@pytest.fixture(params=["quick_start", "dedicated"])
def layout(request, tmp_path, monkeypatch):
    """Both modes with the one user that a test has. IM-0 measured the other user of a dedicated factory."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    user, work = pwd.getpwuid(os.geteuid()).pw_name, tmp_path / "work"
    work.mkdir()
    work.chmod(0o2770)
    return InstallationLayout(
        mode=request.param, controller_user=user, agent_user=user, install_root=tmp_path / "checkout",
        shared_group=grp.getgrgid(os.getegid()).gr_name if request.param == "dedicated" else None,
        state_dir=tmp_path / "checkout" / "backend", work_root=work, controller_unit=None, tmux_unit=None, wsl=False)


def dedicated(layout, work) -> images.ImageFolder:
    """The folder for images when the same installation has two users, and so a work root."""
    work.mkdir(exist_ok=True)
    work.chmod(0o2770)
    layout = layout.model_copy(update={
        "mode": "dedicated", "work_root": work, "shared_group": grp.getgrgid(os.getegid()).gr_name})
    return images.ImageFolder(layout, layout.chat_image_dir(KEY))


async def pieces(content: bytes, size: int = 7):
    for start in range(0, len(content), size):
        yield content[start:start + size]


def folder_of(layout, address=ADDRESS) -> images.ImageFolder:
    return images.image_folder(address, layout)


async def write(layout, content=PNG, position=1):
    return await images.write_image(folder_of(layout), pieces(content), position=position)


def files(layout) -> list[str]:
    folder = folder_of(layout).path
    return sorted(os.listdir(folder)) if folder.is_dir() else []


def mode(path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


async def seed(sessions, state="waiting", **columns) -> None:
    async with sessions.begin() as db:
        db.add(ConversationMessage(
            id=1, link_id=1, actor_id=ACTOR, conversation_id=uuid4(), seq=1, direction="in", speaker="owner",
            kind="text", content_kind="image", channel="slack", account_key="T1:A1", chat_key="D1", reference="ABC234",
            body="", state="waiting", created_at=NOW, state_changed_at=NOW))
        await db.flush()
        db.add(ConversationPart(id=1, message_id=1, part_no=1, start=0, end=0, state="waiting", created_at=NOW))
        await db.flush()
        db.add(ConversationImage(id=1, message_id=1, position=1, state=state, created_at=NOW, **columns))


@pytest.mark.parametrize("extension", TYPES)
async def test_a_stored_image_has_the_rights_of_the_mode_and_opens_again(layout, extension):
    mime_type, content = TYPES[extension]
    stored = await write(layout, content, position=2)
    folder, file = folder_of(layout).path, folder_of(layout).path / stored.file_name
    dedicated = layout.mode == "dedicated"
    assert folder == (layout.work_root / f".chat-images-{KEY}" if dedicated
                      else layout.work_root.parent / "home" / ".albiex-synth-city" / f"chat-images-{KEY}")
    assert not folder.is_relative_to(layout.install_root)
    assert (mode(folder), mode(file)) == ((0o2750, 0o640) if dedicated else (0o700, 0o600))
    assert (folder.stat().st_gid, file.stat().st_gid) == (os.getegid(), os.getegid())
    assert stored.file_name.endswith(f"-2.{extension}") and files(layout) == [stored.file_name]
    assert (stored.mime_type, stored.size_bytes, stored.sha256) == (
        mime_type, len(content), hashlib.sha256(content).hexdigest())
    with await images.open_image(folder_of(layout), stored) as opened:
        assert opened.read() == content


@pytest.mark.parametrize("content, code", [
    (b"", "image_empty"), (b"<!DOCTYPE html><title>Sign in</title>", "image_wrong_type"),
    (b"\x89PN", "image_wrong_type"), (PNG + b"x" * 1000, "image_too_large")], ids=["empty", "a page", "too short", "too large"])
async def test_another_file_is_refused_and_nothing_stays(layout, monkeypatch, content, code):
    monkeypatch.setattr(settings, "bridge_attachment_max_bytes", len(PNG))
    read = 0

    async def counted():
        nonlocal read
        async for piece in pieces(content):
            read += len(piece)
            yield piece

    with pytest.raises(images.ImageRefused) as refused:
        await images.write_image(folder_of(layout), counted(), position=1)
    assert refused.value.code == code and files(layout) == []
    # It stops at the first piece that decides, not at the end of the file.
    assert read <= {"image_wrong_type": 14, "image_too_large": len(PNG) + 7}.get(code, 0)
    assert (await write(layout)).size_bytes == len(PNG)  # exactly the limit


async def test_the_file_has_no_name_of_an_image_until_it_is_complete(layout):
    """So a controller that stops in the middle leaves nothing that a row could mean."""
    async def looked_at():
        async for piece in pieces(PNG):
            yield piece
            [temporary] = files(layout)
            assert not images.FILE_NAME.fullmatch(temporary) and mode(folder_of(layout).path / temporary) == 0o600

    stored = await images.write_image(folder_of(layout), looked_at(), position=1)
    assert images.FILE_NAME.fullmatch(stored.file_name) and files(layout) == [stored.file_name]


@pytest.mark.parametrize("stop", [
    "error of the source", "cancelled", "full disk", "folder not on disk", "cancelled at the folder",
    "cancelled at the end"])
async def test_a_stop_in_the_middle_leaves_no_file(layout, monkeypatch, caplog, stop):
    async def broken():
        yield PNG
        if stop == "error of the source":
            raise ConnectionError("synthetic")
        if stop == "cancelled":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

    sync, rename = os.fsync, images.pane_hub._rename_noreplace

    def full(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == (stop == "folder not on disk"):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "private name")
        sync(fd)

    async def work():
        task, loop = asyncio.current_task(), asyncio.get_running_loop()

        def then_cancel(source, target, folder):
            rename(source, target, folder)
            if bool(images.FILE_NAME.fullmatch(target)) == (stop == "cancelled at the end"):
                loop.call_soon_threadsafe(task.cancel)

        if stop.startswith("cancelled at"):
            monkeypatch.setattr(images.pane_hub, "_rename_noreplace", then_cancel)
        await images.write_image(folder_of(layout), broken(), position=1)

    disk = stop in ("full disk", "folder not on disk")
    if disk:
        monkeypatch.setattr(images.os, "fsync", full)
    expected = {"error of the source": ConnectionError} | ({stop: images.ImageStorageFailed} if disk else {})
    with pytest.raises(expected.get(stop, asyncio.CancelledError)) as error:
        await asyncio.create_task(work())
    assert files(layout) == []
    assert "private name" not in caplog.text + str(error.value)
    assert ("No space left on device" in caplog.text) == disk


@pytest.mark.parametrize("instead", ["link", "file", "other rights"])
async def test_something_else_in_the_place_of_the_folder_is_refused(layout, tmp_path, caplog, instead):
    folder, elsewhere = folder_of(layout).path, tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    folder.parent.mkdir(parents=True, exist_ok=True)
    if instead == "link":
        folder.symlink_to(elsewhere, target_is_directory=True)
    elif instead == "file":
        folder.write_bytes(b"synthetic")
    else:
        folder.mkdir()
        folder.chmod(0o755)
    before = folder.lstat()
    stored = images.StoredImage(f"{'0' * 32}-1.png", "image/png", 1, "x")
    for use in (write(layout), images.open_image(folder_of(layout), stored)):
        with pytest.raises(images.ImageStorageFailed) as error:
            await use
        assert str(tmp_path) not in str(error.value) + caplog.text
    assert "The folder for chat images cannot be used" in caplog.text
    assert folder.lstat() == before and list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("change", ["missing", "no folder", "shorter", "same size", "link", "pipe", "a folder", "other owner"])
async def test_a_changed_file_is_not_opened(layout, monkeypatch, tmp_path, change):
    stored = await write(layout)
    file = folder_of(layout).path / stored.file_name
    if change == "other owner":
        monkeypatch.setattr(images.os, "geteuid", lambda: os.getuid() + 1)
        monkeypatch.setattr(images, "_open_folder", lambda *_, **__: (os.open(file.parent, os.O_RDONLY), None))
    elif change in ("shorter", "same size"):
        file.write_bytes(PNG[:-1] if change == "shorter" else PNG[:-1] + b"!")
    else:
        file.unlink()
        if change == "no folder":
            file.parent.rmdir()
        elif change == "link":
            (tmp_path / "copy").write_bytes(PNG)
            file.symlink_to(tmp_path / "copy")
        elif change == "pipe":
            os.mkfifo(file)
        elif change == "a folder":
            file.mkdir()
            stored = replace(stored, size_bytes=file.stat().st_size)
    with pytest.raises(images.ImageUnavailable) as error:
        await asyncio.wait_for(images.open_image(folder_of(layout), stored), 5)
    assert stored.file_name not in str(error.value)


@pytest.mark.parametrize("back", ["later", "between two looks"])
async def test_an_image_is_not_lost_while_the_work_root_is_away(layout, monkeypatch, back):
    """With one user there is no work root, so there a missing folder is lost."""
    stored, folder, find = await write(layout), folder_of(layout), images._open_folder
    root, elsewhere = folder.path.parent, folder.path.parent.with_name("elsewhere")

    def away_for_a_moment(*args, **options):
        root.rename(elsewhere)
        try:
            return find(*args, **options)
        finally:
            elsewhere.rename(root)

    with monkeypatch.context() as patch:
        if back == "later":
            root.rename(elsewhere)
        else:
            patch.setattr(images, "_open_folder", away_for_a_moment)
        with pytest.raises(images.ImageStorageFailed if layout.mode == "dedicated" else images.ImageUnavailable):
            await images.open_image(folder, stored)
    if back == "later":
        elsewhere.rename(root)
    with await images.open_image(folder, stored) as file:
        assert file.read() == PNG


@pytest.mark.parametrize("kind, content, mime_type, extension", [
    ("pdf", b"%PDF-1.7\nsynthetic", "application/pdf", "pdf"),
    ("text", "Año;1\n".encode() * 9, "text/plain", "txt")])
async def test_a_file_is_stored_only_for_a_caller_that_allows_its_kind(layout, kind, content, mime_type, extension):
    folder, others = folder_of(layout), {"image", "pdf", "text"} - {kind}
    for refusing in ({}, {"allowed": frozenset(others - {"text"})}):
        with pytest.raises(images.ImageRefused, match="^image_wrong_type$"):
            await images.write_image(folder, pieces(content), position=1, **refusing)
    assert files(layout) == []
    stored = await images.write_image(folder, pieces(content), position=3, allowed=frozenset({"image", kind}))
    assert stored.mime_type == mime_type and stored.file_name.endswith(f"-3.{extension}")
    assert files(layout) == [stored.file_name]
    with await images.open_image(folder, stored) as opened:
        assert opened.read() == content


@pytest.mark.parametrize("extension", ["md", "csv", "json"])
async def test_a_file_with_every_known_ending_opens_again(layout, extension):
    stored = await write(layout)
    renamed = replace(stored, file_name=f"{stored.file_name.removesuffix('png')}{extension}")
    os.rename(folder_of(layout).path / stored.file_name, folder_of(layout).path / renamed.file_name)
    with await images.open_image(folder_of(layout), renamed) as opened:
        assert opened.read() == PNG


@pytest.mark.parametrize("name", [f"{'0' * 32}-1.html", "../secret.png", "/etc/hostname", ".hidden", None])
async def test_only_a_name_that_the_factory_made_is_opened(layout, name):
    await write(layout)
    for made in (".hidden", f"{'0' * 32}-1.html"):
        (folder_of(layout).path / made).write_bytes(PNG)
    (folder_of(layout).path.parent / "secret.png").write_bytes(PNG)
    image = images.StoredImage(name, "image/png", len(PNG), hashlib.sha256(PNG).hexdigest())
    with pytest.raises(images.ImageUnavailable):
        await images.open_image(folder_of(layout), image)


async def test_a_stop_between_the_file_and_the_row(layout, sessions):
    """The row still waits, so a second try is possible. The first file stays for the clean-up of IM-1b."""
    await seed(sessions, external_file_id="F1")
    first = await write(layout)
    async with sessions() as db:
        assert (await db.get_one(ConversationImage, 1)).state == "waiting"
    second = await write(layout)
    assert files(layout) == sorted([first.file_name, second.file_name])
    async with sessions.begin() as db:
        assert await images.mark_ready(db, 1, second)
    async with sessions.begin() as db:
        assert not await images.mark_ready(db, 1, first)  # it waits no more
    async with sessions() as db:
        row = await db.get_one(ConversationImage, 1)
        assert (row.state, row.external_file_id, row.file_name) == ("ready", "F1", second.file_name)
        with await images.open_image(folder_of(layout), row) as opened:
            assert opened.read() == PNG


READY = {"file_name": f"{'0' * 32}-1.png", "mime_type": "image/png", "size_bytes": 9, "sha256": "0" * 64}


@pytest.mark.parametrize("missing", READY)
async def test_the_database_refuses_a_ready_image_without_its_file(sessions, missing):
    with pytest.raises(IntegrityError):
        await seed(sessions, "ready", **{**READY, missing: None})
    await seed(sessions, "ready", **READY)


@pytest.mark.parametrize("columns", [{"position": 1}, {"position": 2, "part_id": 1}])
async def test_a_position_and_a_part_have_one_image(sessions, columns):
    await seed(sessions, part_id=1)
    with pytest.raises(IntegrityError):
        async with sessions.begin() as db:
            db.add(ConversationImage(id=2, message_id=1, state="waiting", created_at=NOW, **columns))


def lay(layout, name, *, hours=2.0, address=ADDRESS) -> str:
    """A file in the folder of this database, last written so long before NOW."""
    folder = folder_of(layout, address)
    os.close(images._open_folder(folder, create=True)[0])
    (folder.path / name).write_bytes(b"synthetic")
    written = (NOW - timedelta(hours=hours)).replace(tzinfo=UTC).timestamp()
    os.utime(folder.path / name, (written, written))
    return name


def picture(number: int) -> str:
    return f"{number:032x}-1.png"


async def clean(layout, sessions, address=ADDRESS):
    await images.delete_unneeded(folder_of(layout, address), sessions, now=NOW)


async def test_a_database_keeps_its_folder_and_a_copy_gets_another(layout, tmp_path, monkeypatch):
    """The place decides, not what is in it: a copy has the same id of the instance."""
    monkeypatch.chdir(tmp_path)
    file, copy = tmp_path / "synth.db", tmp_path / "copy.db"
    file.write_bytes(b"the same")
    copy.write_bytes(b"the same")
    (tmp_path / "link.db").symlink_to(file)
    (tmp_path / "folder").symlink_to(tmp_path, target_is_directory=True)
    mine = folder_of(layout, f"sqlite+aiosqlite:///{file}")
    assert images.images_available(f"sqlite+aiosqlite:///{file}")
    for same in ("./synth.db", "link.db", f"{tmp_path}/folder/synth.db", f"file:{file}?mode=rw&uri=true"):
        assert folder_of(layout, f"sqlite+aiosqlite:///{same}") == mine
    assert folder_of(layout, f"sqlite+aiosqlite:///{copy}").path != mine.path


async def test_the_folder_of_a_postgresql_database_does_not_depend_on_who_signs_in(layout, monkeypatch, caplog):
    def of(rest):
        return folder_of(layout, f"postgresql+asyncpg://{rest}")

    hashed, sha256 = [], hashlib.sha256
    monkeypatch.setattr(images.hashlib, "sha256", lambda value: hashed.append(value) or sha256(value))
    same = [of("one:private-word@h:5432/db"), of("two@h:5432/db"), of("two@/db?host=h&port=5432")]
    assert same[0] == same[1] == same[2] and set(hashed) == {b"postgresql\nh\n5432\ndb"}
    others = [of("one@h:5432/other"), of("one@h:5433/db"), of("one@i:5432/db")]
    assert len({folder.path for folder in [same[0], *others]}) == 4


@pytest.mark.parametrize("address", [
    "sqlite+aiosqlite://", "sqlite+aiosqlite:///:memory:", "postgresql+asyncpg://one@h:5432",
    "postgresql+asyncpg:///db?port=5432", "postgresql+asyncpg://one@h/db", "postgresql+asyncpg://one@h/db?port=",
    "postgresql+asyncpg://one@h:0/db"])
@pytest.mark.parametrize("port", [None, "5433"])
async def test_a_database_without_a_fixed_place_has_no_folder(layout, monkeypatch, address, port):
    """PostgreSQL then takes the name of the user, or what the environment says. So two could have the same place."""
    monkeypatch.delenv("PGPORT", raising=False)
    if port:
        monkeypatch.setenv("PGPORT", port)
    assert folder_of(layout, address) is None and not images.images_available(address)


async def test_the_layout_of_the_installation_is_read_or_the_folder_is_not_known(layout, monkeypatch):
    errors = []
    monkeypatch.setattr(images.installation, "load_layout",
                        lambda: images.installation.LayoutResult(layout, "file", None, errors))
    assert images.image_folder(ADDRESS) == folder_of(layout)
    errors.append("work_root: missing")
    with pytest.raises(images.ImageStorageFailed):
        images.image_folder(ADDRESS)


@pytest.mark.parametrize("name, columns, stays", [
    ("waiting", {"state": "waiting", "days": 8}, True),
    ("in delivery", {"state": "delivering", "days": 8}, True),
    ("in delivery, link removed", {"state": "delivering", "days": 1, "link_id": 3}, True),
    ("to be sent", {"state": "queued", "days": 8, "direction": "out"}, True),
    ("sent", {"state": "sent", "days": 0, "direction": "out"}, False),
    ("not sent", {"state": "failed", "days": 0, "direction": "out"}, False),
    ("delivered", {"days": 6.99}, True),
    ("delivered before", {"days": 7}, False),
    ("maybe arrived", {"state": "may_not_have_arrived", "days": 6}, True),
    ("answered", {"state": "answered", "days": 6}, True),
    ("answered now", {"state": "answered", "days": 7, "state_changed_at": NOW}, False),
    ("taken back", {"state": "failed", "state_reason": "deleted", "days": 0}, False),
    ("changed", {"state": "failed", "state_reason": "edited", "days": 0}, False),
    ("failed", {"state": "failed", "state_reason": "link_lost", "days": 0}, False),
    ("expired", {"state": "expired", "days": 0}, False),
    ("not from the owner", {"days": 0, "direction": "out"}, False),
    ("link removed", {"days": 1, "link_id": 3}, False),
])
async def test_a_file_stays_while_its_row_needs_it(layout, sessions, name, columns, stays):
    row = {**READY, "file_name": picture(1), "state": "ready"}
    await store(sessions, link(3, removed_at=NOW, removed_reason="owner"), message(1, **columns), image(1, 1, **row))
    lay(layout, picture(1), hours=24 * 9)
    await clean(layout, sessions)
    assert files(layout) == [picture(1)] * stays, name


async def test_a_file_without_a_row_stays_for_an_hour(layout, sessions):
    """Also a temporary one. A row that does not say ``ready`` needs no file, and a folder is never touched."""
    await store(sessions, message(1, days=0, state="waiting"), image(1, 1, file_name=picture(5)))
    for name, hours in [(picture(1), 0.99), (".new.part", 0.99), (picture(3), 1.01),
                        (".old.part", 1.01), (picture(5), 1.01), ("another", 1.01)]:
        lay(layout, name, hours=hours)
    inside = folder_of(layout).path / "inside"
    inside.mkdir()
    os.utime(inside, (0, 0))
    await clean(layout, sessions)
    await clean(layout, sessions)
    assert files(layout) == [".new.part", picture(1), "inside"]


async def test_two_databases_of_one_user_keep_their_own_files(layout, sessions):
    other = "sqlite+aiosqlite:////srv/another/synth.db"
    for address in (ADDRESS, other):
        lay(layout, picture(1), address=address)
        lay(layout, picture(2), address=address)
    await clean(layout, sessions)
    assert files(layout) == []
    assert sorted(os.listdir(folder_of(layout, other).path)) == [picture(1), picture(2)]
    assert images.delete_all(folder_of(layout)) == (0, 0)
    assert images.delete_all(folder_of(layout, other)) == (2, 0)


async def test_one_file_that_cannot_be_deleted_does_not_stop_the_others(layout, sessions, monkeypatch, caplog):
    for number in (1, 2, 3):
        lay(layout, picture(number))
    unlink = os.unlink

    def refuse(name, **where):
        if name == picture(2):
            raise PermissionError(errno.EPERM, "refused", name)
        unlink(name, **where)

    with monkeypatch.context() as broken:
        broken.setattr(images.os, "unlink", refuse)
        await clean(layout, sessions)
    assert files(layout) == [picture(2)] and "1 files in the folder" in caplog.text
    assert picture(2) not in caplog.text and str(folder_of(layout).path) not in caplog.text
    await clean(layout, sessions)
    assert files(layout) == []


@pytest.mark.parametrize("broken", ["rows", "folder", "work root"])
async def test_nothing_is_deleted_when_something_cannot_be_read(layout, sessions, monkeypatch, broken):
    lay(layout, picture(1))
    folder = folder_of(layout).path
    if broken == "rows":
        def sessions():
            raise RuntimeError("synthetic")
    elif broken == "folder":
        folder.chmod(0o755)
    elif layout.mode == "dedicated":
        layout.work_root.rename(layout.work_root.parent / "elsewhere")
    else:
        pytest.skip("With one user there is no work root to lose")
    with pytest.raises(RuntimeError if broken == "rows" else images.ImageStorageFailed):
        await clean(layout, sessions)
    if broken == "work root":
        with pytest.raises(FileNotFoundError):
            images.delete_all(folder_of(layout))
    else:
        assert os.listdir(folder) == [picture(1)]


async def test_a_file_that_gets_its_row_meanwhile_is_not_deleted(layout, sessions, monkeypatch):
    """The files are listed first. The other way round, this one would be old, and the rows would not know it."""
    needed = images._needed

    async def then_another(*given):
        found = await needed(*given)
        lay(layout, picture(2))
        return found

    lay(layout, picture(1))
    monkeypatch.setattr(images, "_needed", then_another)
    await clean(layout, sessions)
    assert files(layout) == [picture(2)]
