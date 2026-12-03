"""Focused tests for storage URL validation and redirect refusal."""
import unittest

from signer import urlguard
from signer.common import StepError

BLOB = "https://acct.blob.core.windows.net"
ACTIONS = "https://prod-ssa-1.actions.githubusercontent.com"


class ValidateStorageUrlTest(unittest.TestCase):
    def test_accepts_valid_blob_and_actions_hosts(self):
        target = urlguard.validate_storage_url(
            BLOB + "/container/blob?sig=xyz&se=2026-01-01T00%3A00Z", "input")
        self.assertEqual(target.host, "acct.blob.core.windows.net")
        self.assertEqual(target.port, 443)
        self.assertEqual(target.path, "/container/blob")
        target = urlguard.validate_storage_url(ACTIONS + "/results/x", "output")
        self.assertEqual(target.host, "prod-ssa-1.actions.githubusercontent.com")
        target = urlguard.validate_storage_url(BLOB + ":443/c/b", "input")
        self.assertEqual(target.port, 443)

    def test_accepts_real_github_actions_signed_azure_url(self):
        # Fragment-less URLs with long signed queries must pass: urlsplit
        # returns '' (not None) for the fragment of ordinary URLs.
        url = ("https://productionresultssa13.blob.core.windows.net/"
               "github-actions/workspace/12345/download?"
               "sig=AbCdEf0123456789AbCdEf0123456789AbCdEf0123456789"
               "&se=2026-12-03T12%3A10%3A00Z&soid=1.2&oid=2&v=2023-11-03")
        target = urlguard.validate_storage_url(url, "input")
        self.assertEqual(target.path, "/github-actions/workspace/12345/download")

    def test_rejects_real_fragment(self):
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(BLOB + "/c/b#frag", "input")

    def test_allows_contract_url_length(self):
        query = "&".join("p%d=v" % i for i in range(400))  # well past 2048
        url = BLOB + "/c/b?" + query
        self.assertGreater(len(url), 2048)
        urlguard.validate_storage_url(url, "input")
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(BLOB + "/c/b?" + "x" * 8192, "input")

    def test_rejects_non_https(self):
        with self.assertRaises(StepError):
            urlguard.validate_storage_url("http://acct.blob.core.windows.net/c/b", "input")

    def test_rejects_bad_ports(self):
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(BLOB + ":8443/c/b", "input")
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(BLOB + ":80/c/b", "input")

    def test_rejects_userinfo(self):
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(
                "https://user:pass@acct.blob.core.windows.net/c/b", "input")

    def test_suffix_boundary_is_label_exact(self):
        # bare suffix host (no extra label)
        with self.assertRaises(StepError):
            urlguard.validate_storage_url("https://blob.core.windows.net/c/b", "input")
        # suffix glued to attacker labels on the right
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(
                "https://x.blob.core.windows.net.evil.com/c/b", "input")
        # near-miss label that only substring-matches
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(
                "https://xactions.githubusercontent.com/c/b", "input")
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(
                "https://evil.com/?u=https://acct.blob.core.windows.net", "input")
        with self.assertRaises(StepError):
            urlguard.validate_storage_url("https://localhost/c/b", "input")
        with self.assertRaises(StepError):
            urlguard.validate_storage_url("https://127.0.0.1/c/b", "input")

    def test_rejects_bad_host_characters(self):
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(
                "https://foo_bar.blob.core.windows.net/c/b", "input")

    def test_error_codes_are_stage_prefixed_and_url_free(self):
        try:
            urlguard.validate_storage_url("https://evil.com/x", "input")
        except StepError as err:
            self.assertEqual(str(err), "input-url-invalid")
            self.assertNotIn("evil", str(err.__cause__ or ""))

    def test_rejects_control_characters_and_oversize(self):
        with self.assertRaises(StepError):
            urlguard.validate_storage_url(BLOB + "/c/b\nX", "input")
        with self.assertRaises(StepError):
            urlguard.validate_storage_url("https://" + "a" * 3000 + ".blob.core.windows.net/c", "input")

    def test_redirect_handler_refuses(self):
        handler = urlguard._NoRedirect()
        with self.assertRaises(StepError) as ctx:
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.com/x")
        self.assertEqual(ctx.exception.code, "redirect-rejected")


class TargetTest(unittest.TestCase):
    def test_target_ignores_query(self):
        a = urlguard.validate_storage_url(BLOB + "/c/in?sig=one", "input")
        b = urlguard.validate_storage_url(BLOB + "/c/in?sig=two", "output")
        self.assertEqual(a.key(), b.key())
        c = urlguard.validate_storage_url(BLOB + "/c/out?sig=two", "output")
        self.assertNotEqual(a.key(), c.key())


if __name__ == "__main__":
    unittest.main()
