"""Refuse and record every subprocess and every outbound HTTP request of a test."""

import subprocess
from contextlib import contextmanager
from unittest.mock import patch

import httpx


@contextmanager
def record_external_effects(calls: list):
    # tmux, git and provider CLIs all start through subprocess; outbound HTTP goes through the httpx transports.
    def effect(name):
        def refuse(*_args, **_kwargs):
            calls.append(name)
            raise OSError(f"probe test refused {name}")
        return refuse

    with (
        patch.object(subprocess, "Popen", effect("subprocess")),
        patch.object(httpx.HTTPTransport, "handle_request", effect("httpx")),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", effect("httpx")),
    ):
        yield
