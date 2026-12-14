"""Build tmux commands that send literal text to one target."""


def literal_send_commands(target: str, text: str) -> list[list[str]]:
    base = ["tmux", "send-keys", "-t", target]
    prefix = text.rstrip(";")
    if prefix == text:
        return [base + ["-l", text]]

    # tmux treats a trailing semicolon in argv as a command separator even with -l.
    commands = [base + ["-l", prefix]] if prefix else []
    suffix_bytes = ["3b"] * (len(text) - len(prefix))
    commands.append(base + ["-H", *suffix_bytes])
    return commands
