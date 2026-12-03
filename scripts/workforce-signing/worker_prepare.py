"""Worker step 1 (macOS): re-fetch the queue on the runner itself, require a
verifiable OIDC proof via the independently-contributed verify-proof.mjs,
and only then persist the request under RUNNER_TEMP/wfsign.

Job gating contract: this step always emits a boolean `ready` output.
- ready=false for: no request, empty queue, receipt complete/failed,
  schema-invalid, expired request, expired proof, invalid proof.
  Those are no-ops (no failure receipts - the producer refreshes proofs and
  SAS queries; only a verifiable queue item may ever be marked failed).
- ready=true only after verify-proof.mjs returned 0 for the persisted
  request. An expired proof triggers exactly one re-fetch of the latest
  queued request/proof before giving up.
Loud failures (missing config, proof tool broken, queue auth/network) raise
and fail the job with fixed codes.
"""
from __future__ import annotations

import os

from signer import common, contracts, proofcheck, queue_client


def _fetch(client):
    """Returns (raw, request) or (None, None) when there is nothing to do."""
    head = client.get_head()
    raw = client.get_request(head)
    if raw is None:
        return None, None, head
    now = contracts.now_utc()
    try:
        request = contracts.validate_request(raw, now)
    except contracts.StepError as err:
        # request-expired / request-invalid are quiet skips; the producer
        # owns the item until it publishes a verifiable, valid one.
        print(err.code)
        return None, None, head
    return raw, request, head


def _receipt_skip(client, request):
    receipt_raw = client.get_file(client.get_head(), common.RECEIPT_PATH)
    receipt = contracts.validate_receipt(receipt_raw) if receipt_raw else None
    decision = contracts.receipt_decision(request["request_id"], receipt)
    return decision in ("complete", "failed")


def _persist(raw, fingerprint):
    request_path = common.ws_path("request.json")
    fd = os.open(request_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
    fp_path = common.ws_path("request.fp")
    fd = os.open(fp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(fingerprint + "\n")


def decide():
    """Returns True only when a proof-verified request was persisted."""
    token = common.require_env("WORKFORCE_SIGNING_QUEUE_TOKEN")
    client = queue_client.QueueClient(token)

    raw, request, _head = _fetch(client)
    if raw is None:
        return False
    if _receipt_skip(client, request):
        print("queue-receipt-settled")
        return False

    verdict = proofcheck.verify_proof(raw)
    if verdict == proofcheck.PROOF_EXPIRED:
        # The producer refreshes proofs in place; re-read the newest queued
        # request/proof exactly once before giving up.
        print("proof-expired-refetching")
        raw, request, _head = _fetch(client)
        if raw is None:
            return False
        if _receipt_skip(client, request):
            print("queue-receipt-settled")
            return False
        verdict = proofcheck.verify_proof(raw)
    if verdict != proofcheck.PROOF_VALID:
        print("proof-" + verdict)
        return False

    _persist(raw, request["fingerprint"])
    return True


def run():
    ready = decide()
    common.emit_output("ready", "true" if ready else "false")
    print("ready" if ready else "not-ready")


if __name__ == "__main__":
    common.entry(run)
