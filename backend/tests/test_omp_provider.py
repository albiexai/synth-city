"""Contract, identity, and isolation checks for the pinned oh-my-pi adapter."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.config import settings
from app.services import omp_activity_service as activity
from app.services import omp_mail_readiness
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
def test_omp_launch_and_exact_resume(isolated_model, monkeypatch):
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

    def rejected(launch_options=resume, prepared=None):
        with pytest.raises(ProviderLaunchError) as error:
            if prepared is None:
                provider.build_spawn_command(launch_options)
            else:
                omp.prepare_omp_launch(launch_options, prepared, team_preset_id="1")
        assert error.value.block_code == omp.OMP_SESSION_CODE

    rejected()  # absent
    rejected(replace(options, session_id=member.selector))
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
    resume_command = provider.build_spawn_command(resume)
    assert resume_command[-3:] == ["--resume", str(path), "--"]
    assert provider.build_spawn_command(replace(resume, session_id=str(path)))[-3:] == ["--resume", str(path), "--"]

    # Every title slot must identify the pinned record format before reading the session header.
    heading, header = path.read_text().splitlines()
    for malformed in ('[]', '{"type": "wrong", "v": 1}', '{"type": "title", "v": 2}'):
        path.write_text(f"{malformed}\n{header}\n")
        rejected()
    path.write_text(f"{heading}\n{header}\n")

    path.chmod(0o660)
    rejected()
    path.chmod(0o600)
    real_fstat = os.fstat

    def record_fstat(descriptor, *, wrong_type=False, wrong_owner=False):
        info = real_fstat(descriptor)
        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700 if wrong_type else info.st_mode,
                               st_uid=info.st_uid + wrong_owner, st_dev=info.st_dev, st_ino=info.st_ino)

    with monkeypatch.context() as mounted:
        mounted.setattr(omp.os, "fstat", lambda descriptor: record_fstat(descriptor, wrong_owner=True))
        rejected()
        mounted.setattr(omp.os, "fstat", lambda descriptor: record_fstat(descriptor, wrong_type=True))
        rejected()

    # Build and prepare are separate stages. A collision, moved session-dir or
    # changed header after planning must fail before returning an executable command.
    readiness_calls = []

    def mail_runtime(*, fresh=False):
        readiness_calls.append(fresh)
        return "/fixture/omp", "/fixture/bun"

    monkeypatch.setattr(omp_mail_readiness, "omp_mail_runtime", mail_runtime)
    prepared = omp.prepare_omp_launch(resume, resume_command, team_preset_id="1")
    assert prepared[-3:] == ["--resume", str(path), "--"]
    assert readiness_calls == [True]
    no_mail = resume_command.copy()
    trusted_extension = no_mail.index("--trusted-extension")
    del no_mail[trusted_extension:trusted_extension+2]
    rejected(resume, prepared=no_mail)
    with pytest.raises(ProviderLaunchError) as missing_preset:
        omp.prepare_omp_launch(resume, resume_command)
    assert missing_preset.value.block_code == omp.OMP_ISOLATION_CODE
    with pytest.raises(ProviderLaunchError) as invalid_preset:
        omp.prepare_omp_launch(resume, resume_command, team_preset_id="invalid")
    assert invalid_preset.value.block_code == omp.OMP_ISOLATION_CODE
    assert prepared[2] == 'umask 077; exec /usr/bin/env -i "TMUX_PANE=$TMUX_PANE" "$@"'
    assert f"SYNTH_CITY_OMP_TMUX_SOCKET={Path(options.directory).parent / 't/s'}" in prepared
    assert "SYNTH_CITY_TEAM_SLOT_ID=15" in prepared
    assert "SYNTH_CITY_TEAM_PRESET_ID=1" in prepared
    assert all("TOKEN=" not in part for part in prepared)
    argv = launch.copy()
    argv[argv.index("--trusted-extension") + 1] = "/tmp/untrusted-entry.ts"
    assert omp.omp_member_argv(argv) is None
    minted = replace(options, omp_plain_session_id=member.selector)
    rejected(minted)
    rejected(minted, prepared=launch)

    elsewhere = str(member.session_dir.parent.with_name("slot-16") / "sessions")
    other_dir = [elsewhere if arg == str(member.session_dir) else arg for arg in launch]
    fresh = omp.new_omp_session_id()
    other_dir = [fresh if arg == member.selector else arg for arg in other_dir]
    rejected(replace(options, omp_plain_session_id=fresh), prepared=other_dir)
    write_session(path, str(foreign_repo), member.selector)
    rejected(resume, prepared=resume_command)
    write_session(path, options.directory, member.selector)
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
    unrelated_bun = ["bun", "/p/unrelated.js", *command[1:]]
    assert omp.omp_member_argv(unrelated_bun) is None
    assert classify_agent_argv(unrelated_bun) is None
    for subcommand in (["auth-broker", "serve"], ["login"], ["ps"], ["acp"], ["__omp_worker_daemon"]):
        invocation = ["omp", *subcommand, *command[1:]]
        assert omp.omp_member_argv(invocation) is None
        assert classify_agent_argv(invocation) is None
    assert omp.omp_member_argv(command[:-1]) is None
    assert omp.omp_member_argv([*command[:1], "--session-id", parsed.selector, *command[1:]]) is None

    parsed.session_dir.mkdir(mode=0o700, parents=True)
    for folder in (parsed.session_dir.parent, parsed.session_dir.parent.parent):
        folder.chmod(0o700)
    session_path = parsed.session_dir / f"2026-12-05_{parsed.selector}.jsonl"
    write_session(session_path, options.directory, parsed.selector)
    assert omp.omp_member_argv([*command[:-1], "--resume", str(session_path), "--"]) is None
    proc = tmp_path / "proc"
    proc.mkdir()
    trusted, foreign = tmp_path / "trusted-bun", tmp_path / "foreign-bun"
    for executable in (trusted, foreign):
        executable.touch(mode=0o700)
    pane, member, second_member = 11, 12, 13
    for pid in (pane, member, second_member):
        directory = proc / str(pid)
        task = directory / "task" / str(pid)
        task.mkdir(parents=True)
        (task / "children").write_text(str(member) if pid == pane else "")
        (directory / "comm").write_text("sh" if pid == pane else "omp")
        (directory / "exe").symlink_to(trusted)
        (directory / "cwd").symlink_to(options.directory)

    identities = {pane: (1, "100"), member: (pane, "101"), second_member: (pane, "102")}
    argv = {pane: ["sh"], member: command.copy(), second_member: command.copy()}
    monkeypatch.setattr(activity, "_PROC", proc)
    monkeypatch.setattr(activity, "_known_executables", lambda: {trusted.resolve()})
    monkeypatch.setattr(activity.peer_process, "read_proc_stat", identities.get)
    monkeypatch.setattr(activity.peer_process, "pane_agent_argv", lambda pid, start: argv.get(pid))
    monkeypatch.setattr(activity.peer_process, "pane_is_alive", lambda pid, start: identities[pid][1] == start)

    def bound(start="100"):
        return activity.bound_omp_process(pane, start, options.omp_slot_id, parsed.selector, options.directory)

    match = bound()
    assert match is not None and match.pid == member
    peer = activity.peer_process.PeerPane(pane, "100", "isolated:0.0", 22)
    identities[peer.peer_pid] = (member, "110")
    assert activity.omp_registration_matches(peer, member, options.directory, options.omp_slot_id)
    # A textual alias of the right path and a different canonical path cannot claim this process.
    cwd_alias = options.directory + "/../" + Path(options.directory).name
    assert not activity.omp_registration_matches(peer, member, cwd_alias, options.omp_slot_id)
    assert not activity.omp_registration_matches(peer, member, str(tmp_path), options.omp_slot_id)
    assert not activity.omp_registration_matches(peer, pane, options.directory, options.omp_slot_id)
    assert not activity.omp_registration_matches(peer, member, options.directory, options.omp_slot_id + 1)
    identities[peer.peer_pid] = (pane, "110")
    assert not activity.omp_registration_matches(peer, member, options.directory, options.omp_slot_id)
    identities[peer.peer_pid] = (member, "110")

    def registered():
        return activity.omp_registration_matches(peer, member, options.directory, options.omp_slot_id)

    without_mail = replace(match, argv=replace(match.argv, trusted_mail=False))
    with monkeypatch.context() as untrusted:
        untrusted.setattr(activity, "_matches", lambda *_: [without_mail])
        assert not registered()
    with monkeypatch.context() as ambiguous:
        ambiguous.setattr(activity, "_matches", lambda *_: [match, match])
        assert not registered()
    with monkeypatch.context() as reused_pid:
        reused_pid.setattr(activity, "_matches", lambda *_: [match])
        reused_pid.setitem(identities, member, (pane, "999"))
        assert not registered()
    with monkeypatch.context() as vanished_pane:
        vanished_pane.setattr(activity.peer_process, "pane_is_alive", lambda *_: False)
        assert not registered()
    assert registered()

    now = datetime.now(timezone.utc)
    marker = session_path.with_name(f".deck-native-{pane}-100.json")
    record = {
        "version": 1, "pane": {"pid": pane, "start": "100"}, "native": {"pid": member, "start": "101"},
        "cwd": options.directory, "session_id": parsed.selector, "session_file": str(session_path),
        "session_header": {"type": "session", "version": 3, "id": parsed.selector, "cwd": options.directory},
        "state": "idle", "reason": "native_input_requested", "event_source": "tool_approval_requested",
        "event_id": "018eeb70-0533-4f4f-8ae6-48cab4460f23", "observed_at": now.isoformat(),
        "attested_at": now.isoformat(), "attestation_source": "native_event",
    }

    marker.touch(mode=0o600)

    def extension(*, authenticated_pid=member, observed=now, **overrides):
        marker.write_text(json.dumps({**record, **overrides}))
        return activity.observe_omp_extension(pane, "100", options.omp_slot_id, parsed.selector,
                                              options.directory, authenticated_pid, observed,
                                              now - timedelta(seconds=3))

    assert extension()[0] == "waiting_input"
    assert extension(authenticated_pid=second_member) is None
    assert extension(pane={"pid": pane, "start": "0"}) is None
    assert extension(native={"pid": member, "start": "0"}) is None
    assert extension(session_file=str(session_path.with_name("other.jsonl"))) is None
    assert extension(cwd=str(tmp_path)) is None
    assert extension(session_header={**record["session_header"], "id": omp.new_omp_session_id()}) is None
    assert extension(session_header={**record["session_header"], "cwd": str(tmp_path)}) is None
    assert extension(event_id=record["event_id"].upper()) is None
    assert extension(observed_at=(now - timedelta(seconds=4)).isoformat()) is None
    assert extension(observed=now + timedelta(seconds=31)) is None
    assert extension(attested_at=(now + timedelta(seconds=6)).isoformat()) is None
    assert extension(state="working") is None
    with monkeypatch.context() as untrusted:
        untrusted.setattr(activity, "bound_omp_process", lambda *_: without_mail)
        assert extension() is None
    with monkeypatch.context() as rewritten:
        versions = iter((json.dumps(record).encode(), b"changed"))
        rewritten.setattr(activity, "_read_marker", lambda _: next(versions))
        assert extension() is None
    with monkeypatch.context() as rebound:
        processes = iter((match, replace(match, start="102")))
        rebound.setattr(activity, "bound_omp_process", lambda *_: next(processes))
        assert extension() is None
    marker.chmod(0o666)
    assert extension() is None

    children = proc / str(pane) / "task" / str(pane) / "children"
    children.write_text(f"{member} {second_member}")
    assert bound() is None
    children.write_text(str(member))

    with monkeypatch.context() as lifetime:
        lifetime.setattr(activity.peer_process, "pane_is_alive", lambda *args: False)
        assert bound() is None

    write_session(session_path, options.directory, omp.new_omp_session_id())
    assert bound() is None
    write_session(session_path, options.directory, parsed.selector)

    proc_member = proc / str(member)
    (proc_member / "comm").write_text("omp daemon")
    assert bound() is None
    (proc_member / "comm").write_text("omp")
    (proc_member / "exe").unlink()
    (proc_member / "exe").symlink_to(foreign)
    assert bound() is None
    (proc_member / "exe").unlink()
    (proc_member / "exe").symlink_to(trusted)

    monkeypatch.setattr(activity, "verified_omp_tmux_command", lambda: ["private-tmux"])
    title = SimpleNamespace(returncode=0, stdout=f"{pane}\tπ > fixture\n")
    monkeypatch.setattr(activity.subprocess, "run", lambda *args, **kwargs: title)

    def observe():
        return activity.observe_omp_pane(pane, "100", options.omp_slot_id,
                                         parsed.selector, options.directory, "isolated:0.0")

    assert observe() == ("idle", "native_pane_title")
    title.stdout = f"{second_member}\tπ > fixture\n"
    assert observe() == (None, "observation_unavailable")
    title.stdout = f"{pane}\tπ > fixture\n"

    def read_replaced_pane(*args, **kwargs):
        identities[member] = (1, "101")
        return title

    with monkeypatch.context() as rebound:
        rebound.setattr(activity.subprocess, "run", read_replaced_pane)
        assert observe() == (None, "binding_changed")
    identities[member] = (pane, "101")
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

    # These workers import the registry without loading controller settings.
    worker = tmp_path / "worker"
    worker.mkdir()
    (worker / ".env").write_text("DEBUG=invalid\n")
    backend = Path(omp.__file__).resolve().parents[3]
    imported = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); from app.services.providers import get_providers; "
         "assert any(provider.id == 'omp-cli' for provider in get_providers())", str(backend)],
        cwd=worker, env={"HOME": str(worker)}, capture_output=True, text=True, timeout=10,
    )
    assert imported.returncode == 0, imported.stderr

    repo = tmp_path / "repo"
    repo.mkdir()
    options = SpawnCommandOptions(directory=str(repo), omp_slot_id=2)
    provider = omp.OmpCliProvider()
    monkeypatch.setattr(settings, "test_instance", False)
    request = bridge.SpawnRequest(provider="omp-cli", directory=str(repo))
    with pytest.raises(bridge.HTTPException) as production:
        bridge.spawn_session_endpoint(request, principal=None)
    assert production.value.detail["block_code"] == omp.OMP_REAL_PROVIDER_CODE

    monkeypatch.setattr(settings, "test_instance", True)
    monkeypatch.setattr(settings, "test_instance_root", str(tmp_path))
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
    with pytest.raises(ProviderLaunchError) as outside_root:
        provider.build_spawn_command(replace(options, directory=str(tmp_path.parent)))
    assert outside_root.value.block_code == omp.OMP_ISOLATION_CODE
    with pytest.raises(ProviderLaunchError) as real_provider:
        provider.build_spawn_command(replace(options, model="provider/model"))
    assert real_provider.value.block_code == omp.OMP_REAL_PROVIDER_CODE

    argv = provider.build_spawn_command(options)
    dotenv = repo / ".env"
    dotenv.touch()
    with pytest.raises(ProviderLaunchError) as workspace_env:
        omp.prepare_omp_launch(options, argv, team_preset_id="1")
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


@pytest.mark.invariant
def test_omp_mail_readiness_requires_fixed_versions_and_dependencies(isolated_model, monkeypatch):
    root = Path(isolated_model.directory).parent
    monkeypatch.setattr(omp_mail_readiness, "isolated_omp_root", lambda: root)
    monkeypatch.setattr(omp_mail_readiness.shutil, "which", lambda binary, **_kwargs: f"/fixture/{binary}")
    omp_mail_readiness._cached_probe.cache_clear()
    version = b"omp/19.4.4"
    dependency = b"ready"

    def run(args, **kwargs):
        assert kwargs["env"]["HOME"] == str(root)
        assert not any("TOKEN" in key for key in kwargs["env"])
        if args == ("/fixture/bun", "--version"):
            return SimpleNamespace(returncode=0, stdout=b"1.4.5\n")
        if args == ("/fixture/omp", "--version"):
            return SimpleNamespace(returncode=0, stdout=version)
        if args[0] == "/fixture/bun":
            return SimpleNamespace(returncode=0, stdout=dependency)
        return SimpleNamespace(returncode=0, stdout=b"")

    monkeypatch.setattr(omp_mail_readiness.subprocess, "run", run)
    assert omp_mail_readiness.omp_mail_readiness() == (True, None)
    dependency = b"missing"
    with pytest.raises(ProviderLaunchError, match="prerequisites"):
        omp_mail_readiness.omp_mail_runtime(fresh=True)
    omp_mail_readiness._cached_probe.cache_clear()
    assert omp_mail_readiness.omp_mail_readiness()[0] is False
    version = b"omp/19.4.3"
    omp_mail_readiness._cached_probe.cache_clear()
    assert "19.4.4" in omp_mail_readiness.omp_mail_readiness()[1]
    version, dependency = b"omp/19.4.4", b"ready"
    omp_mail_readiness._cached_probe.cache_clear()
    assert omp_mail_readiness.omp_mail_readiness() == (True, None)
    monkeypatch.setattr(settings, "mail_capability_tokens_required", False)
    assert omp_mail_readiness.omp_mail_readiness() == (False, "oh-my-pi Agent Mail requires capability tokens")
    omp_mail_readiness._cached_probe.cache_clear()
