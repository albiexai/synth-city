import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def test_agent_mail_cli_writes_only_callers_home_and_no_db(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude/settings.json").write_text("{}", encoding="utf-8")  # something to back up
    work.mkdir()
    url = "http://127.0.0.1:8123"

    process = subprocess.run(
        [sys.executable, "-m", "app.cli.agent_mail", "apply", "claude-code", "--url", url],
        cwd=work, env={"PATH": os.defpath, "HOME": str(home), "PYTHONPATH": str(BACKEND),
                       "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=60,
    )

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

    usage = subprocess.run([sys.executable, "-m", "app.cli.agent_mail", "apply", "unknown-harness", "--url", url],
                           cwd=work, env={"PATH": os.defpath, "HOME": str(home), "PYTHONPATH": str(BACKEND)},
                           capture_output=True, text=True, timeout=60)
    assert usage.returncode == 3
