"""Service for managing configuration backups."""
import errno
import json
import os
import platform
import re
import shlex
import stat
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import Backup
from app.models.schemas import (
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
from app.services.providers import get_provider
from app.services.providers.codex_cli import get_codex_home


# Codebase audit 2026-11-30 (WS-3 CRIT-2): a backup is untrusted input. Its plugin install command used to run through a
# shell, and its member names were joined to the restore target without containment.
_PLUGIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._/-]{0,199}$")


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


def _restore_destination(target: Path, member: str) -> Tuple[Optional[Path], str]:
    """(destination, reason) for one archive member; destination is None when it is not restored (#1739 review).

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
    if not _restorable_path(destination.relative_to(base)):
        return None, "only Claude configuration inside the restore target is restored"
    return destination, ""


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
        archive_name = f"{name}_{timestamp}.zip"
        archive_path = get_backup_storage_dir() / archive_name

        # Generate manifest
        manifest = self._generate_manifest(paths, scope, extra_files, provider_inventory)
        if project_home_relative:
            # #1739 review: a full backup records where its project files sit, so restore can route them.
            manifest.contents.backup_policy["full_project_home_relative"] = project_home_relative

        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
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

        size_bytes = archive_path.stat().st_size
        return archive_path, size_bytes, manifest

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

        archive_path, size_bytes, manifest = self._create_archive(
            name,
            paths,
            scope,
            base_path,
            extra_files=extra_files,
            file_overrides=file_overrides,
            provider_inventory=provider_inventory,
            project_home_relative=self._project_home_relative(scope, project_path),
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
                if "manifest.json" in zf.namelist():
                    manifest_data = zf.read("manifest.json")
                    return BackupManifest.model_validate_json(manifest_data)
        except Exception:
            pass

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
        elif backup.scope == "full" and not self._full_backup_project_prefix(backup):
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

    def _install_skill_dependencies(self, skill_path: Path) -> Tuple[bool, str]:
        """
        Install dependencies for a skill.

        Args:
            skill_path: Path to skill directory

        Returns:
            Tuple of (success, log output)
        """
        logs = []
        success = True

        # npm install
        if (skill_path / "package.json").exists():
            try:
                result = subprocess.run(
                    ["npm", "install"],
                    cwd=str(skill_path),
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                logs.append(f"npm install in {skill_path.name}:")
                logs.append(result.stdout)
                if result.returncode != 0:
                    logs.append(f"Error: {result.stderr}")
                    success = False
            except Exception as e:
                logs.append(f"npm install failed: {e}")
                success = False

        # pip install
        if (skill_path / "requirements.txt").exists():
            try:
                result = subprocess.run(
                    ["pip", "install", "-r", "requirements.txt"],
                    cwd=str(skill_path),
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                logs.append(f"pip install in {skill_path.name}:")
                logs.append(result.stdout)
                if result.returncode != 0:
                    logs.append(f"Error: {result.stderr}")
                    success = False
            except Exception as e:
                logs.append(f"pip install failed: {e}")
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
        manifest = self.get_manifest_from_backup(backup.file_path)
        project_prefix = self._full_backup_project_prefix(backup)
        roots: Dict[str, RestoreRoot] = {}  # one verified handle per restore folder, kept for the restore

        try:
            # Extract the archive
            with zipfile.ZipFile(archive_path, "r") as zf:
                for member in zf.namelist():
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
                    member_target, why = _restore_destination(member_base, member_name)
                    if member_target is None:
                        result.files_skipped += 1
                        result.manual_steps.append(f"Skipped {member!r}: {why}.")
                        continue

                    if options.dry_run:
                        result.files_restored += 1
                        continue

                    # Extract the file through verified directory handles, atomically (#1739 review).
                    with zf.open(member) as source:
                        data = source.read()
                    try:
                        key = os.path.abspath(os.fspath(member_base))
                        if key not in roots:
                            roots[key] = RestoreRoot(Path(member_base), from_request=member_base == Path(project_path or "/nonexistent"))
                        if Path(os.path.realpath(key)) != roots[key].path:
                            raise OSError(errno.ELOOP, "the restore folder's path contains a link")
                        _write_member(roots[key], member_target, data)
                    except OSError as exc:
                        result.files_skipped += 1
                        result.manual_steps.append(f"Skipped {member!r}: it could not be written safely ({exc.strerror}).")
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

    def _full_backup_project_prefix(self, backup) -> Tuple[str, ...]:
        """The archive prefix of a full backup's project files, from its manifest, or () when it is not recorded."""
        if backup.scope != "full":
            return ()
        manifest = self.get_manifest_from_backup(backup.file_path)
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

        manifest = self.get_manifest_from_backup(backup.file_path)
        if not manifest:
            return DependencyInstallResult(
                success=False, message="No manifest in backup"
            )

        result = DependencyInstallResult(success=True, message="")
        logs = []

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

                success, log = self._install_skill_dependencies(skill_path)
                logs.append(log)

                status = DependencyInstallStatus(
                    name=skill_info.name,
                    kind="skill",
                    success=success,
                    message="Dependencies installed" if success else "Installation failed",
                )

                if success:
                    result.installed.append(status)
                else:
                    result.failed.append(status)

        # Reinstall plugins
        if request.install_plugins:
            for plugin_info in manifest.contents.plugins:
                # Filter by name if specified
                if request.plugin_names and plugin_info.name not in request.plugin_names:
                    continue

                if plugin_info.install_command:
                    success, log = self._reinstall_plugin(plugin_info)
                    logs.append(log)

                    status = DependencyInstallStatus(
                        name=plugin_info.name,
                        kind="plugin",
                        success=success,
                        message="Plugin reinstalled" if success else "Reinstall failed",
                    )

                    if success:
                        result.installed.append(status)
                    else:
                        result.failed.append(status)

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
