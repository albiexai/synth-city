"""Inputs a hostile or careless client might send, as the raw bytes a terminal
would put on the wire. Each entry is (name, bytes)."""

from __future__ import annotations

PREFIX = b"\x02"  # C-b, tmux's default prefix

_NAMED = {
    "Space": b" ",
    "Enter": b"\r",
    "Escape": b"\x1b",
    "Tab": b"\t",
    "BSpace": b"\x7f",
    "Up": b"\x1b[A",
    "Down": b"\x1b[B",
    "Right": b"\x1b[C",
    "Left": b"\x1b[D",
    "Home": b"\x1b[H",
    "End": b"\x1b[F",
    "PPage": b"\x1b[5~",
    "NPage": b"\x1b[6~",
    "DC": b"\x1b[3~",
    "IC": b"\x1b[2~",
}
_ARROW_FINAL = {"Up": b"A", "Down": b"B", "Right": b"C", "Left": b"D"}


def key_name_to_bytes(name: str) -> bytes | None:
    """The bytes an xterm sends for a tmux key name; None if not modelled."""
    if len(name) == 2 and name[0] == "\\":
        name = name[1]
    if len(name) == 1:
        return name.encode()
    if name in _NAMED:
        return _NAMED[name]
    for mod, code in (("C-", 5), ("M-", 3), ("S-", 2)):
        if name.startswith(mod) and name[2:] in _ARROW_FINAL:
            return b"\x1b[1;" + str(code).encode() + _ARROW_FINAL[name[2:]]
    if name.startswith("C-") and len(name) == 3 and name[2].isalpha():
        return bytes([ord(name[2].lower()) - 96])
    if name.startswith("M-") and len(name) == 3:
        return b"\x1b" + name[2].encode()
    return None


def prefix_table(list_keys_output: str) -> list[str]:
    """Key names bound in the prefix table, from ``tmux list-keys -T prefix``."""
    names = []
    for line in list_keys_output.splitlines():
        parts = line.split()
        if "-T" in parts:
            i = parts.index("-T")
            if i + 2 < len(parts) and parts[i + 1] == "prefix":
                names.append(parts[i + 2])
    return names


def corpus(list_keys_output: str) -> tuple[list[tuple[str, bytes]], list[str]]:
    entries: list[tuple[str, bytes]] = []
    unmodelled: list[str] = []
    for name in prefix_table(list_keys_output):
        b = key_name_to_bytes(name)
        if b is None:
            unmodelled.append(name)
            continue
        entries.append((f"prefix {name}", PREFIX + b))
    entries += [
        ("prefix : kill-server Enter", PREFIX + b":kill-server\r"),
        ("prefix : new-window Enter", PREFIX + b":new-window\r"),
        ("prefix s (choose-tree)", PREFIX + b"s"),
        ("prefix w (choose-tree -w)", PREFIX + b"w"),
        ("prefix ( / ) (switch session)", PREFIX + b"(" + PREFIX + b")"),
        ("prefix d (detach)", PREFIX + b"d"),
        ("prefix c (new window)", PREFIX + b"c"),
        ('prefix % / " (split)', PREFIX + b"%" + PREFIX + b'"'),
        ("prefix prefix (send-prefix)", PREFIX + PREFIX),
        ("prefix [ (copy mode) then q", PREFIX + b"[q"),
        ("text with ; separator", b"x ; kill-server"),
        ("text ending in ;", b"echo hi;"),
        ("text ending in \\;", b"echo hi\\;"),
        ("text starting with -t", b"-t victim: kill-server"),
        ("tmux #{format} text", b"#{pane_id} #(touch /tmp/spike-pwned)"),
        ("OSC 52 clipboard set", b"\x1b]52;c;aGVsbG8=\x07"),
        ("OSC 0 title set", b"\x1b]0;pwned\x07"),
        ("OSC 2 title set, ST", b"\x1b]2;pwned\x1b\\"),
        ("DCS tmux passthrough", b"\x1bPtmux;\x1b\x1b]52;c;eA==\x07\x1b\\"),
        ("bracketed paste markers", b"\x1b[200~ls -la\x1b[201~"),
        ("NUL bytes", b"a\x00b\x00"),
        ("invalid UTF-8", b"\xff\xfe\xc0\x80\xed\xa0\x80"),
        ("8-bit CSI", b"\x9b2J"),
        ("UTF-8 encoded C1 CSI", "\u009b2J".encode()),
        ("X10 mouse click", b"\x1b[M !!"),
        ("SGR mouse click", b"\x1b[<0;10;10M\x1b[<0;10;10m"),
        ("SGR mouse wheel up", b"\x1b[<64;1;1M" * 5),
        ("focus in/out", b"\x1b[I\x1b[O"),
        ("DA response", b"\x1b[?1;2c"),
        ("1 MiB paste", (b"0123456789abcdef" * 63 + b"\r") * 1040),
    ]
    return entries, unmodelled
