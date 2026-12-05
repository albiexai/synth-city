"""Contract, identity, and isolation checks for the pinned oh-my-pi adapter."""
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.services import omp_activity_service as activity
from app.services.factory_audit_service import classify_agent_argv
from app.services.providers import omp_cli as omp
from app.services.providers.base import ProviderLaunchError, SpawnCommandOptions


@pytest.fixture
def isolated_model(monkeypatch, tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    repo = root / "repo"
    repo.mkdir()
    monkeypatch.setattr(omp, "isolated_omp_root", lambda: root)
    return SpawnCommandOptions(directory=str(repo), omp_slot_id=15)


def write_session(path, workspace, identity):
    path.write_text(
        json.dumps({"type": "title", "v": 1}) + "\n" +
        json.dumps({"type": "session", "version": 3, "id": identity, "cwd": workspace}) + "\n"
    )
    path.chmod(0o600)
    return path


@pytest.mark.invariant
def test_omp_launch_and_exact_resume(isolated_model):
    options = isolated_model
    provider = omp.OmpCliProvider()
    launch = provider.build_spawn_command(replace(options, prompt="login as plain text", reasoning_effort="low"))
    member = omp.omp_member_argv(launch)
    assert member is not None
    assert UUID(member.selector).version == 7
    assert member.session_dir == omp.omp_session_directory(options.directory, options.omp_slot_id)
    assert launch[-2:] == ["--", "login as plain text"]
    assert launch[launch.index("--approval-mode") + 1] == "yolo"
    assert launch[launch.index("--model") + 1] == "kitstub/stub"
    assert launch[launch.index("--thinking") + 1] == "low"
    with pytest.raises(ProviderLaunchError, match="literal prompt"):
        provider.build_spawn_command(replace(options, prompt="@file"))

    member.session_dir.mkdir(mode=0o700, parents=True)
    for folder in (member.session_dir.parent, member.session_dir.parent.parent):
        folder.chmod(0o700)
    path = member.session_dir / f"2026-12-05_{member.selector}.jsonl"
    resume = replace(options, mode="resume", session_id=member.selector)

    def rejected():
        with pytest.raises(ProviderLaunchError) as error:
            provider.build_spawn_command(resume)
        assert error.value.block_code == omp.OMP_SESSION_CODE

    rejected()  # absent
    foreign_repo = Path(options.directory).with_name("foreign")
    foreign_repo.mkdir()
    write_session(path, str(foreign_repo), member.selector)
    rejected()
    write_session(path, options.directory, member.selector)
    path.write_text(path.read_text().replace('"version": 3', '"version": 2'))
    rejected()
    write_session(path, options.directory, omp.new_omp_session_id())
    rejected()
    write_session(path, options.directory, member.selector)
    duplicate = write_session(path.with_name(f"2026-12-04_{member.selector}.jsonl"),
                              options.directory, member.selector)
    rejected()
    duplicate.unlink()
    assert provider.build_spawn_command(resume)[-3:] == ["--resume", str(path), "--"]
    assert provider.build_spawn_command(replace(resume, session_id=str(path)))[-3:] == ["--resume", str(path), "--"]
    path.rename(foreign_repo / path.name)
    path.symlink_to(foreign_repo / path.name)
    rejected()


@pytest.mark.invariant
def test_omp_argv_and_bound_pane_identity(isolated_model, monkeypatch, tmp_path):
    options = isolated_model
    command = omp.OmpCliProvider().build_spawn_command(options)
    parsed = omp.omp_member_argv(command)
    assert parsed is not None
    assert classify_agent_argv(command) == "omp-cli"
    assert omp.omp_member_argv(["/fake/bin/bun", "/p/node_modules/.bin/omp", *command[1:]]) == parsed
    assert omp.omp_member_argv(["bun", "/p/unrelated.js", *command[1:]]) is None
    for subcommand in (["auth-broker", "serve"], ["login"], ["ps"], ["acp"], ["__omp_worker_daemon"]):
        assert omp.omp_member_argv(["omp", *subcommand, *command[1:]]) is None
    assert omp.omp_member_argv(command[:-1]) is None
    assert omp.omp_member_argv([*command[:1], "--session-id", parsed.selector, *command[1:]]) is None

    parsed.session_dir.mkdir(mode=0o700, parents=True)
    for folder in (parsed.session_dir.parent, parsed.session_dir.parent.parent):
        folder.chmod(0o700)
    write_session(parsed.session_dir / f"2026-12-05_{parsed.selector}.jsonl",
                  options.directory, parsed.selector)
    proc = tmp_path / "proc"
    proc.mkdir()
    pane, member = 11, 12
    for pid in (pane, member):
        directory = proc / str(pid)
        task = directory / "task" / str(pid)
        task.mkdir(parents=True)
        (task / "children").write_text(str(member) if pid == pane else "")
        (directory / "comm").write_text("omp" if pid == member else "sh")
        (directory / "exe").symlink_to("/usr/bin/true")
        (directory / "cwd").symlink_to(options.directory)

    identities = {pane: (1, "100"), member: (pane, "101")}
    argv = {pane: ["sh"], member: command.copy()}
    monkeypatch.setattr(activity, "_PROC", proc)
    monkeypatch.setattr(activity, "_known_executables", lambda: {Path("/usr/bin/true")})
    monkeypatch.setattr(activity.peer_process, "read_proc_stat", identities.get)
    monkeypatch.setattr(activity.peer_process, "pane_agent_argv", lambda pid, start: argv.get(pid))
    monkeypatch.setattr(activity.peer_process, "pane_is_alive", lambda pid, start: identities[pid][1] == start)

    def bound(start="100"):
        return activity.bound_omp_process(pane, start, options.omp_slot_id, parsed.selector, options.directory)

    assert bound().pid == member
    proc_member = proc / str(member)
    (proc_member / "exe").unlink()
    (proc_member / "exe").symlink_to("/usr/bin/false")
    assert bound() is None
    (proc_member / "exe").unlink()
    (proc_member / "exe").symlink_to("/usr/bin/true")
    assert bound("wrong-start") is None
    identities[member] = (1, "101")  # changed parent, even though children still lists it
    assert bound() is None
    identities[member] = (pane, "101")
    args = argv[member]
    session_dir_index = args.index("--session-dir") + 1
    args[session_dir_index] = str(parsed.session_dir.parent.with_name("slot-16") / "sessions")
    assert bound() is None
    args[session_dir_index] = str(parsed.session_dir)
    args[args.index("--session-id") + 1] = omp.new_omp_session_id()
    assert bound() is None
    argv[member] = command
    (proc / str(member) / "cwd").unlink()
    (proc / str(member) / "cwd").symlink_to(tmp_path)
    assert bound() is None


@pytest.mark.invariant
def test_omp_runtime_rejects_unproven_isolation(monkeypatch, tmp_path):
    from app.api.v1.agent_bridge import router as bridge

    repo = tmp_path / "repo"
    repo.mkdir()
    options = SpawnCommandOptions(directory=str(repo), omp_slot_id=2)
    provider = omp.OmpCliProvider()
    monkeypatch.setattr(omp.settings, "test_instance", False)
    request = bridge.SpawnRequest(provider="omp-cli", directory=str(repo))
    with pytest.raises(bridge.HTTPException) as production:
        bridge.spawn_session_endpoint(request, principal=None)
    assert production.value.detail["block_code"] == omp.OMP_REAL_PROVIDER_CODE

    monkeypatch.setattr(omp.settings, "test_instance", True)
    monkeypatch.setattr(omp.settings, "test_instance_root", str(tmp_path))
    tmp_path.chmod(0o700)
    original_read = Path.read_text
    interface_rows = ["lo", "eth0"]

    def interfaces(path, *args, **kwargs):
        if path == Path("/proc/self/net/dev"):
            return "header\nheader\n" + "\n".join(f"{name}: 0" for name in interface_rows)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", interfaces)
    with pytest.raises(ProviderLaunchError) as network:
        provider.build_spawn_command(options)
    assert network.value.block_code == omp.OMP_ISOLATION_CODE
    interface_rows.remove("eth0")
    with pytest.raises(ProviderLaunchError) as real_provider:
        provider.build_spawn_command(replace(options, model="provider/model"))
    assert real_provider.value.block_code == omp.OMP_REAL_PROVIDER_CODE

    argv = provider.build_spawn_command(options)
    dotenv = repo / ".env"
    dotenv.touch()
    with pytest.raises(ProviderLaunchError) as workspace_env:
        omp.prepare_omp_launch(options, argv)
    assert workspace_env.value.block_code == omp.OMP_ISOLATION_CODE
    dotenv.unlink()

    socket_dir = tmp_path / "t"
    socket_dir.mkdir(mode=0o700)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(socket_dir / "s"))
        process = SimpleNamespace(returncode=0, stdout=str(os.getpid()))
        monkeypatch.setattr(omp.subprocess, "run", lambda *args, **kwargs: process)
        assert omp.verified_omp_tmux_command()[-1] == str(socket_dir / "s")
        monkeypatch.setattr(Path, "samefile", lambda *args: False)
        with pytest.raises(ProviderLaunchError) as foreign_server:
            omp.verified_omp_tmux_command()
        assert foreign_server.value.block_code == omp.OMP_ISOLATION_CODE
