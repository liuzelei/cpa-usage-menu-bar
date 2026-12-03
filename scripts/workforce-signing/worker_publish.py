"""Worker step 5 (macOS): upload the packaged result via the output SAS and
write the complete receipt {schema:1, requestId, status:complete, size,
sha256} back to the queue main with a strict compare-and-swap. The receipt
CAS is guarded by the stable identity fingerprint, so in-place producer
refreshes of the proof / input SAS never invalidate an already-successful
artifact. The upload must finish before the request expiry bounds the
output SAS lifetime; network timeouts are trimmed to the remaining time."""
from __future__ import annotations

import json
import os
import re

from signer import common, contracts, queue_client, transfer
from signer.common import StepError

_RX_SHA256 = re.compile(r"[0-9a-f]{64}")
_RX_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def _load_state():
    request_path = common.ws_path("request.json")
    fp_path = common.ws_path("request.fp")
    if not os.path.exists(request_path) or not os.path.exists(fp_path):
        return None  # never ready; defensive no-op
    result_path = common.ws_path("result.json")
    zip_path = common.ws_path("result.zip")
    if not os.path.exists(result_path) or not os.path.exists(zip_path):
        # ready was true but the sign step produced nothing: loud fixed
        # error, never a silent success.
        raise StepError("result-missing")
    with open(request_path, "rb") as handle:
        raw = handle.read()
    try:
        request = contracts.validate_request(raw, contracts.now_utc())
    except StepError as err:
        if err.code == "request-expired":
            return None
        raise
    with open(result_path, "r", encoding="utf-8") as handle:
        result = json.load(handle)
    if not isinstance(result, dict):
        raise StepError("result-invalid")
    size = result.get("size")
    sha256 = result.get("sha256")
    if not isinstance(size, int) or size <= 0 or not isinstance(sha256, str) \
            or not _RX_SHA256.fullmatch(sha256):
        raise StepError("result-invalid")
    with open(fp_path, "r", encoding="utf-8") as handle:
        fingerprint = handle.read().strip()
    if not _RX_FINGERPRINT.fullmatch(fingerprint):
        raise StepError("result-invalid")
    return request, result, zip_path, fingerprint


def main():
    state = _load_state()
    if state is None:
        print("skipped")
        return
    request, result, zip_path, fingerprint = state
    remaining = (request["expires_at"] - contracts.now_utc()).total_seconds()
    if remaining <= 30:
        print("deadline-too-close")
        return
    timeout = max(30, min(transfer.UPLOAD_TIMEOUT, int(remaining) - 30))
    transfer.upload_file(request["output_url"], "output", zip_path, timeout=timeout)

    token = common.require_env("WORKFORCE_SIGNING_QUEUE_TOKEN")
    client = queue_client.QueueClient(token)
    receipt = contracts.complete_receipt(request["request_id"],
                                         result["size"], result["sha256"])
    client.write_receipt(contracts.serialize(receipt),
                         expect_fingerprint=fingerprint)
    print("receipt-written")


if __name__ == "__main__":
    common.entry(main)
