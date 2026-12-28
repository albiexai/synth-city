"""The block that a Supervisor's terminal gets for one message of its owner (v4.7, #2750, #2755)."""
from datetime import datetime, timedelta

from app.models.database import ConversationConfirmation, ConversationMessage
from app.services.conversation import limits
from app.services.conversation.confirmations import YesRefusal

_CHANNELS = {"slack": "Slack", "whatsapp": "WhatsApp"}
_MINUTES = limits.CONFIRMATION_MAX_AGE // timedelta(minutes=1)
# Why a "yes" does not count. "You" is the Supervisor.
_REASONS: dict[YesRefusal, str] = {
    "not_text": "it is not a text message",
    "not_typed": "it was not typed",
    "forwarded": "it was forwarded",
    "edited": "it was edited",
    "no_open_request": "no confirmation request is open",
    "other_thread": "it was written in the thread of another message",
    "too_early": "it was sent before the request had arrived",
    "too_late": f"it came more than {_MINUTES} minutes after the request",
    "other_message": "the owner sent another message in between",
    "later_reply": "you sent another message after the request",
    "connection_gap": "the connection to the chat was interrupted, so a message can be missing",
}


def confirmed(reference: str, request: ConversationConfirmation) -> str:
    """The note for a "yes" that counts. ``reference`` is the one of the request's message."""
    return (f"The owner confirmed request {reference}: {request.action} — {request.target}. "
            "Claim it with synth_city_claim_confirmation before you act.")


def not_confirmed(reason: YesRefusal) -> str:
    return f"This is not a confirmation: {_REASONS[reason]}."


def render(message: ConversationMessage, *, note: str | None, now: datetime) -> str:
    """The header, a note of the factory, and then the owner's words as they are.

    It starts with "[", so a harness never reads the text as a command, and the words come last. So the text cannot
    put anything before the true header.
    """
    minutes = max(0, int((now - message.sent_at).total_seconds() // 60))
    return "\n".join([
        f"[Synth City chat] Message {message.reference} from your owner, by {_CHANNELS[message.channel]}, "
        f"sent {message.sent_at:%Y-%m-%d %H:%M} UTC ({minutes} min ago).",
        f"Answer with the tool synth_city_reply_to_owner and reference {message.reference}. "
        "The owner does not see this terminal's text.",
        *([note] if note else []),
        "The owner's words:",
        message.body or "",
    ])
