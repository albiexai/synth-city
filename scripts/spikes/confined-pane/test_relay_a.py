"""Mocked S0 checks. The subprocess boundary is isolated in every case."""

import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness import Server, TMUX
from relay_a import Refused, Relay, _REFUSAL, open_relay


def result(stdout: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], 0, stdout, b"")


class RelayChecks(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.server = Mock(spec=Server)
        self.server.root = Path(directory.name)
        self.server.tmux.return_value = "%4 42 0 0"
        self.relay = Relay(self.server, "%4", 42, "1000", self.server.root / "out", 9)

    def test_invalid_target_is_refused_before_lookup(self) -> None:
        with self.assertRaises(Refused):
            open_relay(self.server, "fixture:0.0")
        self.server.tmux.assert_not_called()
        self.server.run.assert_not_called()

    def test_snapshot_refuses_stale_process_at_start(self) -> None:
        with patch("relay_a._start_time", return_value="2000"), self.assertRaises(Refused):
            self.relay.snapshot()
        self.server.run.assert_not_called()

    def test_snapshot_rechecks_after_loading_cursor_state(self) -> None:
        self.server.run.return_value = result(b"0 0 0 1\n")
        with patch("relay_a._start_time", side_effect=["1000", "2000"]), self.assertRaises(Refused):
            self.relay.snapshot()
        self.assertEqual(self.server.run.call_count, 1)
        self.assertTrue(self.server.run.call_args.args[5].startswith("display-message "))

    def test_snapshot_capture_and_cursor_queries_are_both_bound(self) -> None:
        self.server.run.side_effect = [result(b"0 0 0 1\n"), result(b"fixture-screen\n")]
        with patch("relay_a._start_time", return_value="1000"):
            self.assertIn(b"fixture-screen", self.relay.snapshot())
        self.assertEqual(self.server.run.call_count, 2)
        for call in self.server.run.call_args_list:
            self.assertEqual(call.args[:4], ("if-shell", "-F", "-t", "%4"))
            self.assertIn("#{==:#{pane_id},%4}", call.args[4])
            self.assertIn("#{==:#{pane_pid},42}", call.args[4])

    def test_pipe_setup_rechecks_process_and_cleans_up_on_refusal(self) -> None:
        with patch("relay_a._start_time", side_effect=["1000", "2000"]), self.assertRaises(Refused):
            open_relay(self.server, "%4")
        self.server.run.assert_not_called()
        self.assertEqual(list(self.server.root.iterdir()), [])

    def test_pipe_setup_checks_bound_pane_and_unused_pipe_on_server(self) -> None:
        self.server.run.return_value = result(f"{_REFUSAL}\n".encode())
        with patch("relay_a._start_time", return_value="1000"), self.assertRaises(Refused):
            open_relay(self.server, "%4")
        args = self.server.run.call_args.args
        self.assertEqual(args[:4], ("if-shell", "-F", "-t", "%4"))
        self.assertIn("#{==:#{pane_pid},42}", args[4])
        self.assertIn("#{==:#{pane_pipe},0}", args[4])
        self.assertEqual(shlex.split(args[5])[:4], ["pipe-pane", "-O", "-t", "%4"])
        self.assertEqual(list(self.server.root.iterdir()), [])

    def test_literal_text_is_encoded_and_write_checks_pane_mode(self) -> None:
        self.server.run.return_value = result()
        text = b"fixture;"
        with patch("relay_a._start_time", return_value="1000"):
            self.relay.write(text)
        args = self.server.run.call_args.args
        self.assertEqual(args[:4], ("if-shell", "-F", "-t", "%4"))
        self.assertIn("#{==:#{pane_in_mode},0}", args[4])
        self.assertEqual(shlex.split(args[5]), ["send-keys", "-t", "%4", "-H", *[f"{b:02x}" for b in text]])


class EnvironmentChecks(unittest.TestCase):
    def test_every_command_uses_the_named_server_and_fixed_environment(self) -> None:
        inherited = {"TMUX": "fixture-socket", "TMUX_PANE": "%98", "S0_FAKE_SECRET": "fixture-secret"}
        with patch.dict(os.environ, inherited), patch("harness.os.access", return_value=True):
            with patch("harness.subprocess.run", return_value=result()) as run:
                with Server() as server:
                    server.run("display-message", "-p", "#{pane_id}")
        self.assertTrue(server.name.startswith("spike-"))
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:5], [TMUX, "-L", server.name, "-f", "/dev/null"])
            self.assertEqual(call.kwargs["env"], {
                "LC_ALL": "C.UTF-8", "PATH": os.defpath, "SHELL": "/bin/sh",
                "TERM": "xterm-256color", "TMUX_TMPDIR": str(server.root),
            })
        self.assertEqual(run.call_args.args[0][5:], ["kill-server"])
