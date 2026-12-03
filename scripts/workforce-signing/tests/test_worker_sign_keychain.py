"""Minimal regression for worker_sign keychain plumbing with a mocked
security runner: signer.keychain-db naming in a real isolated temp dir,
CPA-verified settings forms, and the codesigning find-identity policy."""
import base64
import importlib.util
import os
import tempfile
import unittest
from unittest import mock

from signer import common

_IDENTITY_HASH = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
_FAKE_IDENTITIES = ('  1) %s "Developer ID Application: Example Co (%s)"\n'
                    % (_IDENTITY_HASH, common.TEAM_ID)).encode()


class KeychainPlumbingTest(unittest.TestCase):
    def test_prepare_keychain(self):
        spec = importlib.util.spec_from_file_location(
            "worker_sign_keychain_under_test",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "worker_sign.py"))
        worker_sign = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker_sign)

        calls = []

        def fake_tool(args, timeout, stage, cwd=None):
            calls.append(list(args))
            if "find-identity" in args:
                return _FAKE_IDENTITIES, b""
            return b"", b""

        env = {
            "APPLE_CERTIFICATE_BASE64": base64.b64encode(b"p12-bytes").decode(),
            "APPLE_CERTIFICATE_PASSWORD": "secret",
            "APPLE_ID": "notary@example.com",
            "APPLE_APP_SPECIFIC_PASSWORD": "app-secret",
            "APPLE_TEAM_ID": common.TEAM_ID,
        }
        with tempfile.TemporaryDirectory() as work:
            with mock.patch.object(worker_sign, "_tool", side_effect=fake_tool):
                keychain, identity = worker_sign._prepare_keychain(env, work)
            self.assertEqual(os.path.dirname(keychain), work)
            self.assertEqual(os.path.basename(keychain), "signer.keychain-db")
            self.assertEqual(identity, _IDENTITY_HASH)
            self.assertIn(["/usr/bin/security", "find-identity", "-v", "-p",
                           "codesigning", keychain], calls)
            self.assertIn(["/usr/bin/security", "set-keychain-settings",
                           "-lut", "21600", keychain], calls)


if __name__ == "__main__":
    unittest.main()
