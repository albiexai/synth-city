"""Call the local controller API from a managed Supervisor pane."""

import argparse
import json
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit

import httpx


def _api_path(value: str) -> str:
    try:
        parts = urlsplit(value)
        path = unquote(parts.path, errors="strict")
    except ValueError:
        raise argparse.ArgumentTypeError("invalid API path") from None
    if (parts.scheme or parts.netloc or parts.fragment or not parts.path.startswith("/api/v1/")
            or "\\" in path or any(ord(character) < 32 for character in path)
            or any(segment in {".", ".."} for segment in path.split("/"))
            or any(character.isspace() or ord(character) < 32 for character in value)):
        raise argparse.ArgumentTypeError("path must stay inside /api/v1/")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("method", type=str.upper, choices=("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"))
    parser.add_argument("path", type=_api_path)
    parser.add_argument("--json", type=Path, dest="payload_file")
    args = parser.parse_args(argv)

    session_id = os.environ.get("SYNTH_CITY_SUPERVISOR_SESSION_ID", "")
    if not session_id.isascii() or not session_id.isdecimal() or not session_id.lstrip("0"):
        parser.error("a managed Supervisor session is required")
    options = {}
    if args.payload_file is not None:
        try:
            options["json"] = json.loads(args.payload_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            parser.error("could not read the JSON request file")

    base_url = os.environ.get("SYNTH_CITY_URL", "http://127.0.0.1:8000").rstrip("/")
    try:
        response = httpx.request(
            args.method, base_url + args.path, headers={"X-Synth-City-Supervisor-Session": session_id},
            follow_redirects=False, trust_env=False, timeout=15.0, **options,
        )
    except (httpx.HTTPError, httpx.InvalidURL):
        print("Could not reach the controller API.", file=sys.stderr)
        return 1
    if response.text:
        print(response.text)
    if not response.is_success:
        print(f"Controller API returned HTTP {response.status_code}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
