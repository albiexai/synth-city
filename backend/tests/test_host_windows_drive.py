"""The Windows drive that holds the Linux disk, from made-up answers (#3447). No test asks a real Windows."""
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from app.services import host_windows_drive
from app.services.host_disks import Mount

MOUNTS = [Mount(1, 1, "8:1", "/", "/", "ext4", "/dev/sdc"), Mount(2, 1, "0:69", "/", "/mnt/c", "9p", "C:\\"),
          Mount(3, 1, "0:70", "/", "/mnt/d", "9p", "D:\\"), Mount(4, 1, "0:70", "/sub", "/srv/sub", "9p", "E:\\")]


def listing(entries):
    key = r"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Lxss"
    blocks = [f"{key}\n    DefaultDistribution    REG_SZ    {{0}}"]
    blocks += [f"{key}\\{{{number}}}\n    State    REG_DWORD    0x1\n    DistributionName    REG_SZ    {name}\n"
               f"    BasePath    REG_SZ    {path}" for number, (name, path) in enumerate(entries)]
    return "\n" + "\n\n".join(blocks) + "\n"


@pytest.mark.parametrize(("named", "entries", "letter"), [
    ("environment", [("Other", r"C:\x"), ("Ubuntu", r"\\?\D:\wsl\Ubuntu")], "D"),
    ("wslpath", [("Ubuntu", r"d:\wsl")], "D"),
    ("environment", [("Other", r"C:\x")], None),  # this distribution is not listed
    ("environment", [("Ubuntu", r"\\?\UNC\server\share")], None),
    ("environment", [("Ubuntu", r"D:\a"), ("Ubuntu", r"C:\b")], None),
    ("environment", None, None),  # Windows does not answer
    ("nothing", [("Ubuntu", r"D:\wsl")], None),
])
def test_windows_names_the_drive_of_the_linux_disk_or_nothing(monkeypatch, named, entries, letter):
    monkeypatch.setattr(shutil, "which", lambda _: None)  # a service has no Windows folders on its PATH
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    if named == "environment":
        monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")

    def run(command, **options):
        assert options["timeout"]
        if command[0] == "wslpath":
            return SimpleNamespace(returncode=0 if named == "wslpath" else 1,
                                   stdout="\\\\wsl.localhost\\Ubuntu\\\n" if named == "wslpath" else "")
        assert list(command[:2]) == ["/mnt/c/Windows/System32/reg.exe", "query"]
        if entries is None:
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return SimpleNamespace(returncode=0, stdout=listing(entries))

    assert host_windows_drive.ask_windows(MOUNTS, run) == letter
    whole = {letter for letter, mounted in host_windows_drive.drive_mounts(MOUNTS).items()
             if host_windows_drive.whole_drive(mounted)}
    assert whole == {"C", "D"}  # a folder of a drive is not a drive
    covered = [*MOUNTS, Mount(5, 2, "0:5", "/", "/mnt/c", "tmpfs", "tmpfs")]  # no program from a hidden drive
    assert host_windows_drive.ask_windows(covered, run) is None
