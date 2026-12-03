"""Focused tests for the schema=1 request/receipt contract, proof field,
stable fingerprint and failure policy."""
import unittest
from datetime import datetime, timedelta, timezone

from signer import contracts
from signer.common import StepError

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
BLOB = "https://acct.blob.core.windows.net"


def valid_request():
    return {
        "schema": 1,
        "requestId": "a" * 32,
        "repository": "yungor-ai/yungor-workforce",
        "tag": "v1.2.3",
        "commit": "b" * 40,
        "expiresAt": "2026-12-03T14:00:00Z",
        "inputUrl": BLOB + "/c/in?sig=aa",
        "outputUrl": BLOB + "/c/out?sig=bb",
        "sha256": "c" * 64,
        "proof": "x" * 64,
    }


class RequestValidationTest(unittest.TestCase):
    def validate(self, doc):
        return contracts.validate_request(contracts.serialize(doc), NOW)

    def test_valid_request_passes(self):
        request = self.validate(valid_request())
        self.assertEqual(request["request_id"], "a" * 32)
        self.assertEqual(request["tag"], "v1.2.3")
        self.assertEqual(request["sha256"], "c" * 64)
        self.assertEqual(
            request["expires_at"],
            datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(len(request["fingerprint"]), 64)

    def test_schema_is_required_strict_int_one(self):
        doc = valid_request()
        del doc["schema"]
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["schema"] = True          # bool is not accepted for int 1
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["schema"] = "1"
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["schema"] = 2
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_proof_is_required_and_bounded(self):
        doc = valid_request()
        del doc["proof"]
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["proof"] = ""
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["proof"] = "x" * (contracts.MAX_PROOF_LENGTH + 1)
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["proof"] = "x" * contracts.MAX_PROOF_LENGTH
        self.validate(doc)

    def test_rejects_missing_field(self):
        for key in contracts.REQUIRED_FIELDS:
            doc = valid_request()
            del doc[key]
            with self.assertRaises(StepError):
                self.validate(doc)

    def test_rejects_extra_field(self):
        doc = valid_request()
        doc["cmd"] = "rm -rf /"
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_rejects_wrong_repository(self):
        doc = valid_request()
        doc["repository"] = "yungor-ai/other"
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_regexes_use_fullmatch(self):
        doc = valid_request()
        doc["requestId"] = "a" * 32 + "\n"
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["commit"] = "b" * 40 + "\n"
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["sha256"] = "c" * 64 + "\n"
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["tag"] = "v1.2.3\n"
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["requestId"] = "A" * 32
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["commit"] = "b" * 39
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_rejects_non_stable_tags(self):
        for tag in ("1.2.3", "v1.2", "v01.2.3", "v1.2.3-rc1", "latest"):
            doc = valid_request()
            doc["tag"] = tag
            with self.assertRaises(StepError):
                self.validate(doc)

    def test_rejects_bad_expiry_formats(self):
        for value in ("2026-12-03 14:00:00Z", "2026-12-03T14:00:00",
                      "2026-12-03T16:00:00+02:00", "not-a-time"):
            doc = valid_request()
            doc["expiresAt"] = value
            with self.assertRaises(StepError):
                self.validate(doc)

    def test_rejects_expired_request(self):
        doc = valid_request()
        doc["expiresAt"] = "2026-12-03T11:00:00Z"
        with self.assertRaises(StepError) as ctx:
            self.validate(doc)
        self.assertEqual(ctx.exception.code, "request-expired")

    def test_rejects_too_far_expiry(self):
        doc = valid_request()
        doc["expiresAt"] = (NOW + timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_accepts_expiry_within_bounds(self):
        doc = valid_request()
        doc["expiresAt"] = (NOW + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.validate(doc)

    def test_rejects_bad_urls(self):
        doc = valid_request()
        doc["inputUrl"] = "http://acct.blob.core.windows.net/c/in"
        with self.assertRaises(StepError):
            self.validate(doc)
        doc = valid_request()
        doc["outputUrl"] = "https://evil.example.com/c/out"
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_rejects_same_input_output_target(self):
        doc = valid_request()
        doc["outputUrl"] = BLOB + "/c/in?sig=other"
        with self.assertRaises(StepError):
            self.validate(doc)

    def test_fingerprint_ignores_proof_and_input_query(self):
        base = self.validate(valid_request())
        doc = valid_request()
        doc["proof"] = "completely-different-proof"
        doc["inputUrl"] = BLOB + "/c/in?sig=refreshed-token"
        refreshed = self.validate(doc)
        self.assertEqual(base["fingerprint"], refreshed["fingerprint"])

    def test_fingerprint_changes_with_identity(self):
        fp = contracts.validate_request(
            contracts.serialize(valid_request()), NOW)["fingerprint"]
        doc = valid_request()
        doc["requestId"] = "f" * 32
        self.assertNotEqual(fp, self.validate(doc)["fingerprint"])
        doc = valid_request()
        doc["tag"] = "v1.2.4"
        self.assertNotEqual(fp, self.validate(doc)["fingerprint"])
        doc = valid_request()
        doc["outputUrl"] = BLOB + "/c/out?sig=different"  # output SAS is identity
        self.assertNotEqual(fp, self.validate(doc)["fingerprint"])
        doc = valid_request()
        doc["inputUrl"] = BLOB + "/c/other-blob?sig=aa"  # different input blob
        self.assertNotEqual(fp, self.validate(doc)["fingerprint"])

    def test_fingerprint_from_raw(self):
        raw = contracts.serialize(valid_request())
        fp = contracts.fingerprint_from_raw(raw)
        self.assertEqual(fp, contracts.fingerprint_from_raw(raw))
        self.assertIsNone(contracts.fingerprint_from_raw(b"not json"))
        self.assertIsNone(contracts.fingerprint_from_raw(b"{}"))


class ReceiptTest(unittest.TestCase):
    def test_complete_receipt_roundtrip(self):
        doc = contracts.complete_receipt("a" * 32, 1234, "c" * 64)
        parsed = contracts.validate_receipt(contracts.serialize(doc))
        self.assertEqual(parsed["status"], "complete")
        self.assertEqual(parsed["size"], 1234)
        self.assertEqual(contracts.receipt_decision("a" * 32, parsed), "complete")

    def test_complete_receipt_requires_size_and_sha(self):
        doc = contracts.complete_receipt("a" * 32, 1234, "c" * 64)
        del doc["size"]
        self.assertIsNone(contracts.validate_receipt(contracts.serialize(doc)))
        doc = contracts.complete_receipt("a" * 32, 1234, "c" * 64)
        doc["sha256"] = "short"
        self.assertIsNone(contracts.validate_receipt(contracts.serialize(doc)))

    def test_failed_receipt(self):
        doc = contracts.failed_receipt("a" * 32, "bundle-invalid")
        parsed = contracts.validate_receipt(contracts.serialize(doc))
        self.assertEqual(contracts.receipt_decision("a" * 32, parsed), "failed")

    def test_failed_receipt_rejects_non_permanent_stage(self):
        with self.assertRaises(StepError) as ctx:
            contracts.failed_receipt("a" * 32, "drop tables")
        self.assertEqual(ctx.exception.code, "result-invalid")
        with self.assertRaises(StepError):
            contracts.failed_receipt("a" * 32, "input-http-403")  # refreshable
        doc = {"schema": 1, "requestId": "a" * 32, "status": "failed",
               "message": "input-http-403"}
        self.assertIsNone(contracts.validate_receipt(contracts.serialize(doc)))

    def test_receipt_decision_matrix(self):
        self.assertEqual(contracts.receipt_decision("a" * 32, None), "none")
        other = {"schema": 1, "requestId": "b" * 32, "status": "complete",
                 "size": 1, "sha256": "c" * 64}
        self.assertEqual(contracts.receipt_decision("a" * 32, other), "stale")
        self.assertIsNone(contracts.validate_receipt(b"<xml/>"))

    def test_stage_is_permanent(self):
        self.assertTrue(contracts.stage_is_permanent("sign-failed"))
        self.assertTrue(contracts.stage_is_permanent("notary-rejected"))
        self.assertTrue(contracts.stage_is_permanent("entitlement-audit-failed"))
        self.assertTrue(contracts.stage_is_permanent("bundle-invalid"))
        # refreshable / transient stages must never become permanent failures
        self.assertFalse(contracts.stage_is_permanent("input-http-403"))
        self.assertFalse(contracts.stage_is_permanent("input-sha-mismatch"))
        self.assertFalse(contracts.stage_is_permanent("output-http-403"))
        self.assertFalse(contracts.stage_is_permanent("queue-http-401"))
        self.assertFalse(contracts.stage_is_permanent("deadline-too-close"))
        self.assertFalse(contracts.stage_is_permanent("proof-expired"))

    def test_parse_utc(self):
        self.assertEqual(contracts.parse_utc("2026-01-02T03:04:05Z"),
                         datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        self.assertEqual(contracts.parse_utc("2026-01-02T03:04:05.5+00:00"),
                         datetime(2026, 1, 2, 3, 4, 5, 500000, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            contracts.parse_utc("2026-01-02T03:04:05+02:00")


if __name__ == "__main__":
    unittest.main()
