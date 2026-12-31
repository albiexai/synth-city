"""``dev.sh`` prints a sign-in link when the web app is ready (v4.7, #2646).

Each test runs a copy of the script in a temporary installation, with free ports and small stub servers.
"""
import json
import os
import pty
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
FACTORY, OTHER_FACTORY = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
LINK = "SYNTHETIC LINK"
LAST_LINE = "Press Ctrl+C to stop all servers."
OTHERS = "Other computers need GitHub sign-in"

SERVER = '''
import http.server, json, pathlib, sys, time
role = pathlib.Path(sys.argv[1])
setup = json.loads(role.with_suffix(".json").read_text())
def goes():
    return role.with_suffix(".go").exists()
while setup["waits"] == "to listen" and not goes():
    time.sleep(0.05)
if setup["exits"]:
    sys.exit(1)

class Answer(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(setup["status"], separators=(",", ":")).encode() if self.path != "/health" else b"{}"
        with role.with_suffix(".log").open("a") as log:
            log.write(self.path + "\\n")
        self.send_response(503 if setup["waits"] == "to answer" and not goes() else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass

http.server.ThreadingHTTPServer((setup["host"], setup["port"]), Answer).serve_forever()
'''


def status(instance=FACTORY, **fields):
    return {"signin_enabled": True, "instance_id": instance, "local_signin_available": True} | fields


@contextmanager
def reserve_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        yield listener.getsockname()[1]


class Installation:
    def __init__(self, root: Path):
        self.root, self.process, self.output = root, None, ""
        with reserve_port() as controller, reserve_port() as web, reserve_port() as alternate:
            self.port = {"controller": controller, "web": web}
            self.alternate_web_port = alternate
        for folder in ("scripts", "backend/venv/bin", "frontend/node_modules", "stubs"):
            (root / folder).mkdir(parents=True)
        (root / "backend/venv/bin/activate").touch()
        shutil.copy(SCRIPTS / "dev.sh", root / "scripts")
        self.edit("BACKEND_PORT=8000\n", f"BACKEND_PORT={self.port['controller']}\n")
        self.edit("FRONTEND_PORT=5173\n", f"FRONTEND_PORT={self.port['web']}\n")
        (root / "server.py").write_text(SERVER, encoding="utf-8")
        self.command("scripts/synth-city", f'echo "$@" >> "{root}/ran"; [ -t 1 ] && echo "{LINK}"')
        # Only exact process ids: a search by name could find a real server.
        self.command("stubs/pgrep", '[ "$1" = -P ] && exec /usr/bin/pgrep "$@"; exit 1')
        self.command("stubs/lsof", "exit 1")
        # npm stays the parent of the server, as with the real Vite.
        self.command("stubs/uvicorn", f"exec '{sys.executable}' '{root}/server.py' '{root}/controller'")
        self.command("stubs/npm", f"'{sys.executable}' '{root}/server.py' '{root}/web'; exit 1")
        self.server("controller")
        self.server("web")

    def command(self, name: str, body: str):
        (self.root / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (self.root / name).chmod(0o755)

    def server(self, role, answer=None, host="127.0.0.1", port=None, waits="", exits=False):
        (self.root / f"{role}.json").write_text(json.dumps({
            "status": answer or status(), "host": host, "port": port or self.port[role], "waits": waits,
            "exits": exits}))

    def edit(self, old: str, new: str):
        script = self.root / "scripts/dev.sh"
        text = script.read_text(encoding="utf-8")
        assert text.count(old) == 1
        script.write_text(text.replace(old, new), encoding="utf-8")

    def start(self, *args, terminal=True):
        read, write = pty.openpty() if terminal else os.pipe()
        self.process = subprocess.Popen(
            ["bash", str(self.root / "scripts/dev.sh"), "start", *args], cwd=self.root, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=write, stderr=write,
            env={"HOME": str(self.root), "PATH": f"{self.root}/stubs:/usr/bin:/bin"})
        os.close(write)
        self.reader = threading.Thread(target=self._read, args=(read,))
        self.reader.start()
        return self

    def _read(self, source):
        try:
            while data := os.read(source, 4096):
                self.output += data.decode().replace("\r\n", "\n")
        except OSError:  # a terminal without a writer
            pass
        os.close(source)

    def until(self, found, seconds=20):
        end = time.monotonic() + seconds
        while not found():
            assert time.monotonic() < end, self.output
            time.sleep(0.05)

    def says(self, text):
        self.until(lambda: text in self.output)
        return self

    def asked(self, role, path="/api/v1/auth/status"):
        log = self.root / f"{role}.log"
        self.until(lambda: log.exists() and path in log.read_text())

    def end(self) -> str:
        """Stop the servers. The answer is what came after the start message of v4.6."""
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(20)
        self.reader.join(20)
        return self.output.split(LAST_LINE, 1)[1].split("\nShutting down servers...")[0].strip()

    def ran(self):
        return (self.root / "ran").read_text().splitlines() if (self.root / "ran").exists() else []


@pytest.fixture
def installation(tmp_path):
    made = Installation(tmp_path)
    yield made
    if made.process is not None:
        try:
            os.killpg(made.process.pid, signal.SIGKILL)  # its own session, so only what this test started
        except ProcessLookupError:
            pass
        made.process.wait(20)


@pytest.fixture
def other_program(installation):
    """Another program on this computer. It can pass the requests on, so it can also give the right id."""
    started = []

    def start(host="127.0.0.1", answer=None):
        installation.server("other", answer, host, installation.port["web"])
        started.append(subprocess.Popen(
            [sys.executable, str(installation.root / "server.py"), str(installation.root / "other")]))

        def listens():
            with socket.socket() as client:
                return client.connect_ex((host, installation.port["web"])) == 0
        installation.until(listens)

    yield start
    for process in started:
        process.kill()
        process.wait(20)


@pytest.mark.parametrize("waits, args", [
    ("to listen", ()), ("to answer", ("--host", "localhost")), ("to answer", ("--host", "127.0.0.1")),
])
def test_the_link_appears_after_the_web_app_answers(installation, waits, args):
    installation.server("web", waits=waits)
    installation.start(*args).says(LAST_LINE)
    installation.asked("controller")
    time.sleep(1.2)
    assert installation.ran() == []
    (installation.root / "web.go").touch()
    installation.says(LINK)
    assert installation.process.poll() is None
    assert installation.end() == LINK
    assert installation.ran() == [f"sign-in --port {installation.port['web']}"]


@pytest.mark.parametrize("instance", [FACTORY, OTHER_FACTORY], ids=["same-id", "other-id"])
def test_another_program_on_the_port_gets_no_link(installation, other_program, instance):
    """Vite moved to the next free port. The other program can even give our controller's id."""
    other_program(answer=status(instance))
    installation.server("web", port=installation.alternate_web_port)
    installation.start().says("No sign-in link: another program uses port")
    assert installation.process.poll() is None
    installation.end()
    assert installation.ran() == []


def test_another_program_on_a_second_address_gets_no_link(installation, other_program):
    """A browser can choose either address for localhost."""
    other_program(host="127.0.0.2")
    installation.start().says("No sign-in link: another program uses port")
    installation.end()
    assert installation.ran() == []


@pytest.mark.parametrize("answer, reason", [
    (status(OTHER_FACTORY), "the web app uses another controller"),
    (status(local_signin_available=False), "the controller does not take the web app for a local one"),
])
def test_the_web_app_must_reach_this_controller_locally(installation, answer, reason):
    installation.server("web", answer)
    installation.start().says(f"No sign-in link: {reason}")
    installation.end()
    assert installation.ran() == []


def test_a_failing_command_does_not_stop_the_servers(installation):
    installation.command("scripts/synth-city", "echo first >&2; echo 'The reason.' >&2; exit 2")
    installation.start().says("No sign-in link: The reason.\n")
    time.sleep(0.5)
    for role in ("controller", "web"):
        with socket.create_connection(("127.0.0.1", installation.port[role]), 5):
            pass
    assert installation.end() == "No sign-in link: The reason."


def test_without_a_terminal_only_the_command_is_named(installation):
    installation.start(terminal=False).says(f"./scripts/synth-city sign-in --port {installation.port['web']}")
    installation.end()
    assert installation.ran() == []


def test_an_unknown_owner_of_the_port_gets_only_the_command(installation):
    """As on a system without /proc."""
    installation.edit("[ ! -r /proc/net/tcp ]", "[ ! -r /missing ]")
    installation.start().says(f"run: ./scripts/synth-city sign-in --port {installation.port['web']}")
    installation.end()
    assert installation.ran() == []


def test_the_wait_has_an_end(installation):
    installation.edit("SECONDS + 30", "SECONDS + 2")
    installation.server("web", waits="to answer")
    installation.start().says("No sign-in link: the web app did not answer on port")
    assert installation.process.poll() is None
    installation.end()
    assert installation.ran() == []


def test_a_lan_only_host_gets_no_link(installation):
    for role in ("controller", "web"):
        installation.server(role, host="127.0.0.2")
    installation.start("--host", "127.0.0.2").says("nothing listens on localhost")
    assert OTHERS in installation.end()
    assert installation.ran() == []


def test_a_host_for_every_address_gets_the_link_and_the_note(installation):
    for role in ("controller", "web"):
        installation.server(role, host="0.0.0.0")
    installation.start("--host", "0.0.0.0").says(LINK)
    assert OTHERS in installation.end()


def test_the_wait_ends_with_vite(installation):
    installation.server("web", waits="to listen", exits=True)
    installation.start().says(LAST_LINE)
    installation.asked("controller")
    (installation.root / "web.go").touch()
    installation.process.wait(15)
    assert installation.end() == "No sign-in link: a server has ended."
    assert installation.ran() == []


def test_with_the_switch_off_nothing_is_new(installation):
    answer = status()
    del answer["local_signin_available"]
    for role in ("controller", "web"):
        installation.server(role, answer, host="0.0.0.0")
    installation.start("--host", "0.0.0.0").says(LAST_LINE)
    installation.asked("controller")
    time.sleep(1.5)
    assert installation.end() == ""
    assert installation.ran() == [] and not (installation.root / "web.log").exists()


def test_the_installer_names_both_commands(tmp_path):
    """The real script with stub commands. It installs nothing."""
    for folder in ("scripts", "backend/venv/bin", "frontend", "docs", "stubs"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "backend/venv/bin/activate").touch()
    shutil.copy(SCRIPTS / "install.sh", tmp_path / "scripts")
    for name, body in {"python3": "echo Python 3.12.0", "node": "echo v24.15.0", "npm": "", "pip": ""}.items():
        (tmp_path / "stubs" / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / "stubs" / name).chmod(0o755)
    run = subprocess.run(
        ["bash", str(tmp_path / "scripts/install.sh")], capture_output=True, text=True, timeout=30,
        env={"HOME": str(tmp_path), "PATH": f"{tmp_path}/stubs:/usr/bin:/bin"})
    assert run.returncode == 0, run.stdout + run.stderr
    end = run.stdout.split("Setup complete!", 1)[1]
    assert end.index("./scripts/dev.sh") < end.index("./scripts/synth-city sign-in --port 5173")
