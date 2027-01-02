"""A short-lived session for a command on the controller's own computer.

Each HTTP connection carries credentials only after proof of the listener, peer and
instance. The account that runs the controller is trusted, as in local sign-in.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import signal
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from app.cli.doctor import _read_only_engine
from app.cli.sign_in import _guarded_database, _instance_id, _settings, issue_code
from app.utils.peer_process import find_pid_for_inode, format_endpoint, read_proc_stat

_BACKEND = Path(__file__).resolve().parents[2]
_HOST = "127.0.0.1"
_SESSION_HEADER = "x-synth-city-user-session"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_TIMEOUT = 10
_TERMINATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
_ANSWER_LIMIT = 4 * 1024 * 1024
_ERROR_LIMIT = 64 * 1024
_UNPROVED = "The listener is not a proved controller of this installation. Check the controller and its port."

# Only fixed protocol codes can leave a refusal body. Other text can contain credentials.
SAFE_ERROR_MESSAGES = {
    "admin_required": "Sign in as an admin.",
    "signin_required": "Sign in to continue.",
    "user_session_invalid": "The signing-in session ended.",
    "local_session_requires_local_request": "Run this command on the factory's computer.",
    "setup_admin_session_required": "Setup needs a live admin session.",
    "setup_busy": "Another setup is running. Wait for it to finish.",
    "setup_not_found": "This setup is unavailable.",
    "setup_plan_changed": "The setup plan changed. Preview it again.",
    "setup_accept_failed": "Setup could not record acceptance. Check its state and preview again.",
    "setup_preflight_blocked": "A setup check is blocked or unknown. Preview again.",
    "setup_preflight_failed": "Setup checks could not finish. Preview again.",
    "setup_dedicated_unsupported": "Use Add a repository in the factory instead.",
    "setup_checkout_changed": "The checkout changed. Preview again.",
    "setup_repository_changed": "The repository or branch changed. Preview again.",
    "setup_labels_changed": "The repository labels changed. Preview again.",
    "setup_offline": "Run setup on the online factory.",
    "setup_prepare_failed": "Preparation could not finish. Check the checkout and preview again.",
    "setup_factory_supervisor_present": "Review the inherited Supervisor binding before setup.",
    "setup_inherited_supervisor": "Review the inherited Supervisor binding before setup.",
    "setup_provenance_changed": "Setup history changed. Preview again.",
    "setup_provenance_conflict": "Setup history conflicts with the current records. Review it before setup.",
    "setup_team_conflict": "The team conflicts with the approved plan. Review the team and preview again.",
    "setup_scope_conflict": "The repository scope conflicts with the approved plan. Review it before setup.",
    "setup_other_supervisor": "The team has another Supervisor. Review its binding.",
    "team_has_other_supervisor": "The team has another Supervisor. Review its binding.",
    "setup_team_step_failed": "The team setup step could not finish. Preview again.",
    "setup_owner_changed": "The approving session or owner changed. Sign in and preview again.",
    "setup_codex_trust_required": "Review Codex folder trust and the Supervisor permission mode.",
    "setup_supervisor_changed": "The Supervisor changed. Preview again.",
    "setup_supervisor_mode_changed": "The Supervisor permission mode changed. Preview again.",
    "setup_supervisor_worktree_changed": "The Supervisor worktree changed. Preview again.",
    "setup_supervisor_provenance_failed": "The Supervisor record could not be verified. Review setup history.",
    "setup_supervisor_starting": "The Supervisor is starting. Review its state.",
    "setup_supervisor_stopping": "The Supervisor is stopping. Review its state.",
    "setup_supervisor_lost": "The Supervisor session is lost. Review its state.",
    "setup_supervisor_uncertain": "The Supervisor state is uncertain. Review its state.",
    "setup_supervisor_failed": "The Supervisor step could not finish. Review its state.",
    "setup_supervisor_trust_failed": "Folder trust could not be prepared. Check the factory account's native configuration and preview again.",
    "setup_supervisor_trust_pending": "Open the Supervisor terminal and answer the trust question. Preview setup again.",
    "setup_supervisor_unready": "Open the Supervisor terminal. Check its screen and preview setup again.",
    "setup_supervisor_other_team": "The Supervisor already serves another team. Ask it to propose this repository. Approve on the Supervisor page or in synth.",
    "setup_run_failed": "Setup stopped. Review its state and preview again.",
    "plan_conflict": "The launch plan changed. Review it before starting agents.",
}


class LocalSessionError(Exception):
    """A safe message for the terminal. Never includes a response body or credential."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None,
                 proven_non_write: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.proven_non_write = proven_non_write


async def _local_instance(settings) -> UUID:
    url, _ = await _guarded_database(settings)
    engine = _read_only_engine(url)
    try:
        async with engine.connect() as connection:
            if engine.dialect.name != "sqlite":
                await connection.execute(text("SET TRANSACTION READ ONLY"))
            return await _instance_id(connection)
    finally:
        await engine.dispose()


def _uvicorn_command(args: list[str], cwd: Path) -> bool:
    # The supported launches are python -m uvicorn and the venv's uvicorn script.
    if args[1:4] == ["-m", "uvicorn", "app.main:app"]:
        options = args[4:]
    elif len(args) >= 3 and Path(args[1]).name == "uvicorn" and args[2] == "app.main:app":
        options = args[3:]
    else:
        return False
    for index, option in enumerate(options):
        if option == "--app-dir":
            if index + 1 == len(options) or (cwd / options[index + 1]).resolve() != _BACKEND:
                return False
        elif option.startswith("--app-dir=") and (cwd / option.split("=", 1)[1]).resolve() != _BACKEND:
            return False
    return True


def _process_launch(pid: int) -> tuple[list[str], int] | None:
    proc = Path("/proc") / str(pid)
    try:
        identity = read_proc_stat(pid)
        if (identity is None or proc.stat().st_uid != os.geteuid() or not (proc / "exe").resolve().name.startswith("python")
                or (proc / "cwd").resolve(strict=True) != _BACKEND):
            return None
        args = [os.fsdecode(arg) for arg in (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
        if not args or read_proc_stat(pid) != identity:
            return None
        return args, identity[0]
    except (OSError, RuntimeError, ValueError):
        return None


def _controller_process(pid: int) -> bool:
    found = _process_launch(pid)
    if found is None:
        return False
    args, parent = found
    if _uvicorn_command(args, _BACKEND):
        return True
    # Uvicorn's reload process shares the listening socket with its spawned worker.
    if (len(args) == 4 and args[1] == "-c" and args[2].startswith("from multiprocessing.spawn import spawn_main;")
            and args[3] == "--multiprocessing-fork"):
        launch = _process_launch(parent)
        return launch is not None and _uvicorn_command(launch[0], _BACKEND)
    return False


def _socket_rows():
    """Read both Linux TCP tables, including sockets of other accounts."""
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        with open(path) as table:
            next(table)
            for line in table:
                fields = line.split()
                yield fields[1], fields[2], fields[3], int(fields[7]), int(fields[9])


def _prove_sockets(rows) -> None:
    found = False
    for _, _, _, uid, inode in rows:
        found = True
        if uid != os.geteuid() or not inode:
            raise LocalSessionError(_UNPROVED)
        pid = find_pid_for_inode(inode)
        if pid is None or not _controller_process(pid):
            raise LocalSessionError(_UNPROVED)
    if not found:
        raise LocalSessionError(_UNPROVED)


def _prove_listener(port: int) -> None:
    endpoints = {format_endpoint(address, port) for address in (_HOST, "0.0.0.0", "::ffff:127.0.0.1", "::")}
    _prove_sockets(row for row in _socket_rows() if row[2] == "0A" and row[0] in endpoints)


def _prove_peer(connection: http.client.HTTPConnection) -> None:
    # A listening socket can be replaced while we connect. Check the exact accepted
    # socket on the already connected TCP pair before any secret crosses it.
    if connection.sock is None:
        raise LocalSessionError(_UNPROVED)
    host, port = connection.sock.getpeername()[:2]
    own_host, own_port = connection.sock.getsockname()[:2]
    peers = {format_endpoint(host, port), format_endpoint(f"::ffff:{host}", port)}
    own = {format_endpoint(own_host, own_port), format_endpoint(f"::ffff:{own_host}", own_port)}
    _prove_sockets(row for row in _socket_rows() if row[2] == "01" and row[0] in peers and row[1] in own)


def _refusal_code(response: http.client.HTTPResponse) -> tuple[str | None, bool]:
    try:
        data = response.read(_ERROR_LIMIT + 1)
        answer = json.loads(data) if len(data) <= _ERROR_LIMIT else None
        detail = answer.get("detail") if isinstance(answer, dict) else None
        code = detail.get("code") if isinstance(detail, dict) else detail
        if isinstance(code, str) and code in SAFE_ERROR_MESSAGES:
            non_write = code == "plan_conflict" and isinstance(detail, dict) and detail.get("proven_non_write") is True
            return code, non_write
    except (OSError, http.client.HTTPException, ValueError, RecursionError, TypeError):
        pass
    return None, False


def _exchange(connection: http.client.HTTPConnection, method: str, path: str, *, body=None, token=None):
    headers = {"Accept": "application/json"}
    if token is not None:
        headers[_SESSION_HEADER] = token
    try:
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=data, headers=headers)
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                code, non_write = _refusal_code(response)
                message = SAFE_ERROR_MESSAGES[code] if code else "The controller refused the request."
                raise LocalSessionError(f"{message} (HTTP {response.status})", status=response.status,
                                        code=code, proven_non_write=non_write)
            answer = response.read(_ANSWER_LIMIT + 1)
            if len(answer) > _ANSWER_LIMIT:
                raise LocalSessionError("The controller's answer is too large.")
            return json.loads(answer) if answer else None
    except (OSError, http.client.HTTPException, ValueError, RecursionError, TypeError):
        pass
    # JSON and network exceptions can retain the request or answer. Discard them.
    raise LocalSessionError("The controller gave no usable answer. Check the controller before continuing.")


class LocalSession:
    def __init__(self, settings, instance_id: UUID):
        self._settings = settings
        self._port = settings.port
        self._prefix = settings.api_v1_prefix
        self._instance_id = instance_id
        self._token: str | None = None

    @contextmanager
    def _checked_connection(self):
        # http.client connects directly and follows no redirects. Disable automatic
        # reconnection so a credential cannot leave on an unchecked replacement socket.
        if self._token is not None:
            instance = None
            try:
                instance = asyncio.run(_local_instance(self._settings))
            except Exception:
                pass
            if instance != self._instance_id:
                raise LocalSessionError("The local factory's database has changed or cannot be checked.")
        connection = http.client.HTTPConnection(_HOST, self._port, timeout=_TIMEOUT)
        connection.set_debuglevel(0)
        try:
            try:
                _prove_listener(self._port)
                connection.connect()
                connection.auto_open = 0
                status = _exchange(connection, "GET", self._prefix + "/auth/status")
                _prove_peer(connection)
            except (OSError, ValueError, IndexError, StopIteration):
                raise LocalSessionError(_UNPROVED) from None
            if (not isinstance(status, dict) or status.get("instance_id") != str(self._instance_id)
                    or status.get("local_signin_available") is not True):
                raise LocalSessionError("The controller is not the local factory of this database.")
            yield connection
        finally:
            connection.close()

    def request(self, method: str, path: str, *, json=None, timeout: float = _TIMEOUT):
        """Send a request to an API path (without the API prefix). Return its decoded JSON."""
        if self._token is None:
            raise LocalSessionError("The local session has ended.")
        if not path.startswith("/") or path.startswith("//"):
            raise LocalSessionError("The request needs a local API path.")
        with self._checked_connection() as connection:
            # Keep the short proof limit. Only the authenticated exchange gets the longer limit.
            if connection.sock is None:
                raise LocalSessionError(_UNPROVED)
            try:
                connection.sock.settimeout(timeout)
            except (OSError, ValueError):
                raise LocalSessionError(_UNPROVED) from None
            return _exchange(connection, method, self._prefix + path, body=json, token=self._token)

    def _sign_in(self, settings) -> None:
        with self._checked_connection() as connection:
            code = None
            try:
                code = asyncio.run(issue_code(settings, expected_instance_id=self._instance_id))
            except Exception:
                pass
            if code is None:
                raise LocalSessionError("The local sign-in code could not be made. Check the factory's database.")
            # The existing unremembered device session has the shortest cap and
            # also obeys shorter configured session limits. Never retry redemption.
            answer = _exchange(connection, "POST", self._prefix + "/auth/local/complete",
                               body={"code": code, "client": "device", "remember": False})
            token = answer.get("session_token") if isinstance(answer, dict) else None
            if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
                raise LocalSessionError("The controller did not return a usable local session.")
            self._token = token

    def _sign_out(self) -> None:
        try:
            if self._token is not None:
                self.request("POST", "/auth/sign-out")
        finally:
            self._token = None


def _check_layout() -> None:
    # The settings import must happen inside the guarded entry point.
    from app.services.installation.layout import load_layout

    found = load_layout()
    if found.layout.mode == "dedicated":
        raise LocalSessionError("The setup command is unavailable in Dedicated mode. Use Add a repository on the web page.",
                                code="setup_dedicated_unsupported")
    if found.errors:
        raise LocalSessionError("The factory's installation layout cannot be checked. Check it before continuing.")


def _ignore_termination() -> None:
    # Repeated or mixed terminal signals must let the bounded sign-out finish.
    for signum in _TERMINATION_SIGNALS:
        signal.signal(signum, signal.SIG_IGN)


def _terminate(signum, _frame):
    _ignore_termination()
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


@contextmanager
def _termination_handlers():
    """Turn catchable termination signals into exits that run the cleanup."""
    previous = {signum: signal.getsignal(signum) for signum in _TERMINATION_SIGNALS}
    if any(handler is None for handler in previous.values()):
        raise LocalSessionError("The command cannot preserve the current signal handlers.")
    try:
        for signum, handler in previous.items():
            if handler != signal.SIG_IGN:
                signal.signal(signum, _terminate)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def local_session():
    """Yield a device session for one local command, then end it on every catchable exit."""
    with _termination_handlers():
        try:
            settings = _settings()
        except Exception:
            raise LocalSessionError("The factory's settings cannot be checked.") from None
        _check_layout()
        try:
            instance_id = asyncio.run(_local_instance(settings))
        except Exception:
            raise LocalSessionError("The local factory's database cannot be checked. Start its controller first.") from None
        session = LocalSession(settings, instance_id)
        try:
            try:
                session._sign_in(settings)
                yield session
            finally:
                # Both the normal and the exceptional exits need uninterrupted cleanup.
                _ignore_termination()
        except BaseException as exc:
            try:
                session._sign_out()
            except LocalSessionError:
                exc.add_note("The local sign-out could not be confirmed. The device session expires by itself.")
            raise
        else:
            session._sign_out()
