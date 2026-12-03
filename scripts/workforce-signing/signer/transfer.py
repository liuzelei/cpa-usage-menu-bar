"""Streaming transfer for storage SAS URLs.

- download: streamed GET with hard size cap and rolling sha256 verification
- upload:   single Azure Put Blob (x-ms-blob-type: BlockBlob) streamed from
            disk with an exact Content-Length
All failures are StepError codes (never URLs, never raw exception text).
"""
from __future__ import annotations

import hashlib
import os
import time
from email.utils import formatdate

import urllib.request

from . import urlguard
from .common import StepError

CHUNK = 1024 * 1024
MAX_BYTES = 5 * 1024 ** 3                 # hard cap for any transfer
PUT_BLOB_LIMIT = 4900 * 1024 * 1024       # single Put Blob limit (5000 MiB, margin kept)
MS_VERSION = "2023-11-03"
DOWNLOAD_TIMEOUT = 1800
UPLOAD_TIMEOUT = 3600


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def download_to(url, stage, dest_path, expected_sha256, timeout=None):
    """Download `url` to dest_path (0600) and verify its sha256 digest.
    `timeout` lets callers trim the network budget to the time remaining
    before expiresAt."""
    tmp_path = dest_path + ".part"
    total = 0
    digest = hashlib.sha256()
    request = urllib.request.Request(url)  # GET; url never logged anywhere
    try:
        response = urlguard.open_request(
            request, timeout=timeout or DOWNLOAD_TIMEOUT, stage=stage)
        try:
            length = response.headers.get("Content-Length")
            if length is not None:
                try:
                    if int(length) > MAX_BYTES:
                        raise StepError(stage + "-too-large")
                except ValueError:
                    pass
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise StepError(stage + "-too-large")
                    digest.update(chunk)
                    out.write(chunk)
        finally:
            response.close()
    except StepError as err:
        _discard(tmp_path)
        raise err
    except Exception:
        _discard(tmp_path)
        raise StepError(stage + "-network-failed")
    if total == 0:
        _discard(tmp_path)
        raise StepError(stage + "-empty")
    if digest.hexdigest() != expected_sha256:
        _discard(tmp_path)
        raise StepError(stage + "-sha-mismatch")
    os.replace(tmp_path, dest_path)
    os.chmod(dest_path, 0o600)


def upload_file(url, stage, path, timeout=None):
    """Upload `path` as a single Azure block blob via SAS Put Blob."""
    size = os.path.getsize(path)
    if size <= 0:
        raise StepError(stage + "-empty")
    if size > MAX_BYTES or size > PUT_BLOB_LIMIT:
        raise StepError(stage + "-too-large")
    headers = {
        "Content-Length": str(size),          # required by Azure Put Blob
        "x-ms-blob-type": "BlockBlob",
        "x-ms-version": MS_VERSION,
        "x-ms-date": formatdate(timeval=time.time(), usegmt=True),
        "Content-Type": "application/zip",
    }
    handle = open(path, "rb")
    try:
        request = urllib.request.Request(url, data=handle, headers=headers, method="PUT")
        response = urlguard.open_request(
            request, timeout=timeout or UPLOAD_TIMEOUT, stage=stage)
        response.close()
    finally:
        handle.close()


def _discard(path):
    try:
        os.unlink(path)
    except OSError:
        pass
