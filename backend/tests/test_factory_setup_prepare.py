"""S3 preparation uses real private filesystem/Git fixtures and fake GitHub answers."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.factory_setup import preflight, prepare
from app.services.factory_setup.contracts import (
    CheckoutPlan, FirstSupervisor, LabelPlan, PreflightFacts, SetupRequest, SupervisorWorktree,
)
from app.services.factory_setup.plan import build_plan
from app.services.installation import layout

pytestmark = [pytest.mark.asyncio, pytest.mark.invariant]
OWNER, REPO = "Example-Org", "Project.Name"
ORIGIN = f"https://github.com/{OWNER}/{REPO}.git"
READY, DESIGN = "Albiex-Synth-City-Ready", "albiex-synth-city-design"
SECRET = "fixture-only-secret"


@pytest.fixture
def factory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    root = home / "repositories"
    target = root / OWNER / REPO / "main"
    source = tmp_path / "source"
    source.mkdir()
    real_run = subprocess.run
    git_env = {"PATH": os.defpath, "HOME": str(home), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
               "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}

    def git(*args):
        return real_run(("git", *args), cwd=source, env=git_env, capture_output=True, check=True, timeout=10).stdout.decode().strip()

    git("init", "--initial-branch=main", "--template=")
    git("commit", "--allow-empty", "-m", "Fixture")
    commit = git("rev-parse", "HEAD")
    monkeypatch.setattr(settings, "setup_checkout_root", str(root))
    monkeypatch.setattr(preflight, "factory_home", lambda: home)
    monkeypatch.setattr(prepare, "factory_home", lambda: home)
    found = layout._derived_layout()
    state = SimpleNamespace(mode="quick_start", errors=[], repo_id=1234, commit=commit, clone_commit=commit,
                            origin=ORIGIN, labels=[READY, "unrelated"], calls=[], creates=[], clones=[],
                            late_target=None, late_change=None, unclear=False, bad_reply=False,
                            label_reply=None, page_separator="\n")
    monkeypatch.setattr(preflight, "load_layout", lambda: layout.LayoutResult(
        found.model_copy(update={"mode": state.mode}), "derived", None, state.errors))

    def run(argv, *, env, **kwargs):
        argv = tuple(argv)
        state.calls.append((argv, env))
        if argv[0] == "gh":
            assert argv[:4] == ("gh", "api", "--hostname", "github.com")
            endpoint = next(arg for arg in argv if arg.startswith("repos/"))
            if (state.bad_reply == "repository" and endpoint == f"repos/{OWNER}/{REPO}") or (
                    state.bad_reply == "labels" and endpoint.endswith("/labels?per_page=100")):
                raise subprocess.TimeoutExpired(argv, 5, output=SECRET.encode(), stderr=f"https://{SECRET}@github.com".encode())
            if endpoint.endswith("/labels?per_page=100"):
                assert "--paginate" in argv and "--slurp" not in argv
                pages = [[{"name": name} for name in state.labels[:1]], [{"name": name} for name in state.labels[1:]]]
                # Older gh versions emit each page as a separate JSON value without --slurp.
                reply = state.label_reply if state.label_reply is not None else state.page_separator.join(json.dumps(page) for page in pages)
                return subprocess.CompletedProcess(argv, 0, reply.encode(), b"")
            elif "POST" in argv:
                assert endpoint.endswith("/labels")
                name = next(arg.removeprefix("name=") for arg in argv if arg.startswith("name="))
                state.creates.append(name)
                if state.unclear != "missing":
                    state.labels.append(name)
                if state.unclear:
                    return subprocess.CompletedProcess(argv, 1, b"", SECRET.encode())
                result = {"name": name}
            elif "/git/ref/heads/" in endpoint:
                result = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": state.commit}}
            else:
                assert endpoint == f"repos/{OWNER}/{REPO}"
                result = state.repo_id if "--jq" in argv else {"id": state.repo_id, "full_name": f"{OWNER}/{REPO}"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(result).encode() + b"\n", b"")
        if argv[0] == "git" and "clone" in argv:
            assert argv[-2] == ORIGIN
            dest = Path(argv[-1])
            assert dest.parent.resolve().parent == target.parent
            assert dest.parent.stat().st_mode & 0o077 == 0 and dest.stat().st_mode & 0o077 == 0
            state.clones.append(dest)
            if state.clone_commit != commit:
                git("commit", "--allow-empty", "-m", "Changed after preview")
            single = ("--single-branch",) if "--single-branch" in argv else ()
            git("clone", "--no-hardlinks", "--branch", "main", *single, str(source), str(dest))
            git("-C", str(dest), "remote", "set-url", "origin", state.origin)
            if state.late_target == "folder":
                target.mkdir()
                (target / "keep").write_text("existing")
            elif state.late_target == "symlink":
                target.symlink_to(source, target_is_directory=True)
            if state.late_change == "id":
                state.repo_id += 1
            elif state.late_change == "commit":
                state.commit = "b" * 40
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        assert argv[0] == "git" and ("rev-parse" in argv or "get-url" in argv)
        return real_run(argv, env=env, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    facts = PreflightFacts(
        owner_user_id=1, repo_owner=OWNER, repo_name=REPO, repository_id=1234,
        checkout=CheckoutPlan(path=str(target), clone=True), base_branch="main", base_commit=commit,
        dispatch_label=LabelPlan(name=READY, create=False), design_label=LabelPlan(name=DESIGN, create=True),
        supervisor=FirstSupervisor(actor_id=None, expected_binding_version=0, expected_team_context_key=None,
                                   permission_mode="ask", model=None, effort=None, session_id=None,
                                   worktree=SupervisorWorktree(path=str(home / "supervisor"), branch="setup", existing=False)),
        reused_records=(), computer_changes=(),
    )
    request = SetupRequest(repo_owner=OWNER, repo_name=REPO, harness="codex-cli")
    state.plan = build_plan(request, facts)
    state.target = target
    state.root = root
    state.source = source
    state.git = git
    return state


@pytest.mark.parametrize("mode,errors,offline", [("dedicated", [], False), ("quick_start", ["layout: unreadable"], False),
                                                ("quick_start", [], True)])
async def test_mode_and_offline_refuse_before_effects(factory, monkeypatch, mode, errors, offline):
    factory.mode, factory.errors = mode, errors
    monkeypatch.setattr(settings, "test_instance", offline)
    with pytest.raises(prepare.SetupPrepareError) as error:
        await prepare.prepare_setup(factory.plan)
    if not offline:
        assert error.value.code == "setup_dedicated_unsupported"
    assert factory.calls == [] and not factory.root.exists()


@pytest.mark.parametrize("kind", ["folder", "symlink", "dangling", "late folder", "late symlink"])
async def test_never_replaces_occupied_target(factory, kind):
    target = factory.target
    target.parent.mkdir(parents=True)
    if kind.startswith("late"):
        factory.late_target = kind.removeprefix("late ")
    elif kind == "folder":
        target.mkdir()
        (target / "keep").write_text("existing")
    else:
        target.symlink_to(factory.source if kind == "symlink" else factory.source / "missing", target_is_directory=True)
    with pytest.raises(prepare.SetupPrepareError):
        await prepare.prepare_setup(factory.plan)
    if kind.endswith("folder"):
        assert (target / "keep").read_text() == "existing"
    else:
        assert target.is_symlink()
    assert factory.creates == []


@pytest.mark.parametrize("kind", ["name", "outside path", "symlink parent"])
async def test_clone_cannot_leave_root(factory, kind):
    plan = factory.plan
    if kind == "name":
        plan = plan.model_copy(update={"repo_name": "../other"})
    elif kind == "outside path":
        plan = plan.model_copy(update={"checkout": CheckoutPlan(path=str(factory.source / "main"), clone=True)})
    else:
        factory.root.mkdir()
        (factory.root / OWNER).symlink_to(factory.source, target_is_directory=True)
    with pytest.raises(prepare.SetupPrepareError):
        await prepare.prepare_setup(plan)
    assert not factory.clones and not factory.creates and not (factory.source / "main").exists()


@pytest.mark.parametrize("unclear", [False, "created", "missing"])
async def test_label_case_and_second_approved_run(factory, unclear):
    factory.unclear = unclear
    if unclear == "created":
        factory.page_separator = ""
    if unclear == "missing":
        with pytest.raises(prepare.SetupPrepareError):
            await prepare.prepare_setup(factory.plan)
        assert factory.target.is_dir() and factory.creates == [DESIGN] and DESIGN not in factory.labels
        return
    identity = await prepare.prepare_setup(factory.plan)
    assert factory.target.is_dir() and len(factory.clones) == 1
    assert identity.folder.inode == factory.target.stat().st_ino
    assert identity.fetch_origin == identity.push_origin == ORIGIN
    assert factory.git("-C", str(factory.target), "config", "--get-all", "remote.origin.fetch") == (
        "+refs/heads/*:refs/remotes/origin/*")
    assert factory.labels == [READY, "unrelated", DESIGN]
    assert factory.creates == [DESIGN]
    # A new preview recognizes the verified checkout and the labels already there.
    plan = factory.plan.model_copy(update={
        "checkout": CheckoutPlan(path=str(factory.target), clone=False, existing=identity),
        "design_label": LabelPlan(name=DESIGN, create=False),
    })
    assert await prepare.prepare_setup(plan) == identity
    assert len(factory.clones) == 1 and factory.creates == [DESIGN]


@pytest.mark.parametrize("change", ["id", "id after clone", "remote commit", "commit after clone", "clone commit",
                                    "origin", "secret origin", "label spelling", "empty label reply",
                                    "truncated label page", "wrong label page type", "invalid label entry"])
async def test_changed_approval_facts_prevent_publication(factory, change):
    if change == "id":
        factory.repo_id += 1
    elif change == "id after clone":
        factory.late_change = "id"
    elif change == "remote commit":
        factory.commit = "b" * 40
    elif change == "commit after clone":
        factory.late_change = "commit"
    elif change == "clone commit":
        factory.clone_commit = "b" * 40
    elif change == "origin":
        factory.origin = "https://github.com/Other/Project.git"
    elif change == "secret origin":
        factory.origin = f"https://{SECRET}@github.com/{OWNER}/{REPO}.git"
    elif change == "label spelling":
        factory.labels[0] = READY.lower()
    else:
        valid = json.dumps([{"name": READY}])
        factory.label_reply = {
            "empty label reply": " ", "truncated label page": valid + '[{"name":',
            "wrong label page type": valid + '{"name":"other"}',
            "invalid label entry": valid + '[{"name":1}]',
        }[change]
    with pytest.raises(prepare.SetupPrepareError) as error:
        await prepare.prepare_setup(factory.plan)
    assert SECRET not in str(error.value) and error.value.__context__ is None
    assert not factory.target.exists() and not factory.creates
    if change not in {"id after clone", "commit after clone", "clone commit", "origin", "secret origin"}:
        assert not factory.root.exists()


@pytest.mark.parametrize("reply", ["repository", "labels"])
async def test_errors_do_not_repeat_credentials(factory, capsys, reply):
    factory.bad_reply = reply
    with pytest.raises(prepare.SetupPrepareError) as error:
        await prepare.prepare_setup(factory.plan)
    assert SECRET not in str(error.value) and SECRET not in repr(error.value)
    assert error.value.__context__ is None
    captured = capsys.readouterr()
    assert not captured.out and not captured.err
    assert not factory.root.exists()


async def test_commands_use_stored_signin_without_inherited_overrides(factory, monkeypatch):
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GIT_CONFIG_COUNT", "GIT_CONFIG_VALUE_0",
                "GH_CONFIG_DIR", "GIT_SSH_COMMAND", "GIT_ASKPASS"):
        monkeypatch.setenv(key, SECRET)
    monkeypatch.setenv("GH_HOST", "example.invalid")
    await prepare.prepare_setup(factory.plan)
    assert factory.clones and factory.creates == [DESIGN]
    for args, env in factory.calls:
        assert SECRET not in env.values() and all(SECRET not in value for value in args)
        assert env["GH_HOST"] == "github.com" and env["GIT_TERMINAL_PROMPT"] == "0"


async def test_existing_checkout_identity_is_rechecked(factory):
    identity = await prepare.prepare_setup(factory.plan)
    plan = factory.plan.model_copy(update={
        "checkout": CheckoutPlan(path=str(factory.target), clone=False, existing=identity),
        "design_label": LabelPlan(name=DESIGN, create=False),
    })
    original = factory.target.rename(factory.target.with_name("prior"))
    factory.git("clone", "--no-hardlinks", "--branch", "main", str(factory.source), str(factory.target))
    factory.git("-C", str(factory.target), "remote", "set-url", "origin", ORIGIN)
    with pytest.raises(prepare.SetupPrepareError):
        await prepare.prepare_setup(plan)
    assert original.is_dir() and factory.target.is_dir()
    assert len(factory.clones) == 1 and factory.creates == [DESIGN]
