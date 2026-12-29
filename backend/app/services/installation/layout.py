"""Read a sparse installation layout without exposing invalid input values."""
from __future__ import annotations

import getpass
import hashlib
import os
import stat
import tomllib
from pathlib import Path
from types import NoneType
from typing import Annotated, Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import settings

Mode = Literal["quick_start", "dedicated"]
DEDICATED_LAYOUT_PATH = Path("/etc/synth-city/layout.toml")


class InstallationLayout(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    mode: Mode
    controller_user: str
    agent_user: str
    shared_group: str | None
    install_root: Path
    state_dir: Path
    work_root: Path
    controller_unit: str | None
    tmux_unit: str | None
    tmux_command: list[Annotated[str, Field(min_length=1)]] = Field(
        default_factory=lambda: ["tmux"], min_length=1,
    )
    backup_max_age_hours: int = Field(default=24, ge=1)
    disk_warn_gb: int = Field(default=20, ge=0)
    wsl: bool

    @property
    def supervisor_stream_dir(self) -> Path:
        # #2568: in dedicated mode the agent user's tmux writes into this folder, so it lives in the shared work root.
        # The controller's state folder has private parents the agent cannot traverse.
        if self.mode == "dedicated":
            return self.work_root / ".supervisor-streams"
        return self.state_dir / "supervisor-streams"

    @property
    def supervisor_tmux_socket(self) -> Path:
        """Quick start only (#3547). The key keeps two installations of one user apart.

        Not in state_dir: that can be deep in a checkout, and the path of a socket must be short.
        """
        place = "\n".join(os.path.realpath(path) for path in (self.install_root, self.state_dir))
        key = hashlib.sha256(os.fsencode(place)).hexdigest()[:12]
        return Path.home() / ".albiex-synth-city" / f"tmux-{key}" / "supervisor.sock"

    def chat_image_dir(self, key: str) -> Path:
        # #3395: the agents read these files too. With one user, state_dir is in the git checkout, so not there.
        # #3396: the key names the database, because the clean-up deletes every file that its rows do not need.
        if self.mode == "dedicated":
            return self.work_root / f".chat-images-{key}"
        return Path.home() / ".albiex-synth-city" / f"chat-images-{key}"


def supervisor_stream_directory_matches(info: os.stat_result, owner: int, group: int | None) -> bool:
    mode = 0o700 if group is None else 0o2750
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == owner
            and stat.S_IMODE(info.st_mode) == mode and (group is None or info.st_gid == group))


class LayoutResult(NamedTuple):
    layout: InstallationLayout
    source: Literal["file", "derived"]
    path: Path | None
    errors: list[str]


def _detect_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower()
    except (OSError, UnicodeError):
        return False


def _derived_layout() -> InstallationLayout:
    user = getpass.getuser()
    install_root = Path(__file__).resolve().parents[4]
    return InstallationLayout(
        mode="quick_start",
        controller_user=user,
        agent_user=user,
        shared_group=None,
        install_root=install_root,
        state_dir=install_root / "backend",
        work_root=Path.home() / "work",
        controller_unit=None,
        tmux_unit=None,
        wsl=_detect_wsl(),
    )


def _layout_path(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    if settings.installation_layout_path:
        return Path(settings.installation_layout_path).expanduser()
    for candidate in (
        DEDICATED_LAYOUT_PATH,
        Path.home() / ".config/albiex-synth-city/layout.toml",
    ):
        try:
            candidate.stat()
        except FileNotFoundError:
            continue
        except OSError:
            # An inaccessible default layout is unknown, even when a lower
            # priority path would be readable.
            return candidate
        return candidate
    return None


def _read_layout(path: Path) -> dict:
    # Open without waiting for a writer if the configured path is a FIFO.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("Layout is not a regular file")
            return tomllib.load(stream)
    finally:
        os.close(fd)


def load_layout(path: Path | None = None) -> LayoutResult:
    derived = _derived_layout()
    selected = _layout_path(path)
    if selected is None:
        return LayoutResult(derived, "derived", None, [])

    try:
        payload = _read_layout(selected)
    except (tomllib.TOMLDecodeError, UnicodeError):
        return LayoutResult(derived, "file", selected, ["layout: invalid_toml"])
    except (OSError, ValueError):
        return LayoutResult(derived, "file", selected, ["layout: unreadable"])

    defaults = derived.model_dump()
    errors = {
        f"{field}: missing"
        for field, definition in InstallationLayout.model_fields.items()
        if (
            field != "wsl"
            and definition.is_required()
            and NoneType not in get_args(definition.annotation)
            and field not in payload
        )
    }
    if "wsl" in payload:
        payload.pop("wsl")
        errors.add("wsl: detected_only")
    try:
        loaded = InstallationLayout.model_validate(defaults | payload)
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            field = error["loc"][0]
            payload.pop(field, None)
            safe_field = field if field in defaults else "extra_field"
            errors.add(f'{safe_field}: {error["type"]}')
        loaded = InstallationLayout.model_validate(defaults | payload)
    return LayoutResult(loaded, "file", selected, sorted(errors))
