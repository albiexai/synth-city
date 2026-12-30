"""What a managed Supervisor sends to its owner's chat and claims from it, from its own pane (v4.7, #2752, #2754)."""
import asyncio
import errno
import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime
from typing import IO, Annotated, Any, get_args

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.api.v1.quiet_json import INVALID, quiet_fields, read_quiet_json
from app.database import get_db
from app.services.conversation import images, limits, replies
from app.services.conversation.claims import Claim, ClaimRefused, claim
from app.services.conversation.file_types import CONTENT_TYPES, EVERY_KIND
from app.services.conversation.replies import (
    Reply, ReplyKind, ReplyRefused, ReplyState, reply_state, send_reply,
)
from app.services.conversation.tasks import to_the_end
from app.services.supervisor_caller import OTHER_CREDENTIALS, SupervisorCaller, resolve_supervisor_caller

logger = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
# JSON writes a character in at most 12 bytes. The rest is for the short fields and the names.
_REPLY_MAX_BYTES = 12 * (limits.REPLY_MAX_CHARS + limits.ACTION_MAX_CHARS + limits.TARGET_MAX_CHARS) + 1024
_REPLY_FIELDS = {"body": str | None, "kind": str | None, "idempotency_key": str, "reference": str | None,
                 "action": str | None, "target": str | None}
_FORM_FRAME_BYTES = 4096  # the lines between the parts of a form, with the names of the files
_PIECE_BYTES = 256 * 1024
_STATUS = {
    INVALID: 400,
    "supervisor_pane_not_bound": 403,
    "conversation_reference_missing": 404, "conversation_confirmation_missing": 404,
    "conversation_reference_required": 422, "conversation_reference_not_allowed": 422,
    "conversation_body_empty": 422, "conversation_body_too_long": 422, "conversation_key_invalid": 422,
    "conversation_action_invalid": 422, "conversation_target_invalid": 422,
    "conversation_unprompted_limit": 429, "conversation_files_limit": 429,
    "conversation_file_unreadable": 404,
    "conversation_file_empty": 422, "conversation_file_too_large": 422, "conversation_file_wrong_type": 422,
    "conversation_file_not_utf8": 422, "conversation_file_unsafe_characters": 422,
    "conversation_files_not_allowed": 422, "conversation_files_too_large": 413,
    "conversation_files_busy": 503, "conversation_file_storage_failed": 503,
}  # every other ReplyRefused or ClaimRefused is a 409


def _no_store(response: Response) -> None:
    response.headers.update(_NO_STORE)


_one_at_a_time = asyncio.Lock()  # for the whole factory, which has one controller
router = APIRouter(dependencies=[Depends(_no_store)])
Database = Annotated[AsyncSession, Depends(get_db)]


async def require_replying_supervisor(request: Request, db: Database) -> SupervisorCaller:
    """The table has these routes as inline, so each one must have this check. No other credential passes."""
    caller = await resolve_supervisor_caller(request, db)
    if caller is None:
        # As on every other route of the app, nobody at all gets 401.
        status, code = (403, "supervisor_session_required") if any(
            header in request.headers for header in OTHER_CREDENTIALS) else (401, "signin_required")
        raise HTTPException(status, detail=code, headers=_NO_STORE)
    if not caller.teams:
        raise HTTPException(403, detail="supervisor_team_not_acting", headers=_NO_STORE)
    return caller


ReplyingSupervisor = Annotated[SupervisorCaller, Depends(require_replying_supervisor)]


def _invalid() -> HTTPException:
    return HTTPException(400, detail=INVALID, headers=_NO_STORE)


def _reply(fields: dict[str, Any]) -> Reply:
    if fields["kind"] not in get_args(ReplyKind) or fields["body"] is None:
        raise _invalid()
    return Reply(**fields)


@asynccontextmanager
async def _turn(db: AsyncSession) -> AsyncIterator[asyncio.Timeout]:
    """One request with images at a time, from its first byte to its commit. The wait holds no database session.

    A question for a key takes the turn too. While the reply of this key is being stored, the answer would be "unknown",
    and the Supervisor would send the reply again with a new key. The caller ends the time limit after the reading.
    """
    await db.close()
    try:
        async with asyncio.timeout(limits.REPLY_IMAGES_TIME.total_seconds()) as limit, _one_at_a_time:
            yield limit
    except TimeoutError:
        raise ReplyRefused("conversation_files_busy") from None


def _no_disk(error: OSError) -> ReplyRefused:
    # Never its text: it can hold a path.
    logger.warning("The temporary files of an upload cannot be used: %s",
                   errno.errorcode.get(error.errno, type(error).__name__))
    return ReplyRefused("conversation_file_storage_failed")


def _close_all(files: Iterable[IO[bytes]]) -> None:
    for file in files:
        with suppress(OSError):  # On a full disk a close can fail too. The file is closed then.
            file.close()


@asynccontextmanager
async def _form(request: Request) -> AsyncIterator[tuple[Reply, list[UploadFile]]]:
    """The reply and its files, in temporary files that have no name. The names that the caller gave are not used.

    Each file has one of ``CONTENT_TYPES``. The bytes are compared with it when they are stored.
    """
    async def body() -> AsyncIterator[bytes]:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limits.REPLY_IMAGES_MAX_BYTES + _REPLY_MAX_BYTES + _FORM_FRAME_BYTES:
                raise ReplyRefused("conversation_files_too_large")
            yield chunk

    parser = MultiPartParser(request.headers, body(), max_files=limits.IMAGES_PER_MESSAGE, max_fields=1,
                             max_part_size=_REPLY_MAX_BYTES)
    try:
        try:
            form = await parser.parse()
        except MultiPartException:
            raise _invalid() from None
        except OSError as error:
            raise _no_disk(error) from None
        text, uploads = form.get("reply"), form.getlist("file")
        # The parser reads text that is no UTF-8 as something else. JSON can write every character in ASCII.
        if not isinstance(text, str) or not text.isascii() or len(form.multi_items()) != 1 + len(uploads):
            raise _invalid()
        fields = quiet_fields(text, _REPLY_FIELDS | {"files": int})
        # A body that ends too early has fewer images, and the parser does not tell.
        number = fields.pop("files")
        if not uploads or type(number) is not int or number != len(uploads):  # ``True`` is an int and equals 1
            raise _invalid()
        if sum(upload.size for upload in uploads) > limits.REPLY_IMAGES_MAX_BYTES:
            raise ReplyRefused("conversation_files_too_large")
        reply = _reply(fields)
        for upload in uploads:
            if not upload.size:
                raise ReplyRefused("conversation_file_empty")
            if upload.content_type not in CONTENT_TYPES:
                raise ReplyRefused("conversation_file_wrong_type")
        yield reply, uploads
    finally:
        # The parser stops at the first close that fails. Only this private list of it has every file, also after an
        # error. ``test_a_full_disk_for_temporary_files`` fails when a new version of Starlette has no such list.
        await to_the_end(asyncio.to_thread(_close_all, parser._files_to_close_on_error))


async def _pieces(upload: UploadFile) -> AsyncIterator[bytes]:
    try:
        while piece := await upload.read(_PIECE_BYTES):
            yield piece
    except OSError as error:
        raise _no_disk(error) from None


async def _reply_with_images(request: Request, db: AsyncSession, caller: SupervisorCaller) -> ReplyState:
    """Store the images first and then the reply, which checks everything again under the policy lock."""
    if not replies.IMAGES_ON:
        raise ReplyRefused("conversation_files_off")
    address = db.get_bind().engine.url  # of the database that gets the rows, and not a setting
    if not images.images_available(address):
        raise ReplyRefused("conversation_files_unavailable")
    async with _turn(db) as limit, _form(request) as (reply, uploads):
        folder, stored, keep = None, [], False
        try:
            folder = await asyncio.to_thread(images.image_folder, address)
            for position, upload in enumerate(uploads, 1):
                stored.append(await images.write_image(
                    folder, _pieces(upload), position=position, allowed=EVERY_KIND, content_type=upload.content_type))
            limit.reschedule(None)
            state = await send_reply(db, caller, replace(reply, images=tuple(stored)), now=datetime.utcnow())
            # A repeat does not use them. After a commit that fails nobody knows, so the clean-up decides.
            keep = await images.is_used(db, stored[0])
            await db.commit()
            return state
        except images.ImageRefused as refusal:
            raise ReplyRefused(f"conversation_{refusal.code}") from None
        except images.ImageStorageFailed:
            raise ReplyRefused("conversation_file_storage_failed") from None
        finally:
            if stored and not keep:
                try:
                    await to_the_end(db.rollback())  # The disk must not hold up the policy lock.
                finally:
                    await images.delete_files(folder, stored)


@router.post("/replies")
async def reply_to_owner(caller: ReplyingSupervisor, request: Request, db: Database) -> ReplyState:
    """Send a reply once, or read the state of the reply that the same key sent before.

    With images or files it is a form: ``reply`` has the JSON with their number in ``files``, and each ``file`` is one,
    with its content type. A JSON with only the key asks for the state.
    """
    try:
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() == "multipart/form-data":
            return await _reply_with_images(request, db, caller)
        fields = await read_quiet_json(request, max_bytes=_REPLY_MAX_BYTES, fields=_REPLY_FIELDS)
        if replies.IMAGES_ON and [name for name in fields if fields[name] is not None] == ["idempotency_key"]:
            async with _turn(db) as limit:
                limit.reschedule(None)
                return await reply_state(db, caller, fields["idempotency_key"])
        return await send_reply(db, caller, _reply(fields), now=datetime.utcnow())
    except ReplyRefused as refusal:
        code, wait = refusal.code, refusal.retry_after_seconds
        detail = code if wait is None else {"code": code, "retry_after_seconds": wait}
        raise HTTPException(_STATUS.get(code, 409), detail=detail, headers=_NO_STORE) from None


@router.post("/confirmations/{reference}/claim")
async def claim_confirmation(reference: str, caller: ReplyingSupervisor, db: Database) -> Claim:
    """Take the owner's "yes" once. Every refusal means that the Supervisor must not act."""
    try:
        claimed = await claim(db, caller, reference, clock=datetime.utcnow)
    except ClaimRefused as refusal:
        code = str(refusal)
        raise HTTPException(_STATUS.get(code, 409), detail=code, headers=_NO_STORE) from None
    # Before the answer: the Supervisor must not act on a claim that is not stored.
    await db.commit()
    return claimed
