"""Strict validation and opening of storage URLs (SAS / actions storage).

Rules (checked by parsing, never by substring matching):
  - scheme https, standard port only (443 or omitted)
  - hostname labels must end with .blob.core.windows.net or
    .actions.githubusercontent.com with at least one extra label
  - no userinfo, no fragment, no redirects (custom opener)
The URL itself never appears in errors or logs; failures carry fixed codes.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request

from .common import StepError

MAX_URL_LENGTH = 8192   # real GitHub Actions SAS URLs are long
ALLOWED_SUFFIXES = (
    ("blob", "core", "windows", "net"),
    ("actions", "githubusercontent", "com"),
)
_RX_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect. The stdlib 301/302/303/307/308 handlers all
    delegate to redirect_request(), so raising here stops urllib before it
    can follow the redirect or build an HTTPError carrying the target URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise StepError("redirect-rejected")


_OPENER = urllib.request.build_opener(_NoRedirect)


class Target(object):
    """Parsed, validated location of a blob (host, port, path). The query
    (SAS) is deliberately excluded so equal-target requests are detectable."""

    __slots__ = ("host", "port", "path")

    def __init__(self, host, port, path):
        self.host = host
        self.port = port
        self.path = path

    def key(self):
        return (self.host, self.port, self.path)


def validate_storage_url(url, stage):
    """Validate a storage URL; returns a Target or raises StepError."""
    prefix = stage + "-url-invalid"
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise StepError(prefix)
    for ch in url:
        if ord(ch) < 0x21 or ord(ch) == 0x7F:
            raise StepError(prefix)
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise StepError(prefix)
    if parts.scheme != "https":
        raise StepError(prefix)
    if parts.username is not None or parts.password is not None:
        raise StepError(prefix)
    # urlsplit yields '' (not None) for URLs without a fragment; reject only
    # a non-empty fragment (i.e. a real "#..." part).
    if parts.fragment:
        raise StepError(prefix)
    host = parts.hostname
    if not host:
        raise StepError(prefix)
    labels = host.split(".")
    for label in labels:
        if not _RX_LABEL.match(label):
            raise StepError(prefix)
    suffix_ok = False
    for suffix in ALLOWED_SUFFIXES:
        if len(labels) > len(suffix) and tuple(labels[-len(suffix):]) == suffix:
            suffix_ok = True
            break
    if not suffix_ok:
        raise StepError(prefix)
    if port not in (None, 443):
        raise StepError(prefix)
    path = parts.path or "/"
    if not path.startswith("/") or "\\" in path:
        raise StepError(prefix)
    return Target(host, port or 443, path)


def input_target(url):
    """origin + pathname of a storage URL (query excluded), matching the
    WHATWG URL origin the queue contract's fingerprint uses. Raises on
    invalid URLs."""
    target = validate_storage_url(url, "input")
    origin = "https://" + target.host
    if target.port != 443:
        origin += ":%d" % target.port
    return origin + target.path


def open_request(request, timeout, stage):
    """Open a prepared urllib request with redirects refused. All failures
    collapse to fixed codes: <stage>-http-<status> or <stage>-network-failed."""
    try:
        return _OPENER.open(request, timeout=timeout)
    except StepError:
        raise
    except urllib.error.HTTPError as err:
        err.close()
        raise StepError(stage + "-http-%d" % err.code)
    except Exception:
        raise StepError(stage + "-network-failed")
