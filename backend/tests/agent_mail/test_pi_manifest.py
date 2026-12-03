"""Keep the Pi tool list equal to the real standalone MCP server."""
import importlib.util
import sys
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def sync_module():
    path = Path(__file__).resolve().parents[3] / "integrations/pi-agent-mail/sync_manifest.py"
    spec = importlib.util.spec_from_file_location("fixture_pi_manifest_sync", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.invariant
def test_manifest_matches_real_mcp_tools_without_registration(sync_module, monkeypatch):
    def reject_http(*args, **kwargs):
        raise AssertionError("Schema inspection must not make an HTTP request")

    monkeypatch.setattr(httpx, "request", reject_http)
    monkeypatch.setenv("SYNTH_CITY_PROVIDER", "pi-cli")
    expected = sync_module.render_manifest()
    path = Path(sync_module.__file__).with_name("manifest.ts")
    assert path.read_text() == expected
    for name in (
        "synth_city_get_backlog_coordination", "synth_city_report_backlog_assessment",
        "synth_city_report_owner_followup",
        "synth_city_get_operator_action_contexts", "synth_city_prepare_operator_action_contexts",
        "synth_city_prepare_work_remaining_summary", "synth_city_render_github_summary",
        "synth_city_get_team_summary", "synth_city_update_team_parent_issue",
        "synth_city_supervisor_checkin", "synth_city_watch_required_checks",
        "synth_city_request_scope_amendment", "synth_city_record_revision_review",
        "synth_city_withdraw_revision_review", "synth_city_end_submitted_revision",
        "synth_city_settle_accepted_revision", "synth_city_record_head_review",
        "synth_city_get_review_binding",
        "synth_city_list_campaign_design_reviews", "synth_city_record_campaign_design_verdict",
        "synth_city_preflight_request",
        "synth_city_leader_end_stopped",
    ):
        assert f'"name": "{name}"' in expected
    public, private = expected.split("export const privateTools = ")
    assert "__synth_city_mail_close_generation" not in public
    assert '"name": "__synth_city_mail_close_generation"' in private


def test_sync_manifest_check_reports_drift_and_write_mode_writes_the_list(sync_module, monkeypatch, tmp_path, capsys):
    # Scenario: --check reports drift without writing (was test_check_reports_drift_without_writing)
    check_dir = tmp_path / "check"
    check_dir.mkdir()
    with monkeypatch.context() as patch:
        path = check_dir / "manifest.ts"
        path.write_text("stale list\n")
        patch.setattr(sync_module, "__file__", str(check_dir / "sync_manifest.py"))
        patch.setattr(sync_module, "render_manifest", lambda: "current list\n")
        patch.setattr(sys, "argv", ["sync_manifest.py", "--check"])
        assert sync_module.main() == 1
        assert path.read_text() == "stale list\n"
        assert "differs" in capsys.readouterr().out
        path.write_text("current list\n")
        assert sync_module.main() == 0

    # Scenario: write mode writes the current list (was test_sync_writes_current_list)
    write_dir = tmp_path / "write"
    write_dir.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(sync_module, "__file__", str(write_dir / "sync_manifest.py"))
        patch.setattr(sync_module, "render_manifest", lambda: "current list\n")
        patch.setattr(sys, "argv", ["sync_manifest.py"])
        assert sync_module.main() == 0
        assert (write_dir / "manifest.ts").read_text() == "current list\n"
