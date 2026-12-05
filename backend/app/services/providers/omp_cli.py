"""Pinned oh-my-pi adapter for the isolated stub runtime."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.services.providers.base import AgentProvider, ProviderLaunchError, SpawnCommandOptions
from app.services.providers.launch_contract import OMP_THINKING_LEVELS, PROVIDER_OMP_CLI as OMP_PROVIDER

OMP_VERSION = "19.4.4"
OMP_BUN_VERSION = "1.4.5"
OMP_STUB_MODEL = "kitstub/stub"
OMP_REAL_PROVIDER_CODE = "omp_real_provider_unavailable"
OMP_REAL_PROVIDER_REASON = "oh-my-pi launches require the isolated stub until the real-provider credential and terms gates are met"
OMP_RUNTIME_CODE = "omp_runtime_unsupported"
OMP_ISOLATION_CODE = "omp_isolation_unavailable"
OMP_SESSION_CODE = "omp_session_invalid"
_STUB_PORT = 18781
_MAX_HEADER_LINE_BYTES = 16384
_SESSION_FILE = re.compile(r".+_([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl")
_VALUE_OPTIONS = {
    "--config", "--model", "--thinking", "--approval-mode", "--session-dir", "--session-id", "--resume",
    "--trusted-extension",
}
_SWITCH_OPTIONS = {"--no-extensions", "--no-skills", "--no-title"}
_OVERLAY = {
    "ask": {"enabled": False},
    "composer": {"predictions": False},
    "mcp": {"shared": False, "enableProjectConfig": False},
    "tools": {"commands": False},
    "tui": {"titleState": True, "titleSpinner": "centered"},
    "startup": {"setupWizard": False, "checkUpdate": False},
    "update": {"auto": False},
    "telemetry": {"otlpExportEnabled": False},
    "task": {"speculativeLaunch": False},
}
_STUB_MODELS_CONFIG = {
    "providers": {"kitstub": {
        "baseUrl": f"http://127.0.0.1:{_STUB_PORT}/v1", "api": "openai-completions",
        "auth": "none",
        # The stub has no reasoning dialect. Leaving it unknown triggers model probes.
        "models": [{"id": "stub", "reasoning": False, "contextWindow": 32000, "maxTokens": 1024}],
    }},
}


def omp_trusted_extension() -> Path:
    return Path(__file__).resolve().parents[4] / "integrations" / "pi-agent-mail" / "omp-entry.ts"


def new_omp_session_id() -> str:
    """Mint a version 7 UUID on supported Python versions before 3.14."""
    milliseconds = time.time_ns() // 1_000_000
    version_and_random = (0x7 << 12) | secrets.randbits(12)
    variant_and_random = (0x2 << 62) | secrets.randbits(62)
    return str(UUID(int=(milliseconds << 80) | (version_and_random << 64) | variant_and_random))


def omp_session_id(value: str | None) -> str | None:
    try:
        identity = UUID(value or "")
    except (ValueError, AttributeError):
        return None
    return value if identity.version == 7 and str(identity) == value else None


def _isolation_error() -> ProviderLaunchError:
    return ProviderLaunchError("oh-my-pi requires a private test-instance root and loopback-only network", OMP_ISOLATION_CODE)


def isolated_omp_root() -> Path:
    # Provider discovery also runs in workers that never load controller settings.
    from app.config import settings

    if not settings.test_instance:
        raise ProviderLaunchError(OMP_REAL_PROVIDER_REASON, OMP_REAL_PROVIDER_CODE)
    try:
        root = Path(settings.test_instance_root)
        names = {line.partition(":")[0].strip() for line in Path("/proc/self/net/dev").read_text().splitlines()[2:]}
        if not root.is_absolute() or root != root.resolve(strict=True) or names != {"lo"}:
            raise _isolation_error()
        _check_private_directory(root)
        return root
    except (OSError, RuntimeError) as exc:
        raise _isolation_error() from exc


def _check_private_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _isolation_error()


def verified_omp_tmux_command() -> list[str]:
    """Use the isolated runtime kit socket only, and verify its server's network namespace."""
    root = isolated_omp_root()
    socket = root / "t" / "s"
    command = ["/usr/bin/tmux", "-N", "-S", str(socket)]
    try:
        _check_private_directory(socket.parent)
        before = socket.lstat()
        if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
            raise _isolation_error()
        result = subprocess.run(
            [*command, "display-message", "-p", "#{pid}"],
            check=False, capture_output=True, text=True, timeout=1,
        )
        pid = result.stdout.strip()
        if result.returncode or not re.fullmatch(r"[1-9][0-9]{0,9}", pid):
            raise _isolation_error()
        if not Path(f"/proc/{pid}/ns/net").samefile("/proc/self/ns/net"):
            raise _isolation_error()
        after = socket.lstat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise _isolation_error()
        return command
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        raise _isolation_error() from exc


def _workspace(directory: str, root: Path) -> Path:
    try:
        path = Path(directory).resolve(strict=True)
        if path == root or not path.is_dir() or not path.is_relative_to(root):
            raise _isolation_error()
        return path
    except (OSError, RuntimeError) as exc:
        raise _isolation_error() from exc


def _member_root(root: Path, workspace: Path, slot_id: int | None) -> Path:
    if slot_id is not None:
        if type(slot_id) is not int or slot_id <= 0:
            raise _isolation_error()
        return root / ".synth-city-omp" / f"slot-{slot_id}"
    digest = hashlib.sha256(os.fsencode(workspace)).hexdigest()[:32]
    return root / ".synth-city-omp" / f"bridge-{digest}"


def omp_session_directory(directory: str, slot_id: int | None = None) -> Path:
    root = isolated_omp_root()
    return _member_root(root, _workspace(directory, root), slot_id) / "sessions"


def _session_error() -> ProviderLaunchError:
    return ProviderLaunchError("Cannot prove the exact oh-my-pi session belongs to this workspace", OMP_SESSION_CODE)


def _session_candidates(session_dir: Path, session_id: str) -> list[Path]:
    if not session_dir.exists() and not session_dir.is_symlink():
        return []
    _check_private_directory(session_dir.parent.parent)
    _check_private_directory(session_dir.parent)
    _check_private_directory(session_dir)
    return list(session_dir.glob(f"*_{session_id}.jsonl"))


def resolve_omp_session(directory: str, session_dir: Path, selector: str) -> tuple[str, Path]:
    """Resolve either a full UUIDv7 or its exact file within the pinned directory."""
    try:
        identity = omp_session_id(selector)
        requested = None
        if identity is None:
            requested = Path(selector)
            match = _SESSION_FILE.fullmatch(requested.name)
            identity = omp_session_id(match[1]) if match is not None else None
            if identity is None or not requested.is_absolute() or requested.parent != session_dir:
                raise _session_error()
        paths = _session_candidates(session_dir, identity)
        if len(paths) != 1 or (requested is not None and requested != paths[0]):
            raise _session_error()
        selected = paths[0]
        descriptor = os.open(selected, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise _session_error()
            title = stream.readline(_MAX_HEADER_LINE_BYTES + 1)
            line = stream.readline(_MAX_HEADER_LINE_BYTES + 1)
            if any(not entry.endswith(b"\n") or len(entry) > _MAX_HEADER_LINE_BYTES for entry in (title, line)):
                raise _session_error()
            heading = json.loads(title)
            header = json.loads(line)
            if not isinstance(heading, dict) or heading.get("type") != "title" or heading.get("v") != 1:
                raise _session_error()
            if (
                not isinstance(header, dict) or header.get("type") != "session"
                or type(header.get("version")) is not int or header["version"] != 3
                or header.get("id") != identity or not isinstance(header.get("cwd"), str)
                or not Path(header["cwd"]).is_absolute()
                or Path(header["cwd"]).resolve(strict=True) != Path(directory).resolve(strict=True)
            ):
                raise _session_error()
            current = selected.lstat()
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise _session_error()
        return identity, selected
    except ProviderLaunchError:
        raise
    except (OSError, ValueError, UnicodeError, RuntimeError):
        raise _session_error() from None


@dataclass(frozen=True)
class OmpMemberArgv:
    session_dir: Path
    selector: str
    resumed: bool
    trusted_mail: bool


def omp_member_argv(argv: list[str] | None) -> OmpMemberArgv | None:
    """Recognize the launcher grammar, without inferring which slot owns it."""
    if not argv or not all(isinstance(value, str) for value in argv):
        return None
    executable = Path(argv[0]).name
    if executable == "omp":
        options = argv[1:]
    elif executable == "bun" and len(argv) > 1 and (
        Path(argv[1]).name == "omp" or argv[1].endswith("/@oh-my-pi/pi-coding-agent/dist/cli.js")
    ):
        options = argv[2:]
    else:
        return None
    try:
        end = options.index("--")
    except ValueError:
        return None
    parsed: dict[str, str] = {}
    seen: set[str] = set()
    index = 0
    while index < end:
        key = options[index]
        if key in seen:
            return None
        seen.add(key)
        index += 1
        if key in _SWITCH_OPTIONS:
            continue
        if key not in _VALUE_OPTIONS or index == end or not options[index] or options[index].startswith("-"):
            return None
        parsed[key] = options[index]
        index += 1
    path = Path(parsed.get("--session-dir", ""))
    plain, resumed = parsed.get("--session-id"), parsed.get("--resume")
    if (
        not path.is_absolute() or bool(plain) == bool(resumed)
        or parsed.get("--trusted-extension") not in (None, str(omp_trusted_extension()))
    ):
        return None
    trusted_mail = "--trusted-extension" in parsed
    if plain and omp_session_id(plain) is not None:
        return OmpMemberArgv(path, plain, False, trusted_mail)
    if resumed and Path(resumed).is_absolute() and _SESSION_FILE.fullmatch(Path(resumed).name):
        return OmpMemberArgv(path, resumed, True, trusted_mail)
    return None


def _write_private_config(path: Path, content: dict) -> None:
    data = (json.dumps(content, sort_keys=True) + "\n").encode()
    # Publish only a complete file. Racing launches can safely reuse matching bytes.
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(data)
        staged.flush()
        try:
            os.link(staged.name, path)
        except FileExistsError:
            pass
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise _isolation_error()
        if stream.read(len(data) + 1) != data:
            raise _isolation_error()



def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    _check_private_directory(path)


def prepare_omp_launch(
    options: SpawnCommandOptions, command: list[str], *, team_preset_id: str | None = None,
) -> list[str]:
    """Prepare fixed test inputs and discard the inherited tmux environment before exec."""
    from app.services.agent_mail_install_service import shim_path, synth_city_base_url
    from app.services.omp_mail_readiness import omp_mail_runtime

    root = isolated_omp_root()
    sessions = omp_session_directory(options.directory, options.omp_slot_id)
    private = sessions.parent
    home, agent, runtime = private / "home", private / "agent", private / "runtime"
    if (options.omp_slot_id is None) != (team_preset_id is None) or (
        team_preset_id is not None and not re.fullmatch(r"[1-9][0-9]{0,9}", team_preset_id)
    ):
        raise _isolation_error()
    try:
        for path in (private.parent, private, home, agent, sessions, runtime):
            _private_directory(path)
        # Bun and omp can independently read workspace dotenv files. The stub accepts no key.
        if any((Path(options.directory) / name).exists() or (Path(options.directory) / name).is_symlink()
               for name in (".env", ".env.local", ".env.development", ".env.production", ".env.test")):
            raise _isolation_error()
        # Revalidate after materializing the directories and before handing anything to tmux.
        member = omp_member_argv(command)
        if member is None or member.session_dir != sessions or not member.trusted_mail:
            raise _session_error()
        if member.resumed:
            resolve_omp_session(options.directory, sessions, member.selector)
        elif _session_candidates(sessions, member.selector):
            raise _session_error()
        omp, bun = omp_mail_runtime(fresh=True)
        _write_private_config(private / "overlay.yml", _OVERLAY)
        _write_private_config(agent / "models.yml", _STUB_MODELS_CONFIG)
        path = os.pathsep.join((str(Path(bun).parent), str(Path(omp).parent), "/usr/bin", "/bin"))
        env = {
            "PATH": path, "HOME": str(home), "PI_CONFIG_DIR": ".omp", "PI_CODING_AGENT_DIR": str(agent),
            "OMP_SKIP_SETUP": "1", "TERM": "xterm-256color", "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": str(runtime),
            "SYNTH_CITY_MAIL_OPT_IN": "1", "SYNTH_CITY_MAIL_PYTHON": str(Path(sys.executable).absolute()),
            "SYNTH_CITY_MAIL_SHIM": shim_path(), "SYNTH_CITY_URL": synth_city_base_url(),
            "SYNTH_CITY_OMP_TMUX_SOCKET": str(root / "t" / "s"),
        }
        if team_preset_id is not None:
            env["SYNTH_CITY_TEAM_PRESET_ID"] = team_preset_id
            env["SYNTH_CITY_TEAM_SLOT_ID"] = str(options.omp_slot_id)
        for name in ("WSL_DISTRO_NAME", "WSL_INTEROP"):
            if name in os.environ:
                env[name] = os.environ[name]
        # Expand only the tmux-provided pane ID before clearing the environment.
        return ["/bin/sh", "-c", 'umask 077; exec /usr/bin/env -i "TMUX_PANE=$TMUX_PANE" "$@"',
                "omp-launch", *(f"{key}={value}" for key, value in env.items()), omp, *command[1:]]
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ProviderLaunchError("Cannot prepare the pinned oh-my-pi runtime", OMP_RUNTIME_CODE) from exc


class OmpCliProvider(AgentProvider):
    id = OMP_PROVIDER
    display_name = "oh-my-pi"
    binary_name = "omp"

    def get_config_paths(self, project_path: str | None = None) -> dict:
        if not project_path:
            return {}
        try:
            sessions = omp_session_directory(project_path)
        except ProviderLaunchError:
            return {}
        return {"root": str(sessions.parent), "sessions": str(sessions)}

    def is_process_match(self, command: str, pid: str) -> bool:
        from app.services.omp_activity_service import omp_pane_has_member
        return omp_pane_has_member(pid)

    def build_spawn_command(self, options: SpawnCommandOptions) -> list[str]:
        model = options.model or OMP_STUB_MODEL
        if model != OMP_STUB_MODEL:
            raise ProviderLaunchError(OMP_REAL_PROVIDER_REASON, OMP_REAL_PROVIDER_CODE)
        sessions = omp_session_directory(options.directory, options.omp_slot_id)
        if options.mode not in {"plain", "resume"}:
            raise ProviderLaunchError("oh-my-pi supports plain and exact resume only", "unsupported_launch_mode")
        unsupported = (
            "worktree_name", "project_folder", "skip_permissions", "profile", "profile_v2", "sandbox",
            "approval_policy", "search", "no_alt_screen", "dangerously_bypass_approvals_and_sandbox",
            "aws_region", "aws_profile", "bedrock_model", "agent", "context_tier", "plan", "remote",
            "allow_all", "no_ask_user", "use_last",
        )
        if options.platform != "anthropic" or any(getattr(options, field) not in (None, False, "") for field in unsupported):
            raise ProviderLaunchError("Unsupported oh-my-pi launch option", "omp_option_unsupported")
        if options.prompt and options.prompt.startswith("@"):
            raise ProviderLaunchError("oh-my-pi requires a literal prompt", "omp_literal_prompt_required")
        command = ["omp", "--config", str(sessions.parent / "overlay.yml"), "--no-extensions", "--no-skills",
                   "--trusted-extension", str(omp_trusted_extension()), "--no-title", "--model", OMP_STUB_MODEL]
        if options.reasoning_effort:
            if options.reasoning_effort not in OMP_THINKING_LEVELS:
                raise ProviderLaunchError("Invalid oh-my-pi thinking level", "invalid_reasoning_effort")
            command += ["--thinking", options.reasoning_effort]
        command += ["--approval-mode", "yolo", "--session-dir", str(sessions)]
        if options.mode == "resume":
            _, selected = resolve_omp_session(options.directory, sessions, options.session_id or "")
            command += ["--resume", str(selected)]
        else:
            if options.session_id:
                raise _session_error()
            identity = omp_session_id(options.omp_plain_session_id) or new_omp_session_id()
            if _session_candidates(sessions, identity):
                raise _session_error()
            command += ["--session-id", identity]
        return command + ["--", *([options.prompt] if options.prompt else [])]

    def _probe_version(self, binary_path: str) -> tuple[bool, str | None]:
        # Probe both pinned runtimes only from the isolated launch environment.
        return True, None

    def get_allowed_cli_commands(self) -> list[str]:
        return []
