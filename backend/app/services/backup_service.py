"""Service for managing configuration backups."""
import errno
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import shlex
import stat
import subprocess
import tempfile
import zipfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple
from uuid import uuid4

from packaging.requirements import InvalidRequirement, Requirement
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import Backup
from app.models.schemas import (
    BackupAction,
    BackupConfirmation,
    BackupManifest,
    BackupManifestContents,
    BackupMCPServerInfo,
    BackupPluginInfo,
    BackupSkillDependency,
    BackupSkillInfo,
    DependencyInstallRequest,
    DependencyInstallResult,
    DependencyInstallStatus,
    RestoreOptions,
    RestorePlan,
    RestorePlanDependency,
    RestorePlanWarning,
    RestoreResult,
)
from app.utils.path_utils import (
    get_user_home,
    get_claude_user_config_dir,
    get_claude_user_config_file,
    get_claude_user_settings_file,
    get_claude_user_settings_local_file,
    get_claude_user_commands_dir,
    get_claude_user_agents_dir,
    get_claude_user_skills_dir,
    get_claude_user_plugins_dir,
    get_project_claude_dir,
    get_project_mcp_config_file,
    get_project_claude_md_file,
)
from app.services.cli_executor import ProviderCLIExecutor
from app.services.instance_identity import read_factory_instance_id
from app.services.providers import get_provider
from app.services.providers.codex_cli import get_codex_home


# Codebase audit 2026-11-30 (WS-3 CRIT-2): a backup is untrusted input. Its plugin install command used to run through a
# shell, and its member names were joined to the restore target without containment.
_PLUGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._/-]{0,199}$")
_CONFIRMATION_KEY = secrets.token_bytes(32)
_SKILL_PACKAGE_FILES = {"npm": "package.json", "pip": "requirements.txt"}
_NPM_OUTPUTS = {"node_modules": stat.S_ISDIR, "package-lock.json": stat.S_ISREG}


def _plugin_install_argv(command: str) -> Optional[List[str]]:
    """The argv for a plain ``[claude] plugin install <name>``, or None for anything else (it is not run)."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if tokens[:2] == ["plugin", "install"]:
        tokens = ["claude", *tokens]
    if len(tokens) != 4 or tokens[:3] != ["claude", "plugin", "install"] or not _PLUGIN_NAME.match(tokens[3]):
        return None
    return tokens


def _contained_member(target: Path, member: str) -> Optional[Path]:
    """The path that ``member`` restores to, or None when it would land outside ``target``."""
    if not member or "\x00" in member or os.path.isabs(member) or member.startswith(("/", "\\")):
        return None
    base = Path(os.path.realpath(target))
    destination = Path(os.path.realpath(base / member))
    if destination == base or base not in destination.parents:
        return None
    return destination


# The files a backup creates: Claude configuration only (#1739 review, V2 note 1). A restore writes nothing else, so a
# crafted or hand-copied backup cannot plant ~/.bashrc, ~/.ssh/authorized_keys or a project's .git/hooks.
RESTORABLE_FILES = frozenset({".claude.json", ".mcp.json", "CLAUDE.md", "CLAUDE.local.md"})


def _restorable_path(relative: Path) -> bool:
    parts = relative.parts
    return bool(parts) and (str(relative) in RESTORABLE_FILES or (parts[0] == ".claude" and len(parts) > 1))


def _restore_destination(target: Path, member: str) -> Tuple[Optional[Tuple[Path, Path]], str]:
    """Return the validated absolute and relative destination, or a skip reason.

    The allowlist applies to the resolved destination relative to the real target, never to the raw name, so
    ``.claude/../.bashrc`` or a link such as ``~/.claude/up -> ~`` cannot reach a file outside Claude configuration.
    """
    if ".." in Path(member.replace("\\", "/")).parts:
        return None, "its name uses .."
    destination = _contained_member(target, member)
    if destination is None:
        return None, "it would be written outside the restore target"
    base = Path(os.path.realpath(target))
    claude = Path(os.path.realpath(base / ".claude"))
    if Path(member).parts[:1] == (".claude",) and claude != base / ".claude" and base not in claude.parents:
        return None, "~/.claude is a link outside the restore target, so its files are not restored"
    relative = destination.relative_to(base)
    if not _restorable_path(relative):
        return None, "only Claude configuration inside the restore target is restored"
    return (destination, relative), ""


class RestoreRoot:
    """A restore target folder, opened once by walking its authorized real path with no-follow (#1739 V1 review).

    Each component from ``/`` is opened relative to its parent with ``O_NOFOLLOW``, so the handle names exactly the
    real path that was authorized: a root or ancestor swapped for a link refuses the open instead of following it.
    The handle is kept for the whole restore, and every write is made relative to it.
    """

    def __init__(self, authorized: Path, *, from_request: bool):
        # A project root comes from the request: it is walked as given, never re-resolved, so a link anywhere in it
        # fails closed (the folder it names could change between the authorization and this open). The scope
        # user's home is not request input, and some systems keep it behind a link (/home -> /data/home), so it is
        # walked by its real path.
        given = os.path.abspath(os.path.expanduser(os.fspath(authorized)))
        self.path = Path(given if from_request else os.path.realpath(given))
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open("/", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in self.path.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    def close(self) -> None:
        os.close(self.fd)

    def open_regular(self, relative: Path) -> BinaryIO:
        """Open an existing file without following links below this root."""
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("Expected a file path inside the restore root")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.dup(self.fd)
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            return _open_regular_file(fd, relative.name)
        finally:
            os.close(fd)


_ACCESS_ACL = "system.posix_acl_access"


def _read_access_acl_fd(fd: int) -> Optional[bytes]:
    """The open file's POSIX access ACL, or None when it has none or the platform has no ACLs."""
    if not hasattr(os, "getxattr"):
        return None
    try:
        return os.getxattr(fd, _ACCESS_ACL)
    except OSError as exc:
        if exc.errno in (errno.ENODATA, getattr(errno, "ENOATTR", errno.ENODATA), errno.ENOTSUP, errno.EOPNOTSUPP):
            return None
        raise


def _set_access_acl(fd: int, acl: Optional[bytes]) -> None:
    """Give the open file exactly ``acl``: copy it, or remove an inherited one when the old file had none."""
    if not hasattr(os, "setxattr"):
        return
    if acl is not None:
        os.setxattr(fd, _ACCESS_ACL, acl)
        return
    try:
        os.removexattr(fd, _ACCESS_ACL)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, getattr(errno, "ENOATTR", errno.ENODATA), errno.ENOTSUP, errno.EOPNOTSUPP):
            raise


def _write_member(root: RestoreRoot, destination: Path, data: bytes) -> None:
    """Write one restored file through verified directory handles (#1739 review, CodeQL alerts 24 and 25).

    ``destination`` is the checked real path inside ``root``. Each parent folder is created and opened with
    no-follow below the root handle, so a folder swapped for a link after the check is refused. The file is written
    in a private (0700) staging folder next to the target and atomically renamed into place, so an existing file is
    never truncated, a hard link elsewhere is unchanged, and nobody else can open it while its metadata is set. A replacement keeps the existing file's owner, group and ordinary permission bits
    (never setuid, setgid or sticky); when the owner or group cannot be kept, the original stays and the member is
    reported as skipped. A new file is private (0600).
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    relative = destination.relative_to(root.path)
    fd = os.dup(root.fd)
    try:
        for part in relative.parts[:-1]:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, flags | nofollow, dir_fd=fd)
            os.close(fd)
            fd = child
        name = relative.parts[-1]
        # One consistent read of the existing file: open it once with no-follow, then take its stat and its ACL from
        # that handle, so a concurrent save cannot mix two inodes' metadata (#1739 V1 review). A link or a
        # non-regular entry is treated as absent: the new file is private.
        mode, owner, acl = 0o600, None, None
        try:
            old = os.open(name, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0), dir_fd=fd)
        except FileNotFoundError:
            old = None
        except OSError as exc:
            if exc.errno != errno.ELOOP:
                raise
            old = None
        if old is not None:
            try:
                existing = os.fstat(old)
                if stat.S_ISREG(existing.st_mode):
                    mode, owner = existing.st_mode & 0o777, (existing.st_uid, existing.st_gid)
                    acl = _read_access_acl_fd(old)
            finally:
                os.close(old)
        # Stage the replacement inside a private 0700 folder next to the target, so nobody but this process can
        # open it while its owner, group, ACL and mode are set, in any order (#1739 V1 review). Publication stays one
        # atomic rename within the same filesystem; the staging folder is removed afterwards.
        staging = f".synth-city-restore-{os.getpid()}-{os.urandom(4).hex()}"
        os.mkdir(staging, 0o700, dir_fd=fd)  # 0700 masks any ACL inherited from the folder's default
        sfd = os.open(staging, flags | nofollow, dir_fd=fd)
        ours = None  # (device, inode) of the folder, set only once it is proven to be the one just made
        try:
            # Prove the opened folder is the one just made before anything goes into it: a folder renamed in under
            # this name is refused, never changed or written to (#1739 V2 and V1 reviews).
            made = os.fstat(sfd)
            if not (stat.S_ISDIR(made.st_mode) and made.st_uid == os.geteuid() and made.st_mode & 0o077 == 0
                    and made.st_nlink == 2 and not os.listdir(sfd)):
                raise OSError(errno.EEXIST, "the restore staging folder is not the one just created")
            ours = (made.st_dev, made.st_ino)
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600, dir_fd=sfd)
            try:
                with os.fdopen(out, "wb") as handle:
                    if owner is not None:
                        current = os.fstat(handle.fileno())
                        if (current.st_uid, current.st_gid) != owner:
                            os.fchown(handle.fileno(), *owner)
                    _set_access_acl(handle.fileno(), acl)
                    os.fchmod(handle.fileno(), mode)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, name, src_dir_fd=sfd, dst_dir_fd=fd)
            except BaseException:
                try:
                    os.unlink(name, dir_fd=sfd)
                except OSError:
                    pass
                raise
        finally:
            try:
                current = os.stat(staging, dir_fd=fd, follow_symlinks=False)
                # Only a folder proven ours, still under that name: a refused folder is never removed (#1739 review).
                if ours is not None and (current.st_dev, current.st_ino) == ours:
                    os.rmdir(staging, dir_fd=fd)
            except OSError:
                pass
            os.close(sfd)
    finally:
        os.close(fd)


CODEX_RESTORE_REFUSAL_MESSAGE = (
    "Codex backups are export-only; automatic restore is not supported because "
    "exports intentionally exclude auth, history, cache, and local SQLite state."
)
SENSITIVE_KEY_PATTERN = re.compile(r"(token|secret|password|credential|api[_-]?key|auth|cookie|session)", re.I)
SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"(?P<key>[A-Za-z0-9_.-]*(?:token|secret|password|credential|api[_-]?key|auth|cookie|session)[A-Za-z0-9_.-]*)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<value>[^\s,;]+)",
    re.I,
)
SENSITIVE_TOML_ASSIGNMENT_PATTERN = re.compile(
    r"(?im)^"
    r"(?P<prefix>\s*[A-Za-z0-9_.-]*(?:token|secret|password|credential|api[_-]?key|auth|cookie|session)"
    r"[A-Za-z0-9_.-]*\s*=\s*)"
    r"(?P<value>.+?)"
    r"(?P<suffix>\s*(?:#.*)?)$"
)


def get_backup_storage_dir() -> Path:
    """Get the backup storage directory."""
    # The controller's own data: never follows the harness scope.
    backup_dir = Path.home() / ".albiex-synth-city" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


def _file_digest(file: BinaryIO) -> str:
    file.seek(0)
    digest = hashlib.file_digest(file, "sha256").hexdigest()
    file.seek(0)
    return digest


def _archive_snapshot(file: BinaryIO) -> Tuple[int, int, int]:
    stat_result = os.fstat(file.fileno())
    return stat_result.st_size, stat_result.st_mtime_ns, stat_result.st_ctime_ns


def _open_regular_file(parent_fd: int, name: str) -> BinaryIO:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _skill_inventory(skill_path: Path, *, after_npm: bool = False) -> Dict[str, str]:
    """Hash the files in the exact directory the installer will use."""
    inventory = {}
    pending: Dict[Path, Optional[Tuple[int, int]]] = {Path("."): None}
    root = RestoreRoot(skill_path, from_request=True)

    def reject_walk_error(error: OSError) -> None:
        raise error

    try:
        for directory, children, names, fd in os.fwalk(
            ".", dir_fd=root.fd, follow_symlinks=False, onerror=reject_walk_error,
        ):
            relative = Path(directory)
            expected_directory = pending.pop(relative, ())
            current = os.fstat(fd)
            if expected_directory is not None and expected_directory != (current.st_dev, current.st_ino):
                raise ValueError("A skill directory changed during review")
            if after_npm and relative == Path("."):
                for name, expected_type in _NPM_OUTPUTS.items():
                    try:
                        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                    except FileNotFoundError:
                        continue
                    if not expected_type(mode):
                        raise ValueError("An npm output is not the expected file type")
                children[:] = [child for child in children if child not in _NPM_OUTPUTS]
                names = [name for name in names if name not in _NPM_OUTPUTS]
            for child in children:
                child_stat = os.stat(child, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(child_stat.st_mode):
                    raise OSError(errno.ELOOP, "The skill folder contains a symbolic link")
                if not stat.S_ISDIR(child_stat.st_mode):
                    raise ValueError("A skill directory changed during review")
                pending[relative / child] = (child_stat.st_dev, child_stat.st_ino)
            for name in names:
                with _open_regular_file(fd, name) as file:
                    before = _archive_snapshot(file)
                    digest = _file_digest(file)
                    if before != _archive_snapshot(file):
                        raise ValueError("A dependency file changed during review")
                inventory[(relative / name).as_posix()] = digest
            if current.st_mtime_ns != os.fstat(fd).st_mtime_ns:
                raise ValueError("The skill directory changed during review")
        # A directory can disappear or be skipped after it was listed.
        if pending:
            raise ValueError("A skill directory could not be reviewed")
    finally:
        root.close()
    return inventory


def _inventory_digest(inventory: Dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def _standalone_pip_requirements(skill_path: Path, reviewed_digest: str) -> bytes:
    """Return reviewed index requirements that can run outside the skill directory."""
    root = RestoreRoot(skill_path, from_request=True)
    try:
        with root.open_regular(Path("requirements.txt")) as file:
            data = file.read()
    finally:
        root.close()
    if hashlib.sha256(data).hexdigest() != reviewed_digest:
        raise ValueError("The pip requirements changed during review")

    requirements = []
    try:
        for line in data.decode("utf-8-sig").split("\n"):
            requirement = re.split(r"\s+#", line.strip(), maxsplit=1)[0].strip()
            if not requirement or requirement.startswith("#"):
                continue
            parsed = Requirement(requirement)
            if "\\" in requirement or "${" in requirement or parsed.url is not None:
                raise ValueError("Expected index requirements")
            requirements.append(str(parsed))
    except (InvalidRequirement, UnicodeError) as exc:
        raise ValueError("The pip inputs depend on files outside the reviewed requirements") from exc
    return "".join(f"{requirement}\n" for requirement in requirements).encode()


def _confirmation(
    action: str, backup_id: int, digest: str, selection: List[Any], actions: List[BackupAction],
) -> BackupConfirmation:
    data = json.dumps([action, backup_id, digest, selection], sort_keys=True).encode()
    token = hmac.new(_CONFIRMATION_KEY, data, hashlib.sha256).hexdigest()
    return BackupConfirmation(token=token, actions=actions)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in configuration")
        result[key] = value
    return result


def _read_configuration(data: bytes) -> Dict[str, Any]:
    config = json.loads(data, object_pairs_hook=_unique_json_object)
    if not isinstance(config, dict):
        raise ValueError("Expected a configuration object")
    return config


def _config_entries(value: Any) -> List[Any]:
    return value if isinstance(value, list) else [value]


def _command_with_args(entry: Dict[str, Any]) -> Optional[str]:
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    args = entry.get("args")
    if isinstance(args, list) and args and all(isinstance(arg, str) for arg in args):
        return shlex.join([command, *args])
    return command


def _configuration_actions(
    relative: Path, config: Dict[str, Any], *, bare_mcp: bool = False,
) -> List[BackupAction]:
    actions = []
    documents = [config]
    projects = config.get("projects")
    if relative.name.lower() == ".claude.json" and isinstance(projects, dict):
        documents.extend(project for project in projects.values() if isinstance(project, dict))
    for document in documents:
        hooks = [document.get("hooks")]
        while hooks:
            entry = hooks.pop()
            if isinstance(entry, dict):
                command = _command_with_args(entry)
                if command:
                    actions.append(BackupAction(kind="hook", name=str(relative), command=command))
                hooks.extend(reversed(list(entry.values())))
            elif isinstance(entry, list):
                hooks.extend(reversed(entry))

        servers = document.get("mcpServers")
        if servers is None and (bare_mcp or relative.name.lower() == ".mcp.json"):
            servers = document
        for entries in _config_entries(servers):
            if not isinstance(entries, dict):
                continue
            for name, server in entries.items():
                command = _command_with_args(server) if isinstance(server, dict) else None
                if command:
                    actions.append(BackupAction(kind="mcp", name=f"{relative} · {name}", command=command))
    return actions


def _is_command_configuration(relative: Path) -> bool:
    relative = Path(relative.as_posix().lower())
    return relative.as_posix() in {
        ".claude.json", ".mcp.json", ".claude/settings.json", ".claude/settings.local.json",
    } or (relative.parts[:2] == (".claude", "plugins")
          and relative.name in {".mcp.json", "hooks.json", "plugin.json"})


def _plugin_config_reference(value: str) -> Path:
    reference = Path(value)
    if (not value.startswith("./") or ".." in reference.parts or "\\" in value
            or reference.suffix.lower() != ".json"):
        raise ValueError("Expected a JSON configuration path inside the plugin")
    return reference


def _read_installed_manifest(root: RestoreRoot, relative: Path) -> Optional[bytes]:
    try:
        with root.open_regular(relative) as file:
            before = _archive_snapshot(file)
            data = file.read()
            if before != _archive_snapshot(file):
                raise ValueError("The installed plugin manifest changed during review")
            return data
    except FileNotFoundError:
        return None


def _review_plugin_references(
    archive: zipfile.ZipFile,
    document: Dict[str, Any],
    relative: Path,
    target: Path,
    selected_targets: Dict[Path, List[zipfile.ZipInfo]],
    reviewed: Dict[zipfile.ZipInfo, bytes],
    direct_sources: set[zipfile.ZipInfo],
    installed_root: Optional[RestoreRoot] = None,
) -> List[BackupAction]:
    actions = []
    plugin_root = target.parent
    plugin_relative = relative.parent
    if plugin_root.name.lower() == ".claude-plugin":
        plugin_root = plugin_root.parent
    if plugin_relative.name.lower() == ".claude-plugin":
        plugin_relative = plugin_relative.parent
    for field in ("hooks", "mcpServers"):
        for entry in _config_entries(document.get(field)):
            if not isinstance(entry, str):
                continue
            # An installed plugin may also reference an unchanged remote bundle.
            if installed_root is not None and field == "mcpServers" and entry.startswith("https://"):
                continue
            source_target = plugin_root / Path(entry)
            sources = selected_targets.get(source_target, [])
            if installed_root is not None and not sources:
                # Check that an apparently unchanged reference cannot alias a selected destination.
                reference = Path(entry)
                if not entry.startswith("./") or ".." in reference.parts or "\\" in entry:
                    raise ValueError("The installed plugin configuration path could not be verified")
                try:
                    with installed_root.open_regular(source_target.relative_to(installed_root.path)):
                        pass
                except FileNotFoundError:
                    pass
                continue
            reference = _plugin_config_reference(entry)
            if len(sources) != 1:
                raise ValueError("Select the plugin's referenced JSON file along with the manifest")
            source = sources[0]
            source_data = archive.read(source)
            reviewed[source] = source_data
            source_document = _read_configuration(source_data)
            if field == "hooks" and not isinstance(source_document.get("hooks"), dict):
                raise ValueError("Expected a hooks configuration object")
            if field == "mcpServers" and not isinstance(source_document.get("mcpServers", source_document), dict):
                raise ValueError("Expected an MCP server configuration object")
            if source in direct_sources and (field == "hooks" or reference.name.lower() == ".mcp.json"):
                continue
            actions.extend(_configuration_actions(
                plugin_relative / reference, source_document, bare_mcp=field == "mcpServers",
            ))
    return actions


def _review_restore_commands(
    archive: zipfile.ZipFile,
    config_sources: List[Tuple[zipfile.ZipInfo, Path, Path]],
    selected_targets: Dict[Path, List[zipfile.ZipInfo]],
    verified: bool,
    installed_manifests: Dict[Tuple[RestoreRoot, Path], Optional[bytes]],
) -> Tuple[Dict[zipfile.ZipInfo, bytes], List[BackupAction]]:
    reviewed = {}
    actions = []
    direct_sources = {info for info, _, _ in config_sources}
    for info, target, relative in config_sources:
        try:
            data = archive.read(info)
            reviewed[info] = data
            if verified:
                continue
            document = _read_configuration(data)
            actions.extend(_configuration_actions(relative, document))
            if relative.name.lower() == "plugin.json":
                actions.extend(_review_plugin_references(
                    archive, document, relative, target, selected_targets, reviewed, direct_sources,
                ))
        except (ValueError, RecursionError, zipfile.BadZipFile, RuntimeError) as exc:
            raise ValueError(f"The configuration in {info.filename!r} could not be reviewed.") from exc
    for (root, relative), data in installed_manifests.items():
        if data is None:
            continue
        try:
            actions.extend(_review_plugin_references(
                archive, _read_configuration(data), relative, root.path / relative,
                selected_targets, reviewed, direct_sources, installed_root=root,
            ))
        except (OSError, ValueError, RecursionError, zipfile.BadZipFile, RuntimeError) as exc:
            raise ValueError(f"The configuration referenced by {str(relative)!r} could not be reviewed.") from exc
    unique_actions = {(action.kind, action.name, action.command): action for action in actions}
    return reviewed, list(unique_actions.values())


def _get_current_platform() -> str:
    """Get current platform identifier."""
    system = platform.system().lower()
    if system == "darwin":
        return "darwin"
    elif system == "windows":
        return "win32"
    return "linux"


def _get_claude_code_version() -> Optional[str]:
    """Try to get Claude Code version."""
    try:
        result = subprocess.run(
            ["claude", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return None


class BackupService:
    """Service for managing configuration backups."""

    def __init__(self, db: AsyncSession, codex_home: Optional[Path] = None):
        self.db = db
        self.codex_home = codex_home or get_codex_home()

    async def _provenance_dir(self) -> Path:
        # Two factory instances can share a home. Keep their proofs separate and outside the archives.
        instance_id = await read_factory_instance_id(self.db)
        return get_backup_storage_dir().parent / "backup-provenance" / instance_id.hex

    def _get_user_config_paths(self) -> List[Path]:
        """Get all user-level configuration paths."""
        paths = []

        # Main config files
        for path_fn in [
            get_claude_user_config_file,
            get_claude_user_settings_file,
            get_claude_user_settings_local_file,
        ]:
            path = path_fn()
            if path.exists():
                paths.append(path)

        # Directories
        for dir_fn in [
            get_claude_user_commands_dir,
            get_claude_user_agents_dir,
            get_claude_user_skills_dir,
            get_claude_user_plugins_dir,
        ]:
            dir_path = dir_fn()
            if dir_path.exists():
                for file_path in dir_path.rglob("*"):
                    if file_path.is_file():
                        paths.append(file_path)

        return paths

    def _get_project_config_paths(self, project_path: str) -> List[Path]:
        """Get all project-level configuration paths."""
        paths = []

        # .claude directory
        claude_dir = get_project_claude_dir(project_path)
        if claude_dir.exists():
            for file_path in claude_dir.rglob("*"):
                if file_path.is_file():
                    paths.append(file_path)

        # .mcp.json
        mcp_file = get_project_mcp_config_file(project_path)
        if mcp_file.exists():
            paths.append(mcp_file)

        # CLAUDE.md
        claude_md = get_project_claude_md_file(project_path)
        if claude_md.exists():
            paths.append(claude_md)

        return paths

    def _get_codex_config_paths(self) -> List[Path]:
        """Get safe Codex configuration files for export-only backups."""
        paths: List[Path] = []
        config_file = self.codex_home / "config.toml"
        if config_file.exists() and config_file.is_file():
            paths.append(config_file)

        if self.codex_home.exists():
            for profile in sorted(self.codex_home.glob("*.config.toml")):
                if profile.is_file():
                    paths.append(profile)

            rules_dir = self.codex_home / "rules"
            if rules_dir.exists():
                for rule in sorted(rules_dir.glob("*.rules")):
                    if rule.is_file():
                        paths.append(rule)

        return paths

    def _get_codex_backup_policy(self) -> Dict[str, Any]:
        """Return the Codex export/restore policy used in manifests and status."""
        try:
            provider_policy = get_provider("codex-cli").get_backup_policy()
        except Exception:
            provider_policy = None
        return dict(provider_policy or {
            "provider": "codex-cli",
            "export_supported": True,
            "automatic_restore_supported": False,
            "restore_mode": "manual_review",
            "included": [
                "config.toml with secret-like assignments redacted",
                "*.config.toml profile files with secret-like assignments redacted",
                "rules/*.rules files with secret-like assignments redacted",
                "redacted provider inventory metadata",
            ],
            "excluded": [
                "auth.json",
                "history.jsonl",
                "models_cache.json",
                "*.sqlite and related SQLite sidecar files",
                "raw cache payloads and prompt text",
            ],
            "restore_refusal_reasons": [
                "Codex auth, history, cache, and local state are intentionally excluded from exports.",
                "Automatic restore could overwrite active Codex state without a stable provider-owned restore API.",
            ],
        })

    def _redact_value(self, value: Any, parent_key: str = "") -> Any:
        """Redact sensitive values from generated backup metadata."""
        if value is None:
            return None
        if isinstance(value, dict):
            return {
                key: "[redacted]" if SENSITIVE_KEY_PATTERN.search(key) or SENSITIVE_KEY_PATTERN.search(parent_key)
                else self._redact_value(child, key)
                for key, child in value.items()
            }
        if isinstance(value, list):
            return [self._redact_value(item, parent_key) for item in value]
        if SENSITIVE_KEY_PATTERN.search(parent_key):
            return "[redacted]"
        if isinstance(value, str):
            return SENSITIVE_ASSIGNMENT_PATTERN.sub(r"\g<key>\g<sep>[redacted]", value)
        return value

    def _redact_text_content(self, content: str) -> str:
        """Redact obvious secret assignments in text files before exporting."""
        redacted = SENSITIVE_TOML_ASSIGNMENT_PATTERN.sub(
            lambda match: f'{match.group("prefix")}"[redacted]"{match.group("suffix")}',
            content,
        )
        return SENSITIVE_ASSIGNMENT_PATTERN.sub(r'\g<key>\g<sep>"[redacted]"', redacted)

    def _read_redacted_file(self, path: Path) -> str:
        try:
            return self._redact_text_content(path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            return self._redact_text_content(path.read_text(errors="replace"))

    def _get_codex_provider_inventory(self, paths: List[Path]) -> Dict[str, Any]:
        """Collect safe provider metadata for Codex export manifests."""
        inventory: Dict[str, Any] = {
            "provider": "codex-cli",
            "codex_home": str(self.codex_home),
            "backup_policy": self._get_codex_backup_policy(),
            "files": [
                {
                    "path": str(path),
                    "scope": (
                        "user" if path.name == "config.toml"
                        else "rules" if path.suffix == ".rules"
                        else "profile"
                    ),
                }
                for path in paths
            ],
        }

        try:
            executor = ProviderCLIExecutor("codex-cli")
            if not executor.binary_path:
                inventory["cli"] = {"installed": False}
                return inventory
        except Exception as exc:
            inventory["cli"] = {"installed": False, "error": str(exc)}
            return inventory

        inventory["cli"] = {"installed": True, "binary_path": executor.binary_path}

        mcp_result = executor.execute("mcp", ["list", "--json"], timeout=30)
        mcp_inventory: Dict[str, Any] = {
            "exit_code": mcp_result.exit_code,
            "stderr": self._redact_value(mcp_result.stderr),
        }
        if mcp_result.stdout.strip():
            try:
                mcp_inventory["servers"] = self._redact_value(json.loads(mcp_result.stdout))
            except json.JSONDecodeError as exc:
                mcp_inventory["parse_error"] = str(exc)
                mcp_inventory["raw_stdout"] = self._redact_value(mcp_result.stdout)
        inventory["mcp"] = mcp_inventory

        plugin_result = executor.execute("plugin", ["list"], timeout=30)
        inventory["plugins"] = {
            "exit_code": plugin_result.exit_code,
            "stderr": self._redact_value(plugin_result.stderr),
            "raw_stdout": self._redact_value(plugin_result.stdout),
        }

        return self._redact_value(inventory)

    def _detect_skill_dependencies(self, skill_path: Path) -> BackupSkillInfo:
        """Detect dependencies in a skill directory."""
        skill_name = skill_path.name
        info = BackupSkillInfo(
            name=skill_name,
            path=str(skill_path),
        )

        # Check for package.json
        package_json = skill_path / "package.json"
        if package_json.exists():
            info.has_package_json = True
            try:
                with open(package_json) as f:
                    pkg = json.load(f)
                    deps = pkg.get("dependencies", {})
                    dev_deps = pkg.get("devDependencies", {})
                    for name, version in {**deps, **dev_deps}.items():
                        info.dependencies.append(
                            BackupSkillDependency(kind="npm", name=name, version=version)
                        )
            except Exception:
                pass

        # Check for requirements.txt
        requirements_txt = skill_path / "requirements.txt"
        if requirements_txt.exists():
            info.has_requirements_txt = True
            try:
                with open(requirements_txt) as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#"):
                            # Parse package==version or package>=version
                            for sep in ["==", ">=", "<=", "~=", "!="]:
                                if sep in line:
                                    name, version = line.split(sep, 1)
                                    info.dependencies.append(
                                        BackupSkillDependency(
                                            kind="pip", name=name.strip(), version=version.strip()
                                        )
                                    )
                                    break
                            else:
                                info.dependencies.append(
                                    BackupSkillDependency(kind="pip", name=line)
                                )
            except Exception:
                pass

        # Check for install.sh
        install_sh = skill_path / "install.sh"
        if install_sh.exists():
            info.has_install_script = True

        return info

    def _get_plugin_install_info(self, plugin_name: str, plugin_path: Path) -> BackupPluginInfo:
        """Get plugin install information from plugin metadata."""
        info = BackupPluginInfo(name=plugin_name)

        # Try to read plugin manifest
        manifest_path = plugin_path / "manifest.json"
        if manifest_path.exists():
            try:
                with open(manifest_path) as f:
                    manifest = json.load(f)
                    info.version = manifest.get("version")
                    info.source = manifest.get("source")
            except Exception:
                pass

        # Check for .source file that claude creates
        source_file = plugin_path / ".source"
        if source_file.exists():
            try:
                with open(source_file) as f:
                    source_data = json.load(f)
                    info.marketplace = source_data.get("marketplace")
                    info.install_command = source_data.get("install_command")
            except Exception:
                pass

        return info

    def _detect_mcp_server_info(
        self, name: str, config: Dict[str, Any], scope: str
    ) -> BackupMCPServerInfo:
        """Extract MCP server info from config."""
        server_type = "stdio"
        if "url" in config:
            server_type = "sse" if "sse" in config.get("url", "").lower() else "http"

        info = BackupMCPServerInfo(
            name=name,
            type=server_type,
            scope=scope,
            command=config.get("command"),
            args=config.get("args"),
            url=config.get("url"),
        )

        # Check if it's an npx command that might need npm install
        if info.command and info.command.startswith("npx"):
            info.requires_npm_install = True

        return info

    def _generate_manifest(
        self,
        paths: List[Path],
        scope: str,
        extra_files: Optional[Dict[str, str]] = None,
        provider_inventory: Optional[Dict[str, Any]] = None,
    ) -> BackupManifest:
        """Generate a backup manifest with all dependency information."""
        contents = BackupManifestContents()

        # Track files
        home = get_user_home()
        for path in paths:
            try:
                rel_path = str(path.relative_to(home))
            except ValueError:
                rel_path = str(path)
            contents.files.append(rel_path)
        if extra_files:
            contents.files.extend(extra_files.keys())
        if provider_inventory:
            contents.provider_inventory = provider_inventory
            contents.backup_policy = provider_inventory.get("backup_policy", {})

        # Detect skills
        if scope != "codex":
            skills_dir = get_claude_user_skills_dir()
            if skills_dir.exists():
                for skill_path in skills_dir.iterdir():
                    if skill_path.is_dir():
                        skill_info = self._detect_skill_dependencies(skill_path)
                        contents.skills.append(skill_info)

            # Detect plugins
            plugins_dir = get_claude_user_plugins_dir()
            if plugins_dir.exists():
                for plugin_path in plugins_dir.iterdir():
                    if plugin_path.is_dir():
                        plugin_info = self._get_plugin_install_info(plugin_path.name, plugin_path)
                        contents.plugins.append(plugin_info)

            # Detect MCP servers from user config
            config_file = get_claude_user_config_file()
            if config_file.exists():
                try:
                    with open(config_file) as f:
                        config = json.load(f)
                        mcp_servers = config.get("mcpServers", {})
                        for name, srv_config in mcp_servers.items():
                            mcp_info = self._detect_mcp_server_info(name, srv_config, "user")
                            contents.mcp_servers.append(mcp_info)
                except Exception:
                    pass

            # Detect agents
            agents_dir = get_claude_user_agents_dir()
            if agents_dir.exists():
                for agent_file in agents_dir.glob("*.md"):
                    contents.agents.append(agent_file.stem)

            # Detect commands
            commands_dir = get_claude_user_commands_dir()
            if commands_dir.exists():
                for cmd_file in commands_dir.rglob("*.md"):
                    try:
                        rel = cmd_file.relative_to(commands_dir)
                        contents.commands.append(str(rel).replace(".md", ""))
                    except ValueError:
                        contents.commands.append(cmd_file.stem)

        manifest = BackupManifest(
            created_at=datetime.utcnow().isoformat(),
            claude_code_version=None if scope == "codex" else _get_claude_code_version(),
            platform=_get_current_platform(),
            scope=scope,
            contents=contents,
        )

        return manifest

    def _create_archive(
        self,
        name: str,
        paths: List[Path],
        scope: str,
        base_path: Optional[Path] = None,
        extra_files: Optional[Dict[str, str]] = None,
        file_overrides: Optional[Dict[Path, str]] = None,
        provider_inventory: Optional[Dict[str, Any]] = None,
        project_home_relative: Optional[str] = None,
        provenance_dir: Optional[Path] = None,
    ) -> Tuple[Path, int, BackupManifest]:
        """
        Create a zip archive from the given paths.

        Args:
            name: Backup name
            paths: List of file paths to include
            scope: Backup scope
            base_path: Base path for relative paths in archive

        Returns:
            Tuple of (archive_path, size_bytes, manifest)
        """
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = name.replace("/", "_").replace("\\", "_")
        archive_name = f"{filename}_{timestamp}_{uuid4().hex}.zip"
        archive_path = get_backup_storage_dir() / archive_name

        # Generate manifest
        manifest = self._generate_manifest(paths, scope, extra_files, provider_inventory)
        if project_home_relative:
            # #1739 review: a full backup records where its project files sit, so restore can route them.
            manifest.contents.backup_policy["full_project_home_relative"] = project_home_relative

        with archive_path.open("x+b") as file:
            self._write_archive(file, paths, base_path, manifest, extra_files, file_overrides)
            size_bytes = file.tell()
            if provenance_dir is not None:
                proof = provenance_dir / _file_digest(file)
                proof.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    proof.touch(mode=0o600, exist_ok=False)
                except FileExistsError:
                    pass
        return archive_path, size_bytes, manifest

    @staticmethod
    def _write_archive(
        file: BinaryIO,
        paths: List[Path],
        base_path: Optional[Path],
        manifest: BackupManifest,
        extra_files: Optional[Dict[str, str]],
        file_overrides: Optional[Dict[Path, str]],
    ) -> None:
        with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as zf:
            # Add manifest.json first
            zf.writestr("manifest.json", manifest.model_dump_json(indent=2))
            for arcname, content in (extra_files or {}).items():
                zf.writestr(arcname, content)

            for file_path in paths:
                if base_path:
                    try:
                        arcname = str(file_path.relative_to(base_path))
                    except ValueError:
                        arcname = str(file_path)
                else:
                    # Use path relative to home for user configs
                    try:
                        arcname = str(file_path.relative_to(get_user_home()))
                    except ValueError:
                        arcname = str(file_path)

                if file_overrides and file_path in file_overrides:
                    zf.writestr(arcname, file_overrides[file_path])
                else:
                    zf.write(file_path, arcname)

    async def create_backup(
        self,
        name: str,
        scope: str,
        project_path: Optional[str] = None,
        description: Optional[str] = None,
        project_id: Optional[int] = None,
    ) -> Tuple[Backup, BackupManifest]:
        """
        Create a new backup.

        Args:
            name: Backup name
            scope: Scope ("full", "user", "project")
            project_path: Project path for project/full scope
            description: Optional description
            project_id: Optional project ID reference

        Returns:
            Tuple of (Backup record, BackupManifest)
        """
        paths = []
        extra_files: Dict[str, str] = {}
        file_overrides: Dict[Path, str] = {}
        provider_inventory: Optional[Dict[str, Any]] = None

        if scope in ["full", "user"]:
            paths.extend(self._get_user_config_paths())

        if scope in ["full", "project"] and project_path:
            paths.extend(self._get_project_config_paths(project_path))

        if scope == "codex":
            paths.extend(self._get_codex_config_paths())
            provider_inventory = self._get_codex_provider_inventory(paths)
            inventory_arcname = str(
                (self.codex_home / "provider-inventory.json").relative_to(self.codex_home.parent)
            )
            extra_files[inventory_arcname] = json.dumps(
                provider_inventory,
                indent=2,
                sort_keys=True,
            )
            file_overrides = {
                path: self._read_redacted_file(path)
                for path in paths
            }

        if not paths:
            raise ValueError("No configuration files found to backup")

        # Determine base path for relative paths
        base_path = None
        if scope == "project" and project_path:
            base_path = Path(project_path)
        elif scope == "codex":
            base_path = self.codex_home.parent

        provenance_dir = await self._provenance_dir() if scope in {"user", "project", "full"} else None
        archive_path, size_bytes, manifest = self._create_archive(
            name,
            paths,
            scope,
            base_path,
            extra_files=extra_files,
            file_overrides=file_overrides,
            provider_inventory=provider_inventory,
            project_home_relative=self._project_home_relative(scope, project_path),
            provenance_dir=provenance_dir,
        )

        backup = Backup(
            name=name,
            description=description,
            file_path=str(archive_path),
            scope=scope,
            project_id=project_id,
            size_bytes=size_bytes,
        )

        self.db.add(backup)
        await self.db.commit()
        await self.db.refresh(backup)

        return backup, manifest

    async def list_backups(self) -> List[Backup]:
        """List all backups."""
        result = await self.db.execute(
            select(Backup).order_by(Backup.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_backup(self, backup_id: int) -> Optional[Backup]:
        """Get a backup by ID."""
        result = await self.db.execute(select(Backup).where(Backup.id == backup_id))
        return result.scalar_one_or_none()

    async def delete_backup(self, backup_id: int) -> bool:
        """
        Delete a backup.

        Args:
            backup_id: Backup ID

        Returns:
            True if deleted, False if not found
        """
        backup = await self.get_backup(backup_id)
        if not backup:
            return False

        # Delete the archive file
        archive_path = Path(backup.file_path)
        if archive_path.exists():
            archive_path.unlink()

        # Delete the database record
        await self.db.delete(backup)
        await self.db.commit()

        return True

    def get_manifest_from_backup(self, file_path: str) -> Optional[BackupManifest]:
        """Extract manifest from a backup zip file."""
        archive_path = Path(file_path)
        if not archive_path.exists():
            return None

        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                return self._archive_manifest(zf)
        except Exception:
            return None

    @staticmethod
    def _archive_manifest(archive: zipfile.ZipFile) -> Optional[BackupManifest]:
        try:
            return BackupManifest.model_validate_json(archive.read("manifest.json"))
        except (KeyError, ValueError, zipfile.BadZipFile):
            return None

    async def get_restore_plan(
        self, backup_id: int, project_path: Optional[str] = None
    ) -> Optional[RestorePlan]:
        """
        Analyze a backup and generate a restore plan.

        Args:
            backup_id: Backup ID
            project_path: Target project path

        Returns:
            RestorePlan or None if backup not found
        """
        backup = await self.get_backup(backup_id)
        if not backup:
            return None

        archive_path = Path(backup.file_path)
        if not archive_path.exists():
            return None

        current_platform = _get_current_platform()
        manifest = self.get_manifest_from_backup(backup.file_path)

        plan = RestorePlan(
            backup_id=backup.id,
            backup_name=backup.name,
            created_at=backup.created_at.isoformat(),
            scope=backup.scope,
            platform_current=current_platform,
            platform_backup=manifest.platform if manifest else "unknown",
            platform_compatible=True,
        )
        if backup.scope == "codex":
            policy = self._get_codex_backup_policy()
            plan.warnings.append(
                RestorePlanWarning(
                    type="unsupported_restore",
                    message=CODEX_RESTORE_REFUSAL_MESSAGE,
                    severity="error",
                )
            )
            for reason in policy.get("restore_refusal_reasons", []):
                plan.manual_steps.append(reason)
            plan.manual_steps.append(
                "Download and review the redacted Codex export before manually copying files into CODEX_HOME."
            )

        # #1739 review: say up front when a requested project portion cannot be restored.
        if backup.scope == "project" and not project_path:
            plan.warnings.append(RestorePlanWarning(
                type="project_required", severity="error",
                message="Choose a registered project: a project backup restores only into a chosen project."))
        elif backup.scope == "full" and not project_path:
            plan.warnings.append(RestorePlanWarning(
                type="project_required", severity="warning",
                message="Choose a registered project to restore this backup's project files; "
                        "without one, only the user configuration is restored."))
        elif backup.scope == "full" and not self._full_backup_project_prefix(backup.scope, manifest):
            plan.warnings.append(RestorePlanWarning(
                type="project_unknown", severity="warning",
                message="This full backup does not record its project, so its project files are not restored."))

        # Check platform compatibility
        if manifest and manifest.platform != current_platform:
            plan.platform_compatible = False
            plan.warnings.append(
                RestorePlanWarning(
                    type="platform",
                    message=f"Backup was created on {manifest.platform}, current platform is {current_platform}. Some paths or scripts may not work correctly.",
                    severity="warning",
                )
            )

        # Get files list
        with zipfile.ZipFile(archive_path, "r") as zf:
            plan.files_to_restore = [
                f for f in zf.namelist() if f != "manifest.json"
            ]

        if manifest:
            plan.skills_to_restore = manifest.contents.skills
            plan.plugins_to_restore = manifest.contents.plugins
            plan.mcp_servers_to_restore = manifest.contents.mcp_servers

            # Collect dependencies
            for skill in manifest.contents.skills:
                for dep in skill.dependencies:
                    plan.dependencies.append(
                        RestorePlanDependency(
                            kind=dep.kind,
                            name=dep.name,
                            version=dep.version,
                            source=f"skill:{skill.name}",
                        )
                    )
                if skill.has_install_script:
                    plan.manual_steps.append(
                        f"Run install.sh for skill '{skill.name}'"
                    )

            for plugin in manifest.contents.plugins:
                if plugin.install_command:
                    plan.dependencies.append(
                        RestorePlanDependency(
                            kind="plugin",
                            name=plugin.name,
                            source=plugin.marketplace,
                            install_command=plugin.install_command,
                        )
                    )
                elif plugin.source:
                    plan.manual_steps.append(
                        f"Reinstall plugin '{plugin.name}' from {plugin.source or 'marketplace'}"
                    )

            for mcp in manifest.contents.mcp_servers:
                if mcp.requires_npm_install:
                    # Extract package name from npx command
                    if mcp.args:
                        pkg_name = mcp.args[0] if mcp.args else mcp.name
                    else:
                        pkg_name = mcp.name
                    plan.dependencies.append(
                        RestorePlanDependency(
                            kind="mcp_npm",
                            name=pkg_name,
                            source=f"mcp:{mcp.name}",
                        )
                    )

            plan.has_dependencies = len(plan.dependencies) > 0

        return plan

    async def validate_backup(self, backup_id: int) -> Tuple[bool, List[str]]:
        """
        Validate a backup before restore.

        Args:
            backup_id: Backup ID

        Returns:
            Tuple of (is_valid, list of issues)
        """
        backup = await self.get_backup(backup_id)
        issues = []

        if not backup:
            return False, ["Backup not found"]

        archive_path = Path(backup.file_path)
        if not archive_path.exists():
            return False, ["Backup file not found on disk"]

        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                # Test archive integrity
                bad_file = zf.testzip()
                if bad_file:
                    issues.append(f"Corrupted file in archive: {bad_file}")

                # Check for manifest
                if "manifest.json" not in zf.namelist():
                    issues.append("Backup is missing manifest.json (older format)")
        except zipfile.BadZipFile:
            return False, ["Backup file is corrupted"]

        return len(issues) == 0, issues

    def _install_skill_dependencies(self, skill_path: Path, managers: Dict[str, Dict[str, str]]) -> Tuple[bool, str]:
        """
        Install dependencies for a skill.

        Args:
            skill_path: Path to skill directory
            managers: Selected package managers and their reviewed file inventory

        Returns:
            Tuple of (success, log output)
        """
        logs = []
        success = True
        npm_completed = False

        commands = {"npm": ["npm", "install"], "pip": ["pip", "install", "-r", "requirements.txt"]}
        for kind, reviewed in managers.items():
            argv = commands[kind]
            try:
                with ExitStack() as stack:
                    cwd = skill_path
                    try:
                        current = _skill_inventory(skill_path)
                    except (OSError, ValueError, RecursionError):
                        if kind != "pip" or not npm_completed:
                            raise
                        current = None
                    if current != reviewed:
                        if kind != "pip" or not npm_completed:
                            raise ValueError("The dependency inputs changed. Review them again.")
                        approved_inputs = {
                            name: digest for name, digest in reviewed.items()
                            if name.split("/", 1)[0] not in _NPM_OUTPUTS
                        }
                        if _skill_inventory(skill_path, after_npm=True) != approved_inputs:
                            raise ValueError("The dependency inputs changed. Review them again.")
                        # The changed npm outputs are not part of this pip run's working directory.
                        requirements = _standalone_pip_requirements(skill_path, reviewed["requirements.txt"])
                        cwd = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="synth-city-pip-")))
                        (cwd / "requirements.txt").write_bytes(requirements)
                    result = subprocess.run(
                        argv,
                        cwd=str(cwd),
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                logs.append(f"{kind} install in {skill_path.name}:")
                logs.append(result.stdout)
                if result.returncode != 0:
                    logs.append(f"Error: {result.stderr}")
                    success = False
                elif kind == "npm":
                    npm_completed = True
            except Exception as e:
                logs.append(f"{kind} install failed: {e}")
                success = False

        return success, "\n".join(logs)

    def _reinstall_plugin(self, plugin_info: BackupPluginInfo) -> Tuple[bool, str]:
        """
        Reinstall a plugin using its install command.

        Args:
            plugin_info: Plugin information

        Returns:
            Tuple of (success, log output)
        """
        if not plugin_info.install_command:
            return False, f"No install command for plugin {plugin_info.name}"
        argv = _plugin_install_argv(plugin_info.install_command)
        if argv is None:
            return False, (f"Not run: the install command for {plugin_info.name} is not a plain "
                           "'claude plugin install <name>'. Install the plugin by hand.")

        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=300,
            )
            logs = f"Installing {plugin_info.name}:\n{result.stdout}"
            if result.returncode != 0:
                logs += f"\nError: {result.stderr}"
                return False, logs
            return True, logs
        except Exception as e:
            return False, f"Failed to install {plugin_info.name}: {e}"

    async def restore_backup(
        self,
        backup_id: int,
        project_path: Optional[str] = None,
        options: Optional[RestoreOptions] = None,
    ) -> RestoreResult:
        """
        Restore from a backup.

        Args:
            backup_id: Backup ID
            project_path: Target project path for project-scoped backups
            options: Restore options

        Returns:
            RestoreResult with details
        """
        if options is None:
            options = RestoreOptions()

        backup = await self.get_backup(backup_id)
        if not backup:
            return RestoreResult(success=False, message="Backup not found")

        if backup.scope == "codex":
            return RestoreResult(
                success=False,
                message=CODEX_RESTORE_REFUSAL_MESSAGE,
            )

        archive_path = Path(backup.file_path)
        if not archive_path.exists():
            return RestoreResult(
                success=False, message=f"Backup file not found: {archive_path}"
            )

        # Determine restore target. A project backup restores only into a chosen project, never into the home
        # directory (#1739 review); the route accepts only a registered project.
        if backup.scope == "project":
            if not project_path:
                return RestoreResult(
                    success=False,
                    message="project_path_required: choose the registered project to restore this project backup into",
                )
            target_path = Path(project_path)
        else:
            target_path = get_user_home()

        result = RestoreResult(success=True, message="", dry_run=options.dry_run)
        roots: Dict[str, RestoreRoot] = {}  # one verified handle per restore folder, kept for the restore
        provenance_dir = await self._provenance_dir() if not options.dry_run else None

        def root_for(base: Path) -> RestoreRoot:
            key = os.path.abspath(os.fspath(base))
            if key not in roots:
                roots[key] = RestoreRoot(base, from_request=base == Path(project_path or "/nonexistent"))
            return roots[key]

        try:
            with archive_path.open("rb") as file, zipfile.ZipFile(file) as zf:
                archive_stat = _archive_snapshot(file)
                digest = _file_digest(file) if not options.dry_run else ""
                verified = provenance_dir is not None and (provenance_dir / digest).is_file()
                if options.install_dependencies and not options.dry_run and not verified:
                    return RestoreResult(
                        success=False,
                        message="Restore the files first, then review and confirm dependency installation separately.",
                    )

                manifest = self._archive_manifest(zf)
                project_prefix = self._full_backup_project_prefix(backup.scope, manifest)
                members = []
                selected_targets: Dict[Path, List[zipfile.ZipInfo]] = {}
                config_sources = []
                plugin_directories: Dict[Path, set[Path]] = {}
                for info in zf.infolist():
                    member = info.filename
                    # Skip manifest
                    if member == "manifest.json":
                        continue

                    # Check selective restore
                    if options.selective_restore:
                        if member not in options.selective_restore:
                            result.files_skipped += 1
                            continue

                    # Skip skills if requested
                    if options.skip_skills and ".claude/skills/" in member:
                        result.files_skipped += 1
                        continue

                    # Skip plugins if requested
                    if options.skip_plugins and ".claude/plugins/" in member:
                        result.files_skipped += 1
                        continue

                    # Determine the full target path. Codebase audit 2026-11-30 (WS-3 CRIT-2): a member name that is
                    # absolute or uses .. or a symlink to leave the target is skipped, never written (Zip Slip).
                    # A full backup stores its project files under the project's home-relative path. They restore into
                    # the chosen registered project, never by the home allowlist (#1739 review).
                    member_base, member_name = target_path, member
                    if project_prefix and Path(member).parts[:len(project_prefix)] == project_prefix:
                        if not project_path:
                            result.files_skipped += 1
                            result.manual_steps.append(
                                f"Skipped {member!r}: it belongs to the backup's project; choose a registered project "
                                "to restore the project files into.")
                            continue
                        member_base = Path(project_path)
                        member_name = str(Path(*Path(member).parts[len(project_prefix):]))
                    elif backup.scope == "full" and not project_prefix and not _restorable_path(Path(member)):
                        result.files_skipped += 1
                        result.manual_steps.append(
                            f"Skipped {member!r}: this full backup does not record its project, so project files are "
                            "not restored.")
                        continue
                    destination, why = _restore_destination(member_base, member_name)
                    if destination is None:
                        result.files_skipped += 1
                        result.manual_steps.append(f"Skipped {member!r}: {why}.")
                        continue

                    if options.dry_run:
                        result.files_restored += 1
                        continue

                    member_target, relative = destination
                    members.append((info, member_base, member_target))
                    selected_targets.setdefault(member_target, []).append(info)
                    config_path = Path(member_name)
                    if not _is_command_configuration(config_path):
                        config_path = relative
                    if _is_command_configuration(config_path):
                        config_sources.append((info, member_target, config_path))
                    if not verified:
                        for location in {relative, Path(member_name)}:
                            if location.parts[:2] == (".claude", "plugins"):
                                plugin_directories.setdefault(member_base, set()).update(
                                    parent for parent in location.parents if len(parent.parts) >= 2
                                )

                installed_manifests: Dict[Tuple[RestoreRoot, Path], Optional[bytes]] = {}
                try:
                    for base, directories in plugin_directories.items():
                        root = root_for(base)
                        for directory in sorted(directories):
                            for name in (".claude-plugin/plugin.json", "plugin.json"):
                                relative = directory / name
                                # An archived replacement can be skipped if its destination cannot be written.
                                # Review the effective installed manifest as well, since it can remain active.
                                data = _read_installed_manifest(root, relative)
                                installed_manifests[root, relative] = data
                                if data is not None:
                                    break
                    reviewed_config, actions = _review_restore_commands(
                        zf, config_sources, selected_targets, verified, installed_manifests,
                    )
                except (OSError, RecursionError):
                    return RestoreResult(success=False, message="The installed plugin configuration could not be reviewed.")
                except ValueError as exc:
                    return RestoreResult(success=False, message=str(exc))

                if actions or options.confirmation_token:
                    selection = [
                        options.model_dump(exclude={"confirmation_token"}),
                        [[info.filename, str(target)] for info, _, target in members],
                        [hashlib.sha256(data).hexdigest() for data in reviewed_config.values()],
                        [
                            [str(root.path / relative), hashlib.sha256(data).hexdigest() if data is not None else None]
                            for (root, relative), data in installed_manifests.items()
                        ],
                    ]
                    confirmation = _confirmation("restore", backup_id, digest, selection, actions)
                    if not hmac.compare_digest((options.confirmation_token or "").encode(), confirmation.token.encode()):
                        return RestoreResult(
                            success=False,
                            message=(
                                "Review the commands this backup would restore."
                                if actions else "The restore selection changed. Review the restore again."
                            ),
                            confirmation_required=confirmation if actions else None,
                        )

                if not options.dry_run and archive_stat != _archive_snapshot(file):
                    return RestoreResult(success=False, message="The archive changed during restore. Review it again.")
                try:
                    if any(_read_installed_manifest(root, relative) != data
                           for (root, relative), data in installed_manifests.items()):
                        return RestoreResult(success=False, message="The installed plugin configuration changed. Review it again.")
                except (OSError, ValueError):
                    return RestoreResult(success=False, message="The installed plugin configuration could not be verified.")

                for info, member_base, member_target in members:
                    # Write the same configuration bytes examined for the confirmation.
                    data = reviewed_config[info] if info in reviewed_config else zf.read(info)
                    try:
                        key = os.path.abspath(os.fspath(member_base))
                        root = root_for(member_base)
                        if Path(os.path.realpath(key)) != root.path:
                            raise OSError(errno.ELOOP, "the restore folder's path contains a link")
                        _write_member(root, member_target, data)
                    except OSError as exc:
                        result.files_skipped += 1
                        result.manual_steps.append(
                            f"Skipped {info.filename!r}: it could not be written safely ({exc.strerror})."
                        )
                        continue

                    result.files_restored += 1

        finally:
            for root in roots.values():
                root.close()

        # Handle dependency installation if requested
        if options.install_dependencies and not options.dry_run and manifest:
            dep_result = await self.install_dependencies(
                backup_id,
                DependencyInstallRequest(
                    install_npm=True,
                    install_pip=True,
                    install_plugins=True,
                ),
            )
            result.dependency_results = dep_result.installed + dep_result.failed
            if not dep_result.success and not result.dependency_results:
                result.manual_steps.append(dep_result.message)

        # Add manual steps from manifest
        if manifest:
            for skill in manifest.contents.skills:
                if skill.has_install_script:
                    # #1739 review: a name from the manifest never becomes part of a suggested shell command unless it
                    # is a plain skill folder name.
                    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", skill.name or "") and skill.name not in (".", ".."):
                        result.manual_steps.append(f"Run: cd ~/.claude/skills/{skill.name} && ./install.sh")
                    else:
                        result.manual_steps.append("A skill in this backup has an invalid name; its install script was skipped")

        result.message = (
            f"{'Would restore' if options.dry_run else 'Restored'} "
            f"{result.files_restored} files"
            + (f", skipped {result.files_skipped}" if result.files_skipped else "")
        )

        return result

    @staticmethod
    def _project_home_relative(scope: str, project_path: Optional[str]) -> Optional[str]:
        """For a full backup, the project's path relative to home: the prefix its project members get in the archive."""
        if scope != "full" or not project_path:
            return None
        try:
            return str(Path(project_path).relative_to(get_user_home()))
        except ValueError:
            return None

    @staticmethod
    def _full_backup_project_prefix(scope: str, manifest: Optional[BackupManifest]) -> Tuple[str, ...]:
        """The archive prefix of a full backup's project files, from its manifest, or () when it is not recorded."""
        if scope != "full":
            return ()
        recorded = (manifest.contents.backup_policy or {}).get("full_project_home_relative") if manifest else None
        parts = Path(recorded).parts if isinstance(recorded, str) and recorded else ()
        return () if (not parts or ".." in parts or Path(recorded).is_absolute()) else parts

    @staticmethod
    def _skill_dir(skills_dir: Path, name: str) -> Optional[Path]:
        """The skill's own folder, directly inside the skills folder, or None (#1739 review).

        A manifest is untrusted input: the name must be one plain path component, and the resolved folder must sit
        directly in the real skills folder, so no installer ever runs elsewhere.
        """
        if not name or name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            return None
        root = Path(os.path.realpath(skills_dir))
        folder = Path(os.path.realpath(skills_dir / name))
        return folder if folder.parent == root and folder.is_dir() else None

    async def install_dependencies(
        self, backup_id: int, request: DependencyInstallRequest
    ) -> DependencyInstallResult:
        """
        Install dependencies from a backup.

        Args:
            backup_id: Backup ID
            request: What to install

        Returns:
            DependencyInstallResult
        """
        backup = await self.get_backup(backup_id)
        if not backup:
            return DependencyInstallResult(
                success=False, message="Backup not found"
            )

        provenance_dir = await self._provenance_dir()
        verified_skills: Dict[str, Dict[str, str]] = {}
        try:
            with Path(backup.file_path).open("rb") as file, zipfile.ZipFile(file) as zf:
                archive_stat = _archive_snapshot(file)
                digest = _file_digest(file)
                manifest = self._archive_manifest(zf)
                verified = (provenance_dir / digest).is_file()
                if manifest and verified and backup.scope in {"user", "full"} and (request.install_npm or request.install_pip):
                    selected_skills = set(request.skill_names or [skill.name for skill in manifest.contents.skills])
                    ambiguous_skills = set()
                    for info in zf.infolist():
                        parts = Path(info.filename).parts
                        if (len(parts) < 4 or parts[:2] != (".claude", "skills")
                                or parts[2] not in selected_skills or info.is_dir()):
                            continue
                        name = parts[2]
                        relative = Path(*parts[3:]).as_posix()
                        inventory = verified_skills.setdefault(name, {})
                        if (relative in inventory or ".." in parts or "\\" in info.filename
                                or not stat.S_ISREG(info.external_attr >> 16)):
                            ambiguous_skills.add(name)
                            continue
                        with zf.open(info) as source:
                            inventory[relative] = hashlib.file_digest(source, "sha256").hexdigest()
                    for name in ambiguous_skills:
                        verified_skills.pop(name, None)
                if archive_stat != _archive_snapshot(file):
                    return DependencyInstallResult(
                        success=False, message="The archive changed during dependency review. Review it again.",
                    )
        except (FileNotFoundError, zipfile.BadZipFile):
            manifest = None
        if not manifest:
            return DependencyInstallResult(
                success=False, message="No manifest in backup"
            )

        result = DependencyInstallResult(success=True, message="")
        logs = []
        skills = []
        plugins = []
        actions = []
        metadata = []
        needs_confirmation = False

        # Install skill dependencies
        if request.install_npm or request.install_pip:
            skills_dir = get_claude_user_skills_dir()
            for skill_info in manifest.contents.skills:
                # Filter by name if specified
                if request.skill_names and skill_info.name not in request.skill_names:
                    continue

                skill_path = self._skill_dir(skills_dir, skill_info.name)
                if skill_path is None:
                    result.failed.append(
                        DependencyInstallStatus(
                            name=skill_info.name,
                            kind="skill",
                            success=False,
                            message="Skill folder not found, or the name is not a single skill folder name",
                        )
                    )
                    continue

                try:
                    inventory = _skill_inventory(skill_path)
                except (OSError, ValueError, RecursionError) as exc:
                    message = "The skill folder's dependency inputs could not be reviewed"
                    if isinstance(exc, OSError) and exc.errno == errno.ELOOP:
                        message = "The skill folder contains a symbolic link. Its dependency inputs could not be reviewed."
                    result.failed.append(DependencyInstallStatus(
                        name=skill_info.name, kind="skill", success=False,
                        message=message,
                    ))
                    continue
                reviewed_digest = _inventory_digest(inventory)
                managers = {
                    kind: inventory
                    for kind, selected in (("npm", request.install_npm), ("pip", request.install_pip))
                    if selected and _SKILL_PACKAGE_FILES[kind] in inventory
                }
                for kind in managers:
                    actions.append(BackupAction(kind=kind, name=skill_info.name))
                if managers:
                    metadata.append([str(skill_path), reviewed_digest])
                    needs_confirmation = needs_confirmation or verified_skills.get(skill_info.name) != inventory
                    skills.append((skill_info.name, skill_path, managers))

        if request.install_plugins:
            for plugin_info in manifest.contents.plugins:
                if request.plugin_names and plugin_info.name not in request.plugin_names:
                    continue
                if plugin_info.install_command:
                    plugins.append(plugin_info)
                    argv = _plugin_install_argv(plugin_info.install_command)
                    if argv is not None:
                        actions.append(BackupAction(kind="plugin", name=argv[3]))
                        needs_confirmation = needs_confirmation or not verified

        if needs_confirmation or request.confirmation_token:
            selection = [
                request.model_dump(exclude={"confirmation_token"}),
                metadata,
                [action.model_dump() for action in actions],
            ]
            confirmation = _confirmation("install", backup_id, digest, selection, actions)
            if not hmac.compare_digest((request.confirmation_token or "").encode(), confirmation.token.encode()):
                return DependencyInstallResult(
                    success=False,
                    message=(
                        "Review the dependency installs requested for this backup."
                        if actions else "The dependency selection changed. Review it again."
                    ),
                    confirmation_required=confirmation if actions else None,
                )

        for name, skill_path, managers in skills:
            success, log = self._install_skill_dependencies(skill_path, managers)
            logs.append(log)
            status = DependencyInstallStatus(
                name=name,
                kind="skill",
                success=success,
                message="Dependencies installed" if success else "Installation failed",
            )
            (result.installed if success else result.failed).append(status)

        for plugin_info in plugins:
            success, log = self._reinstall_plugin(plugin_info)
            logs.append(log)
            status = DependencyInstallStatus(
                name=plugin_info.name,
                kind="plugin",
                success=success,
                message="Plugin reinstalled" if success else "Reinstall failed",
            )
            (result.installed if success else result.failed).append(status)

        result.logs = "\n".join(logs)
        result.message = (
            f"Installed {len(result.installed)} dependencies, "
            f"{len(result.failed)} failed"
        )

        if result.failed:
            result.success = False

        return result

    def get_backup_contents(self, backup_id: int, file_path: str) -> List[str]:
        """
        Get the list of files in a backup.

        Args:
            backup_id: Backup ID (not used, file_path is used directly)
            file_path: Path to the backup file

        Returns:
            List of file names in the archive
        """
        archive_path = Path(file_path)
        if not archive_path.exists():
            return []

        with zipfile.ZipFile(archive_path, "r") as zf:
            return [f for f in zf.namelist() if f != "manifest.json"]

    async def export_config(
        self, paths: List[str], name: str = "export"
    ) -> Tuple[Path, int]:
        """
        Export specific configuration files.

        Args:
            paths: List of absolute paths to export
            name: Export name

        Returns:
            Tuple of (archive_path, size_bytes)
        """
        valid_paths = [Path(p) for p in paths if Path(p).exists()]
        if not valid_paths:
            raise ValueError("No valid paths to export")

        archive_path, size_bytes, _ = self._create_archive(name, valid_paths, "export")
        return archive_path, size_bytes
