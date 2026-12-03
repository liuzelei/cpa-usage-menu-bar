"""Focused tests for the queue client: CAS receipt writing (fingerprint
guard), retry policy, queue-empty handling and the Contents API base64
newline format — against a fake transport that records real request bodies.

Note on patching: a plain function is installed for QueueClient._json (via
unittest.mock.patch.object), so normal descriptor binding applies. Patching
a non-descriptor instance here would shift every argument by one.
"""
import base64
import json
import re
import unittest
import urllib.parse
from unittest import mock

from signer import contracts, queue_client
from signer.common import StepError, RECEIPT_PATH

RECEIPT = b'{"schema":1,"requestId":"' + b"a" * 32 + b'","status":"complete"}'


def _request_doc(request_id):
    return {
        "requestId": request_id,
        "repository": "yungor-ai/yungor-workforce",
        "tag": "v1.2.3",
        "commit": "b" * 40,
        "sha256": "c" * 64,
        "inputUrl": "https://acct.blob.core.windows.net/c/in",
        "outputUrl": "https://acct.blob.core.windows.net/c/out",
    }


REQUEST = json.dumps(_request_doc("a" * 32)).encode("utf-8")
NEW_REQUEST = json.dumps(_request_doc("b" * 32)).encode("utf-8")

REPO_PREFIX = "/repos/yungor-ai/workforce-macos-signing-queue"


def lf_wrapped_base64(data):
    """GitHub Contents API returns base64 wrapped with LF newlines."""
    encoded = base64.b64encode(data).decode("ascii")
    return "\n".join(encoded[i:i + 60] for i in range(0, len(encoded), 60))


class FakeTransport(object):
    def __init__(self):
        self.calls = []                # (method, path, body)
        self.head = "1" * 40
        self.tree = "2" * 40
        self.blob = "3" * 40
        self.new_tree = "5" * 40
        self.new_commit = "4" * 40
        self.request_payload = REQUEST
        self.request_content_lf = True   # encode blob base64 with LF wraps
        self.patch_failures = 0
        self.patched_commits = []
        self.patch_bodies = []

    def __call__(self, method, path, body=None, timeout=30):
        self.calls.append((method, path, body))
        # Route on the URL *path* exactly like the real API: a contents GET
        # is "<REPO>/contents/<name>?ref=<40-hex-commit>".
        parsed = urllib.parse.urlsplit(path)
        route = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        ref = (query.get("ref") or [""])[0]
        if ref and not re.fullmatch(r"[0-9a-f]{40}", ref):
            raise AssertionError("bad ref in %s" % path)
        if method == "GET" and route == REPO_PREFIX + "/git/ref/heads/main":
            return {"object": {"sha": self.head}}
        if method == "GET" and route == REPO_PREFIX + "/contents/request.json":
            if not ref:
                raise AssertionError("missing ref in %s" % path)
            if self.request_payload is None:
                raise StepError("queue-http-404")
            if self.request_content_lf:
                encoded = lf_wrapped_base64(self.request_payload)
            else:
                encoded = base64.b64encode(self.request_payload).decode("ascii")
            return {"encoding": "base64", "content": encoded}
        if method == "GET" and route == REPO_PREFIX + "/contents/receipt.json":
            if not ref:
                raise AssertionError("missing ref in %s" % path)
            raise StepError("queue-http-404")
        if method == "GET" and route.startswith(REPO_PREFIX + "/git/commits/"):
            commit = route[len(REPO_PREFIX + "/git/commits/"):]
            if not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise AssertionError("bad commit in %s" % path)
            return {"tree": {"sha": self.tree}}
        if method == "POST" and route == REPO_PREFIX + "/git/blobs":
            return {"sha": self.blob}
        if method == "POST" and route == REPO_PREFIX + "/git/trees":
            return {"sha": self.new_tree}
        if method == "POST" and route == REPO_PREFIX + "/git/commits":
            return {"sha": self.new_commit}
        if method == "PATCH" and route == REPO_PREFIX + "/git/refs/heads/main":
            if self.patch_failures > 0:
                self.patch_failures -= 1
                raise StepError("queue-http-422")
            self.patched_commits.append(body["sha"])
            self.patch_bodies.append(body)
            return {"ok": True}
        raise AssertionError("unexpected call: %s %s" % (method, path))

    def bodies(self, method, suffix):
        return [body for m, path, body in self.calls
                if m == method and path.endswith(suffix)]

    def paths_for(self, method):
        return [(path, body) for m, path, body in self.calls if m == method]


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeTransport()
        patcher = mock.patch.object(
            queue_client.QueueClient, "_json",
            lambda client, method, path, body=None, timeout=30:
                self.api(method, path, body, timeout))
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch.object(queue_client.time, "sleep",
                                          lambda seconds: None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)
        self.client = queue_client.QueueClient("t" * 32)

    def test_paths_hit_real_api_routes(self):
        self.client.get_head()
        self.client.get_request("1" * 40)
        get_paths = [path for path, _body in self.api.paths_for("GET")]
        self.assertIn(REPO_PREFIX + "/git/ref/heads/main", get_paths)
        self.assertIn(REPO_PREFIX + "/contents/request.json?ref=" + "1" * 40,
                      get_paths)

    def test_get_file_decodes_lf_wrapped_base64(self):
        raw = self.client.get_request("1" * 40)
        self.assertEqual(raw, REQUEST)

    def test_get_file_accepts_plain_base64(self):
        self.api.request_content_lf = False
        raw = self.client.get_request("1" * 40)
        self.assertEqual(raw, REQUEST)

    def test_get_file_404_returns_none(self):
        self.api.request_payload = None
        self.assertIsNone(self.client.get_request("1" * 40))

    def test_get_head_empty_repo(self):
        def raiser(_client, method, path, body=None, timeout=30):
            raise StepError("queue-http-409")
        patcher = mock.patch.object(queue_client.QueueClient, "_json", raiser)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaises(StepError) as ctx:
            self.client.get_head()
        self.assertEqual(ctx.exception.code, "queue-empty")

    def test_get_head_retries_transient_then_succeeds(self):
        state = {"n": 0}
        original = self.api
        def flaky(_client, method, path, body=None, timeout=30):
            state["n"] += 1
            if state["n"] == 1:
                raise StepError("queue-http-503")
            return original(method, path, body, timeout)
        patcher = mock.patch.object(queue_client.QueueClient, "_json", flaky)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(self.client.get_head(), "1" * 40)
        self.assertEqual(state["n"], 2)

    def test_get_head_gives_up_after_retries(self):
        def always(_client, _method, _path, body=None, timeout=30):
            raise StepError("queue-http-500")
        patcher = mock.patch.object(queue_client.QueueClient, "_json", always)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaises(StepError) as ctx:
            self.client.get_head()
        self.assertEqual(ctx.exception.code, "queue-http-500")

    def test_token_required(self):
        with self.assertRaises(StepError):
            queue_client.QueueClient("")


class CasWriteTest(unittest.TestCase):
    def setUp(self):
        ClientTest.setUp(self)

    def test_write_receipt_happy_path(self):
        commit = self.client.write_receipt(RECEIPT, expect_fingerprint=None)
        self.assertEqual(commit, self.api.new_commit)
        self.assertEqual(self.api.patched_commits, [self.api.new_commit])

        trees = self.api.bodies("POST", "/git/trees")
        self.assertEqual(len(trees), 1)
        self.assertEqual(trees[0]["base_tree"], self.api.tree)
        self.assertEqual(trees[0]["tree"],
                         [{"path": RECEIPT_PATH, "mode": "100644",
                           "type": "blob", "sha": self.api.blob}])

        commits = self.api.bodies("POST", "/git/commits")
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0]["parents"], [self.api.head])
        self.assertEqual(commits[0]["tree"], self.api.new_tree)

        patches = self.api.bodies("PATCH", "/refs/heads/main")
        self.assertEqual(patches, [{"sha": self.api.new_commit, "force": False}])
        # Recorded by the transport as well; force must never be true.
        self.assertEqual(self.api.patch_bodies, [{"sha": self.api.new_commit,
                                                  "force": False}])

        blobs = self.api.bodies("POST", "/git/blobs")
        self.assertEqual(blobs[0]["encoding"], "base64")
        self.assertEqual(base64.b64decode(blobs[0]["content"]), RECEIPT)

    def test_write_receipt_retries_on_race(self):
        self.api.patch_failures = 2
        commit = self.client.write_receipt(RECEIPT, expect_fingerprint=None)
        self.assertEqual(commit, self.api.new_commit)
        self.assertEqual(len(self.api.patched_commits), 1)
        self.assertEqual(len(self.api.bodies("POST", "/git/commits")), 3)

    def test_write_receipt_aborts_when_fingerprint_changed(self):
        self.api.request_payload = NEW_REQUEST
        with self.assertRaises(StepError) as ctx:
            self.client.write_receipt(
                RECEIPT, expect_fingerprint="0" * 64)  # any other fingerprint
        self.assertEqual(ctx.exception.code, "request-changed")
        self.assertEqual(self.api.patched_commits, [])

    def test_write_receipt_writes_when_fingerprint_matches(self):
        self.api.request_payload = REQUEST
        expected = contracts.request_fingerprint(_request_doc("a" * 32))
        commit = self.client.write_receipt(RECEIPT, expect_fingerprint=expected)
        self.assertEqual(commit, self.api.new_commit)

    def test_write_receipt_aborts_when_request_gone(self):
        self.api.request_payload = None
        with self.assertRaises(StepError) as ctx:
            self.client.write_receipt(RECEIPT, expect_fingerprint="0" * 64)
        self.assertEqual(ctx.exception.code, "request-changed")

    def test_write_receipt_gives_up_after_cas_attempts(self):
        self.api.patch_failures = 99
        with self.assertRaises(StepError) as ctx:
            self.client.write_receipt(RECEIPT, expect_fingerprint=None)
        self.assertEqual(ctx.exception.code, "queue-cas-exhausted")


if __name__ == "__main__":
    unittest.main()
