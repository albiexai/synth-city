"""Tests of go_licences.py. Standard library only; CI runs this file before the check."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import go_licences

SPIKE = "scripts/spikes/whatsapp/go.mod"
WHATSMEOW = "require go.mau.fi/whatsmeow v0.0.0\n"


def write(root: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = Path(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def problems(files: dict[str, str]) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        write(tmp, files)
        return go_licences.problems(Path(tmp), list(files))


class GoLicences(unittest.TestCase):
    def test_the_connector_and_the_trial_may_list_the_modules(self):
        self.assertEqual(problems({"clients/whatsapp/go.mod": WHATSMEOW, SPIKE: WHATSMEOW}), [])

    def test_no_other_file_may_list_them(self):
        others = ["go.mod", "clients/synth/go.mod", "clients/whatsapp-tools/go.mod",
                  "scripts/spikes/other/go.mod", "scripts/spikes/whatsapp/sub/go.mod"]
        lines = [WHATSMEOW, "require (\n\tgo.mau.fi/libsignal v0.2.3 // indirect\n)\n",
                 "replace example.org/x => go.mau.fi/whatsmeow v0.0.0\n", 'require "go.mau.fi/libsignal/v2" v2.0.0\n']
        for name in others:
            for line in lines:
                with self.subTest(name=name, line=line):
                    found = problems({SPIKE: "", name: line})
                    self.assertEqual(len(found), 1, found)
                    self.assertIn(name, found[0])

    def test_a_comment_and_a_similar_name_do_not_count(self):
        text = "// not go.mau.fi/whatsmeow\nrequire go.mau.fi/util v0.1.0 // for go.mau.fi/libsignal\n"
        self.assertEqual(problems({SPIKE: "", "clients/synth/go.mod": text}), [])

    def test_the_exception_must_name_a_file(self):
        found = problems({"clients/whatsapp/go.mod": WHATSMEOW})
        self.assertEqual(len(found), 1, found)
        self.assertIn(SPIKE, found[0])

    def test_the_check_reads_every_tracked_go_mod(self):
        with tempfile.TemporaryDirectory() as tmp:
            names = ["go.mod", "a/b/go.mod", SPIKE, "untracked/go.mod"]
            write(tmp, dict.fromkeys(names, WHATSMEOW))
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "add", *names[:3]], check=True)
            self.assertEqual(sorted(go_licences.tracked_go_mods(Path(tmp))), sorted(names[:3]))
            self.assertEqual(go_licences.main(Path(tmp)), 1)


if __name__ == "__main__":
    unittest.main()
