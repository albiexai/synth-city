"""Chat images as complete files in a folder of the factory (v4.7, #3395).

``write_image`` makes the file and ``mark_ready`` tells its row, in this order. A stop between them leaves a file that
no row means, and the clean-up deletes it. Every step works through the opened folder, never through its path. Errors
have fixed texts: no name of a file, no address and nothing that a chat service answered.
"""
import asyncio
import errno
import hashlib
import logging
import os
import re
import secrets
import stat
from collections.abc import AsyncIterable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import BinaryIO, TypeVar

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import ConversationImage, ConversationMessage
from app.services.agent_bridge.attachments import IMAGE_HEAD_BYTES, image_type
from app.services.conversation.tasks import to_the_end
from app.services.installation.layout import InstallationLayout
from app.services.supervisor_sessions import pane_hub

FILE_NAME = re.compile(r"[0-9a-f]{32}-[0-9]{1,2}\.(?:png|jpg|gif|webp)")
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


async def _on_disk(step: Callable[..., _Result], *args) -> _Result:
    try:
        return await to_the_end(asyncio.to_thread(step, *args))
    except OSError as error:
        # Never the error itself: it can hold a path. The first text is that of the folder check.
        reason = error.strerror or (error.args[0] if error.args else type(error).__name__)
        logger.warning("The folder for chat images cannot be used: %s", reason)
        raise ImageStorageFailed from None


def _open_folder(layout: InstallationLayout, *, create: bool) -> tuple[int, int | None]:
    path = layout.chat_image_dir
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

    def open(self, layout: InstallationLayout) -> None:
        self._folder, self._group = _open_folder(layout, create=True)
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


async def write_image(layout: InstallationLayout, pieces: AsyncIterable[bytes], *, position: int) -> StoredImage:
    """Store one image while it arrives. After an error or a cancellation there is no file."""
    upload, stored = _Upload(), None
    try:
        await _on_disk(upload.open, layout)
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


async def images_in_a_day(db: AsyncSession, actor_id: int, now: datetime) -> int:
    """The images of this Supervisor in the last 24 hours, both directions. The caller holds the policy lock."""
    return await db.scalar(select(func.count(ConversationImage.id)).join(
        ConversationMessage, ConversationMessage.id == ConversationImage.message_id).where(
        ConversationMessage.actor_id == actor_id, ConversationImage.created_at > now - timedelta(days=1)))


def _open_checked(layout: InstallationLayout, image: StoredImage | ConversationImage) -> BinaryIO:
    if not FILE_NAME.fullmatch(image.file_name or ""):
        raise ImageUnavailable
    try:
        folder, _ = _open_folder(layout, create=False)
    except FileNotFoundError:
        raise ImageUnavailable from None
    try:
        # A pipe in the place of the file must not hold up the controller.
        opened = os.open(image.file_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENXIO):
            raise ImageUnavailable from None
        raise
    finally:
        os.close(folder)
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


async def open_image(layout: InstallationLayout, image: StoredImage | ConversationImage) -> BinaryIO:
    """Open the file of a ready image, at its start, after a check of all its bytes. The caller closes it."""
    return await _on_disk(_open_checked, layout, image)
