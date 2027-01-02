"""Prepare only the checkout and labels approved in a factory setup plan."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from app.config import settings
from app.services.dispatch_workspace_provisioning import (
    _DIRECTORY_FLAGS, _identity, _open_directory, _rename_noreplace, _verify_path,
)
from .contracts import ExistingCheckout, LabelPlan
from .plan import SetupPlan
from .preflight import check_checkout, factory_home, setup_environment, setup_layout_check, stored_github_ready

_LABELS = ("albiex-synth-city-ready", "albiex-synth-city-design")
_COMMAND_TIMEOUT = 15
_CLONE_TIMEOUT = 300


class SetupPrepareError(Exception):
    """A fixed message that can be shown without exposing Git or gh output."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _check_mode() -> None:
    if setup_layout_check().status != "ready":
        raise SetupPrepareError("setup_dedicated_unsupported", "Use Add a repository in the factory instead.")
    if settings.test_instance:
        raise SetupPrepareError("setup_offline", "Run setup on the online factory.")


def _target(plan: SetupPlan, home: Path) -> Path:
    root = Path(settings.setup_checkout_root).expanduser().resolve()
    path = Path(plan.checkout.path)
    if not path.is_absolute() or not path.is_relative_to(home) or path.resolve() != path:
        raise SetupPrepareError("setup_checkout_changed", "Check the approved checkout path and preview again.")
    if plan.checkout.clone and (not root.is_relative_to(home) or path != root / plan.repo_owner / plan.repo_name / "main"):
        raise SetupPrepareError("setup_checkout_changed", "Check SETUP_CHECKOUT_ROOT and preview again.")
    return path


@contextmanager
def _parent_directory(path: Path, home: Path, *, create: bool):
    """Walk only real directories beneath the account's home, holding their file descriptors."""
    with _open_directory(home) as home_fd:
        fd = os.dup(home_fd)
        try:
            for part in path.parent.relative_to(home).parts:
                try:
                    child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd, effective_ids=True):
                        raise SetupPrepareError("setup_checkout_changed", "Check the checkout parent permissions.")
                    if not create:
                        yield None
                        return
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd, effective_ids=True):
                raise SetupPrepareError("setup_checkout_changed", "Check the checkout parent permissions.")
            yield fd
        finally:
            os.close(fd)


def _require_absent(path: Path, parent_fd: int) -> None:
    try:
        os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise SetupPrepareError("setup_checkout_changed", "The checkout path is occupied. Preview again.")


async def _run(*argv: str, clone: bool = False) -> str:
    env = setup_environment()
    if clone:
        # Do not let a Git configuration redirect the approved HTTPS clone or its credentials.
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = await asyncio.to_thread(
            subprocess.run, argv, cwd="/", env=env, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=_CLONE_TIMEOUT if clone else _COMMAND_TIMEOUT, check=False,
        )
        if result.returncode == 0:
            return result.stdout.decode("utf-8").removesuffix("\n")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    # Discard stdout, stderr and the exception before giving a message to the caller.
    raise SetupPrepareError("setup_prepare_failed", "A Git or GitHub command failed. Check the factory sign-in and preview again.")


def _repository(plan: SetupPlan) -> str:
    return f"repos/{plan.repo_owner}/{plan.repo_name}"


async def _gh(*args: str):
    answer = await _run("gh", "api", "--hostname", "github.com", *args)
    try:
        return json.loads(answer)
    except (ValueError, RecursionError):
        pass
    raise SetupPrepareError("setup_prepare_failed", "GitHub gave an incomplete answer. Preview again.")


async def _check_repository(plan: SetupPlan) -> None:
    if not await stored_github_ready(plan.repo_owner, plan.repo_name, plan.repository_id):
        raise SetupPrepareError("setup_repository_changed", "Check gh auth login and the approved repository. Preview again.")
    info = await _gh(_repository(plan))
    if (not isinstance(info, dict) or type(info.get("id")) is not int or info["id"] != plan.repository_id
            or info.get("full_name") != f"{plan.repo_owner}/{plan.repo_name}"):
        raise SetupPrepareError("setup_repository_changed", "The approved repository changed. Preview again.")


async def _check_branch(plan: SetupPlan) -> None:
    ref = await _gh(f"{_repository(plan)}/git/ref/heads/{quote(plan.base_branch, safe='/')}")
    if (not isinstance(ref, dict) or ref.get("ref") != f"refs/heads/{plan.base_branch}"
            or not isinstance(ref.get("object"), dict) or ref["object"].get("type") != "commit"
            or ref["object"].get("sha") != plan.base_commit):
        raise SetupPrepareError("setup_checkout_changed", "The approved base branch changed. Preview again.")


def _approved_labels(plan: SetupPlan) -> tuple[LabelPlan, LabelPlan]:
    labels = plan.dispatch_label, plan.design_label
    for label, name, effective in zip(labels, _LABELS, (plan.scope.dispatch_label, plan.scope.design_label)):
        if label.name.casefold() != name or label.name != effective or (label.create and label.name != name):
            raise SetupPrepareError("setup_labels_changed", "Check the approved label names and preview again.")
    return labels


async def _label_names(plan: SetupPlan) -> list[str]:
    # gh versions shipped with Ubuntu 24.04 do not have --slurp. Each page is a JSON value.
    remaining = (await _run("gh", "api", "--hostname", "github.com", "--paginate",
                            f"{_repository(plan)}/labels?per_page=100")).lstrip()
    decoder = json.JSONDecoder()
    names = []
    try:
        if not remaining:
            raise ValueError
        while remaining:
            page, end = decoder.raw_decode(remaining)
            if not isinstance(page, list) or any(not isinstance(label, dict) or not isinstance(label.get("name"), str)
                                                  for label in page):
                raise ValueError
            names.extend(label["name"] for label in page)
            remaining = remaining[end:].lstrip()
        return names
    except (ValueError, RecursionError):
        pass
    raise SetupPrepareError("setup_labels_changed", "GitHub gave an incomplete label list. Preview again.")


def _missing_labels(approved: tuple[LabelPlan, LabelPlan], names: list[str]) -> list[str]:
    missing = []
    for label in approved:
        matches = [name for name in names if name.casefold() == label.name.casefold()]
        if matches == [label.name]:
            continue
        if not matches and label.create:
            missing.append(label.name)
        else:
            raise SetupPrepareError("setup_labels_changed", "The approved label names changed. Preview again.")
    return missing


async def _create_labels(plan: SetupPlan, approved: tuple[LabelPlan, LabelPlan]) -> None:
    missing = _missing_labels(approved, await _label_names(plan))
    for label in approved:
        if label.name not in missing:
            continue
        _check_mode()
        await _check_repository(plan)
        try:
            await _gh("--method", "POST", "-f", f"name={label.name}", "-f", "color=ededed", f"{_repository(plan)}/labels")
        except SetupPrepareError:
            # An error can be an unclear answer after creation. Read again; never repeat the write blindly.
            pass
        missing = _missing_labels(approved, await _label_names(plan))
        if label.name in missing:
            raise SetupPrepareError("setup_labels_changed", "Label creation could not be confirmed. Preview again.")
    if missing:
        raise SetupPrepareError("setup_labels_changed", "The approved labels are incomplete. Preview again.")


async def _checkout_matches(plan: SetupPlan, path: Path) -> ExistingCheckout:
    checks, found = await check_checkout(path, plan.repo_owner, plan.repo_name, plan.base_branch, plan.base_commit)
    if found is None or any(check.status != "ready" for check in checks.values()):
        raise SetupPrepareError("setup_checkout_changed", "The checkout does not match the approved origin or base. Preview again.")
    return found


async def _clone(plan: SetupPlan, path: Path, home: Path) -> ExistingCheckout:
    _check_mode()
    with _parent_directory(path, home, create=True) as parent_fd:
        assert parent_fd is not None
        parent_identity = _identity(os.fstat(parent_fd))
        _require_absent(path, parent_fd)
        anchor = Path(f"/proc/{os.getpid()}/fd/{parent_fd}")
        container = Path(tempfile.mkdtemp(prefix=".synth-setup-", dir=anchor))
        container_fd = os.open(container.name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        try:
            info = os.fstat(container_fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise SetupPrepareError("setup_checkout_changed", "The private clone folder cannot be proved.")
            os.mkdir("checkout", mode=0o700, dir_fd=container_fd)
            staged = Path(f"/proc/{os.getpid()}/fd/{container_fd}/checkout")
            stage_identity = _identity(staged.stat())
            # The credential helper reads the stored GitHub sign-in. No token is in the URL or arguments.
            url = f"https://github.com/{plan.repo_owner}/{plan.repo_name}.git"
            await _run("git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                       "-c", "protocol.file.allow=never", "clone", "--template=", "--no-recurse-submodules",
                       "--branch", plan.base_branch, "--", url, str(staged), clone=True)
            found = await _checkout_matches(plan, staged)
            head = await _run("git", "-C", str(staged), "rev-parse", "--verify", "HEAD^{commit}")
            git_info = (staged / ".git").stat(follow_symlinks=False)
            stage_info = staged.stat(follow_symlinks=False)
            if (head != plan.base_commit or _identity(stage_info) != stage_identity
                    or not stat.S_ISDIR(stage_info.st_mode) or stage_info.st_mode & 0o077
                    or (found.folder.device, found.folder.inode) != stage_identity
                    or not stat.S_ISDIR(git_info.st_mode)
                    or (found.git_folder.device, found.git_folder.inode) != _identity(git_info)):
                raise SetupPrepareError("setup_checkout_changed", "The private clone does not match the approved checkout.")
            _check_mode()
            await _check_repository(plan)
            await _check_branch(plan)
            _verify_path(path.parent, parent_identity)
            _rename_noreplace(staged.name, container_fd, path.name, parent_fd)
            _verify_path(path, stage_identity)
            # Remove only the empty container created by this run, if it is still here.
            if _identity(os.stat(container.name, dir_fd=parent_fd, follow_symlinks=False)) == _identity(info):
                os.rmdir(container.name, dir_fd=parent_fd)
            return found
        finally:
            os.close(container_fd)


async def prepare_setup(plan: SetupPlan) -> ExistingCheckout:
    """Apply the approved preparation only, leaving published work for a new preview after an interruption."""
    try:
        _check_mode()
        plan = SetupPlan.model_validate(plan.model_dump())
        home = factory_home()
        path = _target(plan, home)
        approved = _approved_labels(plan)
        if plan.checkout.clone:
            with _parent_directory(path, home, create=False) as parent_fd:
                if parent_fd is not None:
                    _require_absent(path, parent_fd)
            found = None
        else:
            found = await _checkout_matches(plan, path)
            if found != plan.checkout.existing:
                raise SetupPrepareError("setup_checkout_changed", "The approved checkout identity changed. Preview again.")
        await _check_repository(plan)
        await _check_branch(plan)
        _missing_labels(approved, await _label_names(plan))
        if found is None:
            found = await _clone(plan, path, home)
        _verify_path(path, (found.folder.device, found.folder.inode))
        if await _checkout_matches(plan, path) != found:
            raise SetupPrepareError("setup_checkout_changed", "The prepared checkout changed. Preview again.")
        await _create_labels(plan, approved)
        if await _checkout_matches(plan, path) != found:
            raise SetupPrepareError("setup_checkout_changed", "The prepared checkout changed. Preview again.")
        return found
    except SetupPrepareError as exc:
        code, message = exc.code, str(exc)
    except Exception:
        code = "setup_prepare_failed"
        message = "Preparation could not finish safely. Check the checkout and preview again."
    # Low-level errors can retain arbitrary paths, URLs or subprocess output.
    raise SetupPrepareError(code, message)
