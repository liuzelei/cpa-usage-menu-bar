"""Worker final step (macOS, failure path): when a permanent stage failed
for a proof-verified queue item, record a failed receipt so the Mac is not
re-occupied for the same dead request (waiting for a refresh or manual
action instead). Preparation-stage problems never reach this step: the
workflow gates it on the prepare step's ready output and worker_sign only
writes the failure marker for permanent codes. The receipt compare-and-swap
is guarded by the stable fingerprint and never overwrites a complete
receipt."""
from __future__ import annotations

import os
import re

from signer import common, contracts, queue_client

_RX_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def main():
    failure_path = common.ws_path("failure")
    request_path = common.ws_path("request.json")
    fp_path = common.ws_path("request.fp")
    if not os.path.exists(failure_path) or not os.path.exists(request_path) \
            or not os.path.exists(fp_path):
        print("nothing-to-record")
        return
    with open(failure_path, "r", encoding="utf-8") as handle:
        stage = handle.read().strip()
    if not contracts.stage_is_permanent(stage):
        print("nothing-to-record")
        return
    with open(request_path, "rb") as handle:
        raw = handle.read()
    try:
        request = contracts.validate_request(raw, contracts.now_utc())
    except contracts.StepError:
        # Request replaced or expired meanwhile; the producer owns it now.
        print("request-superseded")
        return
    with open(fp_path, "r", encoding="utf-8") as handle:
        fingerprint = handle.read().strip()
    if not _RX_FINGERPRINT.fullmatch(fingerprint):
        print("nothing-to-record")
        return

    token = common.require_env("WORKFORCE_SIGNING_QUEUE_TOKEN")
    client = queue_client.QueueClient(token)
    receipt_raw = client.get_file(client.get_head(), common.RECEIPT_PATH)
    receipt = contracts.validate_receipt(receipt_raw) if receipt_raw else None
    decision = contracts.receipt_decision(request["request_id"], receipt)
    if decision in ("complete", "failed"):
        print("receipt-already-settled")
        return
    doc = contracts.failed_receipt(request["request_id"], stage)
    client.write_receipt(contracts.serialize(doc), expect_fingerprint=fingerprint)
    print("failure-recorded")


if __name__ == "__main__":
    common.entry(main)
