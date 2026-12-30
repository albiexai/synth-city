"""Load the images and files of the owner's waiting messages from their channel (v4.7, #3399).

No transaction is open during a load, so a slow one holds up nobody. Its result counts only when everything is still as
it was, which one transaction checks and stores. What waits is read from the database, so a restart needs no step.
"""
import asyncio
import logging
from collections.abc import AsyncIterable, Callable, Mapping
from datetime import datetime, timedelta

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.database import ConversationImage, ConversationLink, ConversationMessage
from app.services.conversation import images
from app.services.conversation.channels import ChannelAdapter, Refused, Retry
from app.services.conversation.file_types import FileKind
from app.services.conversation.limits import (
    IMAGE_LOAD_LIMIT, IMAGE_LOADS_AT_ONCE, IMAGE_LOOK_INTERVAL, SEND_RETRY_DELAYS,
)
from app.services.conversation.notices import notify
from app.services.conversation.outbound import lock_transaction
from app.services.conversation.sender import _pause, _utc_now
from app.services.conversation.states import move
from app.services.conversation.tasks import stop_if_cancelled, to_the_end

logger = logging.getLogger(__name__)
# What the owner is told. Every other code is a file that could not be loaded.
_REASONS = {code: code for code in ("file_too_large", "file_wrong_type", "file_not_utf8", "file_unsafe_characters")} | {
    "missing_scope": "file_permission_missing"}


class ImageLoader:
    """At most three loads at once for the factory, and one for each chat, in order. ``sessions`` as in the sender."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], adapters: Mapping[str, ChannelAdapter], *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._sessions, self._adapters, self._clock = sessions, adapters, clock
        self._woken = asyncio.Event()
        self._busy: set[int] = set()  # the links that have a load now
        self._tries: dict[int, tuple[int, datetime]] = {}  # of an image that failed for now: how often, and the next

    def wake(self) -> None:
        self._woken.set()

    async def run(self) -> None:
        """The loads stop with this call."""
        async with asyncio.TaskGroup() as loads:
            while True:
                self._woken.clear()
                wait = IMAGE_LOOK_INTERVAL
                try:
                    wait = await self._start(loads)
                except Exception as error:
                    logger.warning("The loader of chat images looks again (%s)", type(error).__name__)
                    stop_if_cancelled()
                await _pause(self._woken, wait)

    def _loadable(self, now: datetime) -> Select:
        """The images that wait, with their message and link. The look and the check after a load share these rules."""
        image, message, link = ConversationImage, ConversationMessage, ConversationLink
        return (select(image, message, link).join(message, message.id == image.message_id)
                .join(link, link.id == message.link_id)
                .where(image.state == "waiting", message.direction == "in", message.state == "waiting",
                       message.expires_at > now, link.removed_at.is_(None), link.channel.in_(self._adapters)))

    async def _waiting(self) -> list[tuple[ConversationImage, ConversationLink]]:
        async with self._sessions() as db:
            rows = await db.execute(self._loadable(self._clock()).order_by(
                ConversationMessage.id, ConversationImage.position))
            return [(row.ConversationImage, row.ConversationLink) for row in rows]

    async def _start(self, loads: asyncio.TaskGroup) -> timedelta:
        """Start the loads that may start now. The time until the next look."""
        busy = frozenset(self._busy)  # A load can end while the list is read, and its image is still in the list.
        waiting = await to_the_end(self._waiting())
        self._tries = {image.id: self._tries[image.id] for image, _ in waiting if image.id in self._tries}
        now, wait, seen = self._clock(), IMAGE_LOOK_INTERVAL, set()
        for image, link in waiting:
            if link.id in seen:
                continue  # Only the first image of a chat: the others keep their place.
            seen.add(link.id)
            _, next_at = self._tries.get(image.id, (0, now))
            if link.id in busy:
                continue  # The end of its load wakes the loader.
            if next_at > now:
                wait = min(wait, next_at - now)
            elif len(self._busy) < IMAGE_LOADS_AT_ONCE:
                self._busy.add(link.id)
                loads.create_task(self._load(image, link))
        return wait

    async def _load(self, image: ConversationImage, link: ConversationLink) -> None:
        """One attempt and its end. Its errors stay here, so the other loads go on."""
        try:
            result, folder = await self._attempt(image, link)
            if isinstance(result, Retry):
                self._again(image.id, result.after_seconds)
            elif not await to_the_end(self._store(image, link, result)):
                self._again(image.id)
                if isinstance(result, images.StoredImage):
                    await images.delete_files(folder, [result])
        except Exception as error:
            # Nobody knows whether the commit was stored. The clean-up deletes a file that no row means.
            logger.warning("Chat image %s: its end was not stored (%s)", image.id, type(error).__name__)
            stop_if_cancelled()
            self._again(image.id)
        finally:
            self._busy.discard(link.id)
            self.wake()

    def _again(self, image_id: int, after_seconds: float | None = None) -> None:
        """The pauses of the sender, or a longer one of the channel. The last one repeats until the expiry."""
        count, _ = self._tries.get(image_id, (0, None))
        pause = SEND_RETRY_DELAYS[min(count, len(SEND_RETRY_DELAYS) - 1)].total_seconds()
        self._tries[image_id] = count + 1, self._clock() + timedelta(seconds=max(pause, after_seconds or 0))

    async def _attempt(
        self, image: ConversationImage, link: ConversationLink,
    ) -> tuple[images.StoredImage | Retry | Refused, images.ImageFolder | None]:
        """The limit is for all of it, also for the disk. Without a success, no file is left."""
        folder, written = None, []

        async def write(pieces: AsyncIterable[bytes], kind: FileKind) -> None:
            written.append(await images.write_image(
                folder, pieces, position=image.position, allowed=frozenset({kind})))

        try:
            async with asyncio.timeout(IMAGE_LOAD_LIMIT.total_seconds()):
                # The address of the database whose rows are read, and not a setting.
                folder = await asyncio.to_thread(images.image_folder, self._sessions.kw["bind"].url)
                if folder is None:
                    return Refused("file_unavailable"), None
                answer = await self._adapters[link.channel].load(link, image.external_file_id, write)
                return answer or (written.pop() if written else Retry(None)), folder
        except (TimeoutError, images.ImageStorageFailed):
            return Retry(None), folder
        except images.ImageRefused as refusal:
            return Refused(refusal.code), folder
        except Exception as error:
            stop_if_cancelled()
            # Only the type. The error can quote an address.
            logger.warning("Chat image %s: the channel failed (%s)", image.id, type(error).__name__)
            return Refused("file_load_failed"), folder
        finally:
            if written:
                await images.delete_files(folder, written)

    async def _store(
        self, image: ConversationImage, link: ConversationLink, result: images.StoredImage | Refused,
    ) -> bool:
        """Under the policy lock. False, and no change, when the result does not count any more."""
        async with self._sessions.begin() as db:
            await lock_transaction(db)
            now = self._clock()  # after the wait for the lock
            row = (await db.execute(self._loadable(now).where(
                ConversationImage.id == image.id, ConversationLink.id == link.id))).one_or_none()
            # A wrong account must not fail a message either.
            if row is None or not self._adapters[link.channel].is_proved(row.ConversationLink):
                return False
            if isinstance(result, images.StoredImage):
                return await images.mark_ready(db, image.id, result)
            reason, message = _REASONS.get(result.code, "file_not_loaded"), row.ConversationMessage
            await db.execute(update(ConversationImage).where(ConversationImage.id == image.id).values(state="failed"))
            await move(db, ConversationMessage, message.id, from_="waiting", to="failed", reason=reason, now=now)
            await notify(db, message, reason, now=now)
        logger.warning("Chat image %s was not loaded (%s)", image.id, result.code)
        return True
