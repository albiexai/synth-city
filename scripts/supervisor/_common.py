"""Shared pieces of the Supervisor scripts: token handling, a bounded read-only client and safe output (#1116)."""
from __future__ import annotations

import getpass
import http.client
import ipaddress
import json
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings

OPERATOR_ENV = "SYNTH_CITY_OPERATOR_TOKEN"
OPERATOR_HEADER = "x-synth-city-operator-token"
SESSION_ENV = "SYNTH_CITY_SUPERVISOR_SESSION_ID"
SESSION_HEADER = "x-synth-city-supervisor-session"
MAX_BYTES = 1_000_000
TIMEOUT_SECONDS = 10
REMOVED = "[token removed]"


class ConfigError(Exception):
    """The command line or a token source is unsafe or unusable. The text never holds a token."""


class StepError(Exception):
    """One read failed. The text holds no answer body and no token. ``status`` is the HTTP status of a refusal and
    ``reason`` the controller's code for it. The reason is only for a comparison: never print it."""

    def __init__(self, text, status=None, reason=None):
        super().__init__(text)
        self.status, self.reason = status, reason


class Redactor:
    """Replace every known token value in any text. Empty values are ignored."""

    def __init__(self, *secrets):
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def __call__(self, text):
        for secret in self._secrets:
            text = text.replace(secret, REMOVED)
        return text


def clean(text, limit=120):
    """Text from another party for the terminal: no control characters, bounded length."""
    text = "".join(c if c.isprintable() else " " for c in str(text if text is not None else ""))
    return " ".join(text.split())[:limit]


def printable(text):
    """A line for the terminal: every control character becomes a space. Run it last, on the whole line."""
    return "".join(c if c.isprintable() else " " for c in text)


def hidden_prompt(text):
    """Hidden input only. A terminal that cannot hide the input is a setup error, never a visible fallback."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(text)
        except (getpass.GetPassWarning, EOFError):
            raise ConfigError("the terminal cannot hide the input; run it in one that can") from None


def check_base_url(url):
    """Plain http only to this machine. A token never crosses the network unencrypted or goes with a login in the URL."""
    try:
        parts = urllib.parse.urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise ConfigError("the base URL is not valid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ConfigError("the base URL must start with http:// or https://")
    if parts.username or parts.password:
        raise ConfigError("the base URL must not hold a user name or password")
    if parts.scheme == "http" and not _is_loopback(host):
        raise ConfigError("plain http is allowed only for localhost or a loopback address; use https")
    return url.rstrip("/")


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def read_token_file(path, exact=False):
    """The token inside a regular file that only its owner can access, or with ``exact`` of mode 600. No link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ConfigError(f"cannot read the token file ({error.strerror})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError("the token file is not a regular file")
        if (stat.S_IMODE(info.st_mode) != 0o600 if exact else info.st_mode & 0o077) or info.st_uid != os.geteuid():
            raise ConfigError("the token file mode must be 600 and the file must belong to you")
    except BaseException:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd) as stream:
            value = stream.read(4097).strip()
    except (OSError, UnicodeDecodeError):
        raise ConfigError("the token file cannot be read as text") from None
    if not value or len(value) > 4096:
        raise ConfigError("the token file must hold one token of up to 4096 characters")
    return value


def operator_token(ask, prompt):
    """The operator token of a person, from a hidden prompt when asked. It is never read from the environment."""
    if not ask:
        return None
    value = prompt("Operator token (input hidden): ").strip()
    if not value:
        raise ConfigError("no operator token was entered")
    return value


def supervisor_session(env):
    """The id of the managed Supervisor whose pane this is, or None. It is no secret: the controller proves the pane."""
    value = env.get(SESSION_ENV) or ""
    return value if re.fullmatch(r"[1-9][0-9]{0,18}", value) else None


def _body(answer, started, limit=None):
    """The whole body, within the limits of size and total time. It can arrive in any number of parts."""
    chunks, size = [], 0
    while chunk := answer.read1(8192):
        size += len(chunk)
        if size > MAX_BYTES:
            raise StepError(f"the answer is larger than {MAX_BYTES} bytes")
        if time.monotonic() - started > (limit or TIMEOUT_SECONDS):
            raise StepError(f"the answer took longer than {limit or TIMEOUT_SECONDS} seconds")
        chunks.append(chunk)
    return b"".join(chunks)


def _reason(refusal, started):
    """The controller's code in a refused answer. None when there is none, or when the answer is not complete."""
    try:
        body = _body(refusal, started)
        return None if refusal.length else json.loads(body)["detail"]  # The standard library accepts a cut body.
    except (StepError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError):
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    """A client for GET, and for the POST of the maintainer command. It follows no redirect, ignores proxy settings and bounds time and size.

    Each wait for data stops after TIMEOUT_SECONDS, or after the ``timeout`` of a question that the server holds open. The body is also checked against the same limit in total, but only
    between reads. A body with a Content-Length gives one wait per read, so it can run over by at most one wait. A
    chunked body can do several waits inside one read, so it has no tighter bound than the per-wait one. The status
    line and the headers are bounded per wait only: the standard library accepts up to 100 header lines.
    """

    def __init__(self, base_url, redact):
        self.base_url = base_url
        self._redact = redact
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def get(self, path, headers=None, params=None, timeout=None):
        url = self.base_url + path + ("?" + urllib.parse.urlencode(params) if params else "")
        return self._ask(urllib.request.Request(url, headers=headers or {}, method="GET"), timeout)

    def post(self, path, headers, expected, payload=None):
        """``expected`` is the one status that confirms it. With any other success the result is unknown."""
        body = b"" if payload is None else json.dumps(payload).encode()
        headers = {**headers, "Content-Type": "application/json"}
        return self._ask(urllib.request.Request(self.base_url + path, data=body, headers=headers, method="POST"),
                         expected=expected)

    def _ask(self, request, timeout=None, expected=None):
        started = time.monotonic()
        try:
            with self._opener.open(request, timeout=timeout or TIMEOUT_SECONDS) as answer:
                if expected not in (None, answer.status):
                    raise StepError(f"unexpected HTTP {answer.status}")
                body = _body(answer, started, timeout)
                if expected == 204:
                    return None
        except urllib.error.HTTPError as error:
            raise StepError(f"HTTP {error.code}", error.code, _reason(error, started)) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            raise StepError(self._redact(f"cannot read the answer ({type(error).__name__})")) from None
        try:
            return self._scrub(json.loads(body))
        except ValueError:
            raise StepError("the answer is not JSON") from None

    def _scrub(self, value):
        """Redact every text of the answer once, before any cut or reformat, so no part of a token can stay."""
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        if isinstance(value, dict):
            return {key: self._scrub(item) for key, item in value.items()}
        return value
