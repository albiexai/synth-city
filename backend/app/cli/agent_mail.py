"""Install or repair Agent Mail for the calling user only, without the controller or its database."""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from collections.abc import Callable
from pathlib import Path


# A controller address only: scheme, host and an optional port. It is written into hook commands and MCP settings.
_CONTROLLER_URL = re.compile(r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?")


def _controller_url(value: str) -> str:
    if not _CONTROLLER_URL.fullmatch(value):
        raise argparse.ArgumentTypeError("expected http(s)://host[:port]")
    return value


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: invalid arguments\n")


def _harnesses() -> dict[str, tuple[Callable, Callable[[], list[Path]]]]:
    """Each harness's apply function and the configuration files it may change, in the caller's home."""
    from app.services import agent_mail_install_service as mail
    from app.utils.path_utils import get_claude_user_config_file, get_claude_user_settings_file

    return {
        "claude-code": (mail.apply_claude_code_install,
                        lambda: [get_claude_user_settings_file(), get_claude_user_config_file()]),
        "codex-cli": (mail.apply_codex_install,
                      lambda: [mail.get_codex_home() / "config.toml", mail.codex_hooks_path()]),
        "copilot-cli": (mail.apply_copilot_install,
                        lambda: [mail.get_copilot_home() / "mcp-config.json", mail.copilot_hooks_path()]),
        "opencode-cli": (mail.apply_opencode_install,
                         lambda: [*mail.opencode_config_paths(), mail.opencode_plugin_path(),
                                  mail.opencode_question_deny_ledger_path()]),
        "muse-cli": (mail.apply_muse_install, lambda: [mail.muse_settings_path()]),
        "antigravity-cli": (mail.apply_antigravity_install,
                            lambda: [mail.antigravity_mcp_config_path(), mail.antigravity_hooks_path()]),
    }


def _snapshot(paths: list[Path]) -> dict[Path, bytes | None]:
    contents = {}
    for path in paths:
        try:
            contents[path] = path.read_bytes()
        except OSError:
            contents[path] = None
    return contents


def main(argv: list[str] | None = None) -> int:
    harnesses = _harnesses()
    parser = _Parser(prog="synth-city agent-mail", description="Set up Agent Mail for the calling user.")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    apply = commands.add_parser("apply", help="Install or repair Agent Mail for one harness.")
    apply.add_argument("harness", choices=sorted(harnesses))
    apply.add_argument("--url", required=True, type=_controller_url,
                       help="The controller URL the hooks and MCP server call: http(s)://host[:port].")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)

    install, config_paths = harnesses[args.harness]
    before = _snapshot(config_paths())
    try:
        asyncio.run(install(None, base_url=args.url))
    except Exception as exc:
        print(f"agent-mail apply {args.harness} failed: {exc}", file=sys.stderr)
        return 1
    after = _snapshot(config_paths())
    for path in sorted(path for path in after if after[path] != before.get(path)):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
