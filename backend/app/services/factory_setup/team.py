"""Durable, owner-approved team, Leader and scope steps for factory setup."""

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.agent_teams import stage_github_scope
from app.models.database import AgentTeamPreset, AgentTeamSlot, FactoryAuditEvent, TeamGithubScope
from app.models.schemas import AgentTeamPresetCreate, AgentTeamSlotCreate, TeamGithubScopeCreate
from app.services import factory_audit_service as audit
from app.services.agent_team_service import agent_team_service
from app.services.factory_supervisor import read_factory_supervisor
from app.services.github_client import GithubClient, github_client
from app.services.principal import Principal, current_principal
from app.services.supervisor_ownership import is_active_admin, is_active_team_director
from app.services.team_directors_service import serialize_policy_write
from app.services.user_sessions import live_session_method
from .contracts import SetupAuditRecord, SetupStep
from .plan import SetupPlan, plan_hash


SETUP_EVENT = "factory_setup"
TeamStep = Literal["team", "leader", "scope"]
STEP_ORDER = ("accepted", "prepare", "team", "leader", "scope", "supervisor")


class SetupTeamError(ValueError):
    """Fixed refusal code. Never publish raw database, GitHub or host errors."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _target_hash(owner_user_id: int, repository_id: int, team_name: str, checkout_path: str) -> str:
    payload = json.dumps([owner_user_id, repository_id, team_name, checkout_path],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def project_setup_record(record: SetupAuditRecord) -> dict:
    """Fixed audit projection. No raw target text or general redaction exception."""
    record = SetupAuditRecord.model_validate(record.model_dump())
    generated_id = UUID(record.setup_id)
    if record.setup_id not in {str(generated_id), generated_id.hex}:
        raise ValueError("Invalid factory-generated setup id")
    return {
        "setup_id": record.setup_id, "setup_step": record.step, "setup_plan_hash": record.plan_hash,
        "setup_target_hash": _target_hash(record.owner_user_id, record.repository_id, record.team_name, record.checkout_path),
        "setup_owner_user_id": record.owner_user_id, "setup_repository_id": record.repository_id,
        "setup_team_id": record.team_id, "setup_leader_slot_id": record.leader_slot_id,
        "setup_scope_id": record.scope_id, "setup_actor_id": record.actor_id,
    }


async def lookup_provenance(
    db: AsyncSession, *, owner_user_id: int, repository_id: int, team_name: str, checkout_path: str,
) -> tuple[SetupAuditRecord, ...]:
    """Return this exact target's setup events only while their lifetimes and owner remain current."""
    target = _target_hash(owner_user_id, repository_id, team_name, checkout_path)
    events = (await db.scalars(select(FactoryAuditEvent).where(
        FactoryAuditEvent.event_kind == SETUP_EVENT, FactoryAuditEvent.source == SETUP_EVENT,
        FactoryAuditEvent.context_snapshot["setup_target_hash"].as_string() == target,
    ).order_by(FactoryAuditEvent.id))).all()
    records = []
    for event in events:
        try:
            data = event.context_snapshot or {}
            if not isinstance(data, dict):
                raise ValueError
            record = SetupAuditRecord(
                setup_id=data["setup_id"], step=data["setup_step"], plan_hash=data["setup_plan_hash"],
                owner_user_id=owner_user_id, repository_id=repository_id, team_name=team_name,
                checkout_path=checkout_path, team_id=data["setup_team_id"], team_context_key=event.team_context_key,
                leader_slot_id=data["setup_leader_slot_id"], scope_id=data["setup_scope_id"],
                scope_context_key=event.scope_context_key, actor_id=data["setup_actor_id"],
            )
            if (any(data.get(key) != value for key, value in project_setup_record(record).items())
                    or event.actor_user_id != owner_user_id or event.action_outcome != "applied"
                    or event.actor_kind != "operator" or event.actor_credential not in {"session", "local_signin"}
                    or event.team_preset_id != record.team_id or event.scope_id != record.scope_id
                    or event.team_slot_id != record.leader_slot_id):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise SetupTeamError("setup_provenance_conflict") from None
        if record.team_id is not None:
            if (record.team_context_key is None or await audit.context_key_is_current(db, record.team_context_key, "team") != record.team_id
                    or not await is_active_team_director(db, record.team_id, owner_user_id)):
                raise SetupTeamError("setup_provenance_conflict")
        if record.scope_id is not None and (record.scope_context_key is None or await audit.context_key_is_current(
                db, record.scope_context_key, "scope") != record.scope_id):
            raise SetupTeamError("setup_provenance_conflict")
        records.append(record)
    return tuple(records)


async def _require_admin(db: AsyncSession, plan: SetupPlan, principal: Principal) -> None:
    if (db.get_bind().dialect.name != "sqlite" or principal.credential != "session" or principal.role != "admin"
            or principal.user_id != plan.owner_user_id or principal.session_id is None):
        raise SetupTeamError("setup_admin_session_required")
    await serialize_policy_write(db)
    method = await live_session_method(db, principal.session_id, principal.user_id)
    if not await is_active_admin(db, principal.user_id) or method is None or method != principal.sign_in_method:
        raise SetupTeamError("setup_admin_session_required")


def _actor(principal: Principal) -> dict:
    token = current_principal.set(principal)
    try:
        return audit.derive_actor(actor_kind="operator", via=principal.via)
    finally:
        current_principal.reset(token)


async def record_setup_event(
    db: AsyncSession, plan: SetupPlan, setup_id: str, step: SetupStep, principal: Principal, *,
    team_id: int | None = None, leader_slot_id: int | None = None, scope_id: int | None = None,
    actor_id: int | None = None,
) -> SetupAuditRecord:
    """Write the step event in the caller's transaction, including the full approved hash."""
    await _require_admin(db, plan, principal)
    if team_id is not None:
        preset = await db.get(AgentTeamPreset, team_id, populate_existing=True)
        if (preset is None or preset.name != plan.team_name or preset.created_by_user_id != principal.user_id
                or preset.autonomy_enabled or not await is_active_team_director(db, team_id, principal.user_id)
                or (leader_slot_id is not None and leader_slot_id != preset.leader_slot_id)
                or (actor_id is not None and actor_id != preset.supervisor_actor_id)):
            raise SetupTeamError("setup_team_conflict")
    elif leader_slot_id is not None or actor_id is not None:
        raise SetupTeamError("setup_team_conflict")
    if scope_id is not None:
        scope = await db.get(TeamGithubScope, scope_id, populate_existing=True)
        if scope is None or scope.preset_id != team_id:
            raise SetupTeamError("setup_scope_conflict")
        _check_scope(plan, scope)
    record = SetupAuditRecord(
        setup_id=setup_id, step=step, plan_hash=plan_hash(plan), owner_user_id=principal.user_id,
        repository_id=plan.repository_id, team_name=plan.team_name, checkout_path=plan.checkout.path,
        team_id=team_id, team_context_key=await audit.context_key_for(db, "team", team_id) if team_id else None,
        leader_slot_id=leader_slot_id, scope_id=scope_id,
        scope_context_key=await audit.context_key_for(db, "scope", scope_id) if scope_id else None, actor_id=actor_id,
    )
    await audit.record_event(
        db, event_kind=SETUP_EVENT, source=SETUP_EVENT, occurred_at=datetime.now(timezone.utc),
        actor=_actor(principal), team_preset_id=team_id, team_slot_id=leader_slot_id, scope_id=scope_id,
        operation_id=f"setup:{setup_id}:{step}", correlation_id=setup_id,
        action_outcome="applied", setup_record=record,
    )
    return record


async def _approved_records(db: AsyncSession, plan: SetupPlan, setup_id: str, step: TeamStep) -> tuple[SetupAuditRecord, ...]:
    records = await lookup_provenance(db, owner_user_id=plan.owner_user_id, repository_id=plan.repository_id,
                                      team_name=plan.team_name, checkout_path=plan.checkout.path)
    current = [record for record in records if record.setup_id == setup_id]
    current_steps = tuple(record.step for record in current)
    digest = plan_hash(plan)
    if (tuple(record for record in records if record.setup_id != setup_id) != plan.reused_records
            or any(record.plan_hash != digest for record in current)
            or current_steps != STEP_ORDER[:len(current_steps)] or len(current_steps) < STEP_ORDER.index(step)):
        raise SetupTeamError("setup_provenance_changed")
    return records


async def _roster(db: AsyncSession, plan: SetupPlan, preset: AgentTeamPreset) -> int:
    slots = (await db.scalars(select(AgentTeamSlot).where(AgentTeamSlot.preset_id == preset.id)
                              .order_by(AgentTeamSlot.position, AgentTeamSlot.id)
                              .execution_options(populate_existing=True))).all()
    expected = [(slot.display_name, slot.role, plan.harness, plan.checkout.path) for slot in plan.roster]
    if ([(slot.display_name, slot.role, slot.provider, slot.repo_path) for slot in slots] != expected
            or any(not slot.enabled or slot.charter or slot.area_labels or slot.launch_options
                   or slot.bootstrap_prompt or slot.launch_mode != "plain" for slot in slots)):
        raise SetupTeamError("setup_team_conflict")
    return next(slot.id for slot in slots if slot.display_name == "Leader" and slot.role == "Leader")


def _scope_settings(plan: SetupPlan) -> dict:
    return plan.scope.model_dump() | {"repo_owner": plan.repo_owner, "repo_name": plan.repo_name,
                                     "repo_path": plan.checkout.path, "base_ref": f"origin/{plan.base_branch}"}


def _check_scope(plan: SetupPlan, scope: TeamGithubScope) -> None:
    if any(getattr(scope, field) != value for field, value in _scope_settings(plan).items()):
        raise SetupTeamError("setup_scope_conflict")


async def _verified_state(db: AsyncSession, plan: SetupPlan, records: tuple[SetupAuditRecord, ...]):
    preset = await db.scalar(select(AgentTeamPreset).where(AgentTeamPreset.name == plan.team_name)
                             .execution_options(populate_existing=True))
    team_ids = {record.team_id for record in records if record.team_id is not None}
    if team_ids != ({preset.id} if preset else set()):
        raise SetupTeamError("setup_team_conflict")
    if preset is None:
        return None, None, None
    if preset.autonomy_enabled or preset.created_by_user_id != plan.owner_user_id:
        raise SetupTeamError("setup_team_conflict")
    if (preset.supervisor_binding_source == "factory" or (await read_factory_supervisor(db))["actor_id"] is not None):
        raise SetupTeamError("setup_factory_supervisor_present")
    # A reservation can bind before the successful Supervisor event. The new approval
    # must identify the same actor and retain the established team and scope provenance.
    if preset.supervisor_actor_id is not None and (preset.supervisor_binding_source != "team"
            or preset.supervisor_actor_id != plan.supervisor.actor_id or not any(r.step == "scope" for r in records)):
        raise SetupTeamError("setup_other_supervisor")
    leader = await _roster(db, plan, preset)
    leader_ids = {record.leader_slot_id for record in records if record.leader_slot_id is not None}
    if (leader_ids != ({preset.leader_slot_id} if preset.leader_slot_id else set())
            or (preset.leader_slot_id is not None and preset.leader_slot_id != leader)):
        raise SetupTeamError("setup_team_conflict")
    scopes = (await db.scalars(select(TeamGithubScope).where(TeamGithubScope.preset_id == preset.id)
                               .execution_options(populate_existing=True))).all()
    if len(scopes) > 1 or {scope.id for scope in scopes} != {record.scope_id for record in records if record.scope_id is not None}:
        raise SetupTeamError("setup_scope_conflict")
    scope = scopes[0] if scopes else None
    if scope is not None:
        _check_scope(plan, scope)
    return preset, leader, scope


async def _check_labels(plan: SetupPlan, client: GithubClient) -> None:
    try:
        labels = await asyncio.wait_for(client.list_repo_labels(plan.repo_owner, plan.repo_name), timeout=5)
        for selected in (plan.scope.dispatch_label, plan.scope.design_label):
            if [label for label in labels if label.casefold() == selected.casefold()] != [selected]:
                raise ValueError
    except Exception:
        raise SetupTeamError("setup_labels_changed") from None


async def apply_team_step(
    db: AsyncSession, plan: SetupPlan, setup_id: str, principal: Principal, step: TeamStep, *,
    client: GithubClient = github_client,
) -> SetupAuditRecord:
    """One durable step. Revalidate approved provenance and commit the record and event together."""
    try:
        if step not in {"team", "leader", "scope"}:
            raise SetupTeamError("setup_provenance_changed")
        await _require_admin(db, plan, principal)
        records = await _approved_records(db, plan, setup_id, step)
        preset, leader, scope = await _verified_state(db, plan, records)
        existing = next((record for record in records if record.setup_id == setup_id and record.step == step), None)
        if existing is not None:
            await db.rollback()
            return existing
        if step == "team" and preset is None:
            if agent_team_service.normalize_repo_path(plan.checkout.path)[0] != plan.checkout.path:
                raise SetupTeamError("setup_checkout_changed")
            request = AgentTeamPresetCreate(name=plan.team_name, autonomy_enabled=False, slots=[
                AgentTeamSlotCreate(display_name=slot.display_name, role=slot.role, provider=plan.harness,
                                    repo_path=plan.checkout.path) for slot in plan.roster])
            token = current_principal.set(principal)
            try:
                preset = await agent_team_service.stage_preset(db, request, principal=principal, reject_factory_supervisor=True)
            finally:
                current_principal.reset(token)
            leader = await _roster(db, plan, preset)
            if preset.autonomy_enabled or preset.leader_slot_id is not None:
                raise SetupTeamError("setup_team_conflict")
        if preset is None or leader is None:
            raise SetupTeamError("setup_team_conflict")
        if step == "leader" and preset.leader_slot_id is None:
            preset = await agent_team_service.stage_leader(
                db, preset.id, leader_slot_id=leader, expected_leader_slot_id=None,
                expected_updated_at=preset.updated_at, reason="Approved factory setup", actor=_actor(principal),
            )
            if preset.leader_slot_id != leader or preset.autonomy_enabled:
                raise SetupTeamError("setup_team_conflict")
        if step == "scope":
            await _check_labels(plan, client)
            if scope is None:
                scope = await stage_github_scope(db, preset.id, TeamGithubScopeCreate(**_scope_settings(plan)))
                _check_scope(plan, scope)
        record = await record_setup_event(db, plan, setup_id, step, principal, team_id=preset.id,
                                          leader_slot_id=preset.leader_slot_id, scope_id=scope.id if scope else None)
        await db.commit()
        return record
    except BaseException as exc:
        await db.rollback()
        if isinstance(exc, SetupTeamError) or not isinstance(exc, Exception):
            raise
        if isinstance(exc, ValueError) and str(exc) == "setup_factory_supervisor_present":
            raise SetupTeamError("setup_factory_supervisor_present") from None
        raise SetupTeamError("setup_team_step_failed") from None
