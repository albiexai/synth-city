import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def test_agent_mail_cli_writes_only_callers_home_and_no_db(tmp_path):
    install, home, work = tmp_path / "install", tmp_path / "home", tmp_path / "work"
    (install / "scripts").mkdir(parents=True)
    (install / "backend").mkdir()
    shutil.copyfile(BACKEND.parent / "scripts" / "synth-city", install / "scripts" / "synth-city")
    (install / "backend" / "venv").symlink_to(sys.prefix, target_is_directory=True)
    dotenv = install / "backend" / ".env"  # the controller's protected settings, unreadable to the agent user
    dotenv.write_text("DATABASE_URL=sqlite+aiosqlite:///./fixture.sqlite3\n", encoding="utf-8")
    dotenv.chmod(0o000)
    (home / ".claude").mkdir(parents=True)
    (home / ".claude/settings.json").write_text("{}", encoding="utf-8")  # something to back up
    work.mkdir()
    url = "http://127.0.0.1:8123"

    def apply(*argv):
        return subprocess.run(["bash", str(install / "scripts" / "synth-city"), "agent-mail", "apply", *argv],
                              cwd=work, timeout=60, capture_output=True, text=True,
                              env={"PATH": os.defpath, "HOME": str(home), "PYTHONPATH": str(BACKEND),
                                   "PYTHONDONTWRITEBYTECODE": "1"})

    process = apply("claude-code", "--url", url)

    assert process.returncode == 0, process.stderr
    assert "backup failed" not in process.stderr  # no Backup row is attempted without a database
    assert len(list((home / ".albiex-synth-city/backups").glob("pre-agent-mail-user-*.zip"))) == 1
    changed = [Path(line) for line in process.stdout.splitlines()]
    assert changed and all(path.is_relative_to(home) for path in changed)
    hooks = json.loads((home / ".claude/settings.json").read_text(encoding="utf-8"))["hooks"]
    assert url in json.dumps(hooks)
    server = json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["albiex-synth-city-mail"]
    assert server["env"]["SYNTH_CITY_URL"] == url
    assert list(work.iterdir()) == []  # no database, settings or backup in the working directory
    assert sorted(path.name for path in (install / "backend").iterdir()) == [".env", "venv"]

    moved = "http://127.0.0.1:9124"
    assert apply("claude-code", "--url", moved).returncode == 0  # a second apply moves hooks and MCP together
    assert url not in (home / ".claude/settings.json").read_text(encoding="utf-8")
    assert json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"][
        "albiex-synth-city-mail"]["env"]["SYNTH_CITY_URL"] == moved
    for argv in (("unknown-harness", "--url", url), ("claude-code", "--url", "http://x/';id;'")):
        assert apply(*argv).returncode == 3
