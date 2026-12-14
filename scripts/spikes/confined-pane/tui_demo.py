"""A small full-screen curses program, standing in for a Claude-Code-like TUI:
colours, a box, a scrolling transcript, an input line and a status bar, fully
redrawn on every key."""

import curses


def main(stdscr: "curses.window") -> None:
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)
    curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_GREEN)
    curses.init_pair(3, curses.COLOR_YELLOW, -1)
    transcript: list[str] = []
    line = ""
    while True:
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        stdscr.attron(curses.color_pair(1))
        stdscr.box()
        stdscr.addstr(0, 2, " supervisor ")
        stdscr.attroff(curses.color_pair(1))
        shown = transcript[-(h - 5):]
        for i, entry in enumerate(shown):
            attr = curses.color_pair(3) | curses.A_BOLD if entry.startswith(">") else 0
            stdscr.addnstr(1 + i, 2, entry, w - 4, attr)
        stdscr.addnstr(h - 3, 2, "> " + line, w - 4)
        stdscr.addnstr(h - 2, 1, f" {len(transcript)} lines | q quits ".ljust(w - 2), w - 2, curses.color_pair(2))
        stdscr.move(h - 3, min(4 + len(line), w - 3))
        stdscr.refresh()
        ch = stdscr.get_wch()
        if ch in ("\n", "\r", curses.KEY_ENTER):
            if line == "q":
                return
            transcript.append("> " + line)
            transcript.append(f"  echo: {line[::-1]}")
            line = ""
        elif ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            line = line[:-1]
        elif isinstance(ch, str) and ch.isprintable():
            line += ch


curses.wrapper(main)
