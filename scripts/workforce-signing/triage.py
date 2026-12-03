"""Triage (ubuntu): decide whether the queue holds a pending signing request.

Reads request.json and receipt.json from the queue at main, applies the full
schema=1 validation (including the bounded proof field; proof signatures are
verified on the Mac before any work) and the receipt dedupe rules, and emits
work=true/false via GITHUB_OUTPUT (only this boolean ever crosses the job
boundary; request contents and URLs never do). Queue/network failures exit
non-zero with a fixed diagnostic code so they are visible without echoing
secrets. No request / settled receipt / expired or invalid request never
boots the Mac.
"""
from __future__ import annotations

from signer import common, contracts, queue_client


def main():
    token = common.require_env("WORKFORCE_SIGNING_QUEUE_TOKEN")
    work = False
    try:
        client = queue_client.QueueClient(token)
        head = client.get_head()                       # queue-empty -> skip
        raw = client.get_request(head)
        if raw is None:
            print("queue-no-request")
        else:
            request = contracts.validate_request(raw, contracts.now_utc())
            receipt_raw = client.get_file(head, common.RECEIPT_PATH)
            receipt = contracts.validate_receipt(receipt_raw) if receipt_raw else None
            decision = contracts.receipt_decision(request["request_id"], receipt)
            if decision in ("complete", "failed"):
                print("queue-receipt-" + decision)
            else:
                work = True
    except contracts.StepError as err:
        # Quiet, decided skips; anything else (auth, network, protocol)
        # re-raises and fails the job loudly with its fixed code.
        if err.code in ("queue-empty", "request-expired", "request-invalid"):
            print(err.code)
        else:
            raise
    common.emit_output("work", "true" if work else "false")


if __name__ == "__main__":
    common.entry(main)
