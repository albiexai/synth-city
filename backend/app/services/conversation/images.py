"""Chat images as complete files in a folder of the factory (v4.7, #3395, #3396).

Each database has a folder of its own. ``write_image`` makes the file and ``mark_ready`` tells its row, in this order.
A stop between them leaves a file that no row means, and ``delete_unneeded`` deletes it. Every step works through the
opened folder, never through its path. Errors have fixed texts: no name of a file, no address and nothing that a chat
service answered.
"""
import asyncio
import errno
import hashlib
import logging
import os
import re
import secrets
import stat
from collections.abc import AsyncIterable, Callable, Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, NamedTuple, TypeVar

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models.database import ConversationImage, ConversationLink, ConversationMessage
from app.services.agent_bridge.attachments import IMAGE_HEAD_BYTES, image_type
from app.services.conversation.tasks import to_the_end
from app.services.installation import layout as installation
from app.services.installation.layout import InstallationLayout
from app.services.supervisor_sessions import pane_hub
from app.upgrade_bootstrap import _database_choice

FILE_NAME = re.compile(r"[0-9a-f]{32}-[0-9]{1,2}\.(?:png|jpg|gif|webp)")
KEEP = timedelta(days=7)  # an image that the Supervisor got from the owner, from the receipt of its message
UNUSED_KEEP = timedelta(hours=1)  # any file, from its last write
logger = logging.getLogger(__name__)
_Result = TypeVar("_Result")


class ImageRefused(Exception):
    """This is no image that the chat takes. ``code``: image_empty, image_too_large or image_wrong_type."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ImageStorageFailed(Exception):
    """The folder or the disk does not work now. The log says why."""

    def __init__(self) -> None:
        super().__init__("image_storage_failed")


class ImageUnavailable(Exception):
    """The stored file is missing, or it is not the one that was stored."""

    def __init__(self) -> None:
        super().__init__("image_unavailable")


@dataclass(frozen=True)
class StoredImage:
    file_name: str
    mime_type: str
    size_bytes: int
    sha256: str


class ImageFolder(NamedTuple):
    """Where the images of one database are."""

    layout: InstallationLayout
    path: Path


def _place(address: URL | str) -> str | None:
    """What tells this database from every other one, also from a copy of it. Never a user or a password."""
    url, file = _database_choice(address, None)
    if url.get_backend_name() == "sqlite":
        return file and str(file)
    values = url.get_dialect()().create_connect_args(url)[1]
    host, port, name = values.get("host"), values.get("port"), values.get("database")
    # Without one of them the driver takes the user's name, or what the environment says.
    return f"{url.get_backend_name()}\n{host}\n{port}\n{name}" if host and port and name else None


def images_available(address: URL | str) -> bool:
    """Whether the database with this address has a fixed place for images. If not, the factory has text chat only.

    Without a query and without opening a file, so it can be asked under the policy lock. ``address`` is the one of the
    engine whose rows are used, never a setting.
    """
    return _place(address) is not None


def image_folder(address: URL | str, layout: InstallationLayout | None = None) -> ImageFolder | None:
    """The folder for the images of this database, or None as in ``images_available``. It does not make the folder.

    ``ImageStorageFailed`` when the layout of the installation cannot be read now. It opens a file, so call it in a
    thread.
    """
    if (place := _place(address)) is None:
        return None
    if layout is None:
        found = installation.load_layout()
        if found.errors:
            logger.warning("The folder for chat images cannot be used: the installation layout is unavailable")
            raise ImageStorageFailed
        layout = found.layout
    return ImageFolder(layout, layout.chat_image_dir(hashlib.sha256(place.encode()).hexdigest()[:16]))


async def _on_disk(step: Callable[..., _Result], *args) -> _Result:
    try:
        return await to_the_end(asyncio.to_thread(step, *args))
    except OSError as error:
        # Never the error itself: it can hold a path. The first text is that of the folder check.
        reason = error.strerror or (error.args[0] if error.args else type(error).__name__)
        logger.warning("The folder for chat images cannot be used: %s", reason)
        raise ImageStorageFailed from None


def _open_folder(folder: ImageFolder, *, create: bool) -> tuple[int, int | None]:
    layout, path = folder
    if create and layout.mode != "dedicated":
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return pane_hub.open_controller_folder(layout, path, create=create)


class _Upload:
    """One file on its way. Until ``finish`` it has a name that is not the name of an image."""

    def __init__(self) -> None:
        self._limit = settings.bridge_attachment_max_bytes
        self._folder: int | None = None
        self._file: BinaryIO | None = None
        self._name: str | None = None
        self._head, self._size, self._digest = b"", 0, hashlib.sha256()

    def open(self, folder: ImageFolder) -> None:
        self._folder, self._group = _open_folder(folder, create=True)
        name = f".{secrets.token_hex(16)}.part"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        self._file = os.fdopen(os.open(name, flags, 0o600, dir_fd=self._folder), "wb")
        self._name = name

    def add(self, piece: bytes) -> None:
        self._size += len(piece)
        if self._size > self._limit:
            raise ImageRefused("image_too_large")
        self._head += piece[:IMAGE_HEAD_BYTES - len(self._head)]
        if len(self._head) == IMAGE_HEAD_BYTES:
            self._type()
        self._digest.update(piece)
        self._file.write(piece)

    def _type(self) -> tuple[str, str]:
        if (found := image_type(self._head)) is None:
            raise ImageRefused("image_wrong_type")
        return found

    def finish(self, position: int) -> StoredImage:
        if not self._size:
            raise ImageRefused("image_empty")
        mime_type, extension = self._type()
        self._file.flush()
        if self._group is not None:
            # The file has the group of its folder, by the setgid bit that the check of the folder requires.
            os.fchmod(self._file.fileno(), 0o640)
        os.fsync(self._file.fileno())
        name = f"{secrets.token_hex(16)}-{position}.{extension}"
        pane_hub._rename_noreplace(self._name, name, self._folder)
        self._name = name
        os.fsync(self._folder)
        return StoredImage(name, mime_type, self._size, self._digest.hexdigest())

    def close(self, *, keep: bool) -> None:
        """It never fails, so that it cannot hide why the upload ended."""
        if self._file is not None:
            with suppress(OSError):
                self._file.close()
        if self._folder is not None:
            if self._name is not None and not keep:
                with suppress(OSError):
                    os.unlink(self._name, dir_fd=self._folder)
            os.close(self._folder)


async def write_image(folder: ImageFolder, pieces: AsyncIterable[bytes], *, position: int) -> StoredImage:
    """Store one image while it arrives. After an error there is no file, and after a cancellation no half of one.

    A cancellation at the very end can leave the complete file. No row means it, so the clean-up deletes it.
    """
    upload, stored = _Upload(), None
    try:
        await _on_disk(upload.open, folder)
        async for piece in pieces:
            await _on_disk(upload.add, piece)
        stored = await _on_disk(upload.finish, position)
        return stored
    finally:
        await to_the_end(asyncio.to_thread(upload.close, keep=stored is not None))


async def mark_ready(db: AsyncSession, image_id: int, stored: StoredImage) -> bool:
    """Tell the row about its complete file. False when the image waits no more. The caller commits."""
    changed = await db.execute(
        update(ConversationImage).where(ConversationImage.id == image_id, ConversationImage.state == "waiting")
        .values(state="ready", **asdict(stored)).returning(ConversationImage.id))
    return changed.scalar_one_or_none() is not None


async def is_used(db: AsyncSession, stored: StoredImage) -> bool:
    """Whether a row means this file, also one that the caller has not committed yet."""
    return await db.scalar(
        select(ConversationImage.id).where(ConversationImage.file_name == stored.file_name)) is not None


async def images_in_a_day(db: AsyncSession, actor_id: int, now: datetime) -> int:
    """The images of this Supervisor in the last 24 hours, both directions. The caller holds the policy lock."""
    return await db.scalar(select(func.count(ConversationImage.id)).join(
        ConversationMessage, ConversationMessage.id == ConversationImage.message_id).where(
        ConversationMessage.actor_id == actor_id, ConversationImage.created_at > now - timedelta(days=1)))


def _open_checked(folder: ImageFolder, image: StoredImage | ConversationImage) -> BinaryIO:
    if not FILE_NAME.fullmatch(image.file_name or ""):
        raise ImageUnavailable
    if (directory := _open_existing(folder)) is None:
        raise ImageUnavailable
    try:
        # A pipe in the place of the file must not hold up the controller.
        opened = os.open(image.file_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENXIO):
            raise ImageUnavailable from None
        raise
    finally:
        os.close(directory)
    try:
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size != image.size_bytes:
            raise ImageUnavailable
        with os.fdopen(opened, "rb", closefd=False) as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != image.sha256:
                raise ImageUnavailable
        os.lseek(opened, 0, os.SEEK_SET)
        return os.fdopen(opened, "rb")
    except BaseException:
        os.close(opened)
        raise


async def open_image(folder: ImageFolder, image: StoredImage | ConversationImage) -> BinaryIO:
    """Open the file of a ready image, at its start, after a check of all its bytes. The caller closes it."""
    return await _on_disk(_open_checked, folder, image)


def _open_existing(folder: ImageFolder) -> int | None:
    """None when there is no folder. While a work root is not there, nobody can tell: that is an error."""
    try:
        return _open_folder(folder, create=False)[0]
    except FileNotFoundError:
        if folder.layout.mode != "dedicated":
            return None
        root = os.open(folder.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.stat(folder.path.name, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            return None
        finally:
            os.close(root)
        raise  # The work root came back between the two looks, with the folder.


def _files(folder: ImageFolder, before: float | None = None) -> set[str]:
    """The names in the folder, of any kind and also temporary ones. With a time: only those last written before."""
    if (directory := _open_existing(folder)) is None:
        return set()
    found = set()
    try:
        for name in os.listdir(directory):
            with suppress(FileNotFoundError):
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if before is None or info.st_mtime < before:
                    found.add(name)
    finally:
        os.close(directory)
    return found


def _delete(folder: ImageFolder, names: Iterable[str]) -> int:
    """Delete these files and return how many are left. One that fails does not stop the others."""
    if (directory := _open_existing(folder)) is None:
        return 0
    left = 0
    try:
        for name in names:
            try:
                os.unlink(name, dir_fd=directory)  # never a folder
            except FileNotFoundError:
                pass
            except OSError:
                left += 1
        os.fsync(directory)
    finally:
        os.close(directory)
    return left


async def delete_files(folder: ImageFolder, stored: Iterable[StoredImage]) -> None:
    """Delete files that no row means. What cannot be deleted now goes with the clean-up."""
    with suppress(ImageStorageFailed):
        await _on_disk(_delete, folder, [image.file_name for image in stored])


def delete_all(folder: ImageFolder) -> tuple[int, int]:
    """Delete every file. It returns how many are gone and, after a second look, how many are left."""
    names = _files(folder)
    _delete(folder, names)
    left = len(_files(folder))
    return max(0, len(names) - left), left


async def _needed(sessions: async_sessionmaker[AsyncSession], now: datetime) -> set[str]:
    image, message, link = ConversationImage, ConversationMessage, ConversationLink
    async with sessions() as db:
        return set(await db.scalars(
            select(image.file_name).join(message, message.id == image.message_id)
            .join(link, link.id == message.link_id).where(image.state == "ready", or_(
                message.state.in_(("waiting", "delivering", "queued")),
                # The Supervisor got it, or may have got it. One that the owner took back needs its images no more.
                and_(message.direction == "in",
                     message.state.in_(("delivered", "answered", "may_not_have_arrived")),
                     message.created_at > now - KEEP, link.removed_at.is_(None))))))


async def delete_unneeded(folder: ImageFolder, sessions: async_sessionmaker[AsyncSession], *, now: datetime) -> None:
    """Delete each file that is older than one hour and that no row needs. ``sessions`` are of the same database.

    The files are listed before the rows are read. So a file that gets its row meanwhile is not in the list.
    """
    old = await _on_disk(_files, folder, (now - UNUSED_KEEP).replace(tzinfo=UTC).timestamp())
    if not old:
        return
    unneeded = old - await to_the_end(_needed(sessions, now))
    if left := await _on_disk(_delete, folder, unneeded):
        logger.warning("%s files in the folder for chat images could not be deleted", left)
