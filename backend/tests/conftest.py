"""Keep test imports and each test independent of installation settings."""
import copy
import atexit
from functools import cache
import json
import os
import re
import subprocess
import tempfile
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from pydantic_settings import BaseSettings

from tests import home_guard, stray_children

pytest_plugins = ("tests.tmux_guard",)


# A memory database does not suppress independent HOME-resource conversion.
# Establish isolation before config or child conftests can import application code.
# First record the real paths and their state; only then move HOME, XDG and the
# database and attachment settings into a temporary directory (#1122).
_XDG_SUBDIRS = {
    'XDG_CONFIG_HOME': '.config',
    'XDG_DATA_HOME': '.local/share',
    'XDG_STATE_HOME': '.local/state',
    'XDG_CACHE_HOME': '.cache',
}
# With these, a test's own "git" works on the repository of whoever started the run (#3621).
# The names are the output of "git rev-parse --local-env-vars".
for _name in '''GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CONFIG GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
    GIT_DIR GIT_GRAFT_FILE GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE GIT_NO_REPLACE_OBJECTS GIT_OBJECT_DIRECTORY
    GIT_PREFIX GIT_REPLACE_REF_BASE GIT_SHALLOW_FILE GIT_WORK_TREE'''.split():
    os.environ.pop(_name, None)
_original_env = {
    name: value for name, value in os.environ.items()
    if name in home_guard.HOME_NAMES or name.upper() in home_guard.CONFIG_NAMES
}
home_guard.arm(os.environ.get('HOME'), dict(os.environ), os.getcwd())
_session_home = tempfile.TemporaryDirectory(prefix='synth-city-test-home-')
_session_env = {
    'HOME': _session_home.name,
    **{name: os.path.join(_session_home.name, subdir) for name, subdir in _XDG_SUBDIRS.items()},
    'DATABASE_URL': f'sqlite+aiosqlite:///{_session_home.name}/synth_city.db',
    'BRIDGE_ATTACHMENT_DIR': os.path.join(_session_home.name, 'bridge-attachments'),
    'BRIDGE_ATTACHMENT_AGENT_ROOT': os.path.join(_session_home.name, 'bridge-agent-root'),
}
for _name in _original_env:
    os.environ.pop(_name, None)         # every spelling of a configuration name, whatever its case
os.environ.update(_session_env)


def _restore_env():
    for name in _session_env:
        os.environ.pop(name, None)
    os.environ.update(_original_env)
    _session_home.cleanup()


atexit.register(_restore_env)


_settings_init = BaseSettings.__init__


def _isolated_settings_init(self, **values):
    defaults = {
        name: copy.deepcopy(field.get_default(call_default_factory=True))
        for name, field in type(self).model_fields.items()
    }
    defaults["database_url"] = "sqlite+aiosqlite:///:memory:"
    # Init values take precedence over process values. Never open a local .env.
    _settings_init(self, **(defaults | values | {"_env_file": None}))


# app.config constructs its shared instance during import. Isolate that first
# construction before child conftests import the application and its database.
with patch.object(BaseSettings, "__init__", _isolated_settings_init):
    from app.config import Settings, settings


def pytest_sessionfinish(session, exitstatus):
    leaks = stray_children.close_run()
    if leaks:
        session.exitstatus = 1
        summary = ", ".join(f"{kind} pid {pid} ({name})" for kind, pid, name in leaks)
        print(f"\nstray child processes left by this test run: {summary}")
    changed = home_guard.session_changes()
    if changed:
        session.exitstatus = 1
        print(f"\nSynth City real-home paths changed or could not be checked during this test run: {', '.join(changed)}")


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    names = {name.casefold() for name in Settings.model_fields}
    for name in tuple(os.environ):
        if name.casefold() in names:
            monkeypatch.delenv(name)
    monkeypatch.setattr(Settings, "__init__", _isolated_settings_init)
    defaults = Settings()
    for name in Settings.model_fields:
        monkeypatch.setattr(settings, name, copy.deepcopy(getattr(defaults, name)))


@pytest.fixture
def real_startup(monkeypatch):
    """The suite builds every Settings without a .env file. With this fixture a test gets the model's own startup."""
    monkeypatch.setattr(Settings, "__init__", BaseSettings.__init__)


@pytest.fixture(autouse=True)
def isolated_supervisor_stream_layout(monkeypatch, request):
    """Keep the Supervisor cleanup and hub away from the installation layout."""
    from app.services.installation import layout as installation_layout
    from app.services.supervisor_sessions import pane_hub, reconcile, tmux

    @cache
    def load_test_layout():
        tmp_path = request.getfixturevalue("tmp_path")
        state = tmp_path / "supervisor-test-state"
        state.mkdir()
        path = state / "layout.toml"
        directories = "".join(f"{key} = {json.dumps(str(state))}\n" for key in ("install_root", "state_dir", "work_root"))
        path.write_text(
            'mode = "quick_start"\ncontroller_user = "test-controller"\nagent_user = "test-agent"\n' + directories,
            encoding="utf-8",
        )
        result = installation_layout.load_layout(path)
        if result.path != path or result.errors:
            pytest.fail("Supervisor tests must load their explicit temporary layout")
        if not result.layout.supervisor_stream_dir.resolve().is_relative_to(tmp_path.resolve()):
            pytest.fail("Supervisor stream directory resolved outside tmp_path")
        return result

    monkeypatch.setattr(reconcile, "load_layout", load_test_layout)
    monkeypatch.setattr(pane_hub, "load_layout", load_test_layout)
    # The command of a Dedicated installation. test_quick_start_tmux.py tests the other one.
    monkeypatch.setattr(tmux, "load_layout", lambda: installation_layout.LayoutResult(
        SimpleNamespace(mode="dedicated"), "file", None, []))
    return load_test_layout


@pytest.fixture(autouse=True)
def isolate_bridge_tmux(monkeypatch, isolated_settings):
    """Require explicit subprocess doubles for bridge tmux calls."""
    from app.services.agent_bridge import discovery, spawn, terminal_access

    def guarded_run(argv, *args, **kwargs):
        if argv[0] == "git":
            return subprocess.run(argv, *args, **kwargs)
        if len(argv) > 1 and argv[0] == "tmux" and argv[1] in {"list-panes", "show-environment", "capture-pane"}:
            # Older discovery tests allow an absent server. Simulate that without calling tmux.
            raise FileNotFoundError("No tmux discovery fixture")
        pytest.fail("Unstubbed bridge tmux subprocess", pytrace=False)

    # Keep launch and discovery doubles shared within the bridges without patching subprocess globally.
    bridge_subprocess = SimpleNamespace(
        run=guarded_run,
        SubprocessError=subprocess.SubprocessError,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    for module in (discovery, spawn, terminal_access):
        monkeypatch.setattr(module, "subprocess", bridge_subprocess)


@pytest.fixture(autouse=True)
def isolated_claim_start_flag(monkeypatch):
    # #3647: a worker start that fails leaves this true, and then no later test can claim a "yes".
    from app.services.conversation import claims
    monkeypatch.setattr(claims, "_old_requests_left", False)


@pytest.fixture(autouse=True)
def isolated_time_away(monkeypatch):
    # #3724: a test that starts the whole app leaves its clock reading in this object. Two minutes later, every timer
    # in the tests after it would wait. Only the fields are new: the app holds the object itself.
    from app.services.host_time_away import TimeAway, time_away
    monkeypatch.setattr(time_away, "__dict__", vars(TimeAway(time_away._sessions, time_away._clocks)))


@pytest.fixture(autouse=True)
def isolated_github_rate_limit_state(monkeypatch):
    # The rate-limit service is process-wide; a 403 recorded by one test must not pause /health in the next.
    from app.services.github_rate_limit_service import github_rate_limit_service
    monkeypatch.setattr(github_rate_limit_service, "_observations", OrderedDict())


class GatedGithub:
    """A dependency gate, and a GitHub with the list and the links of the test. Any other request fails the test."""

    def __init__(self):
        from app.services.dependency_gate import DependencyGate
        from app.services.github_client import GithubClient

        self.gate, self.sent, self.db = DependencyGate(), [], None
        self.listed: dict[int, list[dict]] = {}  # each ready issue with its blockers
        self.changes: dict[int, dict] = {}  # other fields of a ready issue
        self.links_failure = None  # the answer to every reading of links
        self.answers = {}  # path: the JSON or the httpx.Response of a request that a test expects
        self.closing_failure = None  # the answer to every reading of what closed a blocker
        self.during = {}  # a part of a path: what happens once, while that request runs
        self.client = GithubClient(httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(self._answer)), token="fixture")

    @staticmethod
    def blocker(number, state="OPEN", reason=None, repository="Acme/App", repository_id=1):
        return {"number": number, "title": f"Blocker {number}", "state": state, "stateReason": reason,
                "repository": {"databaseId": repository_id, "nameWithOwner": repository}}

    @staticmethod
    def issue(number, total=0, labels=("albiex-synth-city-ready",)):
        return {"number": number, "title": f"Issue {number}", "state": "open", "milestone": None,
                "html_url": f"https://github.com/Acme/App/issues/{number}", "updated_at": "2026-12-01T00:00:00Z",
                "repository_url": "https://api.github.com/repos/Acme/App",
                "labels": [{"name": name} for name in labels],
                "issue_dependencies_summary": {"total_blocked_by": total}}

    def _ready(self, number):
        return {**self.issue(number, len(self.listed[number])), **self.changes.get(number, {})}

    async def _answer(self, request):
        assert self.db is None or not self.db.in_transaction(), "a request inside a transaction"
        path = request.url.path
        self.sent.append(path)
        for part in [part for part in self.during if part in path]:
            await self.during.pop(part)()
        answer = self.answers.get(path)
        if path == "/repos/Acme/App/issues":
            page = int(request.url.params.get("page", 1))
            rows = [self._ready(number) for number in self.listed]
            following = request.url.copy_set_param("page", page + 1)
            answer = httpx.Response(200, json=rows[(page - 1) * 100:page * 100], headers={
                "link": f'<{following}>; rel="next"'} if len(rows) > page * 100 else {})
        elif path == "/graphql" and b"fragment closing" in request.content:
            answer = self.closing_failure or self._closing(json.loads(request.content)["query"])
        elif path == "/graphql":
            answer = self.links_failure or {"data": {"repository": {f"i{number}": {
                "number": number, "issueDependenciesSummary": {"totalBlockedBy": len(blockers)},
                "blockedBy": {"totalCount": len(blockers), "pageInfo": {"hasNextPage": False}, "nodes": blockers},
            } for number, blockers in self.listed.items()}}}
        elif path.startswith("/repos/Acme/App/git/ref/heads/") and answer is None:
            answer = {"ref": path.removeprefix("/repos/Acme/App/git/").replace("ref/", "refs/", 1),
                      "object": {"type": "commit", "sha": "e" * 40}}
        elif path.lower() == "/repos/acme/app" and answer is None:
            answer = self.answers.get("/repos/Acme/App") or {
                "id": 1, "full_name": "Acme/App", "default_branch": "main"}
        elif answer is None and path.startswith(issues := "/repos/Acme/App/issues/"):
            number = path.removeprefix(issues)
            answer = self._ready(int(number)) if number.isdecimal() and int(number) in self.listed else None
        if answer is None:
            pytest.fail(f"Unexpected GitHub request: {path}")
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    @staticmethod
    def _closing(query):
        """No pull request closed a blocker, and none names it."""
        none = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
        return {"data": {"repository": {"databaseId": 1, "nameWithOwner": "Acme/App"} | {
            f"i{number}": {"number": int(number), "closedByPullRequestsReferences": none, "timelineItems": none}
            for number in re.findall(r"i(\d+): issue\(", query)}}}

    async def read(self, db, scope):
        """What a poll reads before its evaluation: the ready list and the links of its issues."""
        self.db = db
        return await self.gate.read_scope(db, scope, self.client)


@pytest.fixture
def gated_github(monkeypatch):
    from app.services import dependency_facts

    monkeypatch.setattr(dependency_facts, "_COMPARED", {})
    monkeypatch.setattr(dependency_facts, "_NEXT", {})
    return GatedGithub()


@pytest.fixture(autouse=True)
def isolated_cost_reader_caches():
    # #1565: the cost readers keep parsed session facts per file version, process-wide; one test's files must not
    # answer the next test's read.
    from app.services import claude_cost_reader, codex_cost_reader
    claude_cost_reader.clear_cache()
    codex_cost_reader.clear_cache()
    yield
    claude_cost_reader.clear_cache()
    codex_cost_reader.clear_cache()


@pytest.fixture(autouse=True)
def real_home_environment():
    """Fail the test that points HOME, XDG or the configuration back at a real path, then put them right.

    The check runs at the start and again at the end of every test, so a change after the session began is named
    where it happened. It repairs the environment afterwards, so one leak does not fail every later test.
    """
    _fail_on_real_paths('before')
    yield
    _fail_on_real_paths('after')


def _fail_on_real_paths(moment):
    problems = home_guard.guard().environment_problems()
    if problems:
        os.environ.update(_session_env)
        pytest.fail(f"{moment} this test: {'; '.join(problems)}", pytrace=False)
