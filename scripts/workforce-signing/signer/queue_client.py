"""GitHub API client for the source-less private signing queue.

Only two files in yungor-ai/workforce-macos-signing-queue@main are touched:
request.json (read) and receipt.json (CAS write). The GitHub App token is
sent exclusively in the Authorization header; it never reaches URLs, argv,
GITHUB_OUTPUT or logs. All failures collapse to fixed StepError codes with
at most a numeric HTTP status.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.parse
import urllib.request

from . import contracts, urlguard
from .common import QUEUE_OWNER, QUEUE_REPO, RECEIPT_PATH, REQUEST_PATH, StepError

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
GET_ATTEMPTS = 3
CAS_ATTEMPTS = 6
MAX_RESPONSE = 4 * 1024 * 1024


class QueueClient(object):
    def __init__(self, token):
        if not token or len(token) < 16:
            raise StepError("missing-env")
        self._headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "workforce-signing-worker",
        }

    # -- transport ---------------------------------------------------------

    def _json(self, method, path, body=None, timeout=30):
        data = None
        headers = dict(self._headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(API_ROOT + path, data=data,
                                         headers=headers, method=method)
        response = urlguard.open_request(request, timeout=timeout, stage="queue")
        try:
            payload = response.read(MAX_RESPONSE + 1)
        finally:
            response.close()
        if len(payload) > MAX_RESPONSE:
            raise StepError("queue-protocol")
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise StepError("queue-protocol")

    def _is_transient(self, err):
        if err.code == "queue-network-failed":
            return True
        if err.code.startswith("queue-http-"):
            status = err.code[len("queue-http-"):]
            return status.startswith("5")
        return False

    def _json_retry(self, method, path, body=None):
        last = None
        for attempt in range(GET_ATTEMPTS):
            try:
                return self._json(method, path, body)
            except StepError as err:
                last = err
                if self._is_transient(err) and attempt + 1 < GET_ATTEMPTS:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise last

    # -- queue reads -------------------------------------------------------

    def get_head(self):
        """Commit sha of main; StepError('queue-empty') for a missing/empty repo."""
        path = "/repos/%s/%s/git/ref/heads/main" % (QUEUE_OWNER, QUEUE_REPO)
        try:
            doc = self._json_retry("GET", path)
        except StepError as err:
            if err.code in ("queue-http-404", "queue-http-409"):
                raise StepError("queue-empty")
            raise
        obj = doc.get("object") if isinstance(doc, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if not isinstance(sha, str) or len(sha) != 40:
            raise StepError("queue-protocol")
        return sha

    def get_file(self, commit, path):
        """Blob content at a fixed commit, or None when absent (404)."""
        quoted = urllib.parse.quote(path, safe="/")
        target = "/repos/%s/%s/contents/%s?ref=%s" % (
            QUEUE_OWNER, QUEUE_REPO, quoted, urllib.parse.quote(commit, safe=""))
        try:
            doc = self._json_retry("GET", target)
        except StepError as err:
            if err.code == "queue-http-404":
                return None
            raise
        if not isinstance(doc, dict) or doc.get("encoding") != "base64":
            raise StepError("queue-protocol")
        content = doc.get("content")
        if not isinstance(content, str) or len(content) > 2 * 1024 * 1024:
            raise StepError("queue-protocol")
        # The Contents API returns base64 wrapped with LF newlines; strip
        # all whitespace before the strict decode.
        compact = "".join(content.split())
        try:
            return base64.b64decode(compact, validate=True)
        except (ValueError, TypeError):
            raise StepError("queue-protocol")

    def get_request(self, commit):
        return self.get_file(commit, REQUEST_PATH)

    # -- receipt compare-and-swap write ------------------------------------

    def _head_tree(self, commit):
        doc = self._json_retry("GET", "/repos/%s/%s/git/commits/%s" % (
            QUEUE_OWNER, QUEUE_REPO, urllib.parse.quote(commit, safe="")))
        if not isinstance(doc, dict):
            raise StepError("queue-protocol")
        tree = doc.get("tree")
        sha = tree.get("sha") if isinstance(tree, dict) else None
        if not isinstance(sha, str) or len(sha) != 40:
            raise StepError("queue-protocol")
        return sha

    def write_receipt(self, content, expect_fingerprint=None):
        """Fast-forward receipt.json onto main via Git Data API.

        Each attempt re-reads main; when expect_fingerprint is given, the
        request.json blob at that commit must still carry the exact stable
        identity fingerprint the worker processed, otherwise a concurrent
        new request took over and nothing is written ('request-changed').
        Only changes receipt.json (base_tree reuse); never force-updates;
        retries on CAS races (422)."""
        repo = "/repos/%s/%s/git" % (QUEUE_OWNER, QUEUE_REPO)
        for attempt in range(CAS_ATTEMPTS):
            head = self.get_head()
            if expect_fingerprint is not None:
                current = self.get_request(head)
                fp = contracts.fingerprint_from_raw(current) if current else None
                if fp is None or fp != expect_fingerprint:
                    raise StepError("request-changed")
            tree = self._head_tree(head)
            blob = self._json_retry("POST", repo + "/blobs", {
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            })
            blob_sha = blob.get("sha") if isinstance(blob, dict) else None
            if not isinstance(blob_sha, str) or len(blob_sha) != 40:
                raise StepError("queue-protocol")
            new_tree = self._json("POST", repo + "/trees", {
                "base_tree": tree,
                "tree": [{"path": RECEIPT_PATH, "mode": "100644",
                          "type": "blob", "sha": blob_sha}],
            })
            tree_sha = new_tree.get("sha") if isinstance(new_tree, dict) else None
            if not isinstance(tree_sha, str) or len(tree_sha) != 40:
                raise StepError("queue-protocol")
            new_commit = self._json("POST", repo + "/commits", {
                "message": "workforce-signing: update receipt",
                "tree": tree_sha,
                "parents": [head],
            })
            commit_sha = new_commit.get("sha") if isinstance(new_commit, dict) else None
            if not isinstance(commit_sha, str) or len(commit_sha) != 40:
                raise StepError("queue-protocol")
            try:
                self._json("PATCH", repo + "/refs/heads/main",
                           {"sha": commit_sha, "force": False})
                return commit_sha
            except StepError as err:
                # 409/422 = someone moved main concurrently: re-read and
                # retry; exhausting the budget is its own fixed code.
                if err.code not in ("queue-http-409", "queue-http-422"):
                    raise
                if attempt + 1 >= CAS_ATTEMPTS:
                    break
                continue
        raise StepError("queue-cas-exhausted")
