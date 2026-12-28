"""Chat images: a row that is complete or not ready, and a file that is complete or not there (v4.7, #3395)."""
import asyncio
import errno
import grp
import hashlib
import os
import pwd
import stat
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models.database import ConversationImage, ConversationMessage, ConversationPart
from app.services.conversation import images
from app.services.installation.layout import InstallationLayout
from tests.conversation.conftest import ACTOR, NOW

pytestmark = pytest.mark.asyncio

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


async def pieces(content: bytes, size: int = 7):
    for start in range(0, len(content), size):
        yield content[start:start + size]


async def write(layout, content=PNG, position=1):
    return await images.write_image(layout, pieces(content), position=position)


def files(layout) -> list[str]:
    return sorted(os.listdir(layout.chat_image_dir)) if layout.chat_image_dir.is_dir() else []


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
    folder, file = layout.chat_image_dir, layout.chat_image_dir / stored.file_name
    dedicated = layout.mode == "dedicated"
    assert folder == (layout.work_root / ".chat-images" if dedicated
                      else layout.work_root.parent / "home" / ".albiex-synth-city" / "chat-images")
    assert not folder.is_relative_to(layout.install_root)
    assert (mode(folder), mode(file)) == ((0o2750, 0o640) if dedicated else (0o700, 0o600))
    assert (folder.stat().st_gid, file.stat().st_gid) == (os.getegid(), os.getegid())
    assert stored.file_name.endswith(f"-2.{extension}") and files(layout) == [stored.file_name]
    assert (stored.mime_type, stored.size_bytes, stored.sha256) == (
        mime_type, len(content), hashlib.sha256(content).hexdigest())
    with await images.open_image(layout, stored) as opened:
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
        await images.write_image(layout, counted(), position=1)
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
            assert not images.FILE_NAME.fullmatch(temporary) and mode(layout.chat_image_dir / temporary) == 0o600

    stored = await images.write_image(layout, looked_at(), position=1)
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
        await images.write_image(layout, broken(), position=1)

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
    folder, elsewhere = layout.chat_image_dir, tmp_path / "elsewhere"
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
    for use in (write(layout), images.open_image(layout, stored)):
        with pytest.raises(images.ImageStorageFailed) as error:
            await use
        assert str(tmp_path) not in str(error.value) + caplog.text
    assert "The folder for chat images cannot be used" in caplog.text
    assert folder.lstat() == before and list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("change", ["missing", "no folder", "shorter", "same size", "link", "pipe", "a folder", "other owner"])
async def test_a_changed_file_is_not_opened(layout, monkeypatch, tmp_path, change):
    stored = await write(layout)
    file = layout.chat_image_dir / stored.file_name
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
        await asyncio.wait_for(images.open_image(layout, stored), 5)
    assert stored.file_name not in str(error.value)


@pytest.mark.parametrize("name", ["../secret.png", "/etc/hostname", ".hidden", None])
async def test_only_a_name_that_the_factory_made_is_opened(layout, name):
    await write(layout)
    (layout.chat_image_dir / ".hidden").write_bytes(PNG)
    (layout.chat_image_dir.parent / "secret.png").write_bytes(PNG)
    image = images.StoredImage(name, "image/png", len(PNG), hashlib.sha256(PNG).hexdigest())
    with pytest.raises(images.ImageUnavailable):
        await images.open_image(layout, image)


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
        with await images.open_image(layout, row) as opened:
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
