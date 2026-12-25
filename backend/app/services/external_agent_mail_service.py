"""External local orchestration surface for Agent Mail."""
import asyncio
import hashlib
import hmac
import re
import secrets
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Deque, Literal

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    FactoryUser, GithubWorkItem, MailExternalActor, MailMessage, MailReceipt, MailTeamMember, TeamGithubScope, UserSession,
)
from app.models.schemas import (
    ExternalAgentMailContextRequest,
    ExternalAgentMailDeliveryRecipient,
    ExternalAgentMailHandoffRequest,
    ExternalAgentMailMessageRequest,
    ExternalAgentMailRequestStatus,
    ExternalAgentMailSendResponse,
    MailExternalActorCreate,
    MailExternalActorCreateResponse,
    MailExternalActorResponse,
    MailMessageCreate,
    MailThreadResponse,
    TeamListResponse,
)
from app.services import access_revocation, decision_wait_service as decision_waits
from app.services import factory_audit_service as audit
from app.services.agent_mail_service import ActorCredential, ActorSendScopeError, agent_mail_service, is_browser_actor
from app.services.sqlite_busy_retry import retry_when_busy
from app.services.supervisor_ownership import teams_acting
from app.services.team_directors_service import (
    BROWSER_ACTOR_CAPACITY_RETIREMENT,
    BROWSER_ACTOR_LIVE_LIMIT,
    browser_actor_admission_is_current,
    retire_stale_browser_actors,
    serialize_policy_write,
)
from app.services.user_sessions import (
    SESSION_END_COLUMNS, live_session_method, required_signin, session_has_ended, signin_enabled,
)

ACTOR_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{2,80}$")
EXTERNAL_RATE_LIMIT_MAX_MESSAGES = 30
EXTERNAL_RATE_LIMIT_WINDOW_SECONDS = 60
EXTERNAL_WAIT_MAX_SECONDS = 30
EXTERNAL_WAIT_POLL_SECONDS = 0.5
_REQUEST_RECIPIENT = object()


class ExternalAgentMailAuthError(ValueError):
    """Raised when a bearer token cannot be mapped to an external actor."""


class ExternalAgentMailCredentialError(ValueError):
    def __init__(self, code: str, status_code: int) -> None:
        super().__init__(code)
        self.status_code = status_code


class ExternalThreadUnavailable(PermissionError):
    """The actor cannot access the requested thread."""


class ExternalThreadMissing(ValueError):
    """The requested thread does not exist."""


class ExternalAgentMailRateLimitError(ValueError):
    """Raised when an external actor exceeds the local message rate limit."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("External Agent Mail rate limit exceeded")
        self.retry_after_seconds = retry_after_seconds


class ExternalAgentMailService:
    """Token-bound external actor helpers for Agent Mail orchestration."""

    def __init__(self) -> None:
        self._send_windows: dict[int, Deque[datetime]] = {}

    def _hash_token(self, token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _stored_hash(self, token: str, *, browser: bool) -> str:
        """The stored form of a token. v4.6 compares 64 hex characters, so it never matches a browser's token."""
        digest = self._hash_token(token)
        return f"browser:{digest}" if browser and required_signin() else digest

    def actor_response(self, actor: MailExternalActor) -> MailExternalActorResponse:
        return MailExternalActorResponse(
            id=actor.id,
            actor_key=actor.actor_key,
            display_name=actor.display_name,
            kind=actor.kind,
            description=actor.description,
            created_at=actor.created_at,
            last_used_at=actor.last_used_at,
            revoked_at=actor.revoked_at,
            revoked_by=actor.revoked_by,
        )

    @staticmethod
    def _actor_profile(request: MailExternalActorCreate) -> dict:
        actor_key = request.actor_key.strip()
        display_name = request.display_name.strip()
        kind = request.kind.strip() or "external_tool"
        description = request.description.strip() if request.description else None
        if not ACTOR_KEY_PATTERN.match(actor_key):
            raise ValueError("actor_key must be 2-80 chars using letters, numbers, _, ., :, or -")
        if not display_name:
            raise ValueError("display_name is required")
        if len(kind) > 80:
            raise ValueError("kind must be 80 chars or less")
        return dict(actor_key=actor_key, display_name=display_name, kind=kind, description=description)

    async def actor_id_for_key(self, db: AsyncSession, key: str) -> int | None:
        return await db.scalar(select(MailExternalActor.id).where(MailExternalActor.actor_key == key.strip()))

    async def stage_owned_actor(self, db: AsyncSession, *, owner_user_id: int) -> MailExternalActor:
        """Stage a managed actor in the caller's transaction without issuing a credential."""
        actor = MailExternalActor(
            actor_key=f"managed-supervisor-{secrets.token_hex(16)}",
            display_name="Managed Supervisor",
            kind="supervisor",
            owner_user_id=owner_user_id,
            token_hash=self._hash_token(secrets.token_urlsafe(32)),
        )
        db.add(actor)
        await db.flush()
        return actor

    async def create_actor(
        self, db: AsyncSession, request: MailExternalActorCreate,
    ) -> MailExternalActorCreateResponse:
        """Insert a fresh identity. A competing insert never grants rotation authority."""
        profile = self._actor_profile(request)
        token = secrets.token_urlsafe(32)
        return await self._commit_new_actor(db, profile["actor_key"], token, lambda: self._insert_actor(db, profile, token))

    async def register_owned_actor(
        self, db: AsyncSession, request: MailExternalActorCreate,
        user_id: int, session_id: int | None, acting_user: dict,
    ) -> MailExternalActorCreateResponse:
        """Insert an outside tool that belongs to the signed-in admin. An existing key is never rotated here."""
        profile = self._actor_profile(request)
        token = secrets.token_urlsafe(32)

        async def register():
            await serialize_policy_write(db)
            if (await self._live_session_under_lock(db, user_id, session_id)).role != "admin":
                raise ExternalAgentMailCredentialError("admin_required", 403)
            actor = await self._insert_actor(db, profile, token, owner_user_id=user_id)
            # The acting user is the owner.
            await audit.record_event(
                db, event_kind="external_actor_registered", source="external_agent_mail.register_actor",
                occurred_at=datetime.utcnow(), actor=acting_user, context_snapshot={"external_actor_id": actor.id},
                after_values={"kind": actor.kind}, action_outcome="applied",
            )
            return actor

        return await self._commit_new_actor(db, profile["actor_key"], token, register)

    async def _insert_actor(
        self, db: AsyncSession, profile: dict, token: str, *, owner_user_id: int | None = None,
    ) -> MailExternalActor:
        actor = MailExternalActor(
            **profile, token_hash=self._stored_hash(token, browser=False), owner_user_id=owner_user_id)
        db.add(actor)
        await db.flush()
        return actor

    async def _commit_new_actor(
        self, db: AsyncSession, key: str, token: str, create: Callable[[], Awaitable[MailExternalActor]],
    ) -> MailExternalActorCreateResponse:
        try:
            actor = await retry_when_busy(db, create, route="external_actor_create")
        except IntegrityError:
            await db.rollback()
            if await self.actor_id_for_key(db, key) is not None:
                raise ExternalAgentMailCredentialError("external_actor_key_exists", 409) from None
            raise
        except Exception:
            await db.rollback()
            raise
        response = MailExternalActorCreateResponse(actor=self.actor_response(actor), token=token)
        await db.commit()
        return response

    @staticmethod
    async def _live_session_under_lock(
        db: AsyncSession, user_id: int, session_id: int | None, now: datetime | None = None,
    ):
        """The person's role and admission. The caller holds the policy lock, and this locks the session.

        Without ``now``, the time is read after the wait for the session's row, so a session that ends meanwhile is
        refused. A new tab passes the time from before it, as in v4.6: its token ends with the session anyway.
        """
        session = (await db.execute(
            select(FactoryUser.role, FactoryUser.browser_actor_admission, *SESSION_END_COLUMNS)
            .join(UserSession, UserSession.user_id == FactoryUser.id)
            .where(
                FactoryUser.id == user_id, FactoryUser.removed_at.is_(None),
                UserSession.id == session_id,
            ).with_for_update(of=UserSession)
        )).one_or_none()
        if session is None or session_has_ended(session, now or datetime.utcnow()):
            raise ExternalAgentMailCredentialError("user_session_invalid", 401)
        return session

    @staticmethod
    def _active_admission():
        actor = MailExternalActor
        return or_(
            and_(actor.browser_user_id.is_(None), actor.browser_admission.is_(None)),
            browser_actor_admission_is_current(),
        )

    @staticmethod
    async def _bound_browser_pool(
        db: AsyncSession, user_id: int, admission: int, retained_id: int, now: datetime,
    ) -> None:
        await retire_stale_browser_actors(db, user_id, now, current_admission=admission)
        actor = MailExternalActor
        overflow = select(actor.id).where(
            actor.browser_user_id == user_id, actor.browser_admission == admission,
            actor.revoked_at.is_(None), actor.id != retained_id,
        ).order_by(actor.created_at.desc(), actor.id.desc()).offset(BROWSER_ACTOR_LIVE_LIMIT - 1)
        await db.execute(update(actor).where(actor.id.in_(overflow)).values(
            revoked_at=now, revoked_by=BROWSER_ACTOR_CAPACITY_RETIREMENT,
        ).execution_options(synchronize_session=False))

    @staticmethod
    async def _audit_credential_change(
        db: AsyncSession, actor: MailExternalActor, action: str, acting_user: dict, now: datetime,
    ) -> None:
        await audit.record_event(
            db, event_kind="policy_change", source=f"external_agent_mail.{action}_actor",
            occurred_at=now, actor=acting_user, context_snapshot={"external_actor_id": actor.id},
            before_values={"status": "revoked" if action == "restore" else "active"},
            after_values={"status": "revoked" if action == "revoke" else "active"},
            action_outcome="applied",
        )

    async def provision_browser_actor(
        self, db: AsyncSession, request: MailExternalActorCreate,
        user_id: int, session_id: int | None, acting_user: dict,
    ) -> MailExternalActorCreateResponse:
        profile = self._actor_profile(request)
        tab_key = profile.pop("actor_key")
        token = secrets.token_urlsafe(32)
        token_hash = self._stored_hash(token, browser=True)

        async def provision() -> MailExternalActorResponse:
            # One transaction serializes admission changes, reuse and capacity.
            await serialize_policy_write(db)
            now = datetime.utcnow()
            admission = (await self._live_session_under_lock(db, user_id, session_id, now)).browser_actor_admission
            actor_key = f"browser-{hashlib.sha256(f'{user_id}:{admission}:{tab_key}'.encode()).hexdigest()}"
            actor = await db.scalar(select(MailExternalActor).where(
                MailExternalActor.actor_key == actor_key,
            ).with_for_update())
            if actor is None:
                actor = MailExternalActor(
                    **profile, actor_key=actor_key, token_hash=token_hash,
                    browser_user_id=user_id, browser_admission=admission, browser_session_id=session_id,
                )
                try:
                    async with db.begin_nested():
                        db.add(actor)
                        await db.flush()
                except IntegrityError:
                    # A concurrent legacy registration might claim the key.
                    if await self.actor_id_for_key(db, actor_key) is not None:
                        raise ExternalAgentMailCredentialError("external_actor_state_conflict", 409) from None
                    raise
            else:
                if (
                    actor.browser_user_id != user_id or actor.browser_admission != admission
                    or (actor.revoked_at is not None and actor.revoked_by != BROWSER_ACTOR_CAPACITY_RETIREMENT)
                ):
                    raise ExternalAgentMailCredentialError("external_actor_state_conflict", 409)
                action = "restore" if actor.revoked_at is not None else "rotate"
                actor.display_name = profile["display_name"]
                actor.kind = profile["kind"]
                actor.description = profile["description"]
                actor.token_hash = token_hash
                actor.browser_session_id = session_id
                actor.revoked_at = None
                actor.revoked_by = None
                await db.flush()
                await self._audit_credential_change(db, actor, action, acting_user, now)
            await self._bound_browser_pool(db, user_id, admission, actor.id, now)
            return self.actor_response(actor)

        try:
            response = await retry_when_busy(db, provision, route="external_browser_actor_provision")
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return MailExternalActorCreateResponse(actor=response, token=token)

    async def change_actor_credential(
        self, db: AsyncSession, actor_id: int, action: Literal["revoke", "rotate", "restore"],
        director: dict, profile_request: MailExternalActorCreate | None = None,
        *, browser_user_id: int | None = None, browser_admission: int | None = None,
    ) -> MailExternalActorResponse | MailExternalActorCreateResponse:
        now = datetime.utcnow()
        restore = action == "restore"
        revoke = action == "revoke"
        conditions = [MailExternalActor.id == actor_id,
                      MailExternalActor.revoked_at.is_not(None) if restore else MailExternalActor.revoked_at.is_(None)]
        if browser_user_id is not None:
            conditions.append(MailExternalActor.browser_user_id == browser_user_id)
        if browser_admission is not None:
            conditions.append(MailExternalActor.browser_admission == browser_admission)
        if restore:
            conditions.append(self._active_admission())
        values = self._actor_profile(profile_request) if profile_request is not None else {}
        if profile_request is not None:
            conditions.append(MailExternalActor.actor_key == values.pop("actor_key"))
        token = None if revoke else secrets.token_urlsafe(32)
        if token is not None:
            # A browser's row keeps its session, so the new token ends with that session too.
            values["token_hash"] = case(
                (or_(MailExternalActor.browser_user_id.is_not(None), MailExternalActor.browser_admission.is_not(None)),
                 self._stored_hash(token, browser=True)),
                else_=self._stored_hash(token, browser=False),
            )
        if revoke or restore:
            values.update(revoked_at=now if revoke else None, revoked_by=director["actor_reference"] if revoke else None)

        statement = (update(MailExternalActor).where(*conditions).values(**values)
            .returning(MailExternalActor).execution_options(populate_existing=True))

        async def change() -> MailExternalActorResponse:
            if restore:
                await serialize_policy_write(db)
            actor = await db.scalar(statement)
            if actor is None:
                if await db.get(MailExternalActor, actor_id) is None:
                    raise ExternalAgentMailCredentialError("external_actor_not_found", 404)
                raise ExternalAgentMailCredentialError("external_actor_state_conflict", 409)
            if restore and actor.browser_user_id is not None and actor.browser_admission is not None:
                await self._bound_browser_pool(db, actor.browser_user_id, actor.browser_admission, actor.id, now)
            await self._audit_credential_change(db, actor, action, director, now)
            return self.actor_response(actor)

        # Allocation, revocation and the audit record commit together.
        try:
            response = await retry_when_busy(db, change, route="external_actor_credential")
            access_revocation.recheck_after_commit(db)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return MailExternalActorCreateResponse(actor=response, token=token) if token is not None else response

    async def authenticate_actor(self, db: AsyncSession, token: str | None, *, local: bool) -> MailExternalActor:
        if not token:
            raise ExternalAgentMailAuthError("Missing bearer token")
        stored = {browser: self._stored_hash(token, browser=browser) for browser in (False, True)}
        result = await db.execute(select(
            MailExternalActor.id, MailExternalActor.token_hash, MailExternalActor.browser_user_id,
            MailExternalActor.browser_admission, MailExternalActor.browser_session_id,
        ).where(
            or_(*(MailExternalActor.token_hash == value for value in sorted(set(stored.values())))),
            MailExternalActor.revoked_at.is_(None),
        ).limit(1))
        match = result.first()
        browser = match is not None and is_browser_actor(match)
        hashed = stored[browser]
        allowed = match is not None and hmac.compare_digest(match.token_hash, hashed)
        if allowed and browser and required_signin():
            method = await live_session_method(db, match.browser_session_id, match.browser_user_id)
            allowed = method is not None and (local or method != "local")
        if allowed:
            # The last-use write must see the same live credential after any concurrent change.
            statement = update(MailExternalActor).where(
                MailExternalActor.id == match.id, MailExternalActor.token_hash == hashed,
                MailExternalActor.revoked_at.is_(None), self._active_admission(),
            ).values(last_used_at=datetime.utcnow()).returning(MailExternalActor).execution_options(populate_existing=True)
            actor = await retry_when_busy(db, lambda: db.scalar(statement), route="external_actor_authenticate")
            if actor is not None:
                await db.commit()
                return actor
            await db.rollback()
        raise ExternalAgentMailAuthError("Invalid bearer token")

    def check_send_rate_limit(self, actor_id: int) -> None:
        now = datetime.utcnow()
        cutoff = now - timedelta(seconds=EXTERNAL_RATE_LIMIT_WINDOW_SECONDS)
        window = self._send_windows.setdefault(actor_id, deque())
        while window and window[0] < cutoff:
            window.popleft()
        if len(window) >= EXTERNAL_RATE_LIMIT_MAX_MESSAGES:
            retry_after = max(
                1,
                int((window[0] + timedelta(seconds=EXTERNAL_RATE_LIMIT_WINDOW_SECONDS) - now).total_seconds()),
            )
            raise ExternalAgentMailRateLimitError(retry_after)
        window.append(now)

    async def list_members(self, db: AsyncSession, *, actor_id: int) -> TeamListResponse:
        await agent_mail_service.sync_observed_sessions(db)
        return TeamListResponse(members=await agent_mail_service.list_team(db, external_actor_id=actor_id))

    async def send_message(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        request: ExternalAgentMailMessageRequest,
        *,
        kind: str = "message",
        recipient_member_id: int | None | object = _REQUEST_RECIPIENT,
        thread_root_id: int | None = None,
        subject: str | None = None,
        body_markdown: str | None = None,
        payload: dict | None = None,
        credential: ActorCredential | None = None,
    ) -> ExternalAgentMailSendResponse:
        credential = credential or ActorCredential.of(actor)
        if kind != "broadcast" and (
            request.audience_type is not None or request.audience_id is not None
        ):
            raise ValueError("audience_fields_only_allowed_for_broadcasts")
        self.check_send_rate_limit(actor.id)
        resolved_recipient_id = (
            request.recipient_member_id
            if recipient_member_id is _REQUEST_RECIPIENT
            else recipient_member_id
        )
        message_request = MailMessageCreate(
            kind=kind,
            recipient_member_id=resolved_recipient_id,
            thread_root_id=thread_root_id,
            subject=subject if subject is not None else request.subject,
            body_markdown=body_markdown if body_markdown is not None else request.body_markdown,
            payload=payload if payload is not None else request.payload,
            audience_type=request.audience_type if kind == "broadcast" else None,
            audience_id=request.audience_id if kind == "broadcast" else None,
        )
        try:
            message = await agent_mail_service.send_message(
                db,
                message_request,
                auto_nudge=False,
                sender_actor_id=actor.id,
                sender_credential=credential,
            )
        except PermissionError:
            await db.rollback()
            raise
        recipient_ids = await agent_mail_service.recipient_ids_for_message(db, message.id)
        wake_results = await agent_mail_service.wake_members_with_results(db, recipient_ids)
        recipients = await self._delivery_recipients(db, recipient_ids, wake_results)
        return ExternalAgentMailSendResponse(
            actor=self.actor_response(actor),
            message=message,
            delivery_state=self._delivery_state(recipients),
            recipients=recipients,
        )

    async def send_direct_message(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        request: ExternalAgentMailMessageRequest,
    ) -> ExternalAgentMailSendResponse:
        if request.recipient_member_id is None:
            raise ValueError("recipient_member_id is required")
        return await self.send_message(db, actor, request, kind="message")

    async def send_broadcast(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        request: ExternalAgentMailMessageRequest,
    ) -> ExternalAgentMailSendResponse:
        return await self.send_message(db, actor, request, kind="broadcast", recipient_member_id=None)

    async def send_context_request(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        request: ExternalAgentMailContextRequest,
    ) -> ExternalAgentMailSendResponse:
        payload = {
            "why_needed": request.why_needed,
            "files_or_symbols": request.files_or_symbols,
        }
        return await self.send_message(
            db,
            actor,
            ExternalAgentMailMessageRequest(
                recipient_member_id=request.recipient_member_id,
                subject=request.subject,
                body_markdown=request.body_markdown,
            ),
            kind="context_request",
            payload=payload,
        )

    async def send_handoff(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        request: ExternalAgentMailHandoffRequest,
    ) -> ExternalAgentMailSendResponse:
        payload = {
            "files": request.files,
            "next_steps": request.next_steps,
        }
        return await self.send_message(
            db,
            actor,
            ExternalAgentMailMessageRequest(
                recipient_member_id=request.recipient_member_id,
                subject=request.subject,
                body_markdown=request.body_markdown,
            ),
            kind="handoff",
            payload=payload,
        )

    async def _lookup_thread(
        self, db: AsyncSession, actor: MailExternalActor, message_id: int,
    ) -> MailThreadResponse:
        # Distinguish lookup failures from errors during a send or a wait.
        try:
            return await self.thread(db, actor, message_id)
        except PermissionError as exc:
            raise ExternalThreadUnavailable(str(exc)) from exc
        except ValueError as exc:
            if str(exc) != f"Message {message_id} not found":
                raise
            raise ExternalThreadMissing(str(exc)) from exc

    async def reply_in_thread(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        root_id: int,
        request: ExternalAgentMailMessageRequest,
    ) -> ExternalAgentMailSendResponse:
        credential = ActorCredential.of(actor)
        try:
            await self._lookup_thread(db, actor, root_id)
        except (PermissionError, ValueError, OverflowError) as exc:
            if isinstance(exc, PermissionError) and not signin_enabled():
                raise
            send_scope = await agent_mail_service.lock_actor_send_scope(db, actor.id, credential)
            await db.rollback()
            if send_scope is not None:
                if isinstance(exc, (ExternalThreadUnavailable, ExternalThreadMissing)):
                    raise ExternalThreadUnavailable(send_scope.refusal_code) from None
                raise ActorSendScopeError(send_scope.refusal_code) from None
            raise
        return await self.send_message(
            db,
            actor,
            request,
            kind="message",
            recipient_member_id=None,
            thread_root_id=root_id,
            subject=request.subject,
            body_markdown=request.body_markdown,
            payload=request.payload,
            credential=credential,
        )

    async def thread(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        message_id: int,
    ) -> MailThreadResponse:
        thread = await agent_mail_service.get_thread(db, message_id)
        from app.services.agent_team_supervisor_service import is_supervisor_message, require_supervisor_thread
        if is_supervisor_message(thread.root):
            await require_supervisor_thread(db, actor, thread.root)
        else:
            self._require_actor_owns_thread(thread, actor)
            owned_teams = await teams_acting(db, actor.id)
            if owned_teams is not None:
                thread_teams = await self._thread_teams(db, thread.root)
                if not thread_teams or not thread_teams <= owned_teams:
                    raise PermissionError("supervisor_actor_not_bound")
        return thread

    async def _thread_teams(self, db: AsyncSession, root) -> set[int | None]:
        if root.audience_type in {"team_preset", "work_item"}:
            target_id = agent_mail_service._positive_audience_integer(root.audience_id)
            if root.audience_type == "team_preset":
                return {target_id}
            return {await db.scalar(select(TeamGithubScope.preset_id).join(
                GithubWorkItem, GithubWorkItem.scope_id == TeamGithubScope.id,
            ).where(GithubWorkItem.id == target_id))}
        if root.recipient_member_id is not None:
            return {await db.scalar(select(MailTeamMember.team_preset_id).where(
                MailTeamMember.id == root.recipient_member_id,
            ))}
        return set(await db.scalars(select(MailTeamMember.team_preset_id).join(
            MailReceipt, MailReceipt.member_id == MailTeamMember.id,
        ).where(MailReceipt.message_id == root.id).distinct()))

    async def request_status(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        message_id: int,
    ) -> ExternalAgentMailRequestStatus:
        thread = await self._lookup_thread(db, actor, message_id)
        root = thread.root
        if root.kind not in {"context_request", "handoff"}:
            raise ValueError("Message is not a request")
        answered = root.request_status in {"answered", "acknowledged"} or any(
            reply.kind == "answer" for reply in thread.replies
        )
        acknowledged = root.request_status == "acknowledged"
        return ExternalAgentMailRequestStatus(
            message_id=root.id,
            kind=root.kind,
            request_status=root.request_status,
            is_stale=root.is_stale,
            answered=answered,
            acknowledged=acknowledged,
            root=root,
            replies=thread.replies,
        )

    async def wait_for_request_status(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        message_id: int,
        timeout_seconds: int,
    ) -> ExternalAgentMailRequestStatus:
        timeout = max(0, min(timeout_seconds, EXTERNAL_WAIT_MAX_SECONDS))
        deadline = datetime.utcnow() + timedelta(seconds=timeout)
        credential = ActorCredential.of(actor)

        async def read() -> ExternalAgentMailRequestStatus:
            status = await self.request_status(db, actor, message_id)
            # After each read, so that an answer never follows the end of the session.
            if is_browser_actor(actor) and required_signin() and await credential.session_ended(db):
                raise PermissionError("external_actor_credential_changed")
            return status

        status = await read()
        while (
            status.request_status == "pending"
            and not status.answered
            and not status.is_stale
            and datetime.utcnow() < deadline
        ):
            # Do not pin a DB transaction/connection while long-polling.
            await db.rollback()
            await asyncio.sleep(EXTERNAL_WAIT_POLL_SECONDS)
            await db.refresh(actor)
            if actor.revoked_at is not None or not hmac.compare_digest(actor.token_hash, credential.token_hash):
                raise PermissionError("external_actor_credential_changed")
            status = await read()
        return status

    async def _lock_request(self, db: AsyncSession, root_id: int, credential: ActorCredential) -> MailMessage:
        """The last lock before an acknowledgement. Without required sign-in this is only a read, as in v4.6."""
        if not required_signin():
            return await db.get(MailMessage, root_id)
        root = await db.get(MailMessage, root_id, populate_existing=True, with_for_update=True)
        await agent_mail_service.require_live_session(db, credential)
        return root

    async def acknowledge_external_request(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        message_id: int,
    ) -> ExternalAgentMailRequestStatus:
        credential = ActorCredential.of(actor)
        root = await db.get(MailMessage, message_id)
        if root is None:
            raise ValueError("Message not found")
        if root.sender_actor_id != actor.id:
            raise ValueError("External actors can only acknowledge requests they created")
        if root.kind not in {"context_request", "handoff"}:
            raise ValueError("Message is not a request")
        try:
            if root.request_status == "answered":
                await agent_mail_service.lock_actor_credential(db, actor.id, credential)
                await self.thread(db, actor, message_id)
                root = await self._lock_request(db, message_id, credential)
                root.request_status = "acknowledged"
                await db.commit()
            return await self.request_status(db, actor, message_id)
        except PermissionError as exc:
            # This legacy endpoint reports request permission errors as bad requests.
            raise ValueError(str(exc)) from exc

    async def acknowledge_actor_request(
        self,
        db: AsyncSession,
        actor: MailExternalActor,
        message_id: int,
    ) -> ExternalAgentMailRequestStatus:
        """Acknowledge a request as an external actor without member evidence."""
        from app.services.agent_team_supervisor_service import is_supervisor_message

        # Apply the same actor access gate before any request state change.
        credential = ActorCredential.of(actor)
        await agent_mail_service.lock_actor_credential(db, actor.id, credential)
        thread = await self.thread(db, actor, message_id)
        root = await self._lock_request(db, thread.root.id, credential)
        if root.kind not in {"context_request", "handoff"}:
            raise ValueError("Message is not a request")
        # A Supervisor finish request needs a lesson reply. A receipt acknowledgement
        # must leave its pending, answered or superseded status intact.
        if root.kind == "context_request" and is_supervisor_message(thread.root):
            return await self.request_status(db, actor, root.id)
        if root.request_status in {"pending", "answered"}:
            if root.request_status == "pending":
                # #1240: the request ends without an answer from a known member.
                await decision_waits.record_mail_wait_ended(
                    db, root.id, outcome="acknowledged",
                    source="external_agent_mail_service.acknowledge_actor_request")
            root.request_status = "acknowledged"
            await db.commit()
        return await self.request_status(db, actor, root.id)

    async def _delivery_recipients(
        self,
        db: AsyncSession,
        recipient_ids: set[int],
        wake_results: dict[int, dict[str, str | bool]],
    ) -> list[ExternalAgentMailDeliveryRecipient]:
        members = {member.id: member for member in (await agent_mail_service.list_team(db))}
        recipients: list[ExternalAgentMailDeliveryRecipient] = []
        for member_id in sorted(recipient_ids):
            member = members.get(member_id)
            if member is None:
                db_member = await db.get(MailTeamMember, member_id)
                member_name = db_member.display_name if db_member is not None else f"Member {member_id}"
                wake_state = "offline"
            else:
                member_name = member.display_name
                wake_state = member.wake_state
            wake = wake_results.get(member_id, {})
            wake_attempted = bool(wake.get("wake_attempted", False))
            wake_succeeded = bool(wake.get("wake_succeeded", False))
            if wake_succeeded:
                status = "wake_succeeded"
            elif wake_attempted:
                status = "wake_failed"
            elif wake_state == "offline":
                status = "stored_offline"
            elif wake_state == "delivered_waiting":
                status = "delivered_waiting"
            else:
                status = "stored"
            recipients.append(
                ExternalAgentMailDeliveryRecipient(
                    member_id=member_id,
                    member_name=member_name,
                    status=status,
                    wake_state=wake_state,
                    wake_attempted=wake_attempted,
                    wake_succeeded=wake_succeeded,
                    wake_method=str(wake["wake_method"]) if "wake_method" in wake else None,
                    wake_error=str(wake["wake_error"]) if "wake_error" in wake else None,
                )
            )
        return recipients

    def _require_actor_owns_thread(
        self,
        thread: MailThreadResponse,
        actor: MailExternalActor,
    ) -> None:
        if thread.root.sender_actor_id != actor.id:
            raise PermissionError("External actors can only read threads they created")

    def _delivery_state(self, recipients: list[ExternalAgentMailDeliveryRecipient]) -> str:
        if not recipients:
            return "stored_no_recipients"
        statuses = {recipient.status for recipient in recipients}
        if "wake_succeeded" in statuses:
            return "wake_succeeded"
        if "wake_failed" in statuses:
            return "wake_failed"
        if "delivered_waiting" in statuses:
            return "delivered_waiting"
        if "stored_offline" in statuses:
            return "stored_offline"
        return "stored"


external_agent_mail_service = ExternalAgentMailService()
