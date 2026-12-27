"""Everyone signs in, always (v4.7). These names belonged to the mode without sign-in and must not come back."""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.invariant

REPOSITORY = Path(__file__).resolve().parents[2]
SEARCHED = ("backend/app", "frontend/src")
SUFFIXES = {".py", ".ts", ".tsx"}
OLD_CODE = re.compile(r"\b(?:signin_enabled|required_signin|require_signin)\(|require_signin_configured|signin_off")
RETIRED_SETTING = re.compile(r"\bsettings\.(?:mail_capability_tokens_required|signin_required)\b")
# config.py keeps the retired fields. The upgrade check reads the .env of a v4.6 factory into its own V46Settings.
MAY_NAME_A_RETIRED_SETTING = {"backend/app/config.py", "backend/app/services/installation/upgrade_check.py"}


def old_names(root: Path) -> list[str]:
    found = []
    for folder in SEARCHED:
        files = [path for path in sorted((root / folder).rglob("*")) if path.suffix in SUFFIXES]
        assert files, f"{folder} has no source file"
        for path in files:
            name = path.relative_to(root).as_posix()
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if OLD_CODE.search(line) or (name not in MAY_NAME_A_RETIRED_SETTING and RETIRED_SETTING.search(line)):
                    found.append(f"{name}:{number}: {line.strip()}")
    return found


def test_the_old_mode_is_gone():
    assert old_names(REPOSITORY) == []


@pytest.mark.parametrize("line", [
    "if signin_enabled():", "if user_sessions.required_signin():", "dependencies=[Depends(require_signin())]",
    "Depends(require_signin_configured)", "const mode = 'signin_off'",
    "if settings.mail_capability_tokens_required:", "if user_sessions.settings.signin_required:",
])
@pytest.mark.parametrize("name", ["backend/app/api/v1/new.py", "frontend/src/features/new.tsx"])
def test_an_old_name_is_found(tmp_path, name, line):
    for file in ("backend/app/main.py", "frontend/src/main.tsx", name):
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("signin_enabled: true\n")  # the field of /auth/status stays
    assert old_names(tmp_path) == []
    (tmp_path / name).write_text(f"first\n{line}\n")
    assert old_names(tmp_path) == [f"{name}:2: {line}"]


def test_only_the_two_named_files_may_read_a_retired_setting(tmp_path):
    for name in (*MAY_NAME_A_RETIRED_SETTING, "frontend/src/main.tsx", "backend/app/services/config.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("settings.mail_capability_tokens_required\n")
    assert [entry.split(":")[0] for entry in old_names(tmp_path)] == ["backend/app/services/config.py", "frontend/src/main.tsx"]
