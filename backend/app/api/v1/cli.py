"""
CLI API router.

Codebase audit 2026-11-30 (WS-5 §2A, WS-3): the generic ``POST /cli/execute`` route had no caller and ran provider CLI
commands, so it was removed. The router stays registered for the CLI compatibility executor below.
"""

from fastapi import APIRouter
from ...services.cli_executor import CLIExecutor

router = APIRouter(prefix="/cli", tags=["CLI"])

# Initialize default Claude executor for compatibility checks.
cli_executor = CLIExecutor()
