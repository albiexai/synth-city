"""Shared route dependencies for capability-token enforcement."""

import hmac
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Annotated, AsyncIterator, Literal, Optional

from fastapi import Depends, Header, HTTPException, Query, Request
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from app.api.v1.route_authority import ROUTE_AUTHORITY, Authority, TargetKind
from app.config import settings
from app.database import get_db
from app.models.database import AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, MailAgentSession, TeamDirector
from app.services.agent_mail_service import agent_mail_service
from app.services.supervisor_caller import SESSION_HEADER, resolve_supervisor_caller
from app.services.team_targets import team_for_route
from app.services.user_sessions import USER_SESSION_HEADER, required_signin, signin_enabled
from app.utils import peer_process
from app.utils.path_utils import resolve_scope_user, set_scope_home, _scope_home

if TYPE_CHECKING:
    from app.services.principal import Principal


def resolve_request_pane_detailed(
    http_request: Request,
    *,
    max_parent_walk: int = 32,
    supervisor_server: bool = False,
) -> peer_process.PeerPaneResolution:
    """Resolve a live request's process tree while its socket still exists."""
    client = http_request.client
    if client is None:
        return peer_process.PeerPaneResolution(
            None, (), "client_unavailable", max_parent_walk
        )
    local_port = (http_request.scope.get("server") or (None, None))[1]
    server = {"supervisor_server": True} if supervisor_server else {}
    return peer_process.resolve_peer_pane_detailed(
        client.host,
        client.port,
        local_port=local_port,
        max_parent_walk=max_parent_walk,
        **server,
    )


def resolve_request_pane(
    http_request: Request,
) -> Optional[peer_process.PeerPane]:
    """Compatibility projection used by Agent Mail registration."""
    return resolve_request_pane_detailed(http_request).pane


def _lost_its_slot(session: MailAgentSession) -> bool:
    """With sign-in required, Mail is for agents of a team: a session needs a team and a slot (#2641)."""
    return required_signin() and (session.team_preset_id is None or session.team_slot_id is None)


def require_current_mail_session(session: MailAgentSession) -> None:
    """Reject ended sessions, role-bearing sessions whose pane is stale and, with sign-in required, sessions without a
    slot. It has no database: ``mail_session`` also compares the session with the binding of its pane."""
    if session.closed_at is not None:
        raise HTTPException(status_code=401, detail="session_token_closed")
    if _lost_its_slot(session):
        raise HTTPException(status_code=401, detail="session_token_stale")
    if not settings.mail_capability_tokens_required:
        return
    if session.mailbox_status == "offline":
        raise HTTPException(status_code=401, detail="session_token_stale")
    if session.team_slot_id is None:
        return
    if session.bound_pane_pid is None or session.bound_pane_proc_start is None:
        raise HTTPException(status_code=401, detail="session_token_stale")
    if (
        peer_process.pane_is_alive(
            session.bound_pane_pid,
            session.bound_pane_proc_start,
        )
        is not True
    ):
        raise HTTPException(status_code=401, detail="session_token_stale")


async def _session_for_capability(db: AsyncSession, token: str) -> MailAgentSession | None:
    hashed = agent_mail_service.hash_capability_token(token)
    candidates = await db.scalars(select(MailAgentSession).where(
        MailAgentSession.capability_token_hash == hashed).order_by(MailAgentSession.id))
    return next((session for session in candidates if hmac.compare_digest(session.capability_token_hash, hashed)), None)


async def _pane_is_bound_to_its_slot(db: AsyncSession, session: MailAgentSession) -> bool:
    """Does the binding of the session's pane process still name its team and slot, and is the slot still that team's?"""
    return await db.scalar(
        select(AgentPaneBinding.id)
        .join(AgentTeamSlot, AgentTeamSlot.id == AgentPaneBinding.slot_id)
        .where(
            AgentPaneBinding.pane_pid == session.bound_pane_pid,
            AgentPaneBinding.pane_proc_start == session.bound_pane_proc_start,
            AgentPaneBinding.slot_id == session.team_slot_id,
            AgentPaneBinding.preset_id == session.team_preset_id,
            AgentTeamSlot.preset_id == session.team_preset_id,
        )
    ) is not None


async def mail_session(
    x_synth_city_session_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> Optional[MailAgentSession]:
    """Resolve the calling session from its capability token."""
    if not x_synth_city_session_token:
        if settings.mail_capability_tokens_required:
            raise HTTPException(status_code=401, detail="session_token_required")
        return None

    session = await _session_for_capability(db, x_synth_city_session_token)
    if session is not None:
        require_current_mail_session(session)
        if required_signin() and not await _pane_is_bound_to_its_slot(db, session):
            raise HTTPException(status_code=401, detail="session_token_stale")
        return session
    raise HTTPException(status_code=401, detail="session_token_invalid")


async def require_mail_session(
    session: Optional[MailAgentSession] = Depends(mail_session),
) -> MailAgentSession:
    """Like mail_session, but never None."""
    if session is None:
        raise HTTPException(status_code=401, detail="session_token_required")
    return session


async def close_mail_session(
    x_synth_city_session_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> MailAgentSession:
    if not x_synth_city_session_token:
        raise HTTPException(status_code=401, detail="session_token_required")
    session = await _session_for_capability(db, x_synth_city_session_token)
    if session is not None:
        return session
    raise HTTPException(status_code=401, detail="session_token_invalid")


def require_session_slot(session: MailAgentSession) -> int:
    """Return the bound slot id or refuse an unbound session."""
    if session.team_slot_id is None:
        raise HTTPException(status_code=403, detail="session_not_slot_bound")
    return session.team_slot_id


async def require_operator(
    x_synth_city_operator_token: str | None = Header(default=None),
    request: Request = None,
) -> None:
    """Authenticate the operator by a secret no agent is given.

    A sibling of require_session_slot, not a variant: that one authenticates an
    agent by what the kernel says about it, this one authenticates the operator
    by a shared secret. Do not merge them -- an agent's own session token must
    never open an operator route.

    Three distinguishable refusals, in this order:

      settings.operator_token empty  -> 503 operator_token_unconfigured
      no header (or an empty one)    -> 401 operator_token_required
      a header that does not match   -> 401 operator_token_invalid

    The empty check comes FIRST and that ordering is load-bearing. hmac.
    compare_digest("", "") returns True, so an implementation that leaves the
    empty setting to the comparison authorizes every caller who sends no header
    -- measured: 200 with the full workspace listing -- while its source still
    reads fail-closed. It refuses a *garbage* header, so a suite that never
    sends an empty one would not notice.

    The comparison is over BYTES because compare_digest raises TypeError on str
    values holding non-ASCII characters, and an unhandled TypeError here is an
    HTTP 500 rather than a refusal (measured).

    settings.operator_token is read at CALL time, not captured at import: the
    settings object is built when config.py is imported, so a module-level
    constant would freeze the empty default and make the 503 unconditional.

    What this credential is worth: the backend and every agent pane share a
    uid, so a determined pane can read backend/.env. This is a boundary against
    an opportunistic adversary, not a co-resident one -- it moves the attack
    from knowing a URL to deliberately reading a 600 file. Do not describe it
    as authenticating a human.
    """
    # Only an authenticated HTTP read can use an admin session here. Calls
    # that verify the emergency key itself continue to pass no request.
    if x_synth_city_operator_token is None and request is not None and request.method in _READ_METHODS:
        from app.api.v1.read_authority import is_admin_read_session

        if is_admin_read_session(request):
            return
    expected = settings.operator_token
    if not expected:
        raise HTTPException(status_code=503, detail="operator_token_unconfigured")
    if not x_synth_city_operator_token:
        raise HTTPException(status_code=401, detail="operator_token_required")
    if not hmac.compare_digest(
        x_synth_city_operator_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="operator_token_invalid")


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_PRESET_PATH_ID = TypeAdapter(int)
_MEMBER_PATH_ID = TypeAdapter(Annotated[int, Field(ge=1, le=2**63 - 1)])


async def factory_read_visibility(
    x_synth_city_operator_token: str | None = Header(default=None),
    x_synth_city_session_token: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> tuple:
    """Partition shared reads by verified visibility without changing public read access."""
    if request is not None and signin_enabled():
        from app.api.v1.read_authority import ActorReadIdentity, read_identity
        from app.services.principal import Principal

        identity = read_identity(request)
        if identity == "emergency_key":
            return ("operator",)
        if isinstance(identity, Principal):
            if identity.role == "admin":
                return ("operator",)
            return ("user", identity.user_id, identity.role)
        if isinstance(identity, ActorReadIdentity):
            return ("actor", identity.actor_id, tuple(sorted(identity.team_ids)))
        if isinstance(identity, MailAgentSession):
            return ("member", identity.id, identity.member_id, identity.team_preset_id, identity.team_slot_id)
    if x_synth_city_operator_token:
        try:
            await require_operator(x_synth_city_operator_token)
        except HTTPException:
            pass
        else:
            return ("operator",)
    if x_synth_city_session_token:
        try:
            session = await mail_session(x_synth_city_session_token, db)
        except HTTPException:
            pass
        else:
            return ("member", session.id, session.member_id, session.team_preset_id, session.team_slot_id)
    return ("public",)


SessionProblem = Literal["invalid", "closed", "stale"]


def _attribution_session_problem(session: MailAgentSession) -> SessionProblem | None:
    """Why this session is not fresh enough to be named in an audit event, or None if it is. (#945)

    The strict rules, whatever ``mail_capability_tokens_required`` says: the session is not closed, its mailbox is not
    offline, and a role-bearing (slot-bound) session has a recorded pane that is alive. With sign-in required, a session
    without a slot is stale too (#2641). A person's write that carries such a session is refused (#1292).
    This does not change ``require_current_mail_session`` or any Mail authentication.
    """
    if session.closed_at is not None:
        return "closed"
    if session.mailbox_status == "offline" or _lost_its_slot(session):
        return "stale"
    if session.team_slot_id is None:
        return None
    if session.bound_pane_pid is None or session.bound_pane_proc_start is None:
        return "stale"
    alive = peer_process.pane_is_alive(session.bound_pane_pid, session.bound_pane_proc_start)
    return None if alive is True else "stale"


async def operator_write_context(
    origin: Optional[str] = Header(default=None),
    x_synth_city_session_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """How a user-authority write reached the server, for the audit trail (#945).

    The principal determines the write authority. A usable Mail
    session token is the one server-derived fact (``mail_tool``, with the session id read from the session row, never
    from the request). The other paths are labels from the browser's Origin header: a configured origin reads ``ui``,
    anything else ``api``. Neither proves who called. ``session_problem`` says why a token names no session: it is
    unknown (``invalid``), ``closed`` or ``stale``. The route-authority check refuses a write with one (#1292).
    """
    session = None
    problem: SessionProblem | None = None
    if x_synth_city_session_token:
        match = await _session_for_capability(db, x_synth_city_session_token)
        problem = "invalid" if match is None else _attribution_session_problem(match)
        if problem is None:
            session = match
    if session is not None:
        via = "mail_tool"
    else:
        via = "ui" if origin and origin in settings.cors_origins else "api"
    return {"via": via, "session_id": session.id if session is not None else None,
            "member_id": session.member_id if session is not None else None, "session_problem": problem}


def operator_audit_actor(context: dict | None) -> dict:
    """Attribute an authorized operator write using the request dependency."""
    from app.services import factory_audit_service as audit

    if not isinstance(context, dict):
        return audit.derive_actor(actor_kind="operator")
    return audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context["session_id"])


async def enforce_director_access_path(
    db: AsyncSession, context: dict, *, operator_token: str | None, source: str,
    preset_id: int | None = None, session_user: "Principal | None" = None,
) -> None:
    """Refuse a current Mail session and attribute the refusal to verified authority."""
    if context["via"] != "mail_tool":
        return
    from app.services import factory_audit_service as audit

    code = "director_action_not_via_mail"
    session_id = context["session_id"]
    if session_user is not None:
        with _audit_principal(session_user):
            actor = audit.derive_actor(actor_kind="operator", via="mail_tool", session_id=session_id)
    else:
        try:
            await require_operator(operator_token)
        except HTTPException:
            actor = audit.derive_actor(actor_kind="member", member_id=context["member_id"],
                                       via="mail_tool", session_id=session_id)
        else:
            actor = audit.derive_actor(actor_kind="operator", via="mail_tool", session_id=session_id)
            actor["actor_credential"] = "emergency_key"
    preset = await db.get(AgentTeamPreset, preset_id) if preset_id is not None and 0 < preset_id < 2**63 else None
    await audit.record_observation(
        db, event_kind="policy_change", source=source, occurred_at=datetime.now(timezone.utc),
        actor=actor,
        team_preset_id=preset.id if preset is not None else None,
        action_outcome="rejected", sanitized_reason=code,
    )
    raise HTTPException(status_code=403, detail={
        "code": code,
        "message": "Use the UI or operator API for this Director action.",
    })


async def _refuse_unusable_mail_token(
    db: AsyncSession, context: dict, principal: "Principal | None", *, source: str, preset_id: int | None = None,
) -> None:
    """Refuse a person's write that also carries an unknown, closed or stale Mail token (#1292)."""
    if context["session_problem"] is None:
        return
    from app.services import factory_audit_service as audit

    code = f"session_token_{context['session_problem']}"
    # Recording the refusal commits. The refused request must not renew the person's session with it.
    await db.rollback()
    preset = await db.get(AgentTeamPreset, preset_id) if preset_id is not None and 0 < preset_id < 2**63 else None
    with _audit_principal(principal):
        await audit.record_observation(
            db, event_kind="policy_change", source=source, occurred_at=datetime.now(timezone.utc),
            actor=operator_audit_actor(context), team_preset_id=preset.id if preset is not None else None,
            action_outcome="rejected", sanitized_reason=code,
        )
    raise HTTPException(status_code=401, detail=code)


async def _uses_operator_key(request: Request, principal: "Principal") -> bool:
    if principal.role != "admin" or principal.credential != "emergency_key":
        return False
    try:
        await require_operator(request.headers.get("x-synth-city-operator-token"))
    except HTTPException:
        return False
    return True


async def _is_team_director(
    request: Request, db: AsyncSession, principal: "Principal", team_id: int | None,
) -> bool:
    if team_id is None:
        return principal.role == "admin"
    if await _uses_operator_key(request, principal):
        return True
    return await db.get(TeamDirector, (team_id, principal.user_id)) is not None


async def _authorize_user_route(
    request: Request, db: AsyncSession, authority: Authority, context: dict | None = None,
) -> "Principal | MailAgentSession | None":
    from app.services.principal import resolve_principal, validate_supplied_operator_key

    holder = authority.holder
    if authority.allow_user_session and signin_enabled() and USER_SESSION_HEADER in request.headers:
        holder = "any_user"
    session_token = request.headers.get("x-synth-city-session-token")
    source = f"director_action.{request.scope['route'].name}"
    is_write = request.method not in _READ_METHODS
    if holder == "settings" and not settings.operator_token and not required_signin():
        if is_write and session_token:
            context = context or await operator_write_context(
                origin=request.headers.get("origin"), x_synth_city_session_token=session_token, db=db)
            await _refuse_unusable_mail_token(db, context, None, source=source)
        return None
    if SESSION_HEADER not in request.headers and session_token and (
        holder == "agent_or_team_director" or authority.allow_mail_session
    ):
        session_supplied = USER_SESSION_HEADER in request.headers and signin_enabled()
        if session_supplied:
            await validate_supplied_operator_key(request.headers.get("x-synth-city-operator-token"))
        mail_identity = await mail_session(session_token, db)
        if not session_supplied:
            return mail_identity

    if context is None:
        context = await operator_write_context(origin=request.headers.get("origin"),
                                               x_synth_city_session_token=session_token, db=db)
    preset_id = None
    # Preserve the team attribution of the preset patch's Mail refusals.
    if request.scope["route"].name == "update_preset" and session_token:
        try:
            preset_id = _PRESET_PATH_ID.validate_python(request.path_params.get("preset_id"))
        except ValidationError:
            pass
    principal = await resolve_principal(request, db, context, source=source, preset_id=preset_id)
    if is_write:
        await _refuse_unusable_mail_token(db, context, principal, source=source, preset_id=preset_id)
    if principal.credential == "session":
        # Finish the session's last-use write before the handler starts. Its row must not stay locked while the handler
        # waits for the policy lock: an end of access takes these locks in the other order (#2885). Nothing else is
        # pending here, so a later refusal still takes back all of the handler's work.
        await db.commit()
    via_supervisor = principal.credential == "supervisor_pane"
    if (via_supervisor or holder in {"admin", "settings"}) and principal.role != "admin":
        raise HTTPException(403, detail={"code": "admin_required"})

    if via_supervisor or holder in {"team_director", "agent_or_team_director"}:
        parameters = dict(request.query_params)
        parameters.update((name, str(value)) for name, value in request.path_params.items())
        if authority.targets == (("pane", "target"),) and await _uses_operator_key(request, principal):
            # Existing operator calls do not depend on the native pane inventory.
            pass
        else:
            team_id = await team_for_route(db, authority.targets, parameters)
            if via_supervisor:
                caller = await resolve_supervisor_caller(request, db)
                if caller is None or team_id not in caller.teams:
                    raise HTTPException(403, detail="supervisor_team_not_acting")
            admin_override = (
                not via_supervisor and authority.allow_admin_without_directorship and principal.role == "admin"
            )
            if not admin_override and not await _is_team_director(request, db, principal, team_id):
                raise HTTPException(403, detail={"code": "not_team_director"})

    if authority.confirm is not None:
        try:
            payload = await request.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or payload.get("confirm") != authority.confirm:
            raise HTTPException(400, detail={"code": "director_confirmation_required", "confirm": authority.confirm})
    return principal


def _user_authority_dependency(authority: Authority):
    async def dependency(
        request: Request,
        context: dict = Depends(operator_write_context),
        db: AsyncSession = Depends(get_db),
    ) -> "AsyncIterator[Principal | MailAgentSession | None]":
        identity = await _authorize_user_route(request, db, authority, context)
        with _audit_principal(identity):
            yield identity

    return dependency


def require_admin(confirm: str | None = None):
    return _user_authority_dependency(Authority("admin", confirm=confirm))


async def authorize_admin(request: Request, db: AsyncSession) -> None:
    """Apply admin authority inside handlers that gate only a specific operation."""
    await _authorize_user_route(request, db, Authority("admin"))


def require_director_action(confirm: str | None = None):
    """Keep the existing dependency factory available to standalone callers."""
    return require_admin(confirm)


def require_team_director(targets: tuple[tuple[TargetKind, str], ...], confirm: str | None = None):
    return _user_authority_dependency(Authority("team_director", targets, confirm))


def require_any_user(confirm: str | None = None):
    return _user_authority_dependency(Authority("any_user", confirm=confirm))


def require_settings_admin():
    return _user_authority_dependency(Authority("settings"))


def require_mail_session_or_team_director(targets: tuple[tuple[TargetKind, str], ...]):
    return _user_authority_dependency(Authority("agent_or_team_director", targets))


@contextmanager
def _audit_principal(identity: "Principal | MailAgentSession | None"):
    from app.services.principal import Principal, current_principal

    token = current_principal.set(identity if isinstance(identity, Principal) else None)
    try:
        yield
    finally:
        current_principal.reset(token)


async def _table_authority(request: HTTPConnection, db: AsyncSession) -> "Principal | MailAgentSession | None":
    if not isinstance(request, Request):
        # Terminal WebSockets enforce their tickets inline.
        return None
    # FastAPI keeps the original APIRoute in the scope for included routers.
    # Use its matched context when available so the table key includes the mount prefix.
    route = request.scope.get("fastapi", {}).get("effective_route_context") or request.scope["route"]
    authority = ROUTE_AUTHORITY.get((request.method, route.path_format))
    if authority is None:
        if request.method in _READ_METHODS:
            return None
        raise HTTPException(500, detail="Route authority is not configured")
    if authority.inline or authority.holder in {"agent", "open"}:
        return None
    try:
        if authority.refusal_audit == "mail_wake":
            _wake_precheck(request)
        identity = await _authorize_user_route(request, db, authority)
    except HTTPException as exc:
        if authority.refusal_audit == "mail_wake":
            await _record_wake_refusal(request, db, exc)
        raise
    request.state.route_authority_identity = identity
    return identity


def _wake_precheck(request: Request) -> None:
    """Keep the wake route's own first refusals, which come before any credential is checked (#2262)."""
    headers = request.headers
    mail, key = "x-synth-city-session-token" in headers, "x-synth-city-operator-token" in headers
    if mail and key:
        raise HTTPException(status_code=400, detail="wake_principal_ambiguous")
    if not mail and not key and not (signin_enabled() and USER_SESSION_HEADER in headers):
        raise HTTPException(status_code=401, detail="wake_auth_required")


async def _record_wake_refusal(request: Request, db: AsyncSession, exc: HTTPException) -> None:
    """Keep every refused wake in mail_wake_attempts. The actor is what the request claimed, unverified."""
    try:
        member_id = _MEMBER_PATH_ID.validate_python(request.path_params.get("member_id"))
    except ValidationError:
        return
    headers = request.headers
    mail, key = "x-synth-city-session-token" in headers, "x-synth-city-operator-token" in headers
    if mail and key:
        actor_type, source = "ambiguous", "manual_ambiguous"
    elif mail:
        actor_type, source = "session_unverified", "manual_session"
    elif key:
        actor_type, source = "operator_unverified", "manual_operator"
    elif signin_enabled() and USER_SESSION_HEADER in headers:
        actor_type, source = "director_unverified", "manual_director"
    else:
        actor_type, source = "anonymous", "manual_anonymous"
    detail = exc.detail.get("code") if isinstance(exc.detail, dict) else exc.detail
    await agent_mail_service.record_wake_denial(
        db, member_id, actor_type=actor_type, actor_session_id=None, source=source, reason_code=None,
        failure_code=str(detail),
    )


async def require_route_authority(
    request: HTTPConnection,
    db: AsyncSession = Depends(get_db),
) -> "AsyncIterator[Principal | MailAgentSession | None]":
    """Apply the table guard and attribute audit events during the request."""
    identity = await _table_authority(request, db)
    with _audit_principal(identity):
        yield identity


def route_authority_identity(request: Request) -> "Principal | MailAgentSession | None":
    """Read the result of the router's authority check without authenticating again."""
    return getattr(request.state, "route_authority_identity", None)


def route_principal(request: Request) -> "Principal":
    from app.services.principal import Principal

    identity = route_authority_identity(request)
    if not isinstance(identity, Principal):
        raise HTTPException(500, detail="Route user authority is not configured")
    return identity


def route_mail_session(request: Request) -> MailAgentSession | None:
    """Project the Mail branch of a mixed-authority route for its handler."""
    identity = route_authority_identity(request)
    if identity is None:
        raise HTTPException(500, detail="Route authority is not configured")
    return identity if isinstance(identity, MailAgentSession) else None


async def require_operator_for_writes(
    request: Request,
    x_synth_city_operator_token: str | None = Header(default=None),
) -> None:
    """Guard the writes of a router that changes the controller's own settings.

    Hooks, MCP servers and the status line are commands that run as the
    controller, and the MCP test route starts a configured command at once, so
    a write on these routers is as strong as running a command. When a Director
    key is configured, every write needs it; reads stay open.

    An install without a configured key (one user on a laptop) keeps working as
    before. That is deliberate and is the only difference from require_operator,
    which refuses with 503 when no key is configured.
    """
    if request.method in _READ_METHODS or not settings.operator_token:
        return
    await require_operator(x_synth_city_operator_token)


async def require_operator_for_file_access(
    x_synth_city_operator_token: str | None = Header(default=None),
    request: Request = None,
) -> None:
    """Guard the routes that return or change the content of a file the caller names (config viewer, memory editor).

    Codebase audit 2026-11-30, WS-3 CRIT-1: unlike other settings reads, these return file content, and the API process
    can read every file on the machine. When a Director key is configured, every method needs it, reads included. An
    install without a key keeps working as before, like require_operator_for_writes. The path allowlist
    (app.utils.safe_paths) applies in both cases.
    """
    if not settings.operator_token:
        return
    await require_operator(x_synth_city_operator_token, request=request)


async def registered_project_paths(db: AsyncSession) -> list[str]:
    """The project folders registered in Synth City: the only project roots the file routes accept."""
    from app.models.database import Project
    return [path for path in (await db.scalars(select(Project.path))).all() if path]


async def registered_project(
    project_path: Optional[str] = Query(None, description="A registered project path"),
    db: AsyncSession = Depends(get_db),
) -> Optional[str]:
    """The registered project that ``project_path`` names (compared by real path), or None when none is given.

    Codebase audit 2026-11-30 (WS-3 CRIT-1, V1 review of #1738): the memory and command routes read CLAUDE.md, rules and
    command files under the project folder the caller names, so an arbitrary folder exposed its Markdown. Only a project
    registered in Synth City is accepted; anything else answers 403.
    """
    if not project_path:
        return None
    from app.utils.safe_paths import real_path
    wanted = real_path(project_path)
    for registered in await registered_project_paths(db):
        if real_path(registered) == wanted:
            return registered
    raise HTTPException(status_code=403, detail="project_not_registered")


async def require_mail_session_or_operator(
    x_synth_city_session_token: Optional[str] = Header(default=None),
    x_synth_city_operator_token: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> Optional[MailAgentSession]:
    """Authenticate either one agent session or the configured operator."""
    if request is not None and getattr(request.state, "supervisor_read", False) is True:
        # The read gate admitted this Supervisor read for the target's team (S3c).
        return None
    if x_synth_city_session_token:
        return await mail_session(x_synth_city_session_token, db)
    await require_operator(x_synth_city_operator_token)
    return None


def _permission_error(error: BaseException) -> Optional[PermissionError]:
    """The PermissionError that caused this error, if one did."""
    seen = 0
    while error is not None and seen < 8:
        if isinstance(error, PermissionError):
            return error
        error = error.__cause__ or error.__context__
        seen += 1
    return None


async def apply_harness_scope(
    request: Request,
    x_harness_scope_user: Optional[str] = Header(default=None),
) -> AsyncIterator[None]:
    """Show one OS user's global scope for this request, and nothing else.

    The user comes from the X-Harness-Scope-User header and must be one of scope_users(): the controller
    itself or the configured agent user. With no header the default applies: the agent user when one is
    configured, otherwise the controller. Other routers never run this, so backups and the controller's
    own data keep the controller's home.

    A non-controller home that the controller cannot read or write answers 403 and names the directory,
    instead of a 500.
    """
    try:
        user = resolve_scope_user(x_harness_scope_user)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    token = set_scope_home(user.home)
    try:
        yield
    except (PermissionError, HTTPException) as error:
        # Most routes turn an OSError into their own 500. Look for the permission error behind it.
        denied = _permission_error(error)
        if denied is None or user.is_controller:
            raise
        action = "read" if request.method in _READ_METHODS else "write"
        where = denied.filename or str(user.home / ".claude")
        raise HTTPException(
            status_code=403,
            detail=f"The controller cannot {action} {where}. It belongs to {user.name}.",
        ) from error
    finally:
        try:
            _scope_home.reset(token)
        except ValueError:
            pass
