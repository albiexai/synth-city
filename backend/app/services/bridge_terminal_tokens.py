"""Short-lived, single-use grants for one bridge target and purpose."""

import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Literal

from starlette.requests import HTTPConnection

from app.services.request_locality import is_local_request

TerminalPurpose = Literal["readonly", "interactive", "attachment"]
SupervisorTerminalPurpose = Literal["supervisor_watch", "supervisor_type"]
TERMINAL_PROTOCOL_PREFIX = "deck-terminal."
LOCAL_REQUEST_REQUIRED = "local_session_requires_local_request"


def token_from_protocol_header(value: str) -> str:
    protocols = [protocol.strip() for protocol in value.split(",") if protocol.strip()]
    if len(protocols) != 1 or not protocols[0].startswith(TERMINAL_PROTOCOL_PREFIX):
        return ""
    return protocols[0][len(TERMINAL_PROTOCOL_PREFIX):]


@dataclass(frozen=True)
class TicketPrincipal:
    user_id: int
    session_id: int | None
    emergency_key: bool
    # The ticket of a local session: it works only on this computer, like the session.
    local_only: bool = False


@dataclass(frozen=True)
class MailTicketPrincipal:
    member_id: int
    session_id: int
    pane_id: str | None
    pane_pid: int | None
    pane_proc_start: str | None


@dataclass(frozen=True)
class ActorTicketPrincipal:
    actor_id: int
    team_id: int


TerminalPrincipal = TicketPrincipal | MailTicketPrincipal | ActorTicketPrincipal


def refused_as_not_local(principal: TerminalPrincipal | None, connection: HTTPConnection) -> bool:
    """Every consumer of a ticket asks this first, before it looks up a pane or an attachment."""
    return isinstance(principal, TicketPrincipal) and principal.local_only and not is_local_request(connection)


@dataclass(frozen=True)
class TerminalGrant:
    issued_at: float
    target: str
    purpose: TerminalPurpose | SupervisorTerminalPurpose
    principal: TerminalPrincipal | None = None
    supervisor_session_id: int | None = None


class TerminalTokenStore:
    def __init__(self, ttl_seconds: int = 30, *, digest_keys: bool = False):
        self._ttl_seconds = ttl_seconds
        self._digest_keys = digest_keys
        self._tokens: dict[str, TerminalGrant] = {}

    def _key(self, token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest() if self._digest_keys else token

    def issue(
        self, target: str, purpose: TerminalPurpose | SupervisorTerminalPurpose, *,
        principal: TerminalPrincipal | None = None, supervisor_session_id: int | None = None,
    ) -> str:
        now = time.monotonic()
        self._tokens = {
            token: grant
            for token, grant in self._tokens.items()
            if now - grant.issued_at <= self._ttl_seconds
        }
        token = secrets.token_urlsafe(32)
        self._tokens[self._key(token)] = TerminalGrant(now, target, purpose, principal, supervisor_session_id)
        return token

    def consume_grant(
        self, token: str, target: str, purpose: TerminalPurpose | SupervisorTerminalPurpose, *,
        supervisor_session_id: int | None = None,
    ) -> TerminalGrant | None:
        grant = self._tokens.pop(self._key(token), None)
        if (
            grant is not None
            and time.monotonic() - grant.issued_at <= self._ttl_seconds
            and grant.target == target
            and grant.purpose == purpose
            and grant.supervisor_session_id == supervisor_session_id
        ):
            return grant
        return None

    def consume(self, token: str, target: str, purpose: TerminalPurpose) -> bool:
        return self.consume_grant(token, target, purpose) is not None
