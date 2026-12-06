from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.installation import layout
from app.services.installation.engine import CheckContext, CheckResult, _run_checks


@pytest.fixture(autouse=True)
def isolate_default_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "DEDICATED_LAYOUT_PATH", tmp_path / "system" / "layout.toml")
    monkeypatch.setattr(layout.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(layout.getpass, "getuser", lambda: "current-user")


def test_derived_quick_start_defaults_use_current_user(tmp_path):
    result = layout.load_layout()

    assert (result.source, result.path, result.errors) == ("derived", None, [])
    assert result.layout.mode == "quick_start"
    assert result.layout.controller_user == result.layout.agent_user == "current-user"
    assert result.layout.work_root == tmp_path / "home" / "work"
    assert result.layout.tmux_command == ["tmux"]


@pytest.mark.parametrize("selection", ["explicit", "configured", "system", "user"])
def test_dedicated_file_parsed(tmp_path, monkeypatch, selection):
    explicit = tmp_path / "explicit.toml"
    configured = tmp_path / "configured.toml"
    user_file = Path.home() / ".config/albiex-synth-city/layout.toml"
    paths = {
        "explicit": explicit,
        "configured": configured,
        "system": layout.DEDICATED_LAYOUT_PATH,
        "user": user_file,
    }
    use_path = False
    for name, path in paths.items():
        use_path = use_path or name == selection
        if use_path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f'mode = "dedicated"\ncontroller_user = "{name}"\nagent_user = "operator-agent"\n'
                'shared_group = "operators"\ninstall_root = "/example/install"\n'
                'state_dir = "/example/state"\nwork_root = "/example/work"\n'
                'controller_unit = "controller.service"\ntmux_unit = "agent-tmux.service"\n'
                'tmux_command = ["/example/agent-tmux"]\n',
                encoding="utf-8",
            )
    if configured.exists():
        monkeypatch.setattr(settings, "installation_layout_path", str(configured))

    result = layout.load_layout(explicit if selection == "explicit" else None)

    assert (result.source, result.path, result.errors) == ("file", paths[selection], [])
    assert result.layout.mode == "dedicated"
    assert result.layout.controller_user == selection
    assert result.layout.agent_user == "operator-agent"
    assert result.layout.tmux_command == ["/example/agent-tmux"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("contents", "field", "valid_field", "expected_value", "error"),
    [
        ('work_root = 17\nagent_user = "retained-agent"\n',
         "work_root", "agent_user", "retained-agent", "work_root"),
        (None, "work_root", None, "current-user", "unreadable"),
        ('mode = "dedicated"\ncontroller_user = "retained-controller"\n',
         "agent_user", "controller_user", "current-user", "agent_user: missing"),
        ('controller_user = "retained-controller"\nagent_user = "retained-agent"\n',
         "mode", "agent_user", "retained-agent", "mode: missing"),
        ('mode = "quick_start"\ncontroller_user = "current-user"\nagent_user = "current-user"\n'
         'install_root = "/example/install"\nstate_dir = "/example/state"\nwork_root = "/example/work"\n',
         None, "controller_unit", None, None),
    ],
    ids=["invalid-value", "unreadable", "missing-agent-user", "missing-mode", "omitted-nullable-fields"],
)
async def test_partial_layout_marks_dependent_checks_unknown(
    tmp_path, contents, field, valid_field, expected_value, error,
):
    path = tmp_path / "partial.toml"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    result = layout.load_layout(path)
    now = datetime.now(UTC)
    ran = []
    observed_field = "controller_unit" if field is None else "agent_user"

    async def check(context):
        ran.append(getattr(context.layout.layout, observed_field))
        return [CheckResult(id="good", subject=None, area="layout", severity="required", state="pass",
                            summary="checked", evidence={}, fix=None, checked_at=now)]

    def depends(check_id, field):
        return SimpleNamespace(
            id=check_id, area="layout", modes=frozenset({"quick_start", "dedicated"}),
            depends_on_fields=frozenset({field}) if field else frozenset(),
            severity=lambda ctx: "required", run=check,
        )

    probes = [depends("good", valid_field)]
    if field is not None:
        probes.insert(0, depends("bad", field))
    rows = await _run_checks(CheckContext(result, settings, now, None, False), probes)

    assert ran == [expected_value]
    if error is None:
        assert result.errors == []
        assert result.layout.shared_group is None and result.layout.tmux_unit is None
        assert [(row.id, row.state) for row in rows] == [("good", "pass")]
        return
    assert [(row.id, row.state) for row in rows] == [("bad", "unknown"), ("good", "pass")]
    assert error in rows[0].evidence["layout"]


@pytest.mark.parametrize("failure", ["missing", "unreadable", "invalid-toml"])
def test_unreadable_layout_file_falls_back_with_error(tmp_path, failure):
    path = tmp_path / "layout.toml"
    if failure == "unreadable":
        path.mkdir()
    elif failure == "invalid-toml":
        path.write_text('mode = ["unterminated"\n', encoding="utf-8")
    result = layout.load_layout(path)

    assert (result.source, result.path) == ("file", path)
    assert result.errors and result.errors[0].startswith("layout:")
    assert result.layout.mode == "quick_start"


def test_layout_errors_never_contain_values(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, "_detect_wsl", lambda: True)
    path = tmp_path / "layout.toml"
    path.write_text('mode = "s3cr3t-like"\nwsl = false\n'
                    '"s3cr3t-like" = "s3cr3t-like"\n', encoding="utf-8")
    result = layout.load_layout(path)

    assert "s3cr3t-like" not in repr(result.errors)
    assert any(error.startswith("mode:") for error in result.errors)
    assert any(error.startswith("wsl:") for error in result.errors)
    assert result.layout.wsl is True
