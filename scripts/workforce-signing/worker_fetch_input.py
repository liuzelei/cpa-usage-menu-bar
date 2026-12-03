"""Worker step 2 (macOS): download the input zip over its short-lived SAS
and verify the exact sha256 from the request.

The producer may refresh the input SAS query (and the proof) in place for
the same request identity, so HTTP 401/403/404 (and a sha mismatch from a
still-writing blob) trigger exactly one re-fetch of the newest queued
request: if the stable fingerprint is unchanged the fresh URL is used for a
single retry; a changed fingerprint means the request was superseded. If
the retry also fails the step skips quietly - a missing download must never
become a permanent failure receipt. Hard network failures stay loud.
Network timeouts are trimmed to the time remaining until expiresAt.
"""
from __future__ import annotations

import os

from signer import common, contracts, queue_client, transfer
from signer.common import StepError

# Failures a producer-side refresh of the same request can resolve.
_REFRESHABLE = (
    "input-http-401", "input-http-403", "input-http-404",
    "input-sha-mismatch", "input-empty",
)


def _remaining_seconds(request):
    remaining = request["expires_at"] - contracts.now_utc()
    return remaining.total_seconds()


def _download(request):
    remaining = _remaining_seconds(request)
    if remaining <= 60:
        raise StepError("deadline-too-close")
    timeout = max(30, min(transfer.DOWNLOAD_TIMEOUT, int(remaining) - 30))
    transfer.download_to(request["input_url"], "input", common.ws_path("input.zip"),
                         request["sha256"], timeout=timeout)


def _refetch_once(client, fingerprint):
    """Re-read the newest queued request; returns its validated dict only
    when it carries the same stable identity fingerprint (a refreshed SAS
    query or proof for the same artifact)."""
    raw = client.get_request(client.get_head())
    if raw is None:
        return None
    refreshed = contracts.fingerprint_from_raw(raw)
    if refreshed is None or refreshed != fingerprint:
        print("request-superseded")
        return None
    now = contracts.now_utc()
    try:
        return contracts.validate_request(raw, now)
    except contracts.StepError:
        return None


def _load_persisted():
    request_path = common.ws_path("request.json")
    fp_path = common.ws_path("request.fp")
    if not os.path.exists(request_path) or not os.path.exists(fp_path):
        return None
    with open(request_path, "rb") as handle:
        raw = handle.read()
    with open(fp_path, "r", encoding="utf-8") as handle:
        fingerprint = handle.read().strip()
    try:
        request = contracts.validate_request(raw, contracts.now_utc())
    except contracts.StepError as err:
        if err.code == "request-expired":
            print(err.code)
            return None
        raise
    return request, fingerprint


def main():
    state = _load_persisted()
    if state is None:
        print("skipped")
        return
    request, fingerprint = state
    token = common.require_env("WORKFORCE_SIGNING_QUEUE_TOKEN")

    try:
        _download(request)
    except StepError as err:
        if err.code == "deadline-too-close":
            print(err.code)
            return
        if err.code not in _REFRESHABLE:
            raise
        client = queue_client.QueueClient(token)
        refreshed = _refetch_once(client, fingerprint)
        if refreshed is None:
            print("download-unavailable")
            return
        try:
            _download(refreshed)
        except StepError as retry_err:
            if retry_err.code == "deadline-too-close":
                print(retry_err.code)
            else:
                print("download-unavailable")
            return
    print("input-verified")


if __name__ == "__main__":
    common.entry(main)
