"""Bridge to the independently-contributed OIDC proof verifier.

Runs `node scripts/workforce-signing/verify-proof.mjs <raw request.json>`
with WORKFORCE_RELEASE_ACTOR_IDS from the environment. The module fixes
GitHub JWKS verification itself and prints only fixed literals; we consume
just the exit code: 0 = valid, 75 = trusted but expired, anything else =
invalid. The proof must pass strictly before download, processing, signing.
"""
from __future__ import annotations

import os
import subprocess

from . import common
from .common import StepError

PROOF_VALID = "valid"
PROOF_EXPIRED = "expired"
PROOF_INVALID = "invalid"

_TIMEOUT = 120


def verify_proof(raw):
    """Returns PROOF_VALID / PROOF_EXPIRED / PROOF_INVALID. Raises loud
    StepError only for local configuration problems (missing tool, missing
    actor ids, timeout, spawn failure) - those must fail the job visibly,
    not silently skip requests."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tool = os.path.join(here, "verify-proof.mjs")
    if not os.path.isfile(tool):
        raise StepError("proof-tool-missing")
    if not os.environ.get("WORKFORCE_RELEASE_ACTOR_IDS"):
        raise StepError("missing-env")
    path = common.ws_path("proof-check.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
    env = dict(os.environ)
    try:
        proc = subprocess.run(["/usr/bin/env", "node", tool, path],
                              capture_output=True, timeout=_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        raise StepError("proof-tool-timeout")
    except OSError:
        raise StepError("proof-tool-failed")
    if proc.returncode == 0:
        return PROOF_VALID
    if proc.returncode == 75:
        return PROOF_EXPIRED
    return PROOF_INVALID


__all__ = ["verify_proof", "PROOF_VALID", "PROOF_EXPIRED", "PROOF_INVALID"]
