"""The Slack app asks for what the private chat needs, and for nothing more (v4.7, #2764)."""
from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[4] / "docs/guide/slack-app-manifest.yaml"


def test_app_asks_only_for_the_private_chat():
    manifest = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["oauth_config"] == {"scopes": {"bot": [
        "chat:write", "files:read", "files:write", "im:history", "reactions:read", "reactions:write"]}}
    settings, tab = manifest["settings"], manifest["features"]["app_home"]
    assert settings["event_subscriptions"] == {"bot_events": ["message.im", "reaction_added"]}
    assert settings["socket_mode_enabled"] and not settings["org_deploy_enabled"]
    assert not settings["token_rotation_enabled"]  # the factory stores one token and does not renew it
    assert tab["messages_tab_enabled"] and not tab["messages_tab_read_only_enabled"]
