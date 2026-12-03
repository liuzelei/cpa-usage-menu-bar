"""Shared constants and helpers for the workforce signing worker.

Error discipline: every failure is raised as StepError with a *fixed* code.
Codes never contain URLs, SAS tokens, untrusted file names or secrets, so
they are safe to print into the public workflow log.
"""
from __future__ import annotations

import os
import subprocess

APP_NAME = "AI Workforce.app"
BUNDLE_ID = "com.yungor.workforce"
TEAM_ID = "Y29QZHZ797"
QUEUE_OWNER = "yungor-ai"
QUEUE_REPO = "workforce-macos-signing-queue"
REQUEST_PATH = "request.json"
RECEIPT_PATH = "receipt.json"


class StepError(Exception):
    """Failure carrying only a fixed, non-sensitive code suitable for logs."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code


def run_tool(args, timeout, stage, cwd=None):
    """Run a known-trusted tool; return (stdout, stderr) bytes.

    Any non-zero exit, timeout or spawn failure raises StepError(stage + ...)
    without echoing the tool's output (which could contain untrusted names).
    """
    try:
        proc = subprocess.run(list(args), capture_output=True, timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise StepError(stage + "-timeout")
    except OSError:
        raise StepError(stage + "-failed")
    if proc.returncode != 0:
        raise StepError(stage + "-failed")
    return proc.stdout, proc.stderr


def quiet_tool(args, timeout, cwd=None):
    """Run a tool for its side effect, ignoring failures (cleanup paths)."""
    try:
        run_tool(args, timeout, "quiet", cwd=cwd)
    except StepError:
        pass


def workspace_dir():
    base = os.environ.get("RUNNER_TEMP")
    if not base:
        raise StepError("runner-temp-missing")
    path = os.path.join(base, "wfsign")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def ws_path(name: str) -> str:
    return os.path.join(workspace_dir(), name)


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise StepError("missing-env")
    return value


def emit_output(key, value):
    """Append a key=value line to GITHUB_OUTPUT (or print for local runs)."""
    path = os.environ.get("GITHUB_OUTPUT")
    line = "%s=%s\n" % (key, value)
    if not path:
        print(line.strip())
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)


def entry(fn):
    """Entrypoint wrapper: only fixed codes are printed, never tracebacks
    (tracebacks could embed URLs from unexpected exception objects)."""
    try:
        fn()
    except StepError as err:
        print(err.code)
        raise SystemExit(2)
    except SystemExit:
        raise
    except Exception:
        print("internal-error")
        raise SystemExit(3)
