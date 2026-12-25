#!/usr/bin/env python3
"""Tell CI whether a pull request changes only documentation or standalone clients.

Writes `run_suites=false` to $GITHUB_OUTPUT only when every changed file of a
pull request is documentation, mobile or TUI code. Pushes, API or parsing
failures, and incomplete file lists write `run_suites=true`. Required jobs
still report success when the detector verifies a skip. Standard library
only: it runs before any setup step.
"""
from __future__ import annotations

import json
import os
import urllib.request

API = "https://api.github.com"
MAX_FILES = 3000  # GitHub lists at most 3000 files for a pull request


def is_non_product_path(path: object) -> bool:
    # Markdown elsewhere can be application content, so only docs/ and the root count.
    return isinstance(path, str) and (
        path.startswith(("docs/", "clients/mobile/", "clients/synth/", "clients/whatsapp/"))
        or ("/" not in path and path.endswith(".md"))
    )


def is_non_product_only(files: list[dict]) -> bool:
    if not files:
        return False
    for row in files:
        if not is_non_product_path(row.get("filename")):
            return False
        previous = row.get("previous_filename")
        # A rename without its old path cannot establish that both sides can skip.
        if (previous is not None or row.get("status") == "renamed") and not is_non_product_path(previous):
            return False
    return True


def pull_request_files(repository: str, number: int, token: str) -> list[dict]:
    files: list[dict] = []
    page = 1
    while True:
        request = urllib.request.Request(
            f"{API}/repos/{repository}/pulls/{number}/files?per_page=100&page={page}",
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            batch = json.load(response)
        if not isinstance(batch, list):
            raise ValueError("Unexpected pull request files response")
        files.extend(batch)
        if len(batch) < 100 or len(files) >= MAX_FILES:
            return files
        page += 1


def decide() -> bool:
    """Return True when the suites must run."""
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return True
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        pull = json.load(stream)["pull_request"]
    files = pull_request_files(os.environ["GITHUB_REPOSITORY"], int(pull["number"]),
                               os.environ.get("GITHUB_TOKEN", ""))
    if len(files) != pull.get("changed_files") or len(files) >= MAX_FILES:
        return True  # an incomplete list proves nothing
    return not is_non_product_only(files)


def main() -> None:
    try:
        run_suites = decide()
    except Exception as exc:  # any doubt runs the suites
        print(f"Non-product change detection failed ({exc.__class__.__name__}); running the suites.")
        run_suites = True
    message = "Running the suites." if run_suites else "Non-product-only change: the product suites are skipped."
    print(message)
    if not run_suites and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(
                f"{message} Every changed path is under docs/ or a standalone client folder, or is root Markdown.\n"
            )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"run_suites={'true' if run_suites else 'false'}\n")


if __name__ == "__main__":
    main()
