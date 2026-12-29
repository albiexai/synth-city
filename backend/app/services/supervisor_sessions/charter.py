"""The standing instructions of a Supervisor that the factory starts (v4.7, #2758).

The text goes on the command line of the harness, so other processes of this computer can read it. It holds no secret.
"""
from pathlib import Path

# The chat rules of the charter and the tools it names. Raise it only when a change makes old conversations unsafe:
# every Supervisor then needs a fresh start before it gets chat again.
CHAT_REVISION = 2

# Read once with this module, so that the text and the number are always from the same version.
_TEXT = Path(__file__).with_name("charter.md").read_text(encoding="utf-8").strip()
_ASK = ("You stop at a permission prompt until your owner answers in this terminal. Chat messages wait meanwhile. "
        "Avoid commands that need one when your owner is on a phone. What your owner's settings already allow, and {free}, "
        "need no prompt.")
_FULL_ACCESS = "Nothing is refused. Take more care, not less."
_MODE_TEXTS = {
    ("claude-code", "unattended"): (
        "You run without permission prompts. You can use Mail, the chat tools, `git` only with status, diff, log, show, "
        "fetch, switch, add, commit, push and tag, `gh` for issues, pull requests, runs and releases, files in your "
        "checkout, and the factory's script. Read-only commands also run. Every other command is refused and "
        "nobody is asked. You cannot open question screens. This list is not a security barrier."),
    ("codex-cli", "unattended"): (
        "You run without permission prompts. You can use Mail, the chat tools, `gh`, the network, the factory's script, "
        "and files in your checkout. You cannot commit, run `git add` or create a branch: git's folder is "
        "read-only for you. Hand code changes to a builder."),
    ("claude-code", "ask"): _ASK.format(free="reads in your checkout"),
    ("codex-cli", "ask"): _ASK.format(free="work inside your sandbox"),
    ("claude-code", "full_access"): _FULL_ACCESS,
    ("codex-cli", "full_access"): _FULL_ACCESS,
}


def charter(provider: str, mode: str, api_command: str) -> str:
    """The charter for one harness and permission mode. An unknown pair is an error: its limits are not known."""
    return _TEXT.replace("{mode_text}", _MODE_TEXTS[provider, mode]).replace("{api_command}", api_command)
