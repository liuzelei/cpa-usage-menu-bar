"""Focused tests for the verify-proof.mjs bridge: exit-code mapping and the
loud-failure contract for local configuration problems."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from signer import contracts, proofcheck
from signer.common import StepError

RAW = b'{"requestId":"' + b"a" * 32 + b'"}'


def _fake_run(returncode):
    def run(*_args, **_kwargs):
        return mock.Mock(returncode=returncode)
    return run


class ProofCheckTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_temp = os.environ.get("RUNNER_TEMP")
        self._old_actors = os.environ.get("WORKFORCE_RELEASE_ACTOR_IDS")
        os.environ["RUNNER_TEMP"] = self._tmp.name
        os.environ["WORKFORCE_RELEASE_ACTOR_IDS"] = "1,2,3"
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in (("RUNNER_TEMP", self._old_temp),
                           ("WORKFORCE_RELEASE_ACTOR_IDS", self._old_actors)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_exit_codes_map_to_verdicts(self):
        for returncode, verdict in ((0, proofcheck.PROOF_VALID),
                                    (75, proofcheck.PROOF_EXPIRED),
                                    (1, proofcheck.PROOF_INVALID),
                                    (2, proofcheck.PROOF_INVALID)):
            with mock.patch.object(proofcheck.subprocess, "run",
                                   _fake_run(returncode)):
                self.assertEqual(proofcheck.verify_proof(RAW), verdict)

    def test_passes_raw_request_file_and_env(self):
        captured = {}

        def run(args, capture_output, timeout, env):
            captured["args"] = args
            captured["env"] = env
            return mock.Mock(returncode=0)

        with mock.patch.object(proofcheck.subprocess, "run", run):
            self.assertEqual(proofcheck.verify_proof(RAW), proofcheck.PROOF_VALID)
        self.assertEqual(captured["args"][:2], ["/usr/bin/env", "node"])
        self.assertTrue(captured["args"][2].endswith("verify-proof.mjs"))
        with open(captured["args"][3], "rb") as handle:
            self.assertEqual(handle.read(), RAW)
        self.assertEqual(captured["env"]["WORKFORCE_RELEASE_ACTOR_IDS"], "1,2,3")

    def test_missing_actor_ids_fails_loudly(self):
        os.environ.pop("WORKFORCE_RELEASE_ACTOR_IDS", None)
        with self.assertRaises(StepError) as ctx:
            proofcheck.verify_proof(RAW)
        self.assertEqual(ctx.exception.code, "missing-env")

    def test_missing_tool_fails_loudly(self):
        with mock.patch.object(proofcheck.os.path, "isfile", lambda _p: False):
            with self.assertRaises(StepError) as ctx:
                proofcheck.verify_proof(RAW)
        self.assertEqual(ctx.exception.code, "proof-tool-missing")

    def test_timeout_fails_loudly(self):
        def run(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(cmd="node", timeout=120)
        with mock.patch.object(proofcheck.subprocess, "run", run):
            with self.assertRaises(StepError) as ctx:
                proofcheck.verify_proof(RAW)
        self.assertEqual(ctx.exception.code, "proof-tool-timeout")

    def test_verdicts_are_not_permanent_stages(self):
        for verdict in (proofcheck.PROOF_EXPIRED, proofcheck.PROOF_INVALID):
            self.assertFalse(contracts.stage_is_permanent("proof-" + verdict))


if __name__ == "__main__":
    unittest.main()
