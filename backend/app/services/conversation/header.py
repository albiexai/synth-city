"""The block that a Supervisor's terminal gets for one message of its owner (v4.7, #2750)."""
from datetime import datetime

from app.models.database import ConversationMessage

_CHANNELS = {"slack": "Slack", "whatsapp": "WhatsApp"}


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
