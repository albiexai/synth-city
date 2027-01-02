"""Find the disks from the folders (#3440). Mount tables, accounts and tmux are fakes; folders are temporary."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import host_disks, host_reader_process
from app.services.host_disks import Folder
from app.services.installation.layout import InstallationLayout, LayoutResult

MAIN = ("8:1", "ext4")


def mountinfo(*mounts):
    """A mount table: "/" plus (point, device, filesystem, root inside the filesystem), parents first."""
    lines, ids = ["1 0 8:1 / / rw - ext4 /dev/root rw"], {"/": 1}
    for number, (point, device, filesystem, root) in enumerate(mounts, 2):
        parent = max((known for known in ids if Path(point).is_relative_to(known)), key=len)
        lines.append(f"{number} {ids[parent]} {device} {root} {point} rw shared:1 - {filesystem} source rw")
        ids[str(point)] = number
    return "\n".join(lines) + "\n"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """One agent pane on one team tmux server; every process sees what the controller sees until a test changes it."""
    base = tmp_path.resolve()
    proc = base / "proc"
    tmux = {"team": (0, "41 42\n", ""), "supervisor": (1, "", "no server running on /run/sock\n"),
            "display-message": (0, "41\n", ""), "list-sessions": (0, "", "")}
    agent = SimpleNamespace(uid=os.geteuid())

    def run(command, **_):
        assert any(verb in command for verb in ("list-panes", "display-message", "list-sessions"))
        name = "supervisor" if "--supervisor-server" in command else "team"
        answer = next((tmux[verb] for verb in ("display-message", "list-sessions") if verb in command), tmux[name])
        return subprocess.CompletedProcess(command, *answer)

    def see(process, *mounts):
        (proc / str(process)).mkdir(parents=True, exist_ok=True)
        (proc / str(process) / "mountinfo").write_text(mountinfo(*mounts))

    def folder(name, role="added", **options):
        (base / name).mkdir(parents=True, exist_ok=True)
        return Folder(role, base / name, **options)

    def rows(*folders, layout=None):
        own, views = host_disks.read_mounts("self"), host_disks.agent_views("agent", layout)
        found = [host_disks.locate(entry, own, views) for entry in folders]
        return host_disks.disk_rows(entry for entry in found if entry is not None)

    monkeypatch.setattr(host_disks, "_PROC", str(proc))
    monkeypatch.setattr(host_disks, "subprocess", SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError))
    monkeypatch.setattr(host_disks, "supervisor_tmux_command", lambda *_: ("tmux", "--supervisor-server"))
    monkeypatch.setattr(host_disks, "pwd", SimpleNamespace(
        getpwnam=lambda name: SimpleNamespace(pw_uid=agent.uid, pw_dir=f"/home/{name}")))
    for process in ("self", 41, 42):
        see(process)
    return SimpleNamespace(base=base, tmux=tmux, agent=agent, see=see, folder=folder, rows=rows)


def by_path(rows):
    return {str(entry.path): (entry.device, entry.reason) for row in rows for entry in row.folders}


def layout_result(mode, errors=()):
    dedicated = mode == "dedicated"
    return LayoutResult(InstallationLayout(
        mode=mode, controller_user="controller", agent_user="synthagent" if dedicated else "controller",
        shared_group=None, install_root="/opt/app", state_dir="/srv/state", work_root="/srv/work",
        controller_unit=None, tmux_unit=None, wsl=False,
    ), "file", None, list(errors))


@pytest.mark.parametrize("mode, harness_user, errors, data, work_root, agent_home", [
    ("quick_start", None, (), "/srv/state", "/srv/work", "/home/controller"),
    ("dedicated", None, (), "/srv/state", "/srv/work", "/home/synthagent"),
    ("quick_start", "other", (), "/srv/state", "/srv/work", "/home/other"),
    ("dedicated", None, ("layout: unreadable",), None, None, None),
])
def test_the_watched_folders_are_the_real_places(host, mode, harness_user, errors, data, work_root, agent_home):
    folders = host_disks.watched_folders(
        layout_result(mode, errors), harness_user=harness_user,
        database_url="sqlite+aiosqlite:////srv/db/factory.db", workspaces=["/mnt/pool/dispatch-1"], added=["/scratch"])

    assert [(entry.role, str(entry.path) if entry.path else None) for entry in folders] == [
        ("data", data), ("database", "/srv/db/factory.db"),
        ("backups", str(Path.home() / ".albiex-synth-city/backups")), ("work_root", work_root),
        ("agent_home", agent_home), ("workspace", "/mnt/pool/dispatch-1"),
        ("system", "/tmp"), ("system", "/var/tmp"), ("system", "/dev/shm"), ("added", "/scratch"),
    ]
    # Only a default that nothing has to make may be absent: in a quick start without a layout file, the work root too.
    derived = host_disks.watched_folders(
        layout_result("quick_start")._replace(source="derived"), database_url="sqlite+aiosqlite://")
    assert [entry.role for entry in folders if entry.optional] == ["backups"]
    assert [entry.role for entry in derived if entry.optional] == ["backups", "work_root"]


def test_folders_on_one_disk_give_one_row(host):
    base = host.base
    mounts = [(base / "over", "0:50", "overlay", "/"), (base / "net", "0:60", "nfs4", "/"),
              (base / "pool/own", "8:2", "ext4", "/")]
    folders = [
        host.folder("state", "data"), host.folder("work", "work_root"), host.folder("over"), host.folder("net"),
        host.folder("pool/a", "workspace"), host.folder("pool/b", "workspace"), host.folder("pool/own", "workspace"),
        Folder("backups", base / "never-made", optional=True),
    ]
    for process in ("self", 41, 42):
        host.see(process, *mounts)

    rows = host.rows(*folders)

    assert {(row.device, row.filesystem): {str(entry.path) for entry in row.folders} for row in rows} == {
        MAIN: {str(base / "state"), str(base / "work"), str(base / "pool")},
        ("0:50", "overlay"): {str(base / "over")},
        ("0:60", "nfs4"): {str(base / "net")},
        ("8:2", "ext4"): {str(base / "pool/own")},
    }
    assert [len(row.folders) for row in rows if row.device == MAIN[0]] == [3]  # two workspaces, one parent


def test_the_data_folder_disk_is_main_when_the_database_is_on_another_disk(host):
    base = host.base
    data = host.folder("state", "data")
    host.folder("fast")
    (base / "fast/factory.db").write_bytes(b"")
    for process in ("self", 41, 42):
        host.see(process, (base / "fast", "8:3", "ext4", "/"))

    rows = host.rows(data, Folder("database", base / "fast/factory.db"))

    assert [(row.device, row.main, str(row.folders[0].path)) for row in rows] == [
        ("8:1", True, str(base / "state")), ("8:3", False, str(base / "fast")),
    ]


def test_a_folder_the_controller_cannot_see_is_unknown(host):
    base = host.base
    (base / "loop").symlink_to(base / "loop")
    (base / "a-file").write_text("")

    rows = host.rows(host.folder("seen"), Folder("data", base / "missing"), Folder("added", base / "loop"),
                     Folder("added", base / "a-file"), Folder("agent_home", None))

    assert by_path(rows) == {
        str(base / "seen"): ("8:1", None), str(base / "missing"): (None, "not_visible"),
        str(base / "loop"): (None, "cannot_read"), str(base / "a-file"): (None, "not_visible"),
        "None": (None, "no_path"),
    }
    assert [row.main for row in rows] == [False, True, False, False, False]  # an unknown data folder stays Main


@pytest.mark.parametrize("process, device, root", [
    (41, "8:1", "/tmp/systemd-private-1/tmp"),  # a private /tmp on the tmux server
    (42, "0:77", "/"),  # a pane in a container
])
def test_a_folder_the_agents_see_differently_is_unknown(host, process, device, root):
    scratch, state = host.folder("scratch"), host.folder("state", "data")
    shared = host.folder("shared/ws")
    (scratch.path / "ws").symlink_to("../shared/ws")
    (scratch.path / "hop").symlink_to(scratch.path / "ws")
    linked = Folder("system", scratch.path / "hop")  # through two links to a folder outside the private mount
    assert by_path(host.rows(linked)) == {str(shared.path): ("8:1", None)}

    host.see(process, (scratch.path, device, "tmpfs", root))

    assert by_path(host.rows(scratch, state, linked, shared)) == {
        str(scratch.path): (None, "agents_see_differently"), str(linked.path): (None, "agents_see_differently"),
        str(state.path): ("8:1", None), str(shared.path): ("8:1", None),
    }


@pytest.mark.parametrize("failure", ["listing", "read", "mount table", "another user", "41\n", "41 42\n41 4", "0 42\n", ""])
def test_without_the_agents_view_folders_are_unknown(host, failure):
    state = host.folder("state", "data")
    if failure == "listing":
        host.tmux["supervisor"] = (1, "", "error connecting to /run/sock (Permission denied)\n")
    elif failure == "read":
        host.tmux["team"] = (0, "41 42\n41 43\n", "")  # process 43 has no readable mount table
    elif failure == "mount table":
        (host.base / "proc/42/mountinfo").unlink()
    elif failure == "another user":
        host.agent.uid = os.geteuid() + 1  # the listed processes are not the agents
    else:
        host.tmux["team"] = (0, failure, "")  # a listing that succeeds without complete server and pane pairs

    assert by_path(host.rows(state, layout=layout_result("quick_start"))) == {
        str(state.path): (None, "agents_view_unknown")}
    assert host_disks.locate(state, host_disks.read_mounts("self"), []).reason == "agents_view_unknown"


def test_without_a_fresh_layout_absent_servers_are_unknown(host):
    state = host.folder("state", "data")
    host.tmux["team"] = (1, "", "error connecting to /tmp/tmux-1/default (No such file or directory)\n")

    assert by_path(host.rows(state)) == {str(state.path): (None, "agents_view_unknown")}

    # A server without sessions, as `tmux -D` runs, behind sudo's audit warning.
    host.tmux["team"] = (1, "", "sudo: unable to send audit message: Operation not permitted\nno current target\n")
    assert by_path(host.rows(state)) == {str(state.path): ("8:1", None)}

    host.tmux["list-sessions"] = (0, "$0\n", "")  # but its panes were not listed
    assert by_path(host.rows(state)) == {str(state.path): (None, "agents_view_unknown")}


def test_reader_uses_its_view_only_until_a_live_or_unproven_agent_view(host, monkeypatch):
    state = host.folder("state", "data")
    layout = layout_result("quick_start")
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: layout)
    monkeypatch.setattr(host_disks, "watched_folders", lambda *_, **__: [state])
    monkeypatch.setattr(host_reader_process, "_space", lambda _: host_reader_process.Space(5, 10, 3, 9, False))
    reader = host_reader_process.Reader()
    host.tmux["team"] = (1, "", "error connecting to /tmp/my sockets/team (No such file or directory)\n")
    host.tmux["supervisor"] = (1, "", "no server running on /run/my sockets/supervisor\n")

    def reading(reason, device):
        row, = reader.read([])
        assert (row.disk.folders[0].reason, row.disk.device) == (reason, device)
        assert (row.space is not None) == (device is not None)

    reading(None, "8:1")

    def unreadable_layout():
        raise OSError("layout unavailable")

    monkeypatch.setattr(host_reader_process, "load_layout", unreadable_layout)
    reading("agents_view_unknown", None)  # cached folders do not authorize a fallback
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: layout)
    host.tmux["team"] = (0, "41 42\n", "")
    host.see(42, (state.path, "0:77", "tmpfs", "/"))
    reading("agents_see_differently", None)
    host.tmux["team"] = (1, "", "no server running on /run/team.sock\n")
    host.tmux["supervisor"] = (0, "41 42\n", "")
    reading("agents_see_differently", None)
    host.tmux["supervisor"] = (1, "", "error connecting to /run/sock (Permission denied)\n")
    reading("agents_view_unknown", None)


@pytest.mark.parametrize("case", ["dedicated", "invalid", "wsl", "other agent", "other controller", "other declared agent",
                                  "missing account"])
def test_absent_servers_require_a_valid_same_account_native_quick_start(host, monkeypatch, case):
    host.tmux["team"] = (1, "", "no server running on /run/team.sock\n")
    found = layout_result("dedicated" if case == "dedicated" else "quick_start",
                          ("layout: unreadable",) if case == "invalid" else ())
    if case == "wsl":
        found.layout.wsl = True
    if case in ("other agent", "other controller", "other declared agent", "missing account"):
        name = {"other agent": "agent", "other controller": "controller", "other declared agent": "other",
                "missing account": "agent"}[case]
        if case == "other declared agent":
            found.layout.agent_user = name

        def account(user):
            if user == name and case == "missing account":
                raise KeyError(user)
            return SimpleNamespace(pw_uid=os.geteuid() + (user == name))

        monkeypatch.setattr(host_disks.pwd, "getpwnam", account)
    assert host_disks.agent_views("agent", found) is None


@pytest.mark.parametrize("server", ["team", "supervisor"])
@pytest.mark.parametrize("answer", [
    (1, "", "error connecting to /run/sock (Permission denied)\n"),
    (1, "", "usage: tmux [options]\n"),
    (1, "41 42\n", "no server running on /run/sock\n"),
    (2, "", "no server running on /run/sock\n"),
    (0, "", ""),
    (0, "41 42\n41 4", ""),
    (1, "", "no server running on \n"),
    (1, "", "no server running on /run/ \n"),
    (1, "", "no server running on /run/\n"),
    (1, "", "no server running on /run/sock\x00\n"),
    (1, "", "error connecting to (No such file or directory)\n"),
    (1, "", "error connecting to /run/sock (No such file or direc\n"),
    (1, "", "no server running on /run/team.sock (Permission denied)\n"),
    (1, "", "error connecting to /run/sock (Permission denied) (No such file or directory)\n"),
    (1, "", "no server running on /run/sock\nerror connecting to /run/sock (Permission denied)\n"),
])
def test_one_unproven_server_precludes_fallback(host, monkeypatch, server, answer):
    host.tmux["team"] = (1, "", "no server running on /run/team.sock\n")
    host.tmux[server] = answer
    found = layout_result("quick_start")
    assert host_disks.agent_views("agent", found) is None
    state = host.folder("state", "data")
    monkeypatch.setattr(host_reader_process, "load_layout", lambda: found)
    monkeypatch.setattr(host_disks, "watched_folders", lambda *_, **__: [state])
    row, = host_reader_process.Reader().read([])
    assert row.disk.device is None and row.disk.folders[0].reason == "agents_view_unknown"
    assert row.space is None


@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://db.example/factory", "postgresql+asyncpg://localhost/factory", "sqlite+aiosqlite://",
])
def test_a_database_that_is_not_on_this_computer_is_unknown(host, url):
    database = [entry for entry in host_disks.watched_folders(layout_result("quick_start"), database_url=url)
                if entry.role == "database"]

    assert [(row.device, row.folders[0].reason) for row in host.rows(*database)] == [(None, "no_path")]


def test_added_folder_rejects_link(host):
    target = host.folder("target")
    link = host.base / "link"
    link.symlink_to(target.path)
    assert by_path(host.rows(Folder("added", link))) == {str(link): (None, "cannot_read")}
