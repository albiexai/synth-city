"""User and team Director mutations with transactional membership safeguards."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import String, and_, case, cast, delete, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import aliased

from app.models.database import (
    AgentTeamPreset, FactoryAuditEvent, FactorySupervisorBinding, FactoryUser, MailExternalActor, TeamDirector,
    UserSession,
)
from app.services import access_revocation
from app.services.factory_audit_service import derive_actor, record_event
from app.services.github_client import GithubUserProfile
from app.services.supervisor_ownership import (
    is_active_admin, is_active_team_director, unbind_teams_no_longer_directed,
)
from app.services.user_sessions import SESSION_END_COLUMNS, required_signin, revoke_user_sessions, session_has_ended

if TYPE_CHECKING:
    from app.services.principal import Principal


BROWSER_ACTOR_LIVE_LIMIT = 8
BROWSER_ACTOR_CAPACITY_RETIREMENT = "system:browser_actor_capacity"
_BROWSER_ACTOR_ADMISSION_RETIREMENT = "system:browser_actor_admission"


class UserPolicyError(ValueError):
    def __init__(self, status: int, reason: str, **detail):
        super().__init__(reason)
        self.status = status
        self.detail = {"code": reason, **detail} if status == 409 else reason


async def serialize_policy_write(db: AsyncSession) -> None:
    # Users are soft-deleted, so the oldest row is a stable common lock.
    # A SQLite write acquires its writer lock. On PostgreSQL, the row lock
    # serializes decisions even when the writes target different users.
    # NO KEY UPDATE (key_share) still excludes another policy write. It lets the
    # foreign-key check of an insert that names this user pass (#2885).
    anchor = select(FactoryUser.id).order_by(FactoryUser.id).limit(1)
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(
            update(FactoryUser).where(FactoryUser.id == anchor.scalar_subquery())
            .values(id=FactoryUser.id).execution_options(synchronize_session=False)
        )
    else:
        await db.execute(anchor.with_for_update(key_share=True))


def browser_actor_admission_is_current():
    actor = MailExternalActor
    return select(FactoryUser.id).where(
        FactoryUser.id == actor.browser_user_id, FactoryUser.removed_at.is_(None),
        FactoryUser.browser_actor_admission == actor.browser_admission,
    ).correlate(actor).exists()


async def reconcile_browser_actors_on_upgrade(conn: AsyncConnection) -> None:
    """Apply the live actor policy to rows created by earlier releases."""
    actor = MailExternalActor
    now = datetime.utcnow()
    await conn.execute(update(actor).where(
        or_(actor.browser_user_id.is_not(None), actor.browser_admission.is_not(None)),
        actor.revoked_at.is_(None), ~browser_actor_admission_is_current(),
    ).values(revoked_at=now, revoked_by=_BROWSER_ACTOR_ADMISSION_RETIREMENT))
    ranked = select(actor.id, func.row_number().over(
        partition_by=(actor.browser_user_id, actor.browser_admission),
        order_by=(actor.created_at.desc(), actor.id.desc()),
    ).label("position")).where(
        actor.browser_user_id.is_not(None), actor.revoked_at.is_(None),
    ).subquery()
    await conn.execute(update(actor).where(
        actor.id.in_(select(ranked.c.id).where(ranked.c.position > BROWSER_ACTOR_LIVE_LIMIT)),
    ).values(revoked_at=now, revoked_by=BROWSER_ACTOR_CAPACITY_RETIREMENT))


async def retire_stale_browser_actors(
    db: AsyncSession, user_id: int, now: datetime, *, current_admission: int | None = None,
) -> None:
    """Retire old browser credentials inside the serialized user-policy transaction."""
    actor = MailExternalActor
    statement = update(actor).where(actor.browser_user_id == user_id, actor.revoked_at.is_(None))
    if current_admission is not None:
        statement = statement.where(or_(
            actor.browser_admission.is_(None), actor.browser_admission != current_admission,
        ))
    await db.execute(statement.values(
        revoked_at=now, revoked_by=_BROWSER_ACTOR_ADMISSION_RETIREMENT,
    ).execution_options(synchronize_session=False))


async def end_all_access(
    db: AsyncSession, user_id: int, *, reason: str, keep_session_id: int | None = None,
) -> int:
    """End every session, browser Mail credential and live terminal of one active user. Return the ended sessions.

    The caller commits and writes the audit event. ``keep_session_id`` stays signed in, but its browser Mail
    credential ends too, and the tab makes a new one.
    """
    from app.services.local_signin import delete_local_codes

    await serialize_policy_write(db)
    # First, because it locks the user's row: a sign-in that has not committed yet is then revoked below or comes later.
    is_bootstrap = await db.scalar(
        update(FactoryUser).where(FactoryUser.id == user_id, FactoryUser.removed_at.is_(None))
        .values(browser_actor_admission=FactoryUser.browser_actor_admission + 1).returning(FactoryUser.is_bootstrap)
    )
    if is_bootstrap is None:
        raise UserPolicyError(404, "User not found")
    ended = await revoke_user_sessions(db, user_id, reason=reason, keep_session_id=keep_session_id)
    await retire_stale_browser_actors(db, user_id, datetime.utcnow())
    if is_bootstrap:
        await delete_local_codes(db)
    access_revocation.recheck_after_commit(db, user_id=user_id)
    return ended


async def _check_live_session(db: AsyncSession, principal: "Principal") -> str | None:
    """Refuse a caller whose session has ended. The caller holds the policy lock. Return how the session was made."""
    if principal.session_id is None:
        return None
    # This request can have waited, and its session can have ended. The locks keep a sign-out and a sign-in out until
    # the commit: the user's row first, then the session, as a Mail send does. The clock is read after the last wait.
    await db.execute(select(FactoryUser.id).where(FactoryUser.id == principal.user_id).with_for_update(key_share=True))
    session = (await db.execute(
        select(*SESSION_END_COLUMNS).where(UserSession.id == principal.session_id).with_for_update(key_share=True)
    )).one_or_none()
    if session is None or session_has_ended(session, datetime.utcnow()):
        raise UserPolicyError(401, "user_session_invalid")
    return session.sign_in_method


async def _serialize_for_caller(db: AsyncSession, principal: "Principal") -> str | None:
    """Take the policy lock for a caller whose session is still live. Return how that session was made, if there is one."""
    if principal.session_id is not None:
        # Finish the authentication write first. Its session row must not stay locked while this waits for the policy lock.
        await db.commit()
    await serialize_policy_write(db)
    return await _check_live_session(db, principal)


def _lost_right(reason: str) -> UserPolicyError:
    """The route guard admitted this caller, who lost the right during the wait. The answer reads like the guard's."""
    refusal = UserPolicyError(403, reason)
    refusal.detail = {"code": reason}
    return refusal


async def _serialize_for_admin(db: AsyncSession, principal: "Principal") -> None:
    """Take the policy lock for a caller who is still an active admin. The emergency key has no session to check."""
    await _serialize_for_caller(db, principal)
    if principal.session_id is not None and not await is_active_admin(db, principal.user_id):
        raise _lost_right("admin_required")


async def _serialize_for_director(
    db: AsyncSession, principal: "Principal", preset_id: int, *, or_admin: bool = False,
) -> None:
    """Take the policy lock for a caller who still directs this team, or with ``or_admin`` is still an active admin."""
    await _serialize_for_caller(db, principal)
    if principal.session_id is None or await is_active_team_director(db, preset_id, principal.user_id):
        return
    if not (or_admin and await is_active_admin(db, principal.user_id)):
        raise _lost_right("not_team_director")


async def sign_out_everywhere(db: AsyncSession, principal: "Principal") -> int:
    """End all access of the caller's own user, and commit."""
    # An ended session must not end one that the person made after it.
    await _serialize_for_caller(db, principal)
    ended = await end_all_access(db, principal.user_id, reason="signed_out_everywhere")
    await record_event(
        db, event_kind="user_signed_out_everywhere", source="user_sessions", occurred_at=datetime.utcnow(),
        actor=derive_actor(actor_kind="operator", via=principal.via), action_outcome="applied",
        sanitized_reason=f"ended_sessions={ended}",
    )
    await db.commit()
    return ended


async def _active_user(db: AsyncSession, user_id: int) -> FactoryUser:
    user = await db.get(FactoryUser, user_id, populate_existing=True)
    if user is None or user.removed_at is not None:
        raise UserPolicyError(404, "User not found")
    return user


async def _team(db: AsyncSession, preset_id: int, *, for_update: bool = False) -> AgentTeamPreset:
    preset = await db.get(AgentTeamPreset, preset_id, with_for_update=for_update)
    if preset is None:
        raise UserPolicyError(404, "Team not found")
    return preset


def _active_admin_count():
    return (
        select(func.count()).select_from(FactoryUser)
        .where(FactoryUser.role == "admin", FactoryUser.removed_at.is_(None))
        .correlate(None).scalar_subquery()
    )


def _teams_without_another_director(user_id: int):
    departing = TeamDirector.__table__.alias("departing")
    remaining = TeamDirector.__table__.alias("remaining")
    another_director = (
        select(remaining.c.user_id)
        .join(FactoryUser, FactoryUser.id == remaining.c.user_id)
        .where(
            remaining.c.preset_id == departing.c.preset_id,
            remaining.c.user_id != user_id,
            FactoryUser.removed_at.is_(None),
        )
        .correlate(departing)
    )
    return select(departing.c.preset_id).where(
        departing.c.user_id == user_id, ~another_director.exists(),
    )


async def _record_change(db: AsyncSession, principal: "Principal", action: str, user_id: int,
                         preset_id: int | None = None) -> None:
    await record_event(
        db,
        event_kind="policy_change",
        source="user_management",
        occurred_at=datetime.utcnow(),
        actor=derive_actor(actor_kind="operator", via=principal.via),
        action_outcome="applied",
        team_preset_id=preset_id,
        sanitized_reason=f"{action} user {user_id}.",
    )


async def assign_preset_creator(db: AsyncSession, preset: AgentTeamPreset, principal: "Principal") -> None:
    """Attach the creator and initial Director inside the preset transaction."""
    from app.services.factory_supervisor import lock_registered_actor, sync_factory_supervisor

    await serialize_policy_write(db)
    if required_signin():
        # No commit here: the new team is already in this transaction, and a refusal must take it back.
        await _check_live_session(db, principal)
    creator = await _active_user(db, principal.user_id)
    preset.created_by_user_id = creator.id
    db.add(TeamDirector(preset_id=preset.id, user_id=creator.id, added_by_user_id=creator.id))
    await lock_registered_actor(db)
    await sync_factory_supervisor(db, recording_actor=derive_actor(actor_kind="operator", via=principal.via))


async def list_users(db: AsyncSession):
    return (await db.scalars(
        select(FactoryUser).where(FactoryUser.removed_at.is_(None)).order_by(FactoryUser.id)
    )).all()


def _applied_user_events(event):
    return and_(event.event_kind == "policy_change", event.source == "user_management",
                event.record_kind == "observed", event.action_outcome == "applied", event.actor_kind == "operator")


async def removed_user_history(db: AsyncSession, limit: int, before: tuple[datetime, int] | None):
    users = select(FactoryUser.id, FactoryUser.github_login, FactoryUser.display_name,
                   FactoryUser.role, FactoryUser.removed_at).where(FactoryUser.removed_at.is_not(None))
    if before is not None:
        removed_at, user_id = before
        users = users.where(or_(FactoryUser.removed_at < removed_at,
                               (FactoryUser.removed_at == removed_at) & (FactoryUser.id < user_id)))
    page = users.order_by(FactoryUser.removed_at.desc(), FactoryUser.id.desc()).limit(limit + 1).subquery()

    # The audit reason is produced by _record_change. A former removal of the
    # same user predates the timestamp of this soft deletion.
    event = FactoryAuditEvent
    reason = literal("Removed user ") + cast(page.c.id, String) + "."
    latest = select(event.id).where(
        _applied_user_events(event), event.sanitized_reason == reason, event.occurred_at >= page.c.removed_at,
    ).order_by(event.id.desc()).limit(1).correlate(page).scalar_subquery()
    other = aliased(FactoryAuditEvent)
    conflicting = select(other.id).where(
        _applied_user_events(other), other.sanitized_reason == reason, other.occurred_at >= page.c.removed_at,
        or_(other.actor_user_id.is_distinct_from(event.actor_user_id),
            other.actor_credential.is_distinct_from(event.actor_credential),
            other.actor_reference.is_distinct_from(event.actor_reference)),
    ).correlate(page, event).exists()
    actor = aliased(FactoryUser)
    remover = case(
        (conflicting, None),
        ((event.actor_credential == "emergency_key") & (event.actor_reference == "shared-operator-credential"),
         "Emergency key"),
        (event.actor_credential.in_(("session", "local_signin")) &
         (event.actor_reference == literal("user:") + cast(actor.id, String)),
         func.coalesce(actor.github_login, actor.display_name)),
    ).label("removed_by")
    return (await db.execute(
        select(page, remover).outerjoin(event, event.id == latest).outerjoin(actor, actor.id == event.actor_user_id)
        .order_by(page.c.removed_at.desc(), page.c.id.desc())
    )).mappings().all()


async def bootstrap_claim_history(db: AsyncSession):
    event = FactoryAuditEvent
    subject = cast(FactoryUser.id, String) + "."
    claim = literal("Claimed bootstrap user ") + subject
    unclaim = literal("Unclaimed bootstrap user ") + subject
    latest = select(event.id).where(
        _applied_user_events(event), event.sanitized_reason.in_((claim, unclaim)),
        event.occurred_at >= FactoryUser.created_at,
    ).order_by(event.id.desc()).limit(1).correlate(FactoryUser).scalar_subquery()
    return (await db.execute(
        select(FactoryUser.github_login, FactoryUser.github_user_id, event.occurred_at.label("claimed_at"))
        .outerjoin(event, (event.id == latest) & (event.sanitized_reason == claim))
        .where(FactoryUser.is_bootstrap.is_(True), FactoryUser.removed_at.is_(None),
               FactoryUser.github_login.is_not(None))
    )).mappings().one_or_none()


async def list_directed_preset_ids(db: AsyncSession, user_id: int) -> list[int]:
    return list(await db.scalars(
        select(TeamDirector.preset_id).where(TeamDirector.user_id == user_id).order_by(TeamDirector.preset_id)
    ))


async def list_directed_preset_ids_by_user(db: AsyncSession) -> dict[int, list[int]]:
    rows = await db.execute(
        select(TeamDirector.user_id, TeamDirector.preset_id).order_by(TeamDirector.user_id, TeamDirector.preset_id)
    )
    assignments: dict[int, list[int]] = {}
    for user_id, preset_id in rows:
        assignments.setdefault(user_id, []).append(preset_id)
    return assignments


def _active_login(login: str):
    return (func.lower(FactoryUser.github_login) == login.lower()) & FactoryUser.removed_at.is_(None)


async def create_user(
    db: AsyncSession, principal: "Principal", *, github_login: str,
    display_name: str, role: str, profile: GithubUserProfile | None = None,
) -> FactoryUser:
    if required_signin():
        # The request to GitHub held no lock, so the caller can have lost the right to do this.
        await _serialize_for_admin(db, principal)
    else:
        await serialize_policy_write(db)
    if await db.scalar(select(FactoryUser.id).where(_active_login(github_login)).limit(1)) is not None:
        raise UserPolicyError(409, "user_exists")

    user = None
    if profile is not None:
        user = await db.scalar(select(FactoryUser).where(FactoryUser.github_user_id == profile.github_user_id))
        if user is not None and user.removed_at is None:
            raise UserPolicyError(409, "user_exists")
    revived = user is not None
    if user is None:
        user = FactoryUser()
        db.add(user)
    user.github_login = github_login
    user.display_name = display_name
    user.role = role
    if profile is not None:
        user.github_user_id = profile.github_user_id
        user.github_avatar_url = profile.avatar_url
        user.removed_at = None
    await db.flush()
    await _record_change(db, principal, "Revived" if revived else "Created", user.id)
    return user


async def _first_admin_for_claim(db: AsyncSession, principal: "Principal") -> FactoryUser:
    """The first admin, under the policy lock, for a caller who may link and unlink that person's GitHub login."""
    method = await _serialize_for_caller(db, principal)
    user = await db.get(FactoryUser, principal.user_id, populate_existing=True)
    if method == "github" or user is None or not user.is_bootstrap or user.removed_at is not None:
        raise UserPolicyError(403, "emergency_key_required")
    return user


async def claim_bootstrap(
    db: AsyncSession, principal: "Principal", login: str, profile: GithubUserProfile | None,
) -> FactoryUser:
    user = await _first_admin_for_claim(db, principal)
    if user.github_user_id is not None or user.github_login is not None:
        raise UserPolicyError(409, "bootstrap_already_claimed")
    conflict = _active_login(login)
    if profile is not None:
        conflict = or_(conflict, FactoryUser.github_user_id == profile.github_user_id)
    if await db.scalar(select(FactoryUser.id).where(conflict).limit(1)) is not None:
        raise UserPolicyError(409, "user_exists")
    user.github_login = login
    if profile is not None:
        user.github_user_id = profile.github_user_id
        user.github_avatar_url = profile.avatar_url
    await db.flush()
    await _record_change(db, principal, "Claimed bootstrap", user.id)
    return user


async def unclaim_bootstrap(db: AsyncSession, principal: "Principal") -> None:
    user = await _first_admin_for_claim(db, principal)
    # The local session that asks stays signed in: it does not depend on the GitHub login.
    await end_all_access(db, user.id, reason="bootstrap_unclaimed", keep_session_id=principal.session_id)
    user.github_login = None
    user.github_user_id = None
    user.github_avatar_url = None
    await _record_change(db, principal, "Unclaimed bootstrap", user.id)


async def update_user(db: AsyncSession, principal: "Principal", user_id: int, *,
                      role: str | None, display_name: str | None) -> FactoryUser:
    from app.services.factory_supervisor import lock_registered_actor, sync_factory_supervisor

    if required_signin():
        await _serialize_for_admin(db, principal)
    else:
        await serialize_policy_write(db)
    user = await _active_user(db, user_id)
    changes = {}
    if display_name is not None and display_name != user.display_name:
        changes["display_name"] = display_name
    query = update(FactoryUser).where(FactoryUser.id == user_id, FactoryUser.removed_at.is_(None))
    if role is not None and role != user.role:
        changes["role"] = role
        query = query.where(FactoryUser.is_bootstrap.is_(False))
        if role == "member":
            query = query.where(or_(FactoryUser.role != "admin", _active_admin_count() > 1))
    if not changes:
        return user

    changed = await db.scalar(
        query.values(**changes).returning(FactoryUser).execution_options(populate_existing=True)
    )
    if changed is None:
        raise UserPolicyError(409, "bootstrap_user_fixed" if user.is_bootstrap else "last_admin")
    await _record_change(db, principal, "Updated", user_id)
    if "role" in changes:
        await lock_registered_actor(db)
        await sync_factory_supervisor(db, recording_actor=derive_actor(actor_kind="operator", via=principal.via))
        access_revocation.recheck_after_commit(db, user_id=user_id)
    return changed


async def _lock_teams_for_role_removal(db: AsyncSession, user_id: int, affected_directorships) -> None:
    owned_actors = select(MailExternalActor.id).where(MailExternalActor.owner_user_id == user_id)
    registered_actor = select(FactorySupervisorBinding.actor_id).where(FactorySupervisorBinding.id == 1)
    await db.execute(select(MailExternalActor.id).where(or_(
        MailExternalActor.owner_user_id == user_id, MailExternalActor.id.in_(registered_actor),
    )).order_by(MailExternalActor.id).with_for_update())
    await db.execute(select(AgentTeamPreset.id).where(
        or_(affected_directorships, AgentTeamPreset.supervisor_actor_id.in_(owned_actors)),
    ).order_by(AgentTeamPreset.id).with_for_update())


async def remove_user(db: AsyncSession, principal: "Principal", user_id: int) -> None:
    from app.services.conversation.links import remove_user_access
    from app.services.factory_supervisor import sync_factory_supervisor

    # Take the user-policy lock, then actors by ID, then team rows by ID.
    if required_signin():
        await _serialize_for_admin(db, principal)
    else:
        await serialize_policy_write(db)
    user = await _active_user(db, user_id)
    directorships = select(TeamDirector.preset_id).where(TeamDirector.user_id == user_id)
    await _lock_teams_for_role_removal(db, user_id, AgentTeamPreset.id.in_(directorships))
    sole_teams = _teams_without_another_director(user_id)
    removed = await db.scalar(
        update(FactoryUser)
        .where(
            FactoryUser.id == user_id,
            FactoryUser.removed_at.is_(None),
            FactoryUser.is_bootstrap.is_(False),
            or_(FactoryUser.role != "admin", _active_admin_count() > 1),
            ~sole_teams.exists(),
        )
        .values(removed_at=datetime.utcnow(), browser_actor_admission=FactoryUser.browser_actor_admission + 1)
        .returning(FactoryUser.id)
    )
    if removed is None:
        if user.is_bootstrap:
            raise UserPolicyError(409, "bootstrap_user_fixed")
        if user.role == "admin" and (await db.scalar(select(_active_admin_count()))) <= 1:
            raise UserPolicyError(409, "last_admin")
        team_ids = (await db.scalars(sole_teams.order_by("preset_id"))).all()
        raise UserPolicyError(409, "last_team_director", team_ids=list(team_ids))

    await revoke_user_sessions(db, user_id, reason="user_removed")
    await retire_stale_browser_actors(db, user_id, datetime.utcnow())
    team_ids = (await db.scalars(
        delete(TeamDirector).where(TeamDirector.user_id == user_id).returning(TeamDirector.preset_id)
    )).all()
    recording_actor = derive_actor(actor_kind="operator", via=principal.via)
    # Before the teams: a removed user gets no notice about a lost team.
    await remove_user_access(db, user_id, now=datetime.utcnow(), recording_actor=recording_actor)
    await unbind_teams_no_longer_directed(db, user_id, reason="user_removed", recording_actor=recording_actor)
    await sync_factory_supervisor(db, recording_actor=recording_actor)
    for team_id in sorted(team_ids) or [None]:
        await _record_change(db, principal, "Removed", user_id, team_id)
    access_revocation.recheck_after_commit(db, user_id=user_id)


def _director_view(assignment: TeamDirector, display_name: str) -> dict:
    return {
        "user_id": assignment.user_id,
        "display_name": display_name,
        "added_at": assignment.added_at,
        "added_by_user_id": assignment.added_by_user_id,
    }


async def list_directors(db: AsyncSession, preset_id: int) -> dict:
    preset = await _team(db, preset_id)
    rows = await db.execute(
        select(TeamDirector, FactoryUser.display_name)
        .join(FactoryUser, FactoryUser.id == TeamDirector.user_id)
        .where(TeamDirector.preset_id == preset_id, FactoryUser.removed_at.is_(None))
        .order_by(TeamDirector.user_id)
    )
    return {
        "created_by_user_id": preset.created_by_user_id,
        "directors": [_director_view(assignment, display_name) for assignment, display_name in rows],
    }


async def add_director(db: AsyncSession, principal: "Principal", preset_id: int, user_id: int) -> dict:
    from app.services.factory_supervisor import lock_registered_actor, sync_factory_supervisor

    if required_signin():
        await _serialize_for_director(db, principal, preset_id, or_admin=True)
    else:
        await serialize_policy_write(db)
    await lock_registered_actor(db)
    await _team(db, preset_id, for_update=True)
    user = await _active_user(db, user_id)
    assignment = await db.get(TeamDirector, (preset_id, user_id))
    if assignment is None:
        assignment = TeamDirector(preset_id=preset_id, user_id=user_id, added_by_user_id=principal.user_id)
        db.add(assignment)
        await db.flush()
        await _record_change(db, principal, "Added a Director assignment for", user_id, preset_id)
        await sync_factory_supervisor(db, recording_actor=derive_actor(actor_kind="operator", via=principal.via))
    return _director_view(assignment, user.display_name)


async def remove_director(db: AsyncSession, principal: "Principal", preset_id: int, user_id: int) -> None:
    from app.services.factory_supervisor import sync_factory_supervisor

    # Take the user-policy lock, then actors by ID, then team rows by ID.
    if required_signin():
        await _serialize_for_director(db, principal, preset_id)
    else:
        await serialize_policy_write(db)
    await _lock_teams_for_role_removal(db, user_id, AgentTeamPreset.id == preset_id)
    await _team(db, preset_id)
    active_count = (
        select(func.count()).select_from(TeamDirector)
        .join(FactoryUser, FactoryUser.id == TeamDirector.user_id)
        .where(TeamDirector.preset_id == preset_id, FactoryUser.removed_at.is_(None))
        .correlate(None).scalar_subquery()
    )
    removed = await db.scalar(
        delete(TeamDirector)
        .where(TeamDirector.preset_id == preset_id, TeamDirector.user_id == user_id, active_count > 1)
        .returning(TeamDirector.user_id)
    )
    if removed is None:
        if await db.get(TeamDirector, (preset_id, user_id), populate_existing=True) is None:
            raise UserPolicyError(404, "Director assignment not found")
        raise UserPolicyError(409, "last_team_director")
    recording_actor = derive_actor(actor_kind="operator", via=principal.via)
    await unbind_teams_no_longer_directed(db, user_id, reason="director_removed", recording_actor=recording_actor)
    await sync_factory_supervisor(db, recording_actor=recording_actor)
    await _record_change(db, principal, "Removed a Director assignment for", user_id, preset_id)
    access_revocation.recheck_after_commit(db, user_id=user_id)
