"""Short-lived owner decisions for setup requests from managed Supervisors."""

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from time import monotonic
from uuid import uuid4

from sqlalchemy import select

from app.models.database import AgentTeamPreset, SupervisorSession
from app.services.conversation.tasks import to_the_end
from app.services.supervisor_caller import SupervisorCaller
from app.services.supervisor_sessions.tmux import PaneProbe

from . import runner
from .contracts import SetupRequest
from .plan import SetupPlan
from .preflight import setup_layout_check
from .supervisor import SetupSupervisorError, _source, resolve_proposing_supervisor

_PROPOSAL_SECONDS = 30 * 60


@dataclass
class Proposal:
    proposal_id: str
    request: SetupRequest
    owner_user_id: int
    actor_id: int
    session_id: int
    source_team_id: int
    deadline: float
    setup_id: str | None = None

    def state(self) -> dict:
        return {"proposal_id": self.proposal_id, "status": "accepted" if self.setup_id else "open",
                "setup_id": self.setup_id}


def require_supported() -> None:
    layout = setup_layout_check()
    if layout.status != "ready":
        raise runner.SetupRunError(layout.code)


class ProposalStore:
    """Proposals expire 30 minutes after submission or acceptance. A restart loses them."""

    def __init__(self, *, clock: Callable[[], float] = monotonic):
        self.clock = clock
        self.lock = asyncio.Lock()
        self.proposals: dict[str, Proposal] = {}
        self.probe = PaneProbe()

    def _expire(self) -> None:
        now = self.clock()
        for key in [key for key, proposal in self.proposals.items() if proposal.deadline <= now]:
            del self.proposals[key]

    @asynccontextmanager
    async def _turn(self, db):
        # Release the credential read before waiting for a turn. In particular, do not
        # hold a SQLite writer lock from a session touch while another approval runs.
        await db.rollback()
        async with self.lock:
            self._expire()
            yield

    @asynccontextmanager
    async def _owner_turn(self, db, identity):
        async with self._turn(db):
            principal = await runner.require_admin_session(db, identity)
            require_supported()
            yield principal

    def _owned(self, proposal_id: str, owner_user_id: int, *, open_only=False) -> Proposal:
        self._expire()
        proposal = self.proposals.get(proposal_id)
        if proposal is None or proposal.owner_user_id != owner_user_id:
            raise runner.SetupRunError("setup_proposal_not_found", 404)
        if open_only and proposal.setup_id is not None:
            raise runner.SetupRunError("setup_proposal_decided")
        return proposal

    async def _check_source(self, db, proposal: Proposal) -> None:
        try:
            await _source(db, proposal.owner_user_id, proposal.actor_id, proposal.session_id,
                          proposal.source_team_id, self.probe)
        except SetupSupervisorError as exc:
            raise runner.SetupRunError(exc.code) from None

    def _resolver(self, db, proposal: Proposal):
        return partial(resolve_proposing_supervisor, db, actor_id=proposal.actor_id, session_id=proposal.session_id,
                       source_team_id=proposal.source_team_id, probe=self.probe)

    async def submit(self, db, caller: SupervisorCaller, request: SetupRequest) -> dict:
        async with self._turn(db):
            require_supported()
            session = await db.get(SupervisorSession, caller.session_id, populate_existing=True)
            if session is None:
                raise runner.SetupRunError("setup_supervisor_changed", 403)
            source_team_id = await db.scalar(select(AgentTeamPreset.id).where(
                AgentTeamPreset.id.in_(caller.teams), AgentTeamPreset.supervisor_actor_id == caller.actor_id,
                AgentTeamPreset.supervisor_binding_source == "team",
            ).order_by((AgentTeamPreset.id == session.preset_id).desc(), AgentTeamPreset.id).limit(1))
            if source_team_id is None:
                raise runner.SetupRunError("supervisor_team_not_acting", 403)
            proposal = Proposal(str(uuid4()), request, caller.owner_user_id, caller.actor_id, caller.session_id,
                                source_team_id, self.clock() + _PROPOSAL_SECONDS)
            await self._check_source(db, proposal)
            for key in [key for key, old in self.proposals.items() if old.actor_id == caller.actor_id and old.setup_id is None]:
                del self.proposals[key]
            self.proposals[proposal.proposal_id] = proposal
            return {"proposal_id": proposal.proposal_id, "status": "open"}

    async def list_open(self, db, identity) -> list[dict]:
        async with self._owner_turn(db, identity) as principal:
            self._expire()
            return [{**proposal.state(), "request": proposal.request, "actor_id": proposal.actor_id,
                     "session_id": proposal.session_id, "source_team_id": proposal.source_team_id,
                     "expires_in_seconds": max(0, int(proposal.deadline - self.clock()))}
                    for proposal in self.proposals.values()
                    if proposal.owner_user_id == principal.user_id and proposal.setup_id is None]

    async def state(self, db, identity, proposal_id: str) -> dict:
        async with self._owner_turn(db, identity) as principal:
            return self._owned(proposal_id, principal.user_id).state()

    async def preview(self, db, identity, proposal_id: str) -> runner.SetupPreview:
        async with self._owner_turn(db, identity) as principal:
            proposal = self._owned(proposal_id, principal.user_id, open_only=True)
            await self._check_source(db, proposal)
            result = await runner.setup_runner.preview(db, proposal.request, principal,
                                                       supervisor_resolver=self._resolver(db, proposal))
            self._owned(proposal_id, principal.user_id, open_only=True)
            return result

    async def approve(self, db, identity, proposal_id: str, expected_hash: str) -> dict:
        # A lost HTTP answer must not lose the accepted setup ID as well.
        return await to_the_end(self._approve(db, identity, proposal_id, expected_hash))

    async def _approve(self, db, identity, proposal_id: str, expected_hash: str) -> dict:
        async with self._owner_turn(db, identity) as principal:
            proposal = self._owned(proposal_id, principal.user_id, open_only=True)
            await self._check_source(db, proposal)
            resolver = self._resolver(db, proposal)

            async def before_accept(plan: SetupPlan) -> None:
                # S6 holds its acceptance lock and the database policy lock here.
                self._owned(proposal_id, principal.user_id, open_only=True)
                resolution = await resolver(request=proposal.request, owner_user_id=principal.user_id,
                    checkout=plan.checkout, base_branch=plan.base_branch, base_commit=plan.base_commit,
                    reused_records=plan.reused_records)
                if resolution.check.status != "ready" or resolution.supervisor != plan.supervisor:
                    raise runner.SetupRunError("setup_supervisor_changed")
                self._owned(proposal_id, principal.user_id, open_only=True)

            result = await runner.setup_runner.start(db, proposal.request, expected_hash, principal,
                supervisor_resolver=resolver, before_accept=before_accept)
            proposal.setup_id = result["setup_id"]
            proposal.deadline = self.clock() + _PROPOSAL_SECONDS
            return result

    async def decline(self, db, identity, proposal_id: str) -> dict:
        async with self._owner_turn(db, identity) as principal:
            self._owned(proposal_id, principal.user_id, open_only=True)
            del self.proposals[proposal_id]
            return {"proposal_id": proposal_id, "status": "declined"}


proposal_store = ProposalStore()
