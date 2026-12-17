"""C9 release inputs and current product copy are explicit release requirements."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.invariant
def test_all_application_version_fields_match_the_release_version():
    version = (ROOT / "VERSION").read_text().strip()
    # The release version is the newest released CHANGELOG.md section, so a bump
    # without release notes, or notes without a bump, fails here.
    released = re.findall(r"^## \[(\d[^\]]*)\]", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert released and version == released[0]
    package = json.loads((ROOT / "frontend/package.json").read_text())
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text())
    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == version
    project = tomllib.loads((ROOT / "backend/pyproject.toml").read_text())
    uv = tomllib.loads((ROOT / "backend/uv.lock").read_text())
    roots = [entry for entry in uv["package"] if entry.get("source") == {"editable": "."}]
    assert len(roots) == 1
    assert roots[0]["name"] == "albiex-synth-city-backend"
    assert project["project"]["version"] == roots[0]["version"] == version
    from app.config import Settings
    assert Settings().app_version == version
    assert Settings().app_name == "Albiex Synth City"


@pytest.mark.invariant
@pytest.mark.parametrize("drift", [None, "pubspec", "dart"])
def test_android_release_sources_match_version(tmp_path, monkeypatch, drift):
    app = tmp_path / "clients/mobile"
    (app / "lib").mkdir(parents=True)
    (tmp_path / "VERSION").write_text("9.8.7\n")
    pubspec = "9.8.6" if drift == "pubspec" else "9.8.7"
    dart = "9.8.6" if drift == "dart" else "9.8.7"
    (app / "pubspec.yaml").write_text(f"version: {pubspec}+1234\n")
    (app / "lib/app_version.g.dart").write_text(f"const appVersion = '{dart}+1234';\n")

    spec = importlib.util.spec_from_file_location(
        "release_apk", ROOT / "clients/mobile/tool/release_apk.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release, "APP", app)
    if drift is None:
        assert release.check_sources() == ("9.8.7", 1234)
    else:
        with pytest.raises(release.ReleaseError, match="differs"):
            release.check_sources()


def _assert_tui_release_version(tui, version):
    release = subprocess.run(
        ["make", "-n", "release", "VERSION=0.0.1"], cwd=tui,
        capture_output=True, text=True, timeout=20, check=True,
    )
    versions = re.findall(r"-X main\.version=([^\s']+)", release.stdout)
    assert versions == [version] * 4, "TUI release linker version differs from VERSION"


@pytest.mark.invariant
def test_tui_release_binds_all_linker_versions_and_rejects_drift(tmp_path):
    tui = tmp_path / "clients/synth"
    tui.mkdir(parents=True)
    (tmp_path / "VERSION").write_text("9.8.7\n")
    makefile = tui / "Makefile"
    shutil.copyfile(ROOT / "clients/synth/Makefile", makefile)
    _assert_tui_release_version(tui, "9.8.7")

    build = subprocess.run(
        ["make", "-n", "build", "VERSION=dev-fixture"], cwd=tui,
        capture_output=True, text=True, timeout=20, check=True,
    )
    assert "-X main.version=dev-fixture" in build.stdout

    makefile.write_text(makefile.read_text().replace("main.version=$(VERSION)", "main.version=0.0.1"))
    with pytest.raises(AssertionError, match="differs"):
        _assert_tui_release_version(tui, "9.8.7")


@pytest.mark.invariant
def test_release_notes_are_the_director_approved_master_prose():
    text = (ROOT / "CHANGELOG.md").read_text()
    match = re.search(r"^## \[4\.0\.0\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.M | re.S)
    assert match, "The approved [4.0.0] release section is absent"
    body = match.group(1).strip() + "\n"
    # Pin the approved PR818 prose with its two LINK fill-ins resolved to the
    # v4.0.0 tag (PR855). No placeholder may reach the published release notes.
    assert hashlib.sha256(body.encode()).hexdigest() == "3d4e44dd61ad87f74d8018cb1041ab1eed84275ec9a95eeea6926d5380d7f277"
    assert "](LINK)" not in body
    assert "[migration guide](https://github.com/albiexai/synth-city/blob/v4.0.0/docs/guide/migration-v4.md)" in body
    assert "[compatibility design](https://github.com/albiexai/synth-city/blob/v4.0.0/docs/plans/2026-11-06-rename-synth-city/compatibility.md)" in body
    assert body.startswith("# Albiex Synth City v4.0.0 — formerly Claude Deck\n")


def test_current_system_copy_has_the_full_product_first_mention():
    # Real send/inbox paths are also exercised by test_messaging.
    text = (ROOT / "backend/app/services/agent_mail_service.py").read_text()
    assert 'return "Albiex Synth City", "system", None' in text
    assert 'return "Albiex Synth City or Director (recorded before v3.1)", "legacy", None' in text
    assert '[Albiex Synth City Agent Mail]' in text
