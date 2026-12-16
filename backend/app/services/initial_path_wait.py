"""Safe display and recovery guidance for first-plan path refusals."""

from enum import StrEnum
from typing import Literal

_PREFIX = "initial_paths_inconclusive: "
_POLL = "The controller will recheck on its next poll."
_APPROVAL = "The Leader should check the current plan approval and owner acknowledgment in Agent Mail."
_MAIL = "The Leader should check the linked approval request in Agent Mail."
_ESCALATE = "If the evidence cannot be confirmed, the Leader should ask the Supervisor to recover the attempt."


class InitialPathReason(StrEnum):
    actor: Literal["controller", "leader"]
    action: str

    INITIAL_PATHS_BASE_UNREADABLE = ("the PR base SHA could not be read.", "controller", _POLL)
    INITIAL_PATHS_TREE_UNVERIFIABLE = ("complete GitHub tree evidence could not be verified.", "controller", _POLL)
    INITIAL_PATHS_PR_CHANGED = ("the PR changed during the comparison.", "controller", _POLL)
    INITIAL_PATHS_PR_UNREADABLE = ("the PR could not be rechecked.", "controller", _POLL)
    MERGE_BASE_CHANGED = ("the PR base changed during the comparison.", "controller", _POLL)
    INITIAL_PATHS_APPROVED_PATHS_CHANGED = ("the approved file list changed during the comparison.", "controller", _POLL)
    INITIAL_PATHS_APPROVAL_MISMATCH = (
        "the first plan approval does not match the current owner or acknowledgment.", "leader", _APPROVAL,
    )
    INITIAL_PATHS_MAIL_UNLINKED = ("the first plan approval has no linked Mail request.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_MISSING = ("the linked Mail request could not be found.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_PATHS_INVALID = ("the linked Mail request has invalid approved paths.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_NOT_REQUEST = ("the linked Mail message is not a context request root.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_STATUS_MISMATCH = ("the linked Mail request status does not match the approval.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_PARTICIPANTS_MISMATCH = ("the linked Mail participants do not match the approval.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_DELIVERY_MISMATCH = ("the linked Mail delivery key does not match the approval.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_ITEM_MISMATCH = ("the linked Mail request names a different work item.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_DISPATCH_MISMATCH = ("the linked Mail request does not match the dispatch identity.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_ROUND_MISMATCH = ("the linked Mail request names a different approval round.", "leader", _MAIL)
    INITIAL_PATHS_MAIL_FINGERPRINT_MISMATCH = (
        "the linked Mail request fingerprint does not match the approval.", "leader", _MAIL,
    )

    def __new__(cls, detail: str, actor: Literal["controller", "leader"], action: str):
        reason = str.__new__(cls, detail)
        reason._value_ = detail
        reason.actor = actor
        reason.action = action
        return reason

    @property
    def code(self) -> str:
        return self.name.lower()

    @property
    def note(self) -> str:
        return _PREFIX + self.value

    @property
    def summary(self) -> str:
        summary = f"{self.value[0].upper()}{self.value[1:]} {self.action}"
        return f"{summary} {_ESCALATE}" if self.actor == "leader" else summary


def initial_path_reason(note: str) -> InitialPathReason | None:
    if note.startswith(_PREFIX):
        try:
            return InitialPathReason(note.removeprefix(_PREFIX))
        except ValueError:
            return None
    return None
