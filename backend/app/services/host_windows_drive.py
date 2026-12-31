"""The Windows drive that holds the Linux disk of a WSL distribution (#3447).

It never guesses: without one clear answer of Windows the drive is unknown, and an admin can choose it. The process
that reads the disks (#3441) calls this in a thread with a time limit.
"""
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from app.services.host_disks import Mount, _mount_of

_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss"  # where WSL registers its distributions
ANSWER_SECONDS = 10.0


def drive_mounts(mounts: list[Mount]) -> dict[str, list[Mount]]:
    """Every mount of each Windows drive that a path reaches, by letter. A covered mount does not count."""
    found = {}
    for mount in mounts:
        drive = re.match(r"([A-Za-z]):", mount.source)
        if drive and mount.filesystem in ("9p", "drvfs", "virtiofs") and _mount_of(mounts, mount.point) == mount:
            found.setdefault(drive[1].upper(), []).append(mount)
    return found


def whole_drive(mounted: list[Mount]) -> Mount | None:
    """The mount of the whole drive among its mounts. A folder of a drive does not stand for the drive."""
    return next((mount for mount in mounted
                 if re.fullmatch(r"[A-Za-z]:\\?", mount.source) and mount.root == "/"), None)


def _answer(run: Callable, *command: str) -> str | None:
    try:
        answer = run(command, capture_output=True, text=True, errors="replace", timeout=ANSWER_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if answer.returncode else answer.stdout


def _distribution(run: Callable) -> str | None:
    if name := os.environ.get("WSL_DISTRO_NAME"):
        return name
    root = _answer(run, "wslpath", "-w", "/")  # a service does not have the variable
    named = re.fullmatch(r"\\\\wsl(?:\.localhost|\$)\\([^\\]+)\\?", (root or "").strip())
    return named[1] if named else None


def _program(mounts: list[Mount]) -> str | None:
    """reg.exe of the PATH, else of drive C. No other drive is searched: its files must not be run."""
    if found := shutil.which("reg.exe"):
        return found
    system = whole_drive(drive_mounts(mounts).get("C", []))
    return str(Path(system.point, "Windows", "System32", "reg.exe")) if system else None


def ask_windows(mounts: list[Mount], run: Callable = subprocess.run) -> str | None:
    """The letter of the drive that holds the disk file of this distribution, or None."""
    name, program = _distribution(run), _program(mounts)
    if not name or not program or (listing := _answer(run, program, "query", _KEY, "/s")) is None:
        return None
    letters = []
    for block in re.split(r"\n\s*\n", listing):
        values = dict(re.findall(r"^ {4}(\S+) {4}REG_SZ {4}(.*?)\s*$", block, re.MULTILINE))
        if values.get("DistributionName", "").casefold() == name.casefold():
            drive = re.match(r"(?:\\\\\?\\)?([A-Za-z]):\\", values.get("BasePath", ""))
            letters.append(drive and drive[1].upper())
    return letters[0] if len(letters) == 1 else None
