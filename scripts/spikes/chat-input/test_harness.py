"""Safety and observation checks. Only the fake program runs, on private tmux servers."""

import json
import os
import pwd
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from harness import Mask, Refused, Server, system_tmux
from run_checks import fake_case, main, observe, save


class HarnessChecks(unittest.TestCase):
    def setUp(self) -> None:
        # The first tmux on a factory host can be a launcher script. Use the system folders.
        path = patch.dict(os.environ, {"PATH": os.defpath})
        path.start()
        self.addCleanup(path.stop)

    def server(self) -> Server:
        server = Server()
        self.addCleanup(server.close)
        return server

    def watch(self, text: str, **options: str) -> dict:
        case = fake_case(**options)
        pane = self.server().start(case.argv)
        pane.wait_for(case.ready)
        return observe(pane, case, text.encode(), bracketed=True)

    def test_refuses_a_wrapped_tmux(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            ran = Path(folder, "ran")
            wrapper = Path(folder, "tmux")
            wrapper.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
            wrapper.chmod(0o755)
            with patch.dict(os.environ, {"PATH": f"{folder}:{os.defpath}"}):
                with patch("harness.TMUX", str(wrapper)), self.assertRaises(Refused):
                    Server()
                self.assertFalse(ran.exists(), "the wrapper was started")
                wrapper.unlink()
                wrapper.symlink_to("/bin/true")  # A real program, but not tmux.
                ran_program = AssertionError("a program was started")
                with patch("harness.subprocess.run", side_effect=ran_program), self.assertRaises(Refused):
                    Server()

            # The socket that tmux reports is checked as well.
            forced = f"-S '{folder}/shared' -f /dev/null start-server ';' display-message -p '#{{socket_path}}'"
            launcher = Path(folder, "launcher")
            launcher.write_text(f"#!/bin/sh\nexec '{system_tmux()}' {forced}\n")
            launcher.chmod(0o755)
            with patch("harness.system_tmux", return_value=str(launcher)), self.assertRaises(Refused):
                Server()

    def test_kills_only_its_own_server(self) -> None:
        server = self.server()
        # The bystander is the default server of the same private folder, so a kill without -L hits it.
        bystander = [server.binary, "-S", str(server.socket.with_name("default")), "-f", "/dev/null"]

        def ask(*args: str) -> int:
            return subprocess.run([*bystander, *args], env=server.env, capture_output=True, timeout=5).returncode

        self.assertEqual(ask("new-session", "-d", "-s", "bystander", "/bin/cat"), 0)
        try:
            server.start(["/bin/cat"])
            self.assertEqual(server.run("has-session").returncode, 0)
            server.kill()
            self.assertNotEqual(server.run("has-session").returncode, 0, "its own server still runs")
            self.assertEqual(ask("has-session", "-t", "bystander"), 0, "another server was stopped")
        finally:
            ask("kill-server")

    def test_fake_program_without_bracketed_paste_is_reported(self) -> None:
        for mode, evidence, early in (("on", True, False), ("off", False, True), ("silent", None, True)):
            with self.subTest(mode=mode):
                seen = self.watch("first line\nsecond line", brackets=mode)
                self.assertIs(seen["bracketed_paste"], evidence)
                self.assertIs(seen["submitted_before_enter"], early)

    def test_fake_program_that_opens_a_prompt_late_is_reported(self) -> None:
        seen = self.watch("hello", prompt="paste")
        self.assertFalse(seen["prompt_before_paste"])
        self.assertTrue(seen["prompt_after_paste"])
        self.assertEqual(seen["prompt_answered_by"], "enter")
        self.assertEqual(seen["after_enter"], "prompt_answered")
        self.assertEqual(self.watch("hello")["after_enter"], "sent")

    def test_captures_hide_names_and_paths(self) -> None:
        user = pwd.getpwuid(os.getuid()).pw_name
        private = [user, "someone@example.com", "Project Heron", "/srv/private/place", "Folder/sample.txt"]
        case = fake_case()
        pane = self.server().start(case.argv, names=["Project Heron"])
        pane.wait_for(case.ready)
        # The input starts in column 3 of 120. tmux wraps at the space in the last column, and trims it.
        lines = ["f" * 110 + " Project Heron", "f" * 105 + " /srv/a/My Folder/sample.txt",
                 "f" * 117 + " /srv/private/place", "f" * 117 + " /srv/" + "b" * 120 + "/sample", " ".join(private[:4])]
        for line in lines:
            pane.paste(line.encode(), bracketed=True)
            pane.settle()
            for colours in (False, True):
                screen = pane.capture(colours=colours)
                self.assertIn("xxxx", screen)
                for value in (*private, "Project", "Heron", "Folder", "sample"):
                    self.assertNotIn(value, screen)
            pane.keys("Enter")
            pane.settle()

        mask = Mask(["heron"])
        self.assertEqual(mask("| he\x1b[1mron | /help", 80), "| xx\x1b[1mxxx | /help")
        self.assertEqual(mask("say her\non now", 7), "say xxx\nxx now")
        self.assertEqual(mask("me@a.example\nyou@b.example", 13), "x" * 12 + "\n" + "x" * 13)
        self.assertEqual(mask("│ in /srv/My    │\n│ Folder/a      │\n│ 1. Yes        │", 80),
                         "│ in xxxxxxx    │\n│ xxxxxxxx      │\n│ 1. Yes        │")
        self.assertEqual(mask("edit /srv/a/b.txt?\n> 1. Yes, or /help", 80), "edit xxxxxxxxxxxxx\n> 1. Yes, or /help")
        self.assertEqual(mask("\x1b]8;;file:///srv/heron\x1b\\link\x1b]8;;\x1b\\", 80), "link")

    def test_mask_keeps_the_rules_and_the_input_row(self) -> None:
        rule = "─" * 40
        for above in ("  /add-dir  Add  a/b/c", "  enter insert · /one/two", "  see ~/private/folder"):
            screen = f"{above}\n{rule}\n❯ see ~/private/folder\n{rule}\n  ~/private/folder"
            rows = Mask([])(screen, 40).split("\n")
            self.assertEqual([rows[1], rows[3]], [rule, rule])
            self.assertTrue(rows[2].startswith("❯ see xxx"), rows[2])
            self.assertNotIn("private", "".join(rows))
        # A rule can carry a page number. A path that wraps without a rule is still hidden on both rows.
        for counter in (" 1 / 7", " 1 / 1 · 100% ─"):
            row = "─" * 12 + counter
            above = "~/private/".ljust(len(row), "f")
            self.assertEqual(Mask([])(f"{above}\n{row}\n next /a/b", len(row)).split("\n")[1], row)
        self.assertNotIn("folder", Mask([])("x /home/some/" + "l" * 27 + "\nfolder/end", 40))
        # A divider with a path in the same row is not a rule. In colour, codes stand between the characters.
        for divider in ("─" * 10, "-" * 10, "\x1b[2m" + "─" * 10 + "\x1b[0m"):
            screen = f"  {divider} /srv/a/{'f' * 100}\nfolder/file.txt"
            masked = Mask([])(screen, 120)
            self.assertNotIn("folder", masked)
            self.assertNotIn("file", masked)

    def test_saves_only_inside_the_output_folder(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            outside, out, case_file = Path(root, "outside-80x24.txt"), Path(root, "out"), Path(root, "case.json")
            outside.write_text("keep")
            for part in (str(Path(root, "outside")), "../outside", "..", "a/b", ""):
                for change in ({"name": part}, {"version": part}, {"states": {part: []}}):
                    case_file.write_text(json.dumps(asdict(fake_case()) | change))
                    with self.subTest(change=change), self.assertRaises(Refused):
                        main(["--case", str(case_file), "--out", str(out), "--texts", "one_line"])
                    self.assertFalse(out.exists())
            out.mkdir()
            for name in (str(outside), "../outside-80x24.txt"):
                with self.assertRaises(Refused):
                    save(out, name, "changed")
            self.assertEqual(outside.read_text(), "keep")
