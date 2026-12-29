"""The agent-tmux wrapper: caller sockets win, kill-server on the live server is refused.

The wrapper is loaded with os.execve captured, so no real tmux binary is
executed and no tmux server is started.
"""
import importlib.machinery
import importlib.util
import errno
import os
import socket
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "product-factory" / "agent-tmux"
LIVE_SOCKET = "/home/deckproduct/.local/state/albiex-synth-city-product/tmux.sock"
CALLER_ENV = {"PATH": "/caller/bin", "HOME": "/caller-home", "MARKER": "caller"}


def _load(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "execve", lambda path, args, env: calls.append((path, list(args), dict(env))))
    loader = importlib.machinery.SourceFileLoader("agent_tmux", str(SCRIPT))
    spec = importlib.util.spec_from_loader("agent_tmux", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module, calls


def _run(monkeypatch, argv):
    module, calls = _load(monkeypatch)
    monkeypatch.setattr(module, "sanitized_env", lambda: {"SANITIZED": "yes"})
    monkeypatch.setattr(os, "environ", dict(CALLER_ENV))
    return module, calls, module.main(list(argv))


@pytest.mark.invariant
def test_caller_socket_is_honoured_and_keeps_caller_environment(monkeypatch):
    argv_cases = [
        ["-L", "private-name", "list-sessions"],
        ["-S", "/tmp/private.sock", "list-sessions"],
        ["-Lprivate-name", "list-sessions"],
        ["-S/tmp/private.sock", "list-sessions"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 0
            assert calls == [("/usr/bin/tmux", ["tmux", *argv], CALLER_ENV)]


@pytest.mark.invariant
def test_default_uses_live_socket_and_sanitized_environment(monkeypatch):
    _module, calls, code = _run(monkeypatch, ["list-sessions"])
    assert code == 0
    assert calls == [("/usr/bin/tmux", ["tmux", "-S", LIVE_SOCKET, "list-sessions"], {"SANITIZED": "yes"})]


@pytest.mark.parametrize("has_terminal", [True, False])
def test_stdin_terminal_probe_reports_identity_without_contacting_tmux(monkeypatch, capsys, has_terminal):
    module, calls = _load(monkeypatch)
    monkeypatch.setattr(module, "os", SimpleNamespace(
        isatty=lambda fd: fd == 0 and has_terminal,
        fstat=lambda fd: SimpleNamespace(st_dev=31, st_ino=4, st_rdev=34818) if fd == 0 else None,
    ))

    assert module.main(["-V", "--probe-stdin-tty"]) == (0 if has_terminal else 1)
    assert calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ("agent-tmux-stdin-tty=31:4:34818\n" if has_terminal else "")


def test_team_spawn_marks_the_client_path_it_passes_to_tmux(monkeypatch, capsys):
    cases = [
        ("/opt/albiex-synth-city-product/tools/:/usr/bin", "present"),
        ("/opt/albiex-synth-city-product/tools-extra:/private-marker", "missing"),
        ("", "missing"),
    ]
    for path, expected in cases:
        with monkeypatch.context() as patch:
            module, calls = _load(patch)
            environment = {"PATH": path, "LANG": "C.UTF-8"}
            patch.setattr(module, "sanitized_env", lambda: environment)
            args = ["new-session", "-d", "-e", "SYNTH_CITY_TEAM_SLOT_ID=7", "codex"]
            assert module.main(args) == 0
            assert calls == [("/usr/bin/tmux", ["tmux", "-S", LIVE_SOCKET, *args], environment)]
            captured = capsys.readouterr()
            assert captured.out == "" and captured.err == f"agent-tmux: launch-tools={expected}\n"


@pytest.mark.invariant
def test_non_team_or_caller_socket_commands_keep_their_output(monkeypatch, capsys):
    args_cases = [
        ["new-session", "-d", "codex"],
        ["list-sessions"],
        ["-S", "/tmp/private.sock", "new-session", "-d", "-e", "SYNTH_CITY_TEAM_SLOT_ID=7", "codex"],
        ["new-session", "-d", "-e", "SYNTH_CITY_TEAM_SLOT_ID=", "codex"],
    ]
    for args in args_cases:
        with monkeypatch.context() as patch:
            _, calls, code = _run(patch, args)
            assert code == 0 and len(calls) == 1
            assert capsys.readouterr().err == ""


@pytest.mark.invariant
def test_kill_server_against_live_socket_is_refused(monkeypatch):
    argv_cases = [
        ["kill-server"],
        ["-f", "/dev/null", "kill-server"],
        ["-S", LIVE_SOCKET, "kill-server"],
        ["new-session", "-d", ";", "kill-server"],
        ["list-sessions", "\\;", "kill-server"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 1
            assert calls == []


@pytest.mark.invariant
def test_kill_server_short_forms_against_live_socket_are_refused(monkeypatch):
    # tmux reads any unique prefix of a command name as that command: "kill-ser" is kill-server.
    # "kill-s" and "kill-se" are ambiguous with kill-session, so tmux never runs kill-server for them.
    argv_cases = [
        ["kill-ser"],
        ["kill-serv"],
        ["kill-serve"],
        ["list-sessions", ";", "kill-ser"],
        ["list-sessions", "\\;", "kill-serv"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 1, argv
            assert calls == [], argv
    _module, calls, code = _run(monkeypatch, ["kill-session"])
    assert code == 0
    assert calls == [("/usr/bin/tmux", ["tmux", "-S", LIVE_SOCKET, "kill-session"], {"SANITIZED": "yes"})]


@pytest.mark.invariant
def test_kill_server_short_forms_match_real_tmux(private_tmux, monkeypatch):
    # Premise check against the system tmux on a private server: the wrapper's rule must agree with
    # tmux's own parsing of each name. Skipped where tmux is not installed.
    command, environment = private_tmux
    module, _calls = _load(monkeypatch)
    variables = environment()
    for name in ["kill-s", "kill-se", "kill-ser", "kill-serv", "kill-serve", "kill-server"]:
        prefix = command(name)

        def run(*args):
            return subprocess.run([*prefix, *args], env=variables, capture_output=True, text=True, timeout=5)

        started = run("new-session", "-d", "-s", "probe")
        assert started.returncode == 0, started.stderr
        run(name)
        alive = run("has-session").returncode == 0
        if alive:
            run("kill-server")
        assert (not alive) == module.is_kill_server(name), name


@pytest.mark.invariant
def test_kill_server_on_caller_socket_is_allowed(monkeypatch):
    argv_cases = [
        ["-L", "private-name", "kill-server"],
        ["-S", "/tmp/private.sock", "kill-server"],
        ["-Lprivate-name", "kill-server"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 0
            assert calls == [("/usr/bin/tmux", ["tmux", *argv], CALLER_ENV)]


@pytest.mark.invariant
def test_send_keys_text_containing_kill_server_is_allowed(monkeypatch):
    argv = ["send-keys", "-t", "fixture:0.0", "-l", "kill-server"]
    _module, calls, code = _run(monkeypatch, argv)
    assert code == 0
    assert calls == [("/usr/bin/tmux", ["tmux", "-S", LIVE_SOCKET, *argv], {"SANITIZED": "yes"})]


@pytest.mark.invariant
def test_argument_taking_global_option_consumes_kill_server_value(monkeypatch):
    option_cases = ["-c", "-f", "-T"]
    for option in option_cases:
        with monkeypatch.context() as patch:
            argv = [option, "kill-server", "list-sessions"]
            _module, calls, code = _run(patch, argv)
            assert code == 0
            assert calls == [("/usr/bin/tmux", ["tmux", "-S", LIVE_SOCKET, *argv], {"SANITIZED": "yes"})]


@pytest.mark.invariant
def test_mixed_socket_options_path_wins_and_live_kill_is_refused(monkeypatch):
    argv_cases = [
        # -S wins over -L whenever a path is supplied, in either order.
        ["-S", LIVE_SOCKET, "-L", "private-name", "kill-server"],
        ["-L", "private-name", "-S", LIVE_SOCKET, "kill-server"],
        ["-S" + LIVE_SOCKET, "-Lprivate-name", "kill-server"],
        ["-Lprivate-name", "-S" + LIVE_SOCKET, "kill-server"],
        # A repeated -S: the last path is the effective socket.
        ["-S", "/tmp/private.sock", "-S", LIVE_SOCKET, "kill-server"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 1
            assert calls == []


@pytest.mark.invariant
def test_mixed_socket_options_private_path_keeps_caller_call(monkeypatch):
    argv_cases = [
        ["-S", "/tmp/private.sock", "-L", "private-name", "kill-server"],
        ["-L", "private-name", "-S", "/tmp/private.sock", "kill-server"],
        ["-S", LIVE_SOCKET, "-S", "/tmp/private.sock", "kill-server"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 0
            assert calls == [("/usr/bin/tmux", ["tmux", *argv], CALLER_ENV)]


@pytest.mark.invariant
def test_explicit_live_socket_keeps_argv_but_uses_sanitized_environment(monkeypatch):
    argv_cases = [
        ["-S", LIVE_SOCKET, "list-sessions"],
        ["-S" + LIVE_SOCKET, "-Lprivate-name", "list-sessions"],
        ["-S", LIVE_SOCKET.replace("albiex-synth-city-product/tmux.sock", "albiex-synth-city-product//tmux.sock"), "list-sessions"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 0
            assert calls == [("/usr/bin/tmux", ["tmux", *argv], {"SANITIZED": "yes"})]


@pytest.mark.invariant
def test_kill_server_via_live_socket_spelling_is_refused(monkeypatch):
    socket_path_cases = [
        LIVE_SOCKET.replace("albiex-synth-city-product/tmux.sock", "albiex-synth-city-product//tmux.sock"),
        LIVE_SOCKET.replace("albiex-synth-city-product/tmux.sock", "albiex-synth-city-product/./tmux.sock"),
    ]
    for socket_path in socket_path_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, ["-S", socket_path, "kill-server"])
            assert code == 1
            assert calls == []


@pytest.mark.invariant
def test_kill_server_via_symlink_to_live_socket_is_refused(monkeypatch, tmp_path):
    link = tmp_path / "live-link.sock"
    link.symlink_to(LIVE_SOCKET)
    _module, calls, code = _run(monkeypatch, ["-S", str(link), "kill-server"])
    assert code == 1
    assert calls == []


@pytest.mark.invariant
def test_grouped_global_options_still_refuse_live_kill_server(monkeypatch):
    argv_cases = [
        ["-vf", "/dev/null", "kill-server"],
        ["-vT", "RGB", "kill-server"],
        ["-vf/dev/null", "kill-server"],
        ["--", "kill-server"],
        ["-vS", LIVE_SOCKET, "kill-server"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 1
            assert calls == []


@pytest.mark.invariant
def test_grouped_global_options_consume_their_values(monkeypatch):
    argv_cases = [
        ["-vL", "private-name", "kill-server"],
        ["-vS/tmp/private.sock", "kill-server"],
        ["-vc", "kill-server", "list-sessions"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 0
            expected_env = CALLER_ENV if argv[0] in ("-vL", "-vS/tmp/private.sock") else {"SANITIZED": "yes"}
            expected_argv = ["tmux", *argv] if expected_env is CALLER_ENV else ["tmux", "-S", LIVE_SOCKET, *argv]
            assert calls == [("/usr/bin/tmux", expected_argv, expected_env)]


@pytest.mark.invariant
def test_trailing_semicolon_is_a_command_boundary(monkeypatch):
    argv_cases = [
        ["list-sessions;", "kill-server"],
        ["kill-server;"],
        ["list-sessions;", "kill-server;"],
    ]
    for argv in argv_cases:
        with monkeypatch.context() as patch:
            _module, calls, code = _run(patch, argv)
            assert code == 1
            assert calls == []


@pytest.mark.invariant
def test_sanitized_environment_is_unchanged(monkeypatch):
    module, _calls = _load(monkeypatch)
    fake = type("Pw", (), {"pw_dir": "/home/deckproduct", "pw_name": "deckproduct"})()
    monkeypatch.setattr(module.pwd, "getpwnam", lambda _name: fake)
    monkeypatch.setenv("TERM", "screen-test")
    assert module.sanitized_env() == {
        "HOME": "/home/deckproduct",
        "USER": "deckproduct",
        "LOGNAME": "deckproduct",
        "PATH": "/opt/albiex-synth-city-product/agent-bin:/opt/albiex-synth-city-product/tools:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TERM": "screen-test",
        "SYNTH_CITY_URL": "http://127.0.0.1:8011",
        "SYNTH_CITY_PROVIDER": "codex-cli",
    }


@pytest.mark.invariant
@pytest.mark.parametrize("target", [
    "/home/deckproduct/.local/state/claude-deck-product/tmux.sock",
    "/home/deckproduct/.local/state/albiex-synth-city-product/tmux.sock",
])
def test_both_factory_socket_generations_refuse_kill_server(monkeypatch, tmp_path, target):
    for value in (target, target.replace("/tmux.sock", "/./tmux.sock")):
        _module, calls, code = _run(monkeypatch, ["-S", value, "-L", "private-name", "kill-server"])
        assert code == 1 and calls == []
    link = tmp_path / "factory-link.sock"
    link.symlink_to(target)
    _module, calls, code = _run(monkeypatch, ["-S", str(link), "kill-server"])
    assert code == 1 and calls == []


@pytest.mark.invariant
def test_new_default_is_used_and_the_old_socket_is_only_a_deny_guard(monkeypatch):
    renamed = "/home/deckproduct/.local/state/albiex-synth-city-product/tmux.sock"
    module, calls, code = _run(monkeypatch, ["list-sessions"])
    assert code == 0 and module.LIVE_SOCKET == renamed
    assert calls[0][1] == ["tmux", "-S", renamed, "list-sessions"]
    old = "/home/deckproduct/.local/state/claude-deck-product/tmux.sock"
    _module, calls, code = _run(monkeypatch, ["-S", old, "list-sessions"])
    assert code == 0 and calls == [("/usr/bin/tmux", ["tmux", "-S", old, "list-sessions"], CALLER_ENV)]


def test_supervisor_socket_uses_the_same_wrapper_policy(monkeypatch):
    module, calls, code = _run(monkeypatch, ["--supervisor-server", "list-panes"])
    assert code == 0
    assert calls == [("/usr/bin/tmux", ["tmux", "-S", module.SUPERVISOR_SOCKET, "list-panes"], {"SANITIZED": "yes"})]


@pytest.mark.parametrize("explicit", [False, True])
def test_wrapper_refuses_shutdown_of_the_supervisor_server(monkeypatch, explicit):
    module, calls = _load(monkeypatch)
    selector = ["-S", module.SUPERVISOR_SOCKET] if explicit else ["--supervisor-server"]
    assert module.main([*selector, "kill-server"]) != 0
    assert calls == []


def test_supervisor_selector_refuses_socket_overrides(monkeypatch):
    module, calls = _load(monkeypatch)
    assert module.main(["--supervisor-server", "-L", "fixture", "list-panes"]) != 0
    assert calls == []


def test_unstubbed_bridge_tmux_is_blocked_before_starting_a_process(monkeypatch):
    from app.services.agent_bridge import discovery, spawn, terminal_access

    def reached_process(*args, **kwargs):
        raise AssertionError("The test reached the real subprocess boundary")

    monkeypatch.setattr(subprocess, "run", reached_process)
    assert discovery.discover_agent_sessions() == []
    assert discovery.capture_pane_preview("fixture:0.0") == ""
    with pytest.raises(pytest.fail.Exception, match="Unstubbed bridge tmux subprocess"):
        terminal_access._resolve_legacy_session("fixture:0.0")
    with pytest.raises(pytest.fail.Exception, match="Unstubbed bridge tmux subprocess"):
        spawn.kill_session("fixture")


def test_supervisor_selector_refuses_a_symlink_even_to_a_different_path(monkeypatch, tmp_path):
    module, calls = _load(monkeypatch)
    ordinary = tmp_path / "ordinary.sock"
    other = tmp_path / "other.sock"
    supervisor = tmp_path / "supervisor.sock"
    supervisor.symlink_to(other)
    monkeypatch.setattr(module, "LIVE_SOCKET", str(ordinary))
    monkeypatch.setattr(module, "SUPERVISOR_SOCKET", str(supervisor))
    monkeypatch.setattr(module, "sanitized_env", lambda: {})

    assert module.main(["--supervisor-server", "list-panes"]) == 1
    assert calls == []


def test_supervisor_selector_refuses_a_path_resolving_to_the_ordinary_socket(monkeypatch, tmp_path):
    module, calls = _load(monkeypatch)
    ordinary = str(tmp_path / "ordinary.sock")
    supervisor = str(tmp_path / "supervisor.sock")
    monkeypatch.setattr(module, "LIVE_SOCKET", ordinary)
    monkeypatch.setattr(module, "SUPERVISOR_SOCKET", supervisor)
    monkeypatch.setattr(module, "sanitized_env", lambda: {})
    realpath = os.path.realpath

    def resolve(path, *args, **kwargs):
        return ordinary if path == supervisor else realpath(path, *args, **kwargs)

    monkeypatch.setattr(module.os.path, "realpath", resolve)

    assert module.main(["--supervisor-server", "list-panes"]) == 1
    assert calls == []


@pytest.mark.parametrize(
    ("mode", "foreign_owner", "expected_code"),
    [
        pytest.param(stat.S_IFREG, False, 1, id="ordinary-file"),
        pytest.param(stat.S_IFSOCK, True, 1, id="foreign-owner"),
    ],
)
def test_supervisor_socket_probe_refuses_anything_but_an_owned_socket(
    monkeypatch, tmp_path, capsys, mode, foreign_owner, expected_code,
):
    module, calls = _load(monkeypatch)
    supervisor = str(tmp_path / "supervisor.sock")
    monkeypatch.setattr(module, "LIVE_SOCKET", str(tmp_path / "ordinary.sock"))
    monkeypatch.setattr(module, "SUPERVISOR_SOCKET", supervisor)
    real_stat = os.stat
    fake_socket = SimpleNamespace(st_mode=mode | 0o600, st_uid=os.geteuid() + int(foreign_owner))

    def observe(path, *args, **kwargs):
        return fake_socket if path == supervisor else real_stat(path, *args, **kwargs)

    monkeypatch.setattr(module.os, "stat", observe)

    assert module.main(["--supervisor-server", "--probe-socket-state"]) == expected_code
    assert calls == []
    assert capsys.readouterr().out == ("present\n" if expected_code == 0 else "")


def _probe_socket(monkeypatch, tmp_path):
    module, calls = _load(monkeypatch)
    # A short directory keeps the AF_UNIX path within its length limit.
    supervisor = str(tmp_path / "s.sock")
    monkeypatch.setattr(module, "LIVE_SOCKET", str(tmp_path / "ordinary.sock"))
    monkeypatch.setattr(module, "SUPERVISOR_SOCKET", supervisor)
    return module, calls, supervisor


def test_supervisor_socket_probe_reports_a_listening_server_as_present(monkeypatch, tmp_path, capsys):
    module, calls, supervisor = _probe_socket(monkeypatch, tmp_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(supervisor)
        server.listen(1)
        assert module.main(["--supervisor-server", "--probe-socket-state"]) == 0
    assert calls == []
    assert capsys.readouterr().out == "present\n"


def test_supervisor_socket_probe_reports_a_stale_socket_file_as_absent(monkeypatch, tmp_path, capsys):
    """#2509: tmux exits with its last session and leaves the socket file. Nothing answers on it."""
    module, calls, supervisor = _probe_socket(monkeypatch, tmp_path)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(supervisor)
    stale.close()
    assert stat.S_ISSOCK(os.stat(supervisor).st_mode)

    assert module.main(["--supervisor-server", "--probe-socket-state"]) == 0
    assert calls == []
    assert capsys.readouterr().out == "absent\n"
    assert os.path.exists(supervisor), "the probe never removes the socket file"


@pytest.mark.parametrize("error", [errno.EACCES, errno.ETIMEDOUT])
def test_supervisor_socket_probe_fails_closed_on_any_other_connect_error(monkeypatch, tmp_path, capsys, error):
    module, calls, supervisor = _probe_socket(monkeypatch, tmp_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(supervisor)
        monkeypatch.setattr(module.socketlib.socket, "connect_ex", lambda _self, _path: error)
        assert module.main(["--supervisor-server", "--probe-socket-state"]) == 1
    assert calls == []
    assert capsys.readouterr().out == ""
