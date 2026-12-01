"""Tests for normalized provider API errors."""
from types import SimpleNamespace

import pytest


def test_provider_status_unknown_provider_returns_structured_404():
    from app.api.v1 import providers as providers_api

    with pytest.raises(providers_api.HTTPException) as exc_info:
        providers_api.get_provider_status("missing-provider")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail["code"] == "unknown_provider"
    assert exc_info.value.detail["provider"] == "missing-provider"


def test_provider_doctor_unsupported_capability_returns_contract_error():
    from app.api.v1 import providers as providers_api

    with pytest.raises(providers_api.HTTPException) as exc_info:
        providers_api.get_provider_doctor("claude-code")

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == {
        "code": "unsupported_operation",
        "message": "Claude Code does not support doctor diagnostics",
        "provider": "claude-code",
        "operation": "doctor diagnostics",
        "capability": "doctor",
    }


def test_provider_mcp_inventory_wrong_provider_returns_contract_error():
    from app.api.v1 import providers as providers_api

    with pytest.raises(providers_api.HTTPException) as exc_info:
        providers_api.get_provider_mcp_inventory("claude-code")

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "unsupported_provider_operation"
    assert exc_info.value.detail["provider"] == "claude-code"
    assert exc_info.value.detail["operation"] == "MCP inventory"
    assert exc_info.value.detail["supported_providers"] == ["codex-cli"]


def test_provider_launch_options_supports_non_codex_provider():
    from app.api.v1 import providers as providers_api

    response = providers_api.get_provider_launch_options("claude-code")

    assert response["provider"] == "claude-code"
    assert response["supported_launch_modes"] == ["plain", "worktree", "resume"]
    assert response["bedrock_supported"] is True


@pytest.mark.invariant
def test_provider_launch_options_excludes_copilot_bedrock_options():
    from app.api.v1 import providers as providers_api

    response = providers_api.get_provider_launch_options("copilot-cli")

    assert response["provider"] == "copilot-cli"
    assert response["bedrock_supported"] is False
    assert "aws_profile" not in response["supported_launch_options"]
    assert "bedrock_model" not in response["supported_launch_options"]


def test_provider_launch_options_uses_codex_config_service(monkeypatch):
    from app.api.v1 import providers as providers_api

    class FakeCodexConfigService:
        def get_launch_options(self):
            return {
                "provider": "codex-cli",
                "model_options": [{"value": "gpt-5-codex", "label": "GPT-5 Codex"}],
                "profile_options": [{"value": "reviewer", "label": "reviewer"}],
            }

    from app.services.providers import launch_options

    monkeypatch.setattr(launch_options, "CodexConfigService", FakeCodexConfigService)

    response = providers_api.get_provider_launch_options("codex-cli")

    assert response["provider"] == "codex-cli"
    assert response["model_options"][0]["value"] == "gpt-5-codex"
    assert response["profile_options"][0]["value"] == "reviewer"
    assert response["reasoning_effort_options"][-1]["value"] == "xhigh"


