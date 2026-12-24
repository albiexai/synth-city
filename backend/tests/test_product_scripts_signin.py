"""#2975: the administrator's scripts with required sign-in.

Each script runs against a stub that answers 401 to a protected request without the key. No real factory, process or
key is used.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.invariant

ROOT = Path(__file__).resolve().parents[2]
FACTORY = ROOT / "scripts" / "product-factory"
KEY = "synthetic-operator-key"
FROZEN = [{"pid": 0, "proc_start": "synthetic"}]


class Stub:
    def __init__(self):
        self.requests: list[tuple[str, str, bool]] = []  # method, path, whether the key was sent
        self.signin = True
        self.broken: set[str] = set()
        self.cut_off: set[str] = set()  # the answer ends before its announced length
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?")[0]
                keyed = self.headers.get("X-Synth-City-Operator-Token") == KEY
                stub.requests.append((self.command, path, keyed))
                public = {"/health": {"status": "running"}, "/api/v1/auth/status": {"signin_enabled": stub.signin}}
                if path in public:
                    status, body = 200, public[path]
                elif stub.signin and not keyed:
                    status, body = 401, {"detail": "signin_required"}
                else:
                    status, body = (500 if path in stub.broken else 200), {"autonomy_enabled": False, "slots": []}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data) + (5 if path in stub.cut_off else 0)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    server = Stub()
    yield server
    server.close()


def _settings(tmp_path, key):
    path = tmp_path / "controller" / "backend" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("OTHER=kept\n" + ("" if key is None else f"OPERATOR_TOKEN={key}\n"))
    return path


def _productctl(tmp_path, monkeypatch, stub, command):
    script = FACTORY / "productctl"
    text = script.read_text().replace("/opt/albiex-synth-city-product", str(tmp_path))
    text = text.replace("127.0.0.1:8011", stub.url.removeprefix("http://"))
    monkeypatch.setattr(sys, "argv", ["productctl", command])
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with redirect_stdout(io.StringIO()):
        try:
            exec(compile(text, str(script), "exec"), {"__name__": "__main__", "__file__": str(script)})
        except SystemExit as exc:
            return exc.code
    return 0


@pytest.mark.parametrize("key,signin,problem", [
    (KEY, True, None), (None, True, "no operator key"), ("", True, "no operator key"),
    ("synthetic-wrong-key", True, "refused"), ("", False, None),  # a factory without a key, as before
])
def test_productctl_sends_the_key_from_the_settings_file_and_says_when_it_is_unusable(
        tmp_path, monkeypatch, stub, key, signin, problem):
    stub.signin = signin
    _settings(tmp_path, key)

    result = _productctl(tmp_path, monkeypatch, stub, "pause")

    if problem is None:
        assert result == 0 and stub.requests == [("PATCH", "/api/v1/agent-teams/presets/1", key == KEY)]
    else:
        assert problem in result and "synthetic-wrong-key" not in result


def test_productctl_sign_in_runs_the_cli_as_the_controller_user_on_the_factory_port(tmp_path, monkeypatch, stub):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr(subprocess, "run", run)

    assert _productctl(tmp_path, monkeypatch, stub, "sign-in") == 7  # the CLI's own exit code
    # Nothing is captured: the CLI shows the link only on the administrator's terminal.
    assert calls == [(["sudo", "-H", "-u", "deckproductctl", str(tmp_path / "venv/bin/python"), "-m",
                       "app.cli.sign_in", "--port", str(stub.server.server_port)],
                      {"cwd": str(tmp_path / "controller/backend")})]


def _load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(FACTORY / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _team_supervisor(tmp_path, monkeypatch, url, key, armed):
    """One run of the guard. Returns what it recorded about the team."""
    module = _load("team-supervisor")
    if armed:
        (tmp_path / "armed").write_text("")
    supervisor = module.Supervisor({
        "api": url + "/api/v1", "operator_env": str(_settings(tmp_path, key)), "preset_id": 3, "slot_ids": [],
        "scope_ids": [4], "state_path": str(tmp_path / "state.json"), "hold_path": str(tmp_path / "HOLD.json"),
        "armed_path": str(tmp_path / "armed")})
    monkeypatch.setattr(supervisor, "freeze", lambda: FROZEN)
    monkeypatch.setattr(supervisor, "bindings", lambda: [])
    module.run(supervisor)
    incident = supervisor.state.get("incident")
    return incident and (incident["reason"], incident["autonomy_off_verified"], incident["frozen_processes"])


def _product_supervisor(tmp_path, monkeypatch, url, key, armed):
    module = _load("product-supervisor")
    for name, value in (("BASE", tmp_path), ("STATE", tmp_path / "state"), ("OPS", tmp_path / "ops"),
                        ("API", url + "/api/v1"), ("freeze_product_execution", lambda: FROZEN)):
        monkeypatch.setattr(module, name, value)
    # The script names the factory user's session folder outright. A test must never read a real home.
    monkeypatch.setattr(module, "pathlib", SimpleNamespace(
        Path=lambda path: tmp_path / "sessions" if str(path).startswith("/home/") else Path(path)))
    for directory in ("state", "ops"):
        (tmp_path / directory).mkdir()
    _settings(tmp_path, key)
    if armed:
        (tmp_path / "state" / "arming-requested").write_text("")
    module.tick()
    hold = tmp_path / "ops" / "HOLD.json"
    if not hold.exists():
        return None
    event = json.loads(hold.read_text())
    return event["kind"], event["autonomy_off_verified"], event["frozen_processes"]


SUPERVISORS = [(_team_supervisor, "supervision_URLError"), (_product_supervisor, "controller_unavailable")]


@pytest.mark.parametrize("supervise,controller_gone", SUPERVISORS)
@pytest.mark.parametrize("key,armed", [(None, True), ("", True), ("synthetic-wrong-key", True), (None, False)])
def test_a_supervisor_without_a_usable_key_freezes_an_armed_team_and_records_autonomy_unverified(
        tmp_path, monkeypatch, stub, capsys, supervise, controller_gone, key, armed):
    recorded = supervise(tmp_path, monkeypatch, stub.url, key, armed)

    assert recorded == (("operator_key_unavailable", False, FROZEN) if armed else None)
    assert ("GET", "/health", False) in stub.requests  # liveness needs no key
    said = capsys.readouterr()
    assert "operator key" in said.err and "synthetic-wrong-key" not in said.out + said.err


@pytest.mark.parametrize("supervise,controller_gone", SUPERVISORS)
def test_a_supervisor_with_an_empty_key_and_sign_in_off_works_as_before(
        tmp_path, monkeypatch, stub, capsys, supervise, controller_gone):
    stub.signin = False

    recorded = supervise(tmp_path, monkeypatch, stub.url, "", True)

    assert (recorded or ("",))[0] != "operator_key_unavailable"
    assert any(path.startswith("/api/v1/agent-teams/presets/") for _, path, _ in stub.requests)
    assert "operator key" not in capsys.readouterr().err


@pytest.mark.parametrize("supervise,controller_gone", SUPERVISORS)
def test_a_controller_that_is_down_is_not_reported_as_a_missing_key(
        tmp_path, monkeypatch, supervise, controller_gone):
    gone = Stub()
    gone.close()

    assert supervise(tmp_path, monkeypatch, gone.url, KEY, True) == (controller_gone, False, FROZEN)


def _key_file(tmp_path, text=KEY + "\n", mode=0o600):
    path = tmp_path / "operator-key"
    path.write_text(text)
    path.chmod(mode)
    return path


def _environment(tmp_path, **extra):
    """A script's whole environment. Nothing else of the caller's reaches it, and its settings folders are the test's."""
    folders = dict.fromkeys(("HOME", "CURL_HOME", "XDG_CONFIG_HOME", "TMPDIR"), str(tmp_path))
    return {"PATH": os.environ["PATH"], **folders, **extra}


def _commands_api(tmp_path, stub, *arguments, base_url=None, bash=("bash",), extra=None):
    env = _environment(tmp_path, **{"BASE_URL": base_url or stub.url + "/api/v1", **(extra or {})})
    if arguments:
        env["http_proxy"] = "http://127.0.0.1:9"  # a request with the key must not go to a proxy
    # -x: a trace must not print the key either.
    return subprocess.run([*bash, "-x", str(ROOT / "backend" / "test_commands_api.sh"), *arguments],
                          env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("signin,with_file", [(True, True), (True, False), (False, False), (None, False)])
def test_the_commands_api_script_needs_the_key_file_only_when_sign_in_is_on(tmp_path, stub, signin, with_file):
    stub.signin = bool(signin)
    if signin is None:  # unreadable: what did arrive says "off", but the request failed
        stub.cut_off = {"/api/v1/auth/status"}
    (tmp_path / ".curlrc").write_text("verbose\n")  # it would print the key header if curl read it

    result = _commands_api(tmp_path, stub, *(["--operator-token-file", str(_key_file(tmp_path))] if with_file else []))

    protected = [keyed for _, path, keyed in stub.requests if path.startswith("/api/v1/commands")]
    assert KEY not in result.stdout + result.stderr
    if signin is None:
        assert result.returncode != 0 and "could not read" in result.stderr and protected == []
    elif signin and not with_file:
        assert result.returncode != 0 and "--operator-token-file" in result.stderr and protected == []
    else:
        assert result.returncode == 0, result.stderr
        assert protected and set(protected) == {with_file}


@pytest.mark.parametrize("bash,extra", [(("bash",), {"operator_token": "exported"}), (("bash", "-a"), {})])
def test_the_key_never_reaches_a_child_process(tmp_path, monkeypatch, stub, bash, extra):
    monkeypatch.setenv("SYNTHETIC_UNRELATED", "of the caller")
    facts = tmp_path / "curl-facts"  # the double writes these words only, never an argument or a variable
    (tmp_path / "curl").write_text(f"""#!/bin/sh
echo ran >> '{facts}'
env | grep -q '{KEY}' && echo key-in-environment >> '{facts}'
case "$*" in *'{KEY}'*) echo key-in-arguments >> '{facts}' ;; esac
case "$*" in *'::1,factory.invalid'*) echo own-proxy-kept >> '{facts}' ;; esac
[ -n "$SYNTHETIC_UNRELATED" ] && echo caller-environment >> '{facts}'
exec '{shutil.which("curl")}' "$@"
""")
    (tmp_path / "curl").chmod(0o755)

    result = _commands_api(tmp_path, stub, "--operator-token-file", str(_key_file(tmp_path)), bash=bash, extra={
        **extra, "PATH": f"{tmp_path}:{os.environ['PATH']}", "no_proxy": "factory.invalid"})

    assert result.returncode == 0 and set(facts.read_text().split()) == {"ran", "own-proxy-kept"}


@pytest.mark.parametrize("problem", ["open mode", "link", "missing", "empty", "two lines", "plain http elsewhere",
                                     "a name that starts like loopback"])
def test_an_unsafe_key_file_or_address_is_refused_before_any_request(tmp_path, stub, problem):
    path, base_url = _key_file(tmp_path), None
    if problem == "open mode":
        path.chmod(0o640)
    elif problem == "link":
        (tmp_path / "link").symlink_to(path)
        path = tmp_path / "link"
    elif problem == "missing":
        path = tmp_path / "nowhere"
    elif problem in ("empty", "two lines"):
        path = _key_file(tmp_path, "" if problem == "empty" else f"{KEY}\nsecond\n")
    else:
        base_url = ("http://192.0.2.1:9" if problem == "plain http elsewhere" else "http://127.0.0.1.invalid") + "/api/v1"

    result = _commands_api(tmp_path, stub, "--operator-token-file", str(path), base_url=base_url)

    assert result.returncode != 0 and "operator token" in result.stderr
    assert stub.requests == [] and KEY not in result.stdout + result.stderr


@pytest.mark.parametrize("with_file", [True, False])
def test_the_agent_mail_script_sends_the_key_from_its_file(tmp_path, monkeypatch, stub, with_file):
    foreign = tmp_path / "callers-curl-settings"
    foreign.mkdir()
    (foreign / ".curlrc").write_text('verbose\nuser-agent = "read-outside-the-test"\n')
    monkeypatch.setenv("CURL_HOME", str(foreign))
    for tool in ("tmux", "codex", "rg"):
        (tmp_path / tool).write_text("#!/bin/sh\nexit 0\n")
        (tmp_path / tool).chmod(0o755)
    stub.broken = {"/api/v1/agent-teams/presets"}  # the script stops at its first write
    arguments = ["--operator-token-file", str(_key_file(tmp_path))] if with_file else []

    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "e2e-agent-mail-same-repo-codex.sh"), *arguments, str(tmp_path)],
        env=_environment(tmp_path, DECK_URL=stub.url, PATH=f"{tmp_path}:{os.environ['PATH']}"),
        capture_output=True, text=True, timeout=60)

    writes = [(method, path, keyed) for method, path, keyed in stub.requests if method != "GET"]
    assert result.returncode != 0 and KEY not in result.stdout + result.stderr
    assert "read-outside-the-test" not in result.stderr
    assert writes == ([("POST", "/api/v1/agent-teams/presets", True)] if with_file else [])
