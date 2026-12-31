"""Albiex Synth City Agent Mail MCP server over stdio."""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import sys
import threading
import time
import uuid
from typing import Any, Literal, Optional
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP

if __name__ == "__main__" and not __package__:
    from mail_call_counts import ACK_HEADER, REPORT_HEADER, MailCallCounts
else:
    from mcp_shim.mail_call_counts import ACK_HEADER, REPORT_HEADER, MailCallCounts

DECK_URL = os.environ.get("SYNTH_CITY_URL", "http://127.0.0.1:8000").rstrip("/")
# Managed runs use the existing actor identity with a report-only grant. Never register a slot session.
_MANAGED_RUN = os.environ.get("SYNTH_CITY_SUPERVISOR_RUN_ID")
_SUPERVISOR_SESSION = os.environ.get("SYNTH_CITY_SUPERVISOR_SESSION_ID")
_SUPERVISOR_HEADER = "X-Synth-City-Supervisor-Session"
_SUPERVISOR_PREFIXES = {"agent-mail", "agent-teams", "conversation", "external/agent-mail"}
_CREDENTIAL_HEADERS = {
    "authorization", "cookie", "x-synth-city-operator-token", "x-synth-city-user-session",
    "x-synth-city-session-token", "x-synth-city-terminal-token", _SUPERVISOR_HEADER.lower(),
    "x-synth-city-proposed-session-token",
}
PROVIDER = os.environ.get("SYNTH_CITY_PROVIDER", "unknown")
_EXTENSION_PROVIDERS = {"pi-cli", "omp-cli"}
DECK_API = f"{DECK_URL}/api/v1"
API = f"{DECK_API}/agent-mail"
DECK_HTTP_TIMEOUT = httpx.Timeout(connect=0.5, read=15.0, write=5.0, pool=0.5)
OFFLINE_BACKOFF_SECONDS = 2.0
IMAGES_PER_REPLY = 5
REPLY_IMAGES_MAX_BYTES = 20 * 1024 * 1024  # all files of one reply together; the factory limits each one
# For the whole call, also for writing: the factory waits up to 60 seconds for the turn of a reply before it reads
# the files.
IMAGE_REPLY_SECONDS = 90.0
HEARTBEAT_INTERVAL_SECONDS = 60.0
HEARTBEAT_REQUEST_BUDGET_SECONDS = 15.0
HEARTBEAT_UNAVAILABLE_INTERVAL_SECONDS = 300.0

_UPGRADE_PROBE = "--synth-city-upgrade-tools-list-probe" in sys.argv[1:]


class _UpgradeSafeFastMCP(FastMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]):
        # The upgrade process needs initialize and tools/list only. Refuse all
        # tools/call dispatch centrally, including tools without registration.
        if _UPGRADE_PROBE:
            return {"ok": False, "error": {"code": "upgrade_probe_read_only"}}
        if _MANAGED_RUN and not _actor_mode() and name != "synth_city_supervisor_checkin":
            return {"ok": False, "error": {"code": "supervisor_reporting_only"}}
        return await super().call_tool(name, arguments)


logger = logging.getLogger(__name__)

mcp = _UpgradeSafeFastMCP("albiex-synth-city-mail")
_register_lock = threading.Lock()
_heartbeat_stop = threading.Event()
_heartbeat_thread: threading.Thread | None = None
_request_budget = threading.local()
_mail_call_counts = MailCallCounts()

_state: dict[str, Any] = {
    "member_id": None,
    "capability_token": None,
    "session_key": f"mcp:{uuid.uuid4().hex[:12]}",
    "offline_until": 0.0,
    "last_error": None,
    "closing": False,
    "closed": False,
}


def _env_int(name: str) -> int | None:
    value = os.environ.get(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _unreachable_result(message: str) -> dict:
    return {
        "ok": False,
        "error": {"code": "synth_city_unreachable", "message": message},
        "suggestion": "Continue without mailbox coordination, or ask the user to start Albiex Synth City.",
    }


_PROGRESS_CONTEXT_REASONS = frozenset({
    "no_context", "nonce_changed", "owner_changed", "revision_changed",
    "generation_changed", "status_changed", "terminal_mismatch",
})


def _http_error_result(exc: httpx.HTTPStatusError) -> dict:
    response = exc.response
    message = response.text
    block_code = None
    detail_code = None
    reason = None
    try:
        body = response.json()
        detail = body.get("detail") if isinstance(body, dict) else body
        if isinstance(detail, str):
            message = detail
            if detail.replace("_", "").isalnum():
                detail_code = detail
            if detail == "progress_context_unavailable" and response.status_code == 409 and isinstance(body, dict):
                reason = body.get("reason")
        elif isinstance(detail, dict):
            message = str(detail.get("message") or detail)
            block_code = detail.get("block_code")
            detail_code = detail.get("code") or block_code
        elif detail is not None:
            message = str(detail)
    except ValueError:
        pass
    if detail_code == "bind_unverifiable":
        message = "Agent Mail is for agents in a team. Synth City could not verify that this agent runs in one."
    error = {
        "code": detail_code or "synth_city_http_error",
        "status_code": response.status_code,
        "message": message,
    }
    if block_code:
        error["block_code"] = block_code
    if isinstance(reason, str) and reason in _PROGRESS_CONTEXT_REASONS:
        error["reason"] = reason
    if detail_code in {"campaign_summary_path_unknown", "campaign_summary_figure_unknown",
                       "campaign_summary_figure_mismatch"} and isinstance(detail, dict):
        error["figures"] = detail.get("figures", [])
    return {
        "ok": False,
        "error": error,
    }


async def _bounded_http_request(method: str, url: str, budget: float, timeout, kwargs) -> httpx.Response:
    async with asyncio.timeout(budget):
        client_options = {"trust_env": False} if _actor_mode() else {}
        async with httpx.AsyncClient(timeout=timeout, **client_options) as client:
            return await client.request(method, url, **kwargs)


def _run_bounded_http_request(method: str, url: str, budget: float, timeout, kwargs) -> httpx.Response:
    results = []
    failures = []
    def run():
        try:
            results.append(asyncio.run(_bounded_http_request(method, url, budget, timeout, kwargs)))
        except Exception as exc:
            failures.append(exc)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=budget)
    if worker.is_alive():
        raise TimeoutError("Synth City request total deadline expired")
    if failures:
        raise failures[0]
    return results[0]


def _actor_mode() -> bool:
    return _SUPERVISOR_SESSION is not None


def _pane_headers(api_prefix: str, headers) -> dict:
    clean = {name: value for name, value in (headers or {}).items() if name.lower() not in _CREDENTIAL_HEADERS}
    if api_prefix in _SUPERVISOR_PREFIXES:
        clean[_SUPERVISOR_HEADER] = _SUPERVISOR_SESSION
    return clean


def _synth_city_request(method: str, api_prefix: str, path: str, **kwargs) -> dict:
    if _state.get("closing") and path != "/agent/close":
        return {"ok": False, "error": {"code": "mail_generation_closing"}}
    now = time.monotonic()
    if now < _state.get("offline_until", 0.0):
        return _unreachable_result(_state.get("last_error") or "Albiex Synth City is unavailable.")
    normalized_path = path if path.startswith("/") else f"/{path}"
    api_prefix = api_prefix.strip("/")
    url = f"{DECK_API}/{api_prefix}{normalized_path}"
    actor_mode = _actor_mode()
    external_supervisor = kwargs.pop("external_supervisor", False) and not actor_mode
    if external_supervisor and _MANAGED_RUN:
        return {"ok": False, "error": {"code": "supervisor_reporting_only"}}
    session_token = None if actor_mode or external_supervisor else _state.get("capability_token")
    actor_token = (
        os.environ.get("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN")
        if not actor_mode and (external_supervisor
            or method.upper() == "GET" and api_prefix in {"agent-mail", "agent-teams", "agent-bridge"})
        else None
    )
    if external_supervisor and not actor_token:
        return {"ok": False, "error": {"code": "supervisor_actor_credential_missing"}}
    if actor_mode:
        kwargs["headers"] = _pane_headers(api_prefix, kwargs.get("headers"))
        kwargs.pop("auth", None)
        kwargs.pop("cookies", None)
    elif session_token or actor_token:
        headers = dict(kwargs.pop("headers", {}) or {})
        if session_token:
            headers["X-Synth-City-Session-Token"] = session_token
        if actor_token:
            headers.setdefault("Authorization", f"Bearer {actor_token}")
        kwargs["headers"] = headers
    error_result = kwargs.pop("error_result", _http_error_result)
    accept_no_content = kwargs.pop("accept_no_content", False)
    budget = kwargs.pop("total_timeout", None)
    deadline = getattr(_request_budget, "deadline", None)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        budget = min(budget, remaining) if budget is not None else remaining
    if budget is not None and budget <= 0:
        return {"ok": False, "error": {"code": "mail_startup_expired"}}
    count_call = not actor_mode and not _UPGRADE_PROBE
    registering = api_prefix == "agent-mail" and normalized_path == "/agent/register"
    report = _mail_call_counts.report() if count_call and (session_token or registering) else None
    if report is not None:
        kwargs["headers"] = {**(kwargs.get("headers") or {}), REPORT_HEADER: report.encode()}
    timed_out = False
    try:
        timeout = kwargs.pop("timeout", DECK_HTTP_TIMEOUT)
        if actor_mode and budget is None:
            kwargs["trust_env"] = False
        response = (
            _run_bounded_http_request(method, url, budget, timeout, kwargs)
            if budget is not None else httpx.request(method, url, timeout=timeout, **kwargs)
        )
        response.raise_for_status()
        if report is not None:
            _mail_call_counts.acknowledge(report, response.headers.get(ACK_HEADER))
        _state["offline_until"] = 0.0
        _state["last_error"] = None
        data = None if accept_no_content and response.status_code == 204 else response.json()
        if actor_token:
            data = _redact_actor_credential(data, actor_token)
        return {"ok": True, "data": data}
    except httpx.HTTPStatusError as exc:
        _state["offline_until"] = 0.0
        _state["last_error"] = None
        result = error_result(exc)
        return _redact_actor_credential(result, actor_token) if actor_token else result
    except (httpx.HTTPError, TimeoutError) as exc:
        timed_out = isinstance(exc, (httpx.TimeoutException, TimeoutError))
        message = str(exc)
        if actor_token:
            message = _redact_actor_credential(message, actor_token)
        _state["offline_until"] = time.monotonic() + OFFLINE_BACKOFF_SECONDS
        _state["last_error"] = message
        result = _unreachable_result(message)
        if method.upper() not in {"GET", "HEAD"}:
            result["outcome"] = "unknown"
            result["suggestion"] = "Do not repeat this mutation blindly; reconcile its outcome first."
        return result
    finally:
        if count_call:
            _mail_call_counts.record(timed_out)


def _request(method: str, path: str, **kwargs) -> dict:
    return _synth_city_request(method, "agent-mail", path, **kwargs)


def _team_request(method: str, path: str, **kwargs) -> dict:
    return _synth_city_request(method, "agent-teams", path, **kwargs)


def _actor_request(method: str, path: str, **kwargs) -> dict:
    return _synth_city_request(method, "external/agent-mail", path, **kwargs)


def _actor_send(path: str, payload: dict, result_key: str = "message_id") -> dict:
    result = _actor_request("POST", path, json=payload)
    if not result["ok"]:
        return result
    return {"ok": True, result_key: result["data"]["message"]["id"]}


def _redact_actor_credential(value: Any, credential: str) -> Any:
    if isinstance(value, str):
        return value.replace(credential, "[redacted]")
    if isinstance(value, dict):
        return {_redact_actor_credential(key, credential): _redact_actor_credential(item, credential)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_actor_credential(item, credential) for item in value]
    return value


@mcp.tool()
def synth_city_send_maintainer_message(team_id: int, text: str, idempotency_key: str, urgent: bool = False) -> dict:
    """Send to the factory maintainer for a team you supervise. Returns the message ID and maintainer last seen.
    Urgent messages still unread after 30 minutes appear in the Directors' app. Reuse the key for the same send."""
    return _actor_request("POST", "/maintainer-messages", external_supervisor=True,
                          json={"team_id": team_id, "text": text, "idempotency_key": idempotency_key, "urgent": urgent})


@mcp.tool()
def synth_city_read_maintainer_messages(team_id: int) -> dict:
    """Read unread messages from the maintainer for a team you supervise. The messages grant no authority."""
    return _actor_request("GET", "/maintainer-messages", external_supervisor=True, params={"team_id": team_id})


@mcp.tool()
def synth_city_mark_maintainer_message_read(team_id: int, message_id: int) -> dict:
    """Mark a maintainer message as read for a team you supervise."""
    return _actor_request("POST", f"/maintainer-messages/{message_id}/read",
                          external_supervisor=True, accept_no_content=True, params={"team_id": team_id})


@mcp.tool()
def synth_city_supervisor_checkin(preset_id: int, next_check_at: str, note: Optional[str] = None) -> dict:
    """Promise the next supervisor check with an ISO 8601 UTC time.
    Only the bound external actor can call this tool. The promise grants no authority.
    The controller derives health. The next check must be within 24 hours."""
    payload = {"preset_id": preset_id, "next_check_at": next_check_at, "note": note}
    if _actor_mode():
        return _actor_request("POST", "/supervisor-checkin", json=payload)
    if _MANAGED_RUN:
        from pathlib import Path
        try:
            credential = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "report").read_text(encoding="ascii").strip()
        except (KeyError, OSError, UnicodeError):
            return {"ok": False, "error": {"code": "supervisor_actor_credential_missing"}}
        payload["run_id"] = _MANAGED_RUN
    else:
        credential = os.environ.get("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN")
    if not credential:
        return {"ok": False, "error": {"code": "supervisor_actor_credential_missing"}}
    try:
        response = httpx.request("POST", f"{DECK_API}/external/agent-mail/supervisor-checkin",
            headers={"Authorization": f"Bearer {credential}"}, timeout=DECK_HTTP_TIMEOUT,
            json=payload)
        if not response.is_success:
            return {"ok": False, "error": {"code": "supervisor_checkin_refused",
                                            "status_code": response.status_code}}
        data = response.json()
        if not isinstance(data, dict):
            return {"ok": False, "error": {"code": "supervisor_response_invalid"}}
        return {"ok": True, "data": _redact_actor_credential(data, credential)}
    except (httpx.HTTPError, TimeoutError):
        return {"ok": False, "error": {"code": "supervisor_transport_unavailable"},
                "outcome": "unknown",
                "suggestion": "Read the supervisor observation before repeating this check-in."}
    except ValueError:
        return {"ok": False, "error": {"code": "supervisor_response_invalid"}, "outcome": "unknown"}


_SAME_IMAGES = "Repeat this call with the same idempotency_key, text and files. It never sends twice."
_OTHER_CALL = (
    "data is the state of an earlier call with this key, which had another text or other files. This call sent "
    "nothing. For a new message, make a new key.")
_IMAGE_ENDINGS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_FILE_TYPES = {".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
               ".json": "application/json", ".log": "text/plain"}
# From app/utils/safe_paths.py, because this server runs alone. A test compares them. The endings and folders of that
# list need no copy: no such ending is allowed here, and every such folder starts with a dot.
_SECRET_NAMES = frozenset({
    ".credentials.json", "credentials.json", "auth.json", ".env", ".netrc", ".git-credentials", ".pgpass",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
})
_SECRET_PREFIXES = (".env.", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_FACTORY_CODE = re.compile(r"(?:conversation|supervisor)_[a-z0-9_]{1,60}|signin_required")


class _ImageRefused(Exception):
    """Its text is a fixed code, never a path."""


def _ending(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def _check_path(path: str) -> None:
    """Refuse a path that must not be sent, without opening it. This prevents mistakes with the usual places.

    It cannot know what is inside an ordinary file.
    """
    ending = _ending(path)
    if ending in _IMAGE_ENDINGS:
        return
    if ending not in _FILE_TYPES:
        raise _ImageRefused("conversation_file_wrong_type")
    try:
        parts = os.path.realpath(path).lower().split(os.sep)
    except (OSError, ValueError):  # ValueError: a character that no path can have
        raise _ImageRefused("conversation_file_not_allowed") from None
    if (any(part.startswith(".") for part in parts) or parts[-1] in _SECRET_NAMES
            or parts[-1].startswith(_SECRET_PREFIXES)):
        raise _ImageRefused("conversation_file_not_allowed")


def _read_images(paths: list[str]) -> list[bytes]:
    """Read the files as the user of this process, so an agent can send only what it can read itself.

    The last part of a path must not be a link, so nobody can swap the file for one. A pipe does not hold up the call.
    """
    contents, left = [], REPLY_IMAGES_MAX_BYTES
    for path in paths:
        content = bytearray()
        try:
            if not os.path.isabs(path):
                raise _ImageRefused("conversation_file_unreadable")
            opened = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
            try:
                if not stat.S_ISREG(os.fstat(opened).st_mode):
                    raise _ImageRefused("conversation_file_unreadable")
                # The file can grow meanwhile, so only what was read counts.
                while len(content) <= left and (piece := os.read(opened, min(left + 1 - len(content), 1 << 20))):
                    content += piece
            finally:
                os.close(opened)
        except (OSError, ValueError):  # ValueError: a character that no path can have
            raise _ImageRefused("conversation_file_unreadable") from None
        left -= len(content)
        if left < 0:
            raise _ImageRefused("conversation_files_too_large")
        contents.append(bytes(content))
    return contents


def _image_content_type(content: bytes) -> str:
    """The type by the first bytes, because a name can be wrong. The factory refuses a file that is no image."""
    for start, content_type in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                                (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif")):
        if content.startswith(start):
            return content_type
    return "image/webp" if content[:4] == b"RIFF" and content[8:12] == b"WEBP" else "application/octet-stream"


def _image_error(exc: httpx.HTTPStatusError) -> dict:
    """Only a fixed code of the factory, and no text of the answer."""
    status, detail = exc.response.status_code, None
    try:
        detail = exc.response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        pass  # not an answer of the factory
    given = detail if isinstance(detail, dict) else {"code": detail}
    code, wait = given.get("code"), given.get("retry_after_seconds")
    known = isinstance(code, str) and _FACTORY_CODE.fullmatch(code) is not None
    error = {"code": code if known else "synth_city_http_error", "status_code": status}
    if type(wait) is int:
        error["retry_after_seconds"] = wait
    result = {"ok": False, "error": error}
    if status >= 500:
        result |= {"suggestion": _SAME_IMAGES} if known else {"outcome": "unknown", "suggestion": _SAME_IMAGES}
    return result


def _image_request(deadline: float, **body) -> dict:
    """Send files, or ask for the state of a key. An error has only fixed codes, and no text from anywhere."""
    seconds = max(0.01, deadline - time.monotonic())
    try:
        result = _synth_city_request(
            "POST", "conversation", "/replies", total_timeout=seconds, error_result=_image_error,
            timeout=httpx.Timeout(seconds, connect=0.5, pool=0.5), **body)
    except Exception:  # an answer that cannot be read
        result = _unreachable_result("")
    if not result["ok"] and result["error"]["code"] == "synth_city_unreachable":
        # Also when nothing was asked now: an earlier call can have arrived.
        return {"ok": False, "error": {"code": "synth_city_unreachable"}, "outcome": "unknown",
                "suggestion": _SAME_IMAGES}
    return result


def _reply_with_images(reply: dict, paths: list[str]) -> dict:
    if reply["kind"] == "confirmation_request":
        return {"ok": False, "error": {"code": "conversation_files_not_allowed"}}
    if len(paths) > IMAGES_PER_REPLY:
        return {"ok": False, "error": {"code": "conversation_request_invalid"}}
    try:
        for path in paths:
            _check_path(path)
    except _ImageRefused as refusal:
        return {"ok": False, "error": {"code": str(refusal)}}
    deadline, only_key = time.monotonic() + IMAGE_REPLY_SECONDS, {"idempotency_key": reply["idempotency_key"]}
    try:
        contents = _read_images(paths)
    except _ImageRefused as refusal:
        # An earlier call with this key can have been sent, when the files were still there.
        answer = _image_request(deadline, json=only_key)
        if not answer["ok"] and answer["error"]["code"] == "conversation_file_unreadable":
            return {"ok": False, "error": {"code": str(refusal)}}  # The factory does not know the key.
        return answer
    answer = _image_request(
        deadline, data={"reply": json.dumps({**reply, "files": len(contents)})},
        files=[("file", (f"file-{number}", content, _FILE_TYPES.get(_ending(path)) or _image_content_type(content)))
               for number, (path, content) in enumerate(zip(paths, contents), 1)])
    if not answer["ok"] and answer["error"]["code"] == "conversation_key_reused":
        # A file can have changed since a call without an answer. It stays an error: this call was not sent.
        state = _image_request(deadline, json=only_key)
        if state["ok"]:
            answer |= {"data": state["data"], "suggestion": _OTHER_CALL}
    return answer


@mcp.tool()
def synth_city_reply_to_owner(
    body: str,
    kind: Literal["progress", "final", "confirmation_request", "unprompted"],
    idempotency_key: str,
    reference: Optional[str] = None,
    action: Optional[str] = None,
    target: Optional[str] = None,
    files: Optional[list[str]] = None,
) -> dict:
    """Send a message to your owner's chat. Only a managed Supervisor can call this, from its own terminal.

    progress and final answer a message of the owner: give its reference. final also marks it as answered.
    unprompted starts a message yourself, without a reference. It goes to the chat your owner chose, at most 6 in
    an hour and 30 in a day. confirmation_request asks the owner to confirm one action on one target; only this
    kind has action and target. After it, send nothing else until the owner writes: any other message, also a final,
    cancels the request.
    idempotency_key is 8 to 64 characters of A-Z a-z 0-9 _ -. Make a new key for each new message. If the outcome is
    unknown, repeat the call with the same key and the same arguments: it never sends twice. The same call later
    reads the state again: queued, sent or failed.
    files are absolute paths of up to 5 files, not links, 10 MB each and 20 MB together: images (.png .jpg .jpeg .gif
    .webp), .pdf, and text in UTF-8 (.txt .md .csv .json .log). A PDF or text from a hidden folder, or with the name
    of a credential file, is refused. So copy a file that you received into your checkout first. Look through a log
    before you send it. The files arrive after the body, which is still required. Not with confirmation_request.
    Such a call can take 90 seconds. If it ends without an answer, repeat it with the same key, body and files. The
    files must not change until then, so copy a log that still grows and send the copy.
    The body is plain text of at most 20,000 characters and 20 parts. Very long code fence marks can need more
    parts, and are refused.
    """
    if not _actor_mode():
        return {"ok": False, "error": {"code": "supervisor_session_required"}}
    reply = {"body": body, "kind": kind, "idempotency_key": idempotency_key, "reference": reference, "action": action,
             "target": target}
    if files:
        return _reply_with_images(reply, files)
    result = _synth_city_request("POST", "conversation", "/replies", json=reply)
    if result.get("outcome") == "unknown":
        result["suggestion"] = "Repeat this call with the same idempotency_key and arguments. It never sends twice."
    elif kind == "confirmation_request" and result["ok"] and result["data"].get("state") in ("queued", "sent"):
        # Not after "failed": the factory has cancelled that request, and the owner may never write.
        result["suggestion"] = (
            "Send nothing else to the chat until your owner writes, also no final. "
            "Any other message cancels this request.")
    return result


@mcp.tool()
def synth_city_claim_confirmation(request_reference: str) -> dict:
    """Claim the owner's yes once, right before you act. A refusal means: do not act.

    Only a managed Supervisor can call this, from its own terminal. request_reference is the reference of your
    confirmation_request. The answer has the exact action and target: do only that, once. A yes can be claimed for 30
    minutes. If the outcome is unknown, do not act; call again.
    """
    if not _actor_mode():
        return {"ok": False, "error": {"code": "supervisor_session_required"}}
    result = _synth_city_request("POST", "conversation", f"/confirmations/{quote(request_reference, safe='')}/claim")
    if result.get("outcome") == "unknown":
        result["suggestion"] = (
            "Do not act. Call again: act only if that claim succeeds. If it answers "
            "conversation_confirmation_claimed, look whether the action happened, then ask your owner again.")
    return result


def _bridge_request(method: str, path: str, **kwargs) -> dict:
    return _synth_city_request(method, "agent-bridge", path, **kwargs)


def _dispatch_request(method: str, path: str, **kwargs) -> dict:
    return _synth_city_request(method, "agent-teams", path, **kwargs)


def _bridge_request_with_token(method: str, path: str, *, target: str, **kwargs) -> dict:
    token_result = _bridge_request(
        "GET", f"/token?target={quote(target, safe='')}&purpose=attachment"
    )
    if not token_result["ok"]:
        return token_result
    token = token_result["data"].get("token")
    if not token:
        return {
            "ok": False,
            "error": {
                "code": "missing_terminal_token",
                "message": "Albiex Synth City did not return an Agent Bridge terminal token.",
            },
        }
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["X-Synth-City-Terminal-Token"] = token
    return _bridge_request(method, path, headers=headers, **kwargs)


def _bridge_session_path(target: str) -> str:
    return f"/sessions/{quote(target, safe='')}"


def tool_catalog_fingerprint() -> str:
    """A short digest of the public tools this shim registered and their input schemas (#1146).

    The same digest as the backend's tool_catalog.catalog_fingerprint: one sorted "name<TAB>canonical schema JSON" line
    per tool, so a parameter changed under an unchanged name makes a session that loaded the older schema stale.
    """
    lines = sorted(f"{tool.name}\t{json.dumps(tool.parameters, sort_keys=True, separators=(',', ':'))}"
                   for tool in mcp._tool_manager.list_tools() if tool.name.startswith("synth_city_"))
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:32]


def _ensure_registered() -> dict:
    # Schema verification is registration-free and read-only. Member tools
    # cannot turn this startup probe into a synthetic authenticated session.
    if _UPGRADE_PROBE:
        return {"ok": False, "error": {"code": "upgrade_probe_read_only"}}
    if _actor_mode():
        return {"ok": False, "error": {"code": "supervisor_member_tool_unavailable"}}
    outer_deadline = getattr(_request_budget, "deadline", None)
    if outer_deadline is None:
        _register_lock.acquire()
    else:
        remaining = outer_deadline - time.monotonic()
        if remaining <= 0 or not _register_lock.acquire(timeout=remaining):
            return {"ok": False, "error": {"code": "mail_startup_expired"}}
    try:
        if _state.get("closing"):
            return {"ok": False, "error": {"code": "mail_generation_closing"}}
        payload = {
            "source": "mcp",
            "provider": PROVIDER,
            "cwd": os.getcwd(),
            "session_key": _state["session_key"],
            "pid": os.getppid(),
            # What this session was started with, so the team view can say when the deployed list has moved on.
            "tool_catalog": tool_catalog_fingerprint(),
        }
        team_preset_id = _env_int("SYNTH_CITY_TEAM_PRESET_ID")
        team_slot_id = _env_int("SYNTH_CITY_TEAM_SLOT_ID")
        if team_preset_id is not None:
            payload["team_preset_id"] = team_preset_id
        if team_slot_id is not None:
            payload["team_slot_id"] = team_slot_id
        deadline = time.monotonic() + 15.0
        if outer_deadline is not None:
            deadline = min(deadline, outer_deadline)
        delay = 0.25
        # #2777: a repeat after a lost reply sends the same value, so the controller can answer it.
        headers = {} if _state.get("capability_token") else {
            "X-Synth-City-Proposed-Session-Token": _state.setdefault("proposed_token", secrets.token_urlsafe(32))}
        while True:
            remaining = deadline - time.monotonic()
            if PROVIDER in _EXTENSION_PROVIDERS and (remaining <= 0 or _heartbeat_stop.is_set()):
                return {"ok": False, "error": {"code": "mail_startup_expired"}}
            result = _request("POST", "/agent/register", json=payload, headers=headers, **(
                {"total_timeout": remaining} if PROVIDER in _EXTENSION_PROVIDERS else {}
            ))
            if (
                PROVIDER not in _EXTENSION_PROVIDERS
                or result.get("ok")
                or result.get("error", {}).get("code") != "bind_pending"
                or time.monotonic() >= deadline
                or _heartbeat_stop.is_set()
            ):
                break
            if _heartbeat_stop.wait(min(delay, max(0.0, deadline - time.monotonic()))):
                break
            delay = min(delay * 2, 1.0)
        if result["ok"]:
            _state["member_id"] = result["data"]["member"]["id"]
            minted = result["data"].get("capability_token")
            if minted:
                _state["capability_token"] = minted
            if PROVIDER in _EXTENSION_PROVIDERS and _heartbeat_thread is None and not _heartbeat_stop.is_set():
                _start_heartbeat_thread()
        return result
    finally:
        _register_lock.release()


def _heartbeat_once() -> float:
    _request_budget.deadline = time.monotonic() + HEARTBEAT_REQUEST_BUDGET_SECONDS
    try:
        if _ensure_registered()["ok"]:
            return HEARTBEAT_INTERVAL_SECONDS
    except Exception as error:
        # Keep the background worker alive through unexpected registration failures.
        logger.warning("Agent Mail heartbeat failed (%s); retrying", type(error).__name__)
    finally:
        del _request_budget.deadline
    return HEARTBEAT_UNAVAILABLE_INTERVAL_SECONDS


def _heartbeat_loop() -> None:
    while not _heartbeat_stop.is_set():
        if _heartbeat_stop.wait(_heartbeat_once()):
            break


def _start_heartbeat_thread() -> threading.Thread:
    global _heartbeat_thread
    thread = threading.Thread(
        target=_heartbeat_loop,
        name="albiex-synth-city-agent-mail-heartbeat",
        daemon=True,
    )
    thread.start()
    _heartbeat_thread = thread
    return thread


def __synth_city_mail_close_generation() -> dict:
    """Private lifecycle control; not a model tool."""
    if _state.get("closed"):
        return {"ok": True, "closed": True}
    _state["closing"] = True
    _heartbeat_stop.set()
    if not _register_lock.acquire(timeout=2.0):
        return {"ok": False, "error": {"code": "close_unconfirmed"}}
    try:
        if not _state.get("capability_token"):
            return {"ok": False, "error": {"code": "close_unconfirmed"}}
        result = _request("POST", "/agent/close", timeout=httpx.Timeout(3.0), total_timeout=3.0)
        if result.get("ok") and result.get("data", {}).get("closed") is True:
            _state["closed"] = True
            return {"ok": True, "closed": True}
        return {"ok": False, "error": {"code": "close_unconfirmed"}}
    finally:
        _register_lock.release()


if PROVIDER in _EXTENSION_PROVIDERS:
    mcp.tool()(__synth_city_mail_close_generation)
    mcp._tool_manager.get_tool("__synth_city_mail_close_generation").parameters["additionalProperties"] = False


def _counts() -> dict:
    if _state["member_id"] is None:
        return {}
    result = _request(
        "GET",
        "/agent/inbox?unread_only=true&limit=1",
    )
    if not result["ok"]:
        return {}
    return {
        "unread_count": result["data"]["unread_count"],
        "pending_count": result["data"]["pending_count"],
    }


def _guard() -> Optional[dict]:
    registered = _ensure_registered()
    return None if registered["ok"] else registered


@mcp.tool()
def synth_city_whoami() -> dict:
    """Register with Albiex Synth City Agent Mail and return your participant identity, role,
    charter, repo, live status, and unread/pending inbox counts. Call this once when
    starting coordinated work."""
    if PROVIDER not in _EXTENSION_PROVIDERS:
        return _whoami()
    _request_budget.deadline = time.monotonic() + 15.0
    try:
        return _whoami()
    finally:
        del _request_budget.deadline


def _whoami() -> dict:
    if _actor_mode():
        result = _actor_request("GET", "/actors/me")
        return {"ok": True, "me": result["data"]} if result["ok"] else result
    err = _guard()
    if err:
        return err
    result = _request("GET", "/team?sync=false")
    if not result["ok"]:
        return result
    me = next(
        (member for member in result["data"]["members"] if member["id"] == _state["member_id"]),
        None,
    )
    return {"ok": True, "me": me, **_counts()}


@mcp.tool()
def synth_city_list_team() -> dict:
    """List all local Agent Mail participants Albiex Synth City knows about, including member
    ids, display names, roles, repos, team slots, charters, and live statuses."""
    if _actor_mode():
        result = _actor_request("GET", "/members")
        return {"ok": True, "members": result["data"]["members"]} if result["ok"] else result
    err = _guard()
    if err:
        return err
    result = _request("GET", "/team?sync=false")
    if not result["ok"]:
        return result
    members = [
        {
            key: member.get(key)
            for key in (
                "id",
                "display_name",
                "participant_kind",
                "role",
                "repo_name",
                "status",
                "agent_status",
                "charter",
                "team_preset_name",
                "team_slot_name",
            )
        }
        for member in result["data"]["members"]
    ]
    return {"ok": True, "members": members, **_counts()}


@mcp.tool()
def synth_city_check_inbox(unread_only: bool = True, limit: int = 20) -> dict:
    """Read your Agent Mail inbox, including messages, context requests, handoffs, and
    answers. Member inbox reads mark messages as read. Managed Supervisors read the
    external actor inbox, which has no unread-only filter."""
    if _actor_mode():
        result = _actor_request("GET", "/supervisor-inbox", params={"limit": limit})
        return {"ok": True, "messages": result["data"]} if result["ok"] else result
    err = _guard()
    if err:
        return err
    result = _request(
        "GET",
        f"/agent/inbox?unread_only={'true' if unread_only else 'false'}"
        f"&mark_read=true&limit={limit}",
    )
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"]}


@mcp.tool()
def synth_city_send_message(to_member_id: Optional[int] = None, body: str = "", subject: str = "",
                      to_supervisor_actor_id: Optional[int] = None) -> dict:
    """Send a plain message to a team member or the current bound Supervisor.
    Set exactly one target. For context requests use synth_city_request_context.
    For handoffs use synth_city_create_handoff. Supervisor messages grant no authority."""
    if (to_member_id is None) == (to_supervisor_actor_id is None):
        return {"ok": False, "error": {"code": "mail_target_required"}}
    if _actor_mode():
        if to_member_id is None:
            return {"ok": False, "error": {"code": "mail_member_target_required"}}
        return _actor_send("/messages", {
            "recipient_member_id": to_member_id, "subject": subject or None, "body_markdown": body,
        })
    err = _guard()
    if err:
        return err
    if to_supervisor_actor_id is not None:
        result = _request("POST", "/supervisor/messages", json={"actor_id": to_supervisor_actor_id,
            "subject": subject or None, "body_markdown": body})
        if not result["ok"]:
            return result
        return {"ok": True, "message_id": result["data"]["id"], **_counts()}
    result = _request(
        "POST",
        "/messages",
        json={
            "kind": "message",
            "sender_member_id": _state["member_id"],
            "recipient_member_id": to_member_id,
            "subject": subject or None,
            "body_markdown": body,
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, "message_id": result["data"]["id"], **_counts()}


@mcp.tool()
def synth_city_reply(thread_root_id: int, body: str) -> dict:
    """Reply in an existing thread. If the root is a pending context request addressed
    to you, your reply is recorded as the answer and resolves it."""
    if _actor_mode():
        return _actor_send(f"/threads/{thread_root_id}/replies", {"body_markdown": body})
    err = _guard()
    if err:
        return err
    thread = _request("GET", f"/messages/{thread_root_id}/thread")
    if not thread["ok"]:
        return thread
    root = thread["data"]["root"]
    is_answer = (
        root["kind"] == "context_request"
        and root.get("request_status") == "pending"
        and root.get("recipient_member_id") == _state["member_id"]
    )
    result = _request(
        "POST",
        "/messages",
        json={
            "kind": "answer" if is_answer else "message",
            "sender_member_id": _state["member_id"],
            "thread_root_id": thread_root_id,
            "body_markdown": body,
        },
    )
    if not result["ok"]:
        return result
    return {
        "ok": True,
        "message_id": result["data"]["id"],
        "resolved_request": is_answer,
        **_counts(),
    }


@mcp.tool()
def synth_city_set_issue_difficulty(work_item_id: int, difficulty: Literal["low", "medium", "high"]) -> dict:
    """Set the GitHub issue difficulty during triage as the current Leader.

    A Director, bound Supervisor, or direct GitHub selection is protected.
    Successful writes return the difficulty and its Factory actor provenance.
    """
    if _actor_mode():
        return _actor_request("PUT", f"/work-items/{work_item_id}/difficulty", json={"difficulty": difficulty})
    err = _guard()
    if err:
        return err
    return _request("PUT", f"/work-items/{work_item_id}/difficulty", json={"difficulty": difficulty})


@mcp.tool()
def synth_city_watch_required_checks(work_item_id: int, dispatch_nonce: str, scope_revision: int,
                                    head_sha: str, reviewer_member_id: Optional[int]) -> dict:
    """Register or clear the current head's independent reviewer for scheduled CI notices.

    Only the current designated Leader may bind a current enabled team reviewer.
    Use a full PR head SHA and current attempt revision. Repeat for each new head.
    Pass null to clear the reviewer. Completion wakes are durable and deduplicated.
    A watch grants no approval, acceptance, retry, lease or merge authority.
    """
    err = _guard()
    if err:
        return err
    return _request("POST", "/required-check-watch", json={"work_item_id": work_item_id,
        "dispatch_nonce": dispatch_nonce, "scope_revision": scope_revision,
        "head_sha": head_sha, "reviewer_member_id": reviewer_member_id})


@mcp.tool()
def synth_city_request_work_item_approval(
    work_item_id: int,
    dispatch_nonce: str,
    summary: str,
    plan_metadata: Optional[dict[str, Any]] = None,
) -> dict:
    """Submit the current work item's initial plan to its designated Leader.

    This creates normalized approval authority and returns its stable request id.
    Do not use synth_city_request_context for initial-plan approval; ordinary context
    questions are non-authoritative.
    """
    err = _guard()
    if err:
        return err
    result = _request(
        "POST",
        "/approval-requests",
        json={
            "work_item_id": work_item_id,
            "dispatch_nonce": dispatch_nonce,
            "summary": summary,
            "plan_metadata": plan_metadata or {},
        },
    )
    if not result["ok"]:
        return result
    approval = result["data"]
    return {
        "ok": True,
        "approval_request_id": approval["id"],
        "request_message_id": approval.get("request_message_id"),
        "status": approval["status"],
        "approval_round": approval["approval_round"],
        **_counts(),
    }


@mcp.tool()
def synth_city_preflight_request(
    kind: str,
    work_item_id: int,
    dispatch_nonce: str,
    summary: str = "",
    plan_metadata: Optional[dict[str, Any]] = None,
    phase: Optional[str] = None,
    execution_target: Optional[str] = None,
    allowed_paths: Optional[list[str]] = None,
    allowed_actions: Optional[list[str]] = None,
    allowed_commands: Optional[list[str]] = None,
    prohibited_actions: Optional[list[str]] = None,
    max_failed_heads: Optional[int] = None,
    tool_fallbacks: Optional[dict[str, Any]] = None,
    estimate_active_minutes: Optional[Any] = None,
    lease_token: Optional[str] = None,
) -> dict:
    """Check a request before you submit it. Nothing is created, sent or changed.

    kind is initial_plan (summary and plan_metadata), scope_amendment or continuation (the same
    fields as synth_city_request_scope_amendment and synth_city_request_continuation). Returns
    passed, problems and warnings. Each problem has a code, a field and a message; every problem
    is listed at once. estimate_active_minutes is optional: a number of minutes, or an object
    with high and optionally low. It is checked against the current authority window and is not
    stored. Only the item's owner may ask. A request that passes is not refused for these rules.
    """
    err = _guard()
    if err:
        return err
    body: dict[str, Any] = {
        "kind": kind, "work_item_id": work_item_id, "dispatch_nonce": dispatch_nonce, "summary": summary,
        "plan_metadata": plan_metadata or {}, "phase": phase, "execution_target": execution_target,
        "allowed_paths": allowed_paths or [], "allowed_actions": allowed_actions or [],
        "allowed_commands": allowed_commands or [], "prohibited_actions": prohibited_actions or [],
        "max_failed_heads": max_failed_heads, "tool_fallbacks": tool_fallbacks or {},
        "estimate_active_minutes": estimate_active_minutes, "lease_token": lease_token,
    }
    result = _request("POST", "/preflight-request", json=body)
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"]}


@mcp.tool()
def synth_city_approve_work_item(
    work_item_id: int,
    dispatch_nonce: str,
    decision: str,
    reason: str,
    approval_request_id: int,
    reassign_to_slot_id: Optional[int] = None,
) -> dict:
    """Approve or reject a normalized initial-plan request as its designated Leader.

    Pass approval_request_id from synth_city_request_work_item_approval. A rejection opens
    the next round automatically when one remains. To reroute a pending plan, reject it
    with reassign_to_slot_id set to an eligible slot. The target accepts the handoff
    before submitting its own plan.
    """
    if decision not in {"approved", "rejected"}:
        return {
            "ok": False,
            "error": {
                "code": "invalid_decision",
                "message": "decision must be approved or rejected",
            },
        }
    err = _guard()
    if err:
        return err
    result = _request(
        "POST",
        "/decisions",
        json={
            "work_item_id": work_item_id,
            "dispatch_nonce": dispatch_nonce,
            "approval_request_id": approval_request_id,
            "decision": decision,
            "reason": reason,
            **({"reassign_to_slot_id": reassign_to_slot_id} if reassign_to_slot_id is not None else {}),
        },
    )
    if not result["ok"]:
        return result
    return {
        "ok": True,
        "message_id": result["data"]["id"],
        "decision": result["data"].get("decision"),
        **_counts(),
    }


@mcp.tool()
def synth_city_request_continuation(
    work_item_id: int,
    dispatch_nonce: str,
    phase: str,
    execution_target: str,
    summary: str,
    allowed_paths: list[str],
    allowed_actions: list[str],
    allowed_commands: list[str],
    prohibited_actions: list[str],
    max_failed_heads: int,
    tool_fallbacks: dict[str, Any],
    lease_token: str,
) -> dict:
    """Request one bounded continuation revision from the designated Leader."""
    err = _guard()
    if err:
        return err
    result = _dispatch_request(
        "POST",
        f"/github-work-items/{work_item_id}/continuation-requests",
        json={
            "dispatch_nonce": dispatch_nonce,
            "phase": phase,
            "execution_target": execution_target,
            "summary": summary,
            "allowed_paths": allowed_paths,
            "allowed_actions": allowed_actions,
            "allowed_commands": allowed_commands,
            "prohibited_actions": prohibited_actions,
            "max_failed_heads": max_failed_heads,
            "tool_fallbacks": tool_fallbacks,
            "lease_token": lease_token,
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"], **_counts()}


@mcp.tool()
def synth_city_request_scope_amendment(
    work_item_id: int,
    dispatch_nonce: str,
    execution_target: str,
    summary: str,
    allowed_paths: list[str],
    allowed_actions: list[str],
    allowed_commands: list[str],
    prohibited_actions: list[str],
    max_failed_heads: int,
    tool_fallbacks: dict[str, Any],
    lease_token: str,
    withdrawn_paths: Optional[list[str]] = None,
) -> dict:
    """Request a bounded healthy scope amendment. Fresh Leader decision and owner activation are required.

    allowed_paths is the whole effective set: name every approved path you keep, not only the new ones. List each
    approved path you deliberately drop in withdrawn_paths; otherwise the request is refused with
    amendment_base_paths_omitted (a wrong withdrawal is amendment_withdrawn_paths_invalid).
    """
    err = _guard()
    if err:
        return err
    result = _dispatch_request(
        "POST",
        f"/github-work-items/{work_item_id}/scope-amendments",
        json={
            "dispatch_nonce": dispatch_nonce,
            "phase": "implementation",
            "execution_target": execution_target,
            "summary": summary,
            "allowed_paths": allowed_paths,
            "allowed_actions": allowed_actions,
            "allowed_commands": allowed_commands,
            "prohibited_actions": prohibited_actions,
            "max_failed_heads": max_failed_heads,
            "tool_fallbacks": tool_fallbacks,
            "lease_token": lease_token,
            "withdrawn_paths": withdrawn_paths or [],
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"], **_counts()}


@mcp.tool()
def synth_city_extend_effort_limit(
    work_item_id: int,
    dispatch_nonce: str,
    minutes: int,
    reason: str,
    expected_extension_minutes: int,
    evidence: str,
) -> dict:
    """Leader only: extend a work item's effort limit, and extend again up to the scope ceiling.

    The scope sets the minutes and percentage bounds for one step. The default is the smaller of 30 minutes and
    25 percent of the original limit. The limit plus all extensions must stay within the scope ceiling
    (max_item_effort_minutes). An extension beyond the ceiling is refused with
    extension_exceeds_ceiling and notifies the Supervisor once per attempt, because beyond the ceiling the Supervisor
    decides. The item's effort shows the room left as extension_cap_minutes.

    The limit and its ledger are advisory elapsed working time from the system, not the owner's reported active
    effort. The extension changes no expiry, nonce, lease or status. The owner asks for it by Mail.
    Reaching the limit stops nothing. minutes means that many more working minutes from now: time already past
    the limit is added to the step, within the same ceiling.

    expected_extension_minutes is the extension total you saw in the item's effort (0 before any extension). A call
    whose total is no longer the recorded one is refused with effort_extension_total_changed and grants nothing, so a
    repeated call never extends twice. evidence is the work so far that supports the extension; it is recorded with
    the reason.
    """
    err = _guard()
    if err:
        return err
    result = _request(
        "POST",
        "/effort-extensions",
        json={
            "work_item_id": work_item_id,
            "dispatch_nonce": dispatch_nonce,
            "minutes": minutes,
            "reason": reason,
            "expected_extension_minutes": expected_extension_minutes,
            "evidence": evidence,
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"], **_counts()}


@mcp.tool()
def synth_city_decide_continuation(
    approval_request_id: int,
    work_item_id: int,
    dispatch_nonce: str,
    decision: str,
    reason: str,
) -> dict:
    """Approve or reject one explicit continuation authority request."""
    if decision not in {"approved", "rejected"}:
        return {
            "ok": False,
            "error": {
                "code": "invalid_decision",
                "message": "decision must be approved or rejected",
            },
        }
    err = _guard()
    if err:
        return err
    result = _request(
        "POST",
        "/continuation-decisions",
        json={
            "approval_request_id": approval_request_id,
            "work_item_id": work_item_id,
            "dispatch_nonce": dispatch_nonce,
            "decision": decision,
            "reason": reason,
        },
    )
    if not result["ok"]:
        return result
    return {
        "ok": True,
        "message_id": result["data"]["id"],
        "decision": result["data"].get("decision"),
        **_counts(),
    }


@mcp.tool()
def synth_city_ack_continuation(
    work_item_id: int,
    revision: int,
    dispatch_nonce: str,
    lease_token: str,
) -> dict:
    """Acknowledge and activate one delivered continuation revision."""
    err = _guard()
    if err:
        return err
    result = _dispatch_request(
        "POST",
        f"/github-work-items/{work_item_id}/scope-revisions/{revision}/ack",
        json={
            "dispatch_nonce": dispatch_nonce,
            "lease_token": lease_token,
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, "work_item": result["data"]}


@mcp.tool()
def synth_city_list_scope_revisions(work_item_id: int) -> dict:
    """List safe continuation authority history for one work item."""
    err = _guard()
    if err:
        return err
    result = _dispatch_request(
        "GET",
        f"/github-work-items/{work_item_id}/scope-revisions",
    )
    if not result["ok"]:
        return result
    return {"ok": True, "revisions": result["data"]}


@mcp.tool()
def synth_city_ack_message(message_id: int) -> dict:
    """Acknowledge a message. Acking an answer to your context request closes it; acking
    a handoff addressed to you accepts and closes the handoff."""
    if _actor_mode():
        return _actor_request("POST", f"/requests/{message_id}/actor-ack")
    err = _guard()
    if err:
        return err
    result = _request(
        "POST",
        f"/messages/{message_id}/ack",
        json={"member_id": _state["member_id"]},
    )
    if not result["ok"]:
        return result
    return {"ok": True, **_counts()}


@mcp.tool()
def synth_city_request_context(
    to_member_id: int,
    topic: str,
    why_needed: str = "",
    files_or_symbols: Optional[list[str]] = None,
    work_item_id: Optional[int] = None,
    dispatch_nonce: Optional[str] = None,
) -> dict:
    """Ask another Agent Mail participant a non-authoritative structured question.

    Creates a pending context request they will be nudged to answer. For initial-plan
    approval, use synth_city_request_work_item_approval instead; a context answer cannot
    authorize implementation.
    """
    if _actor_mode():
        return _actor_send("/context-requests", {
            "recipient_member_id": to_member_id, "subject": topic[:120], "body_markdown": topic,
            "why_needed": why_needed, "files_or_symbols": files_or_symbols or [],
        }, "request_id")
    err = _guard()
    if err:
        return err
    files_or_symbols = files_or_symbols or []
    body = topic
    if why_needed:
        body += f"\n\n**Why needed:** {why_needed}"
    payload = {"why_needed": why_needed, "files_or_symbols": files_or_symbols}
    if work_item_id is not None:
        payload["work_item_id"] = work_item_id
    if dispatch_nonce is not None:
        payload["dispatch_nonce"] = dispatch_nonce
    result = _request(
        "POST",
        "/messages",
        json={
            "kind": "context_request",
            "sender_member_id": _state["member_id"],
            "recipient_member_id": to_member_id,
            "subject": topic[:120],
            "body_markdown": body,
            "payload": payload,
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, "request_id": result["data"]["id"], **_counts()}


@mcp.tool()
def synth_city_create_handoff(
    to_member_id: int,
    summary: str,
    files: Optional[list[str]] = None,
    next_steps: Optional[list[str]] = None,
) -> dict:
    """Hand work over to another Agent Mail participant with a summary, touched files, and next
    steps. The recipient acknowledges it to accept the handoff."""
    if _actor_mode():
        return _actor_send("/handoffs", {
            "recipient_member_id": to_member_id, "subject": f"Handoff: {summary[:100]}",
            "body_markdown": summary, "files": files or [], "next_steps": next_steps or [],
        }, "handoff_id")
    err = _guard()
    if err:
        return err
    files = files or []
    next_steps = next_steps or []
    body_lines = ["## Handoff", "", f"**Summary:** {summary}"]
    if files:
        body_lines += ["", "**Files touched:**"] + [f"- `{file}`" for file in files]
    if next_steps:
        body_lines += ["", "**Next steps:**"] + [
            f"{index + 1}. {step}" for index, step in enumerate(next_steps)
        ]
    result = _request(
        "POST",
        "/messages",
        json={
            "kind": "handoff",
            "sender_member_id": _state["member_id"],
            "recipient_member_id": to_member_id,
            "subject": f"Handoff: {summary[:100]}",
            "body_markdown": "\n".join(body_lines),
            "payload": {"files": files, "next_steps": next_steps},
        },
    )
    if not result["ok"]:
        return result
    return {"ok": True, "handoff_id": result["data"]["id"], **_counts()}


@mcp.tool()
def synth_city_attach_image_to_bridge_session(
    target: str,
    file_path: str,
    submit: bool = False,
    prompt: str = "",
) -> dict:
    """Upload a local image file to an Agent Bridge tmux session, paste the
    generated image-path prompt, and optionally submit it. target is the
    tmux target from Agent Bridge, such as "repo-1234:0.0". file_path must
    point to an image readable by this trusted MCP server process."""
    expanded_path = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(expanded_path):
        return {
            "ok": False,
            "error": {
                "code": "image_file_not_found",
                "message": f"Image file not found: {expanded_path}",
            },
        }

    data = {"created_by": "mcp"}
    if prompt:
        data["prompt"] = prompt
    with open(expanded_path, "rb") as handle:
        upload = _bridge_request_with_token(
            "POST",
            f"{_bridge_session_path(target)}/attachments",
            target=target,
            files={"file": (os.path.basename(expanded_path), handle)},
            data=data,
        )
    if not upload["ok"]:
        return upload

    attachment = upload["data"]
    paste = _bridge_request_with_token(
        "POST",
        f"{_bridge_session_path(target)}/attachments/{attachment['id']}/paste",
        target=target,
        json={"submit": submit},
    )
    if not paste["ok"]:
        return {"ok": False, "attachment": attachment, "error": paste["error"]}
    return {"ok": True, "attachment": attachment, "paste": paste["data"]}


@mcp.tool()
def synth_city_list_bridge_attachments(target: str) -> dict:
    """List recent image attachments for an Agent Bridge tmux target."""
    result = _bridge_request_with_token(
        "GET", f"{_bridge_session_path(target)}/attachments", target=target
    )
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"]}


@mcp.tool()
def synth_city_paste_bridge_attachment(
    target: str,
    attachment_id: int,
    submit: bool = False,
) -> dict:
    """Paste an existing Agent Bridge attachment prompt into a tmux session,
    optionally submitting it with Enter."""
    result = _bridge_request_with_token(
        "POST",
        f"{_bridge_session_path(target)}/attachments/{attachment_id}/paste",
        target=target,
        json={"submit": submit},
    )
    if not result["ok"]:
        return result
    return {"ok": True, "paste": result["data"]}


@mcp.tool()
def synth_city_list_teams() -> dict:
    """List saved Albiex Synth City Agent Team presets. Returns preset ids, names,
    descriptions, and slots with launch options and validation warnings."""
    result = _team_request("GET", "/presets")
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"]}


@mcp.tool()
def synth_city_create_team(
    name: str,
    description: str = "",
    slots: Optional[list[dict[str, Any]]] = None,
    parent_issue_url: Optional[str] = None,
) -> dict:
    """Team creation is a Director action. Create teams from the UI or operator API.

    parent_issue_url is an HTTPS GitHub issue URL.

    Valid providers: claude-code, codex-cli, copilot-cli, opencode-cli.
    Common slot fields: display_name, provider, repo_path, role, charter,
    ui_color, launch_mode, launch_options. ui_color values: blue, purple,
    green, amber, red, cyan, slate. Provider launch modes/options:
    - claude-code: modes plain/worktree/resume; launch_options
      skip_permissions, platform, aws_region, aws_profile, bedrock_model,
      prompt, session_id, project_folder, worktree_name.
    - codex-cli: modes plain/resume/fork; launch_options model, profile,
      profile_v2, sandbox, approval_policy, search, no_alt_screen,
      dangerously_bypass_approvals_and_sandbox, use_last, session_id,
      platform, aws_region, aws_profile, bedrock_model, reasoning_effort,
      prompt. reasoning_effort: low/medium/high/xhigh.
    - copilot-cli: modes plain/resume; launch_options model, agent,
      context_tier, reasoning_effort, plan, remote, allow_all, no_ask_user,
      skip_permissions, dangerously_bypass_approvals_and_sandbox, use_last,
      session_id, prompt. reasoning_effort: none/low/medium/high/xhigh/max;
      context_tier: default/long_context. Bedrock launch options are not
      supported for copilot-cli.
    - opencode-cli (OpenCode 2): modes plain/resume; launch_options model
      (provider/model with an optional #variant), agent (default agent),
      skip_permissions (--auto), session_id (ses…), platform, aws_region,
      aws_profile, prompt. A first launch saves an exact ses… session id;
      --continue (use_last) and reasoning_effort are not supported. On
      Bedrock the model must be amazon-bedrock/….
    Eligible Mail sessions can use synth_city_plan_team_launch to prepare a plan.
    """
    payload = {
        "name": name,
        "description": description or None,
        "created_by": "mcp",
        "parent_issue_url": parent_issue_url,
        "slots": slots or [],
    }
    result = _team_request("POST", "/presets", json=payload)
    if not result["ok"]:
        return result
    return {"ok": True, "preset": result["data"]}


@mcp.tool()
def synth_city_update_team_parent_issue(preset_id: int, parent_issue_url: Optional[str]) -> dict:
    """Set a team's GitHub parent issue link. Use null to clear the link.

    This operation changes only the parent link. It grants no execution authority.
    """
    result = _team_request("PATCH", f"/presets/{preset_id}", json={"parent_issue_url": parent_issue_url})
    if not result["ok"]:
        return result
    return {"ok": True, "preset": result["data"]}


@mcp.tool()
def synth_city_update_team_campaign(
    preset_id: int,
    backlog_milestone: Optional[str],
    planned_decisions: Optional[list[dict[str, Any]]],
    director_key: Optional[str] = None,
) -> dict:
    """Campaign metadata must be updated from the UI.

    This tool sends the request as Agent Mail for an audited refusal. The legacy
    Director key argument is ignored.
    """
    result = _team_request("PATCH", f"/presets/{preset_id}",
                           json={"backlog_milestone": backlog_milestone, "planned_decisions": planned_decisions})
    error = result.get("error")
    message = "Use the UI to update campaign metadata."
    if isinstance(error, dict) and error.get("code") == "director_action_not_via_mail":
        return {"ok": False, "error": {"code": "director_action_not_via_mail", "status_code": 403, "message": message}}
    return {"ok": False, "error": {"code": "campaign_update_failed", "message": message}}


@mcp.tool()
def synth_city_get_team_summary(
    preset_id: int, work_item_id: int | None = None, force: bool | None = None,
) -> dict:
    """Read a team's outcome, parent link, existing attention signals, effort total and next actors.

    For a PR's final hold check, pass its tracked work_item_id. Attention and human actions then keep
    only that item and unbound signals. Team coverage, HOLD, and native waiting signals still apply.
    Scoped reads ask to bypass the cache by default. Set force=True to ask on any read; the server
    allows one forced observation per team per ten seconds. Check the returned observation timestamp.
    Unknown or incomplete observations keep the total Unknown. This read grants no execution authority.
    """
    params = {} if work_item_id is None else {"work_item_id": work_item_id}
    if force is True or (force is None and work_item_id is not None):
        params["force"] = True
    filters = {"params": params} if params else {}
    result = _team_request("GET", f"/presets/{preset_id}/summary", **filters)
    if not result["ok"]:
        return result
    return {"ok": True, "summary": result["data"]}


@mcp.tool()
def synth_city_plan_team_launch(
    preset_id: int,
    reuse_existing: bool = True,
    slot_ids: Optional[list[int]] = None,
    include_disabled: bool = False,
) -> dict:
    """Prepare an Agent Team launch plan and return its plan_hash.

    An eligible Mail session can plan. A Director reviews the plan and launches
    from the UI or operator API. Disabled slots and forced respawn require an operator.
    """
    if not reuse_existing or include_disabled:
        return {
            "ok": False,
            "error": {
                "code": "operator_launch_override_required",
                "message": "Disabled slots and forced respawn require an operator token.",
            },
        }
    payload = {
        "reuse_existing": reuse_existing,
        "slot_ids": slot_ids,
        "include_disabled": include_disabled,
    }
    result = _team_request("POST", f"/presets/{preset_id}/plan-launch", json=payload)
    if not result["ok"]:
        return result
    return {"ok": True, "plan": result["data"]}


@mcp.tool()
def synth_city_launch_team(
    preset_id: int,
    confirm_plan_hash: str = "",
    reuse_existing: bool = True,
    slot_ids: Optional[list[int]] = None,
    force_without_plan: bool = False,
) -> dict:
    """Team launch is a Director action. Launch from the UI or operator API.

    Eligible Mail sessions can call synth_city_plan_team_launch to prepare a
    plan for the Director to review. The server refuses an Agent Mail launch.
    """
    if not reuse_existing or force_without_plan:
        return {
            "ok": False,
            "error": {
                "code": "operator_launch_override_required",
                "message": "Forced respawn and plan bypass require an operator token.",
            },
        }
    if not confirm_plan_hash:
        return {
            "ok": False,
            "error": {
                "code": "plan_hash_required",
                "message": "Call synth_city_plan_team_launch first and pass confirm_plan_hash.",
            },
        }
    payload = {
        "requested_by": "mcp",
        "reuse_existing": reuse_existing,
        "slot_ids": slot_ids,
        "confirm_plan_hash": confirm_plan_hash or None,
        "skip_plan_confirmation": force_without_plan,
    }
    result = _team_request("POST", f"/presets/{preset_id}/launch", json=payload)
    if not result["ok"]:
        return result
    return {"ok": True, "launch": result["data"]}


@mcp.tool()
def synth_city_render_github_summary(
    current_body: str,
    summary: dict[str, Any],
    expected_body_sha256: Optional[str] = None,
) -> dict:
    """Render one short current summary in an issue or PR body.

    Supply goal, status, completed, remaining, next_action and human_action.
    Status is Working, Checking, Awaiting review, Blocked or Complete.
    Optional effort bounds are minutes of active work, with confidence and scope.
    Waiting is a separate description. Source SHA is an optional public checkpoint.
    Read the current body with existing authorized GitHub access before rendering.
    The tool preserves all text outside its deck:current-summary block.
    It refuses ambiguous markers, private summary text and a changed expected body hash.
    It performs no GitHub write and grants no approval, merge or milestone authority.
    Use one responsible body publisher. Reconcile concurrent edits before publication.
    """
    identity = _ensure_registered()
    if not identity.get("ok"):
        return identity
    try:
        from datetime import datetime, timezone
        try:
            from mcp_shim.github_summary_protocol import CurrentSummary, explain, render_summary
        except ModuleNotFoundError as error:
            if error.name != "mcp_shim":
                raise
            from github_summary_protocol import CurrentSummary, explain, render_summary
        report = CurrentSummary.model_validate({**summary, "reported_at": datetime.now(timezone.utc)})
        result = render_summary(current_body, report, expected_body_sha256=expected_body_sha256)
    except (ValueError, TypeError) as error:
        # The code stays; the reason and the failing field names (never their values) say what to fix.
        refusal = explain(error)
        return {"ok": False, "error": {key: value for key, value in refusal.items() if key != "suggestion"},
                "suggestion": refusal["suggestion"]}
    return {"ok": True, **result,
            "next_action": "Publish with existing authorized access after reconciling the current body."}


@mcp.tool()
def synth_city_prepare_work_remaining_summary(
    work_item_id: int,
    remaining: str,
    next_action: str,
    effort_low_minutes: Optional[int] = None,
    effort_high_minutes: Optional[int] = None,
    confidence: str = "unknown",
    effort_scope: str = "",
    completed: str = "",
    assumptions: str = "",
) -> dict:
    """Leader-only: prepare three short public lines for the main GitHub issue and PR.

    This tool does not publish to GitHub. Use existing authorized GitHub access.
    State what remains and who acts next. An effort range covers active work only;
    name its scope and confidence. Omit both bounds when the estimate is unknown.
    Publish after a safe checkpoint and refresh after source, scope or phase changes.
    Reports grant no approval and do not satisfy review, CI or milestone gates.
    Do not include private values, raw output, prompts or an inferred percentage.
    A progress_context_unavailable error can include a reason. The status_changed
    reason is retryable after the server's one automatic retry.
    """
    identity = _ensure_registered()
    if not identity.get("ok"):
        return identity
    result = _team_request("GET", f"/github-work-items/{work_item_id}/remaining-work-context")
    if not result.get("ok"):
        return result
    context = result["data"].get("remaining_work_context")
    if context is None:
        return {"ok": False, "error": {"code": "progress_context_unavailable", "reason": "no_context"},
                "suggestion": "Reconcile the current item and its published checkpoint first."}
    try:
        from datetime import datetime, timezone
        try:
            from mcp_shim.work_remaining_protocol import RemainingReport
        except ModuleNotFoundError as error:
            if error.name != "mcp_shim":
                raise
            from work_remaining_protocol import RemainingReport
        report = RemainingReport.model_validate({**context,
            "reported_at": datetime.now(timezone.utc),
            "reported_by": f"Team member {_state['member_id']}",
            "remaining": remaining, "next_action": next_action,
            "effort_low_minutes": effort_low_minutes, "effort_high_minutes": effort_high_minutes,
            "confidence": confidence, "effort_scope": effort_scope,
            "completed": completed, "assumptions": assumptions})
    except ValueError:
        return {"ok": False, "error": {"code": "invalid_remaining_summary"},
                "suggestion": "Use short public text and a scoped range with confidence, or Unknown."}
    return {"ok": True, "body_markdown": report.markdown(),
            "issue_url": result["data"].get("remaining_work", {}).get("source_url"),
            "next_action": "Replace only the marked Work remaining block near the start of the main issue and PR."}


@mcp.tool()
def synth_city_render_pull_summary(scope_id: int, pull_number: int) -> dict:
    """Leader-only, read-only: render the generated Human review summary and Work remaining blocks of a PR.

    Facts come from recorded work, review and check facts, or from GitHub alone for a pull request that is not a
    dispatched work item (plan, review and effort then read 'not recorded'). Estimate is always Unknown here;
    the recorded effort limit is shown on its own line and is not an estimate of remaining work.
    If the tool returns github_checks_unavailable (HTTP 503), retry after a short delay.
    This call writes nothing and grants no approval, review or merge authority.
    """
    identity = _ensure_registered()
    if not identity.get("ok"):
        return identity
    result = _team_request("GET", f"/github-pull-summaries/{scope_id}/{pull_number}")
    if not result.get("ok"):
        return result
    return {"ok": True, **result["data"]}


@mcp.tool()
def synth_city_publish_pull_summary(scope_id: int, pull_number: int) -> dict:
    """Leader-only: write or refresh the system-owned summary comment of a PR.

    It creates one comment and then edits only that comment by id. It never edits a PR or issue body, an
    operator record or any other comment, and it grants no approval, review or merge authority.
    """
    identity = _ensure_registered()
    if not identity.get("ok"):
        return identity
    result = _team_request("POST", f"/github-pull-summaries/{scope_id}/{pull_number}/publish")
    if not result.get("ok"):
        return result
    return {"ok": True, **result["data"]}


@mcp.tool()
def synth_city_report_dispatch_status(
    work_item_id: int,
    status: str,
    pr_number: Optional[int] = None,
    head_ref: Optional[str] = None,
    reassign_to_slot_id: Optional[int] = None,
    note: Optional[str] = None,
    lease_token: Optional[str] = None,
    revision: Optional[int] = None,
    dispatch_nonce: Optional[str] = None,
    current_head_sha: Optional[str] = None,
    summary: Optional[str] = None,
    evidence: Optional[dict[str, Any]] = None,
) -> dict:
    """Report progress on a GitHub issue dispatched by Albiex Synth City.

    status is one of: triaging, ack_received, in_progress, pr_ready (with
    head_ref), pr_opened (with pr_number), handoff_initiated (with
    reassign_to_slot_id), handoff_accepted, handoff_withdrawn, blocked, continuation_completed,
    diagnostic_completed, workspace_released. Both completion statuses require
    revision, dispatch_nonce, current_head_sha, summary, evidence, and lease_token.
    diagnostic_completed is accepted only after the PR tree is restored exactly to
    the approved diagnostic baseline. Never send both head_ref and pr_number. Report
    ack_received only after the designated
    leader records an explicit approved decision with synth_city_approve_work_item;
    prose replies are not approval. The current Leader uses handoff_withdrawn
    with the work item id to withdraw a queued handoff. Other reports use the
    authorized owner or target and the lease token when required.
    """
    identity = _ensure_registered()
    if not identity.get("ok"):
        return identity
    payload = {
        "work_item_id": work_item_id,
        "status": status,
        "pr_number": pr_number,
        "head_ref": head_ref,
        "reassign_to_slot_id": reassign_to_slot_id,
        "note": note,
        "lease_token": lease_token,
        "revision": revision,
        "dispatch_nonce": dispatch_nonce,
        "current_head_sha": current_head_sha,
        "summary": summary,
        "evidence": evidence,
    }
    return _dispatch_request("POST", "/dispatch-status", json=payload)


@mcp.tool()
def synth_city_get_work_item_context(work_item_id: int, leader_release: bool = False) -> dict:
    """Claim the current owner's continuation context, including the persisted
    branch, approval round, workspace, and lease capability after a handoff or
    session restart.

    Set leader_release=True for a read-only Leader context on a terminal item.
    Use the returned workspace_id and leased_at as expected_leased_at for
    synth_city_leader_release_workspace.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    prefix = f"/github-work-items/{work_item_id}"
    if leader_release:
        result = _dispatch_request("GET", f"{prefix}/leader-recovery/release-workspace/context")
    else:
        result = _dispatch_request("POST", f"{prefix}/claim-continuation")
    if not result["ok"]:
        return result
    return {"ok": True, "context": result["data"]}


@mcp.tool()
def synth_city_list_work_items(status: str = "escalated", limit: int = 100) -> dict:
    """Leader-only: list this team's work items, their state and what they wait for.

    Defaults to escalated items (pass status="" for all). ``dependencies`` says
    what holds an item, or that a stopped item can be retried.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    preset_id = registered["data"]["member"].get("team_preset_id")
    if preset_id is None:
        return {
            "ok": False,
            "error": {
                "code": "no_team_preset",
                "message": "Caller is not a member of a team preset.",
            },
        }
    result = _dispatch_request(
        "GET",
        f"/presets/{preset_id}/github-work-items",
        params={"limit": limit},
    )
    if not result["ok"]:
        return result
    items = result["data"].get("items", [])
    if status:
        items = [
            item for item in items if item.get("dispatch_status") == status
        ]
    return {
        "ok": True,
        "items": [
            {
                "work_item_id": item.get("id"),
                "issue_number": item.get("issue_number"),
                "dispatch_status": item.get("dispatch_status"),
                **({"dispatch_generation": item["dispatch_generation"]}
                   if item.get("dispatch_generation") is not None else {}),
                "escalation_reason": item.get("escalation_reason"),
                "status_note": item.get("status_note"),
                "ack_approval_round": item.get("ack_approval_round"),
                "ack_enforcement_epoch": item.get("ack_enforcement_epoch"),
                "dispatch_head_ref": item.get("dispatch_head_ref"),
                "pr_number": item.get("pr_number"),
                "attempt_phase": item.get("attempt_phase"),
                "active_scope_revision": item.get("active_scope_revision"),
                "active_scope_summary": item.get("active_scope_summary"),
                "active_scope_status": item.get("active_scope_status"),
                "pending_approval_request_id": item.get(
                    "pending_approval_request_id"
                ),
                "pending_approval_kind": item.get("pending_approval_kind"),
                "diagnostic_retry_count": item.get("diagnostic_retry_count"),
                "revision_failed_head_count": item.get(
                    "revision_failed_head_count"
                ),
                "revision_failed_head_budget": item.get(
                    "revision_failed_head_budget"
                ),
                "continuation_block_code": item.get("continuation_block_code"),
                "retry_allowed": item.get("retry_allowed"),
                "retry_block_code": item.get("retry_block_code"),
                "continuation_nudged_at": item.get("continuation_nudged_at"),
                "continuation_activated_at": item.get("continuation_activated_at"),
                **({"dependencies": item["dependencies"]} if item.get("dependencies") else {}),
            }
            for item in items
        ],
    }


@mcp.tool()
def synth_city_retry_work_item(work_item_id: int, reason: str = "") -> dict:
    """Leader-only: request a new attempt of a stopped item after its cause is fixed.

    Not for dependencies, unless the item's reason says that it can be retried.
    Pass the work_item_id and a short reason. Rejected (409) if the item is not
    escalated.
    """
    _ensure_registered()
    return _dispatch_request(
        "POST",
        f"/github-work-items/{work_item_id}/retry",
        json={"reason": reason},
    )


@mcp.tool()
def synth_city_get_backlog_coordination(scope_id: int) -> dict:
    """Current Leader: read the assigned backlog, observations and request version.

    Reconcile reviewed milestone gates and already-landed fixes even for
    issues without a dispatch-ready label. While ON, this read returns a short-lived
    snapshot_token for publishing a current assessment without another notification.
    Read again immediately before reporting; keep the token private. OFF/HOLD reads
    grant no publication challenge. This tool grants no implementation authority.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    return _dispatch_request("GET", f"/github-scopes/{scope_id}/coordination-request")


@mcp.tool()
def synth_city_report_owner_followup(
    scope_id: int, work_item_id: int, action: str, reason: str,
    expected_sequence: int, followup_token: str,
) -> dict:
    """Current Leader: persist or resolve a bounded owner settlement watch.

    Read synth_city_get_backlog_coordination immediately before this call. Select the
    current owner_followups entry. Keep its followup_token private and use its
    event_sequence as expected_sequence. Use action watch and reason
    unfinished_authorized_work before ending a turn with unfinished initial
    implementation. Watch supports current revision0 work with a tracked PR.
    Arrange the next authorized action before ending your turn.

    For an observed pending event, use action assess and reason
    next_action_arranged, blocked, or complete. This records only a coordination
    disposition. A Mail read or an older backlog assessment does not resolve it.
    If work remains, read again and register the next watch. Changed authority,
    event, binding, policy, expired challenges and OFF/HOLD refuse stale writes.
    A watch never wakes the owner, renews a lease, resets budgets, approves work,
    merges a PR, or satisfies a review or milestone gate.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    return _dispatch_request("POST", f"/github-scopes/{scope_id}/owner-followups", json={
        "work_item_id": work_item_id, "action": action, "reason": reason,
        "expected_sequence": expected_sequence, "followup_token": followup_token,
    })


@mcp.tool()
def synth_city_get_operator_action_contexts(preset_id: int) -> dict:
    """Read current requests and issue instruction templates. This grants no authority.

    The Leader must publish completed templates near the start of each main
    GitHub issue. Use the returned section markers. Fill every WRITE_ placeholder.
    State the reason, responsible person, exact steps, evidence and completion
    condition. Use a UTC update time. Keep existing content and other scopes.
    Use existing authorized GitHub access. Never copy tokens, leases, nonces,
    private paths, prompts or raw logs into GitHub. The read does not write to
    GitHub, retry work, release a lease, approve a plan or merge a PR.
    Missing or stale instructions appear as Action details pending in Synth City.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    return _dispatch_request("GET", f"/presets/{preset_id}/human-actions?include_templates=true")


@mcp.tool()
def synth_city_prepare_operator_action_contexts(scope_id: int, entries: list[dict]) -> dict:
    """Prepare issue records for the current Leader's intended human requests.

    Entries use the backlog assessment schema. Supply only the assigned issues
    that have intended human_actions. Use required_actor operator. Up to sixteen
    unique actions and eight PRs are allowed. PRs need their full expected head.
    Inspection actions require a current stopped attempt.

    Publish the completed templates in the main issue body before requesting
    input. Preserve other issue facts and other scopes. Clear or supersede old
    records when the request changes. A PR record must include its target and
    reviewed head. Do not leave instructions only in Mail or comments.
    After publication, read fresh backlog coordination and pass its private
    snapshot_token to the normal assessment tool. This preparation is read-only
    and grants no approval, lease, retry, merge or milestone authority.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    return _dispatch_request("POST", f"/github-scopes/{scope_id}/operator-action-contexts/prepare",
                             json={"entries":entries})


@mcp.tool()
def synth_city_report_backlog_assessment(
    scope_id: int, generation: int, request_sequence: int, entries: list[dict],
    snapshot_token: str | None = None,
) -> dict:
    """Current Leader: submit one advisory disposition per assigned issue.

    Each entry: issue_number; disposition (eligible, dependency_blocked,
    human_decision_blocked, resource_blocked, completed, needs_scope_clarification,
    standing); reason (admission, dependency, m1a_acceptance, pilot_decision,
    m1b_acceptance, authority_prerequisite, human_merge, review_evidence, resource,
    owner, scope_clarification, complete, standing, unknown); required_actor
    (leader, operator, owner, reviewer, none); evidence_issue_numbers (assigned
    positive issue numbers, at least one). Unknown/out-of-scope evidence is refused.

    An entry may also include human_actions (at most four per entry,16 overall):
    kind (review_pr, merge_pr, pilot_decision, milestone_acceptance, provide_evidence,
    scope_clarification, inspect_attempt, inspect_checkpoint); readiness (requested, waiting_for_prerequisites);
    prerequisite_issue_numbers (assigned references). PR actions require
    pull_request_number and expected_head_sha (full40-character lowercase SHA;
    at most eight distinct PRs). Fresh same-repository/open/head checks are required.
    Include standing documentation PRs as explicit human requests in their assigned
    standing issue. Distinguish current review requests from future pilot/acceptance
    gates; never mark a gated decision requested before its prerequisites permit it.
    These requests appear above the Roster and Autonomy tabs and grant no authority.
    Human actions require required_actor operator. Before reporting requested,
    prepare and publish current issue instructions with
    synth_city_prepare_operator_action_contexts. Missing, stale or changed records are
    refused. Clear or supersede replaced records in the issue body first.
    Automatic dispatch requests use synth_city_get_operator_action_contexts templates.

    Pass snapshot_token from a fresh synth_city_get_backlog_coordination read to publish
    while already working, even when notification quota is exhausted or no request
    has been sent (request_sequence may be zero). This spends no notification quota.
    A changed or expired read requires a fresh read; never reuse it for a correction.
    Omitting the token retains the legacy one-assessment-per-notification protocol.

    Assessments do not approve implementation, add dispatch labels, release leases,
    change policy or satisfy human merge/milestone gates. Stale requests, OFF/HOLD
    and a changed Leader binding are refused. Use the existing authorized admission
    workflow only after verifying every reviewed gate and resource assignment.
    """
    registered = _ensure_registered()
    if not registered["ok"]:
        return registered
    return _dispatch_request("POST", f"/github-scopes/{scope_id}/coordination-assessments",
                             json={"generation": generation, "request_sequence": request_sequence,
                                   "entries": entries, "snapshot_token": snapshot_token})




def _revision_review_request(path: str, payload: dict) -> dict:
    err = _guard()
    if err:
        return err
    result = _dispatch_request("POST", path, json=payload)
    if not result["ok"]:
        return result
    return {"ok": True, **result["data"], **_counts()}


@mcp.tool()
def synth_city_leader_cancel_revision(work_item_id: int, revision_number: int, dispatch_nonce: str,
    operation_id: str, reason: str) -> dict:
    """Current Leader cancels one active or submitted revision with every operator guard.

    Replays with the same operation_id are safe; a different request under the same id is refused.
    One audit fact and one notice to the bound Supervisor are written. This changes no policy or
    limit and does not approve, retry, release a lease or merge.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/leader-recovery/cancel-revision",
        {"revision_number": revision_number, "dispatch_nonce": dispatch_nonce,
         "operation_id": operation_id, "reason": reason})


@mcp.tool()
def synth_city_leader_finalize_merged(work_item_id: int, operation_id: str = "", expected_context_sha256: str = "",
    reason: str = "", dry_run: bool = True) -> dict:
    """Current Leader records a merged PR the poll could not settle, from fresh evidence.

    Call with dry_run true (the default) for the evidence and its digest. Then call with dry_run false,
    the digest, an operation_id and a reason. It performs no merge and releases nothing. Replay-safe;
    one notice to the bound Supervisor.
    """
    if dry_run:
        return _revision_review_request(
            f"/github-work-items/{work_item_id}/leader-recovery/finalize-merged/preview", {})
    return _revision_review_request(f"/github-work-items/{work_item_id}/leader-recovery/finalize-merged",
        {"operation_id": operation_id, "expected_context_sha256": expected_context_sha256, "reason": reason})


@mcp.tool()
def synth_city_leader_release_workspace(work_item_id: int, workspace_id: int, expected_leased_at: str,
    operation_id: str, reason: str) -> dict:
    """Current Leader releases a CLEAN workspace of a terminal item.

    Read workspace_id and leased_at with synth_city_get_work_item_context(leader_release=True).
    Refused when the tree is dirty, has unpushed commits or cannot be inspected, when the item is not
    terminal, or when the lease changed. Dirty or unknown state is operator-only. One notice to the
    bound Supervisor; replay-safe.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/leader-recovery/release-workspace",
        {"workspace_id": workspace_id, "expected_leased_at": expected_leased_at,
         "operation_id": operation_id, "reason": reason})


@mcp.tool()
def synth_city_leader_end_stopped(work_item_id: int, expected_dispatch_generation: str | None,
    expected_scope_revision: int, operation_id: str, outcome: Literal["deferred", "superseded"],
    reason: str, target_milestone: str | None = None, superseding_pr_number: int | None = None) -> dict:
    """Current Leader ends one stopped work item and safely releases any clean workspace.

    Read dispatch_generation and active_scope_revision from list_work_items. Use null generation only if the
    item has none. Supply a target milestone for deferred or the delivering PR number for superseded.
    A matching operation_id replay is safe. HOLD, a changed attempt or an unsafe lease refuses the action.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/leader-recovery/end-stopped", {
        "expected_dispatch_generation": expected_dispatch_generation, "expected_scope_revision": expected_scope_revision,
        "operation_id": operation_id, "outcome": outcome, "reason": reason,
        "target_milestone": target_milestone, "superseding_pr_number": superseding_pr_number,
    })


@mcp.tool()
def synth_city_record_revision_review(work_item_id: int, revision: int, dispatch_nonce: str,
    head_sha: str, summary: str, evidence_url: str, verdict: str = "changes_required",
    cause: str | None = None, corrections: list[dict[str, Any]] | None = None) -> dict:
    """Assigned independent reviewer records CHANGES REQUIRED (default) or ACCEPTED for this exact submitted head.

    First publish a comment-only review on the pull request at the exact head. Then record the verdict with
    that review's link as evidence_url: https://github.com/<owner>/<repo>/pull/<number>#pullrequestreview-<id>.
    This fact grants no source, readiness or merge authority.
    A separate current-Leader settlement must act on it. For changes required,
    choose a cause from the review binding. On acceptance, corrections can name
    earlier findings with review_kind, review_id and an optional regression_test.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/revision-reviews",
        {"revision": revision, "dispatch_nonce": dispatch_nonce, "head_sha": head_sha,
         "summary": summary, "evidence_url": evidence_url, "verdict": verdict,
         **_review_cause_fields(cause, corrections)})


@mcp.tool()
def synth_city_record_head_review(work_item_id: int, dispatch_nonce: str, head_sha: str, verdict: str,
    summary: str, evidence_url: str, cause: str | None = None,
    corrections: list[dict[str, Any]] | None = None,
    review_kind: Literal["general", "security"] = "general") -> dict:
    """Assigned verifier records an explicit ACCEPTED or CHANGES_REQUIRED verdict for the PR's exact current head.

    The verdict is required and is never inferred from the summary. Auto-merge needs an accepted fact for the
    current head. The fact grants no source or readiness authority.
    First publish a comment-only review on the pull request at the exact head. Then record the verdict with
    that review's link as evidence_url: https://github.com/<owner>/<repo>/pull/<number>#pullrequestreview-<id>.
    For changes required, use a cause from the review binding. An acceptance can
    link earlier findings via corrections with review_kind, review_id and an
    optional repository-relative regression_test.
    The review_kind argument records a general or security verdict for that head.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/head-reviews",
        {"dispatch_nonce": dispatch_nonce, "head_sha": head_sha, "verdict": verdict,
         "summary": summary, "evidence_url": evidence_url, **_review_cause_fields(cause, corrections),
         **({"review_kind": review_kind} if review_kind != "general" else {})})


def _review_cause_fields(cause, corrections) -> dict:
    return {key: value for key, value in {"cause": cause, "corrections": corrections}.items() if value is not None}


@mcp.tool()
def synth_city_submit_campaign_summary(
    request_id: int, snapshot_version: int, findings: list[dict[str, Any]],
) -> dict:
    """Submit checked findings to a campaign pace request addressed to you.

    Send 1–12 findings with a title, Markdown reading, 1–6 figures and optional section anchor links.
    A figure has a catalog path, value and unit. Use catalog units for exact values, or convert seconds
    to minutes/hours and fractions to percent. Converted values may differ by at most half a unit of
    the last written decimal digit, inclusive. Use a decimal string to preserve trailing zeros.
    Unknown and mismatched figures are refused together. Replaying the same content is safe.
    """
    path = f"/campaign-summaries/{request_id}"
    payload = {"snapshot_version": snapshot_version, "findings": findings}
    if _actor_mode():
        return _actor_request("POST", path, json=payload)
    if _MANAGED_RUN:
        return {"ok": False, "error": {"code": "supervisor_reporting_only"}}
    credential = os.environ.get("SYNTH_CITY_EXTERNAL_ACTOR_TOKEN")
    if credential:
        result = _synth_city_request("POST", "external/agent-mail", path, json=payload,
                                     headers={"Authorization": f"Bearer {credential}"})
        return _redact_actor_credential(result, credential)
    return _revision_review_request(path, payload)


@mcp.tool()
def synth_city_list_campaign_design_reviews() -> dict:
    """List current campaign feature reviews for an independent verifier.

    Use the repository's integration branch and preview instructions. If no recipe is set,
    follow the repository's own instructions. Run the preview separately from this tool.
    """
    error = _guard()
    if error:
        return error
    result = _dispatch_request("GET", "/campaign-design-reviews")
    if not result["ok"]:
        return result
    return {"ok": True, "reviews": result["data"], **_counts()}


@mcp.tool()
def synth_city_record_campaign_design_verdict(
    review_id: int, head_sha: str, verdict: Literal["matches", "differs", "missing"],
    run_notes: str, evidence: list[dict], findings: list[dict] | None = None,
) -> dict:
    """Record a verdict for the exact integration build you reviewed.

    Describe how you ran the preview. For each configured viewport use evidence with
    kind screenshot, viewport width, and a stable HTTPS url. Use kind output and a
    stable HTTPS url for nonvisual evidence. Findings have element, kind, severity
    (minor, major, or blocking), and detail. Use a finding for each differs or missing
    element. Evidence links and descriptions must be safe to share with the campaign.
    """
    return _revision_review_request(f"/campaign-design-reviews/{review_id}/verdict", {
        "head_sha": head_sha, "verdict": verdict, "run_notes": run_notes,
        "evidence": evidence, "findings": findings or [],
    })


@mcp.tool()
def synth_city_get_review_binding(work_item_id: int) -> dict:
    """Assigned reviewer reads the binding needed to record a head or revision review for one item (#999).

    Allowed for the team's current verifier, or the reviewer named on the item's required-check watch for the
    PR's exact current head. Returns work_item_id, pr_number, dispatch_nonce, active_scope_revision, and
    the optional current first-plan path comparison for the observed PR head and base.
    review_link_prefix is the start of the link that a verdict accepts. The id of your review follows it.
    Also returns the scope's review causes and recent findings with outstanding correction evidence.
    The nonce is private: use it only in synth_city_record_head_review or synth_city_record_revision_review,
    and never publish it.
    """
    err = _guard()
    if err:
        return err
    result = _dispatch_request("GET", f"/github-work-items/{work_item_id}/review-binding")
    if not result["ok"]:
        return result
    return {"ok": True, "binding": result["data"], **_counts()}


@mcp.tool()
def synth_city_withdraw_revision_review(work_item_id: int, review_id: int, dispatch_nonce: str) -> dict:
    """Withdraw your active negative review disposition. History is retained."""
    return _revision_review_request(f"/github-work-items/{work_item_id}/revision-reviews/{review_id}/withdraw",
        {"dispatch_nonce": dispatch_nonce})


@mcp.tool()
def synth_city_settle_accepted_revision(work_item_id: int, review_id: int, dispatch_nonce: str, reason: str) -> dict:
    """Current Leader completes a submitted revision from a current independent ACCEPTED review.

    Every required job must be successful at the exact head with GitHub Actions provenance.
    This does not mark the PR ready, merge, lift a pause or HOLD, waive a prohibition,
    change policy or budgets, release a lease or approve source.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/submitted-revision/settle-accepted",
        {"review_id": review_id, "dispatch_nonce": dispatch_nonce, "reason": reason})


@mcp.tool()
def synth_city_end_submitted_revision(work_item_id: int, review_id: int, dispatch_nonce: str, reason: str) -> dict:
    """Current Leader settles a current independent negative review and stops the revision.

    Further source work needs a fresh bounded amendment, approval and owner acknowledgement.
    This decision does not approve source, merge, retry or release the workspace.
    """
    return _revision_review_request(f"/github-work-items/{work_item_id}/submitted-revision/end",
        {"review_id": review_id, "dispatch_nonce": dispatch_nonce, "reason": reason})


if __name__ == "__main__":
    try:
        from mcp_shim.environment_warning import warn_legacy_environment
    except ModuleNotFoundError:
        from environment_warning import warn_legacy_environment
    warn_legacy_environment()
    if PROVIDER not in _EXTENSION_PROVIDERS and not _UPGRADE_PROBE and not _MANAGED_RUN and not _actor_mode():
        _start_heartbeat_thread()
    mcp.run()
