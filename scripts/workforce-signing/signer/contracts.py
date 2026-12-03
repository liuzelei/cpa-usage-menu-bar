"""Queue schema=1 contract: request validation, proof field, stable
identity fingerprint, receipt schema and failure policy.

Request (exact fields, no extras, no instructions):
  {
    "schema": 1,                      # required, strictly the int 1
    "requestId": 32 lowercase hex,
    "repository": "yungor-ai/yungor-workforce",
    "tag": "vX.Y.Z" strict stable semver (ASCII decimal),
    "commit": 40 lowercase hex,
    "expiresAt": UTC ISO-8601, 0 < expiry - now <= 24 h,
    "inputUrl":  SAS GET url (may be refreshed in place by the producer),
    "outputUrl": SAS PUT url,
    "sha256":    64 lowercase hex digest of the input zip,
    "proof":     bounded signing-entitlement proof (OIDC-based, verified by
                 scripts/workforce-signing/verify-proof.mjs before any work)
  }

Stable identity fingerprint (proof and input SAS query changes do NOT
change the identity of a request):
  SHA256(UTF8(JSON.stringify([requestId, repository, tag, commit, sha256,
           inputUrl.origin + inputUrl.pathname, outputUrl])))

Receipt:
  complete: {"schema":1,"requestId","status":"complete","size","sha256"}
  failed:   {"schema":1,"requestId","status":"failed","message":<fixed stage>}
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from . import urlguard
from .common import StepError

SCHEMA_VERSION = 1
REPOSITORY = "yungor-ai/yungor-workforce"

REQUIRED_FIELDS = ("schema", "requestId", "repository", "tag", "commit",
                   "expiresAt", "inputUrl", "outputUrl", "sha256", "proof")

MAX_PROOF_LENGTH = 16 * 1024   # matches verify-proof.mjs MAX_PROOF_CHARS
MAX_EXPIRY = timedelta(hours=24)

_RX_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_RX_COMMIT = re.compile(r"[0-9a-f]{40}")
_RX_SHA256 = re.compile(r"[0-9a-f]{64}")
_RX_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_RX_ISO = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,6})?(Z|\+00:00)")

RECEIPT_COMPLETE = "complete"
RECEIPT_FAILED = "failed"
_RECEIPT_STATUSES = frozenset((RECEIPT_COMPLETE, RECEIPT_FAILED))

# Deterministic failures worth recording as a permanent failure receipt so
# the Mac is not re-occupied for the same dead request. Everything that a
# producer refresh (proof / SAS) or a retry can still resolve is transient:
# especially download failures and expired proofs, which must never be
# recorded as permanent.
PERMANENT_STAGES = frozenset((
    "request-invalid", "certificate-invalid", "team-mismatch",
    "identity-missing", "identity-ambiguous",
    "zip-invalid", "zip-corrupt", "input-too-large", "bundle-invalid",
    "app-verify-failed", "dmg-verify-failed", "sign-failed",
    "notary-rejected", "staple-validate-failed", "entitlement-audit-failed",
    "signed-zip-invalid", "outer-zip-invalid", "output-too-large",
    "result-invalid",
))


def stage_is_permanent(code: str) -> bool:
    return code in PERMANENT_STAGES


def now_utc():
    return datetime.now(timezone.utc)


def parse_utc(value):
    """Parse a strict UTC ISO-8601 timestamp (Z or +00:00)."""
    if not isinstance(value, str):
        raise ValueError("not a string")
    match = _RX_ISO.fullmatch(value)
    if not match:
        raise ValueError("not UTC ISO-8601")
    micro = 0
    if match.group(7):
        micro = int(match.group(7)[1:].ljust(6, "0"))
    return datetime(
        int(match.group(1)), int(match.group(2)), int(match.group(3)),
        int(match.group(4)), int(match.group(5)), int(match.group(6)),
        micro, tzinfo=timezone.utc)


def _field_error():
    return StepError("request-invalid")


def request_fingerprint(doc):
    """Stable identity fingerprint per the queue contract. Only fields that
    define the artifact participate; refreshed proof text and refreshed
    input SAS query do not change it. Call after validate_request()."""
    input_target = urlguard.input_target(doc["inputUrl"])
    payload = [
        doc["requestId"], doc["repository"], doc["tag"], doc["commit"],
        doc["sha256"], input_target, doc["outputUrl"],
    ]
    data = json.dumps(payload, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def fingerprint_from_raw(raw):
    """Best-effort fingerprint of raw request bytes; None when unparsable."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    required = ("requestId", "repository", "tag", "commit", "sha256",
                "inputUrl", "outputUrl")
    if not all(isinstance(doc.get(key), str) for key in required):
        return None
    try:
        return request_fingerprint(doc)
    except StepError:
        return None


def validate_request(raw, now):
    """Validate raw request.json bytes against the schema=1 contract."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _field_error()
    if not isinstance(doc, dict):
        raise _field_error()
    if set(doc.keys()) != set(REQUIRED_FIELDS):
        raise _field_error()
    if type(doc["schema"]) is not int or doc["schema"] != SCHEMA_VERSION:
        raise _field_error()

    request_id = doc["requestId"]
    if not isinstance(request_id, str) or not _RX_REQUEST_ID.fullmatch(request_id):
        raise _field_error()
    if doc["repository"] != REPOSITORY:
        raise _field_error()
    tag = doc["tag"]
    if not isinstance(tag, str) or not _RX_TAG.fullmatch(tag):
        raise _field_error()
    commit = doc["commit"]
    if not isinstance(commit, str) or not _RX_COMMIT.fullmatch(commit):
        raise _field_error()
    sha256 = doc["sha256"]
    if not isinstance(sha256, str) or not _RX_SHA256.fullmatch(sha256):
        raise _field_error()
    proof = doc["proof"]
    if not isinstance(proof, str) or not (0 < len(proof) <= MAX_PROOF_LENGTH):
        raise _field_error()

    try:
        expires_at = parse_utc(doc["expiresAt"])
    except ValueError:
        raise _field_error()
    remaining = expires_at - now
    if remaining <= timedelta(0):
        raise StepError("request-expired")
    if remaining > MAX_EXPIRY:
        raise _field_error()

    input_url = urlguard.validate_storage_url(doc["inputUrl"], "input")
    output_url = urlguard.validate_storage_url(doc["outputUrl"], "output")
    if input_url.key() == output_url.key():
        raise _field_error()

    return {
        "request_id": request_id,
        "tag": tag,
        "commit": commit,
        "expires_at": expires_at,
        "input_url": doc["inputUrl"],
        "output_url": doc["outputUrl"],
        "sha256": sha256,
        "proof": proof,
        "fingerprint": request_fingerprint(doc),
    }


def complete_receipt(request_id, size, sha256):
    if not isinstance(size, int) or size <= 0 or not _RX_SHA256.fullmatch(sha256):
        raise StepError("result-invalid")
    return {
        "schema": SCHEMA_VERSION,
        "requestId": request_id,
        "status": RECEIPT_COMPLETE,
        "size": size,
        "sha256": sha256,
    }


def failed_receipt(request_id, stage):
    if stage not in PERMANENT_STAGES:
        raise StepError("result-invalid")
    return {
        "schema": SCHEMA_VERSION,
        "requestId": request_id,
        "status": RECEIPT_FAILED,
        "message": stage,
    }


def serialize(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


def validate_receipt(raw):
    """Parse a receipt document; returns dict or None when malformed."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_VERSION:
        return None
    request_id = doc.get("requestId")
    status = doc.get("status")
    if not isinstance(request_id, str) or not _RX_REQUEST_ID.fullmatch(request_id):
        return None
    if status not in _RECEIPT_STATUSES:
        return None
    if status == RECEIPT_COMPLETE:
        size = doc.get("size")
        sha256 = doc.get("sha256")
        if not isinstance(size, int) or size <= 0:
            return None
        if not isinstance(sha256, str) or not _RX_SHA256.fullmatch(sha256):
            return None
    else:
        message = doc.get("message")
        if not isinstance(message, str) or message not in PERMANENT_STAGES:
            return None
    return doc


def receipt_decision(request_id, receipt):
    """'complete' (skip), 'failed' (skip, wait for refresh or manual),
    'stale' (receipt belongs to an older request), or 'none'."""
    if receipt is None:
        return "none"
    if receipt.get("requestId") != request_id:
        return "stale"
    if receipt.get("status") == RECEIPT_COMPLETE:
        return "complete"
    return "failed"
