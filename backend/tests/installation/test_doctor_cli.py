import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.cli import doctor
from app.models.database import FactoryInstance, HostPolicyOverride
from app.services import host_settings
from app.services.installation import checks, layout
from app.services.installation.checks import permissions, resources
from app.services.installation.engine import CheckResult
from tests.installation.test_checks_machine import fake_tmux


@pytest.fixture(autouse=True)
def isolate_default_layout(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, "DEDICATED_LAYOUT_PATH", tmp_path / "absent.toml")
    monkeypatch.setattr(checks, "EXPECTED_CHECK_IDS", frozenset())


def fixture_check(state, *, severity="required", subject=None, run=None, observation=None):
    async def report(ctx):
        evidence = {"kind": "synthetic"}
        if observation is not None:
            evidence["observation"] = observation
        return [CheckResult(
            id="fixture", subject=subject, area="layout", state=state, severity=severity,
            summary="fixture result", evidence=evidence, fix=None, checked_at=ctx.now,
        )]

    return SimpleNamespace(
        id="fixture", area="layout", modes=frozenset({"quick_start", "dedicated"}),
        depends_on_fields=frozenset(), severity=lambda ctx: severity, run=run or report,
    )


def test_exit_1_on_required_fail():
    assert doctor.main([], registry=[fixture_check("fail")]) == 1


def test_exit_0_on_recommended_warn_only():
    assert doctor.main([], registry=[fixture_check("warn", severity="recommended")]) == 0


def test_exit_2_on_required_unknown():
    assert doctor.main([], registry=[fixture_check("unknown")]) == 2


@pytest.mark.parametrize(("other_state", "exit_code"), [("pass", 0), ("fail", 1), ("unknown", 2)])
def test_not_measurable_observation_does_not_change_doctor_exit(other_state, exit_code, capsys):
    registry = [fixture_check("unknown", observation="not_measurable"), fixture_check(other_state)]
    assert doctor.main(["--json"], registry=registry) == exit_code
    report = json.loads(capsys.readouterr().out)
    assert any(row["state"] == "unknown" and row["evidence"].get("observation") == "not_measurable"
               for row in report["results"])


def test_exit_2_when_expected_id_missing(monkeypatch, capsys):
    monkeypatch.setattr(checks, "EXPECTED_CHECK_IDS", frozenset({"absent", "fixture"}))

    assert doctor.main(["--json"], registry=[fixture_check("pass")]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["missing_check_ids"] == ["absent"]


@pytest.mark.parametrize(
    ("contents", "error"),
    [(None, "layout: unreadable"), ('agent_user = "agent"\n', "mode: missing")],
    ids=["unreadable", "missing-mode"],
)
def test_unreadable_declared_layout_exits_unknown(tmp_path, monkeypatch, capsys, contents, error):
    path = tmp_path / "layout.toml"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(settings, "installation_layout_path", str(path))

    assert doctor.main(["--json"], registry=[]) == 2
    data = json.loads(capsys.readouterr().out)
    assert error in data["layout"]["errors"]


def test_usage_error_exit_3(capsys):
    assert doctor.main(["--scope", "s3cr3t-like"], registry=[]) == 3

    error = capsys.readouterr().err
    assert "usage:" in error
    assert "s3cr3t-like" not in error


def test_json_output_shape(capsys):
    assert doctor.main(["--json", "--scope", "11"],
                       registry=[fixture_check("pass", subject="scope:11")]) == 0

    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "quick_start"
    assert data["layout"] == {"source": "derived", "path": None, "errors": []}
    [result] = data["results"]
    assert result == {
        "id": "fixture", "subject": "scope:11", "area": "layout", "state": "pass",
        "severity": "required", "summary": "fixture result", "evidence": {"kind": "synthetic"},
        "fix": None, "checked_at": result["checked_at"],
    }


@pytest.mark.parametrize("existing", [True, False])
def test_doctor_opens_its_database_read_only(tmp_path, monkeypatch, existing):
    database = tmp_path / "temporary state.sqlite3"
    if existing:
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE fixture (value INTEGER)")
            connection.execute("INSERT INTO fixture VALUES (5)")
            connection.commit()
        finally:
            connection.close()
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database}")

    async def check(ctx):
        async with ctx.session_factory() as session:
            if existing:
                assert await session.scalar(text("SELECT value FROM fixture")) == 5
                with pytest.raises(OperationalError):
                    await session.execute(text("CREATE TEMP TABLE unwanted (value INTEGER)"))
            else:
                with pytest.raises(OperationalError):
                    await session.scalar(text("SELECT 1"))
        return []

    assert doctor.main([], registry=[fixture_check("pass", run=check)]) == 0
    assert database.exists() is existing


@pytest.mark.parametrize("stored, state, threshold", [
    ({"memory_min_mb": 99_999_999}, "warn", "99999999"),
    (None, "pass", "3000"),
    ({"memory_min_mb": -1}, "unknown", None),
    ("no table", "unknown", None),
], ids=["stored_limit", "nothing_stored", "invalid_values", "no_table"])
def test_doctor_uses_the_stored_memory_limit(tmp_path, monkeypatch, capsys, stored, state, threshold):
    database = tmp_path / "state.sqlite3"
    engine = create_engine(f"sqlite:///{database}")
    with engine.begin() as connection:
        FactoryInstance.__table__.create(connection)
        if stored != "no table":
            factory_id = uuid4()
            HostPolicyOverride.__table__.create(connection)
            connection.execute(FactoryInstance.__table__.insert().values(id=1, instance_id=factory_id))
            if stored is not None:
                connection.execute(HostPolicyOverride.__table__.insert().values(factory_id=factory_id, values=stored))
    engine.dispose()
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setattr(settings, "github_min_available_memory_mb", 3000)
    monkeypatch.setattr(settings, "host_monitoring", type(settings.host_monitoring)())
    monkeypatch.setattr(host_settings, "_overrides", {})
    monkeypatch.setattr(host_settings, "_stored_policy_in_use", True)
    monkeypatch.setattr(resources, "_memory_mib", lambda: 8765)
    [memory] = [row for row in resources.CHECKS if row.id == "resources.memory"]

    assert doctor.main(["--json"], registry=[memory, fixture_check("pass")]) == 0

    rows = {row["id"]: row for row in json.loads(capsys.readouterr().out)["results"]}
    assert rows["fixture"]["state"] == "pass"  # the other checks still run
    assert rows["resources.memory"]["state"] == state
    assert rows["resources.memory"]["evidence"].get("threshold_MiB") == threshold


def test_doctor_launcher_loads_backend_dotenv_from_tmp(tmp_path):
    repository = Path(__file__).resolve().parents[3]
    sandbox = tmp_path / "install"
    scripts = sandbox / "scripts"
    backend = sandbox / "backend"
    scripts.mkdir(parents=True)
    backend.mkdir()
    commands = tmp_path / "commands"
    commands.mkdir()
    for command in ("bash", "dirname"):
        (commands / command).symlink_to(shutil.which(command))
    (backend / "venv").symlink_to(sys.prefix, target_is_directory=True)
    # This subprocess exercises the real launcher and dotenv path while the
    # fixture supplies a registry that cannot run live machine probes.
    (backend / "sitecustomize.py").write_text(
        "from app.services.installation import checks\n"
        "checks.EXPECTED_CHECK_IDS = frozenset()\n"
        "checks.registered_checks = lambda: ()\n",
        encoding="utf-8",
    )
    home = tmp_path / "home"
    home.mkdir()
    shutil.copyfile(repository / "scripts" / "synth-city", scripts / "synth-city")
    (backend / ".env").write_text(
        "INSTALLATION_LAYOUT_PATH=./fixture-layout.toml\n"
        "DATABASE_URL=sqlite+aiosqlite:///./fixture.sqlite3\n"
        "TEST_INSTANCE=true\n",
        encoding="utf-8",
    )
    (backend / "fixture-layout.toml").write_text(
        'mode = "dedicated"\ncontroller_user = "controller"\nagent_user = "agent"\n'
        'shared_group = "operators"\ninstall_root = "/example/install"\n'
        'state_dir = "/example/state"\nwork_root = "/example/work"\n'
        'controller_unit = "controller.service"\ntmux_unit = "agent-tmux.service"\n',
        encoding="utf-8",
    )

    process = subprocess.run(
        ["bash", str(scripts / "synth-city"), "doctor", "--json"],
        cwd=tempfile.gettempdir(),
        env={"PATH": str(commands), "HOME": str(home),
             "PYTHONPATH": os.pathsep.join((str(backend), str(repository / "backend"))),
             "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=10,
    )

    assert process.returncode == 0, process.stderr
    data = json.loads(process.stdout)
    assert data["layout"] == {"source": "file", "path": "fixture-layout.toml", "errors": []}
    assert data["mode"] == "dedicated"
    assert not (backend / "fixture.sqlite3").exists()


GITHUB = {
    "github_oauth_client_id": "synthetic-client", "github_oauth_client_secret": "synthetic-oauth-secret",
    "synth_city_public_url": "https://factory.invalid", "operator_token": "synthetic-operator-key",
}


@pytest.mark.parametrize("mode,github,tmux,ordinary,exit_code,state", [
    ("quick_start", False, "plain", "reachable", 0, "pass"),
    ("quick_start", True, "plain", "reachable", 0, "pass"),
    ("quick_start", False, "wrapper, no server", "reachable", 0, "pass"),
    ("quick_start", False, "plain", "refused", 2, "unknown"),
    ("quick_start", False, "socket refused", "reachable", 2, "unknown"),
    ("dedicated", False, "wrapper, server", "reachable", 0, "pass"),
    ("dedicated", False, "wrapper, no server", "reachable", 1, "fail"),
    ("dedicated", False, "plain", "reachable", 2, "unknown"),
])
def test_doctor_exit_for_the_tmux_check(
    tmp_path, monkeypatch, capsys, mode, github, tmux, ordinary, exit_code, state,
):
    path = tmp_path / "layout.toml"
    path.write_text(
        f'mode = "{mode}"\ncontroller_user = "controller"\nagent_user = "agent"\nshared_group = "operators"\n'
        f'install_root = "{tmp_path}"\nstate_dir = "{tmp_path}"\nwork_root = "{tmp_path}"\n'
        'controller_unit = "controller.service"\ntmux_unit = "agent-tmux.service"\n', encoding="utf-8")
    monkeypatch.setattr(settings, "installation_layout_path", str(path))
    for name, value in GITHUB.items():
        monkeypatch.setattr(settings, name, value if github else type(value)())
    fake_tmux(tmp_path, monkeypatch, tmux, ordinary)
    [check] = [row for row in permissions.CHECKS if row.id == "permissions.tmux_socket_reachable"]

    assert doctor.main(["--json"], registry=[check]) == exit_code
    output = capsys.readouterr()
    [row] = json.loads(output.out)["results"]
    assert (row["severity"], row["state"]) == ("required", state)
    assert "usage" not in output.out + output.err and "Permission denied" not in output.out + output.err
