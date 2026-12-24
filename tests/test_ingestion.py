import os
import socket
import unittest
from unittest.mock import patch

from copilot.ingestion import IntakeError, pinned_destination, validate_file_url
from copilot.pipeline import extract_facts


class IntakeAllowlistTests(unittest.TestCase):
    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
    )
    def test_local_eval_server_url_is_accepted(self):
        self.assertEqual(
            validate_file_url("http://127.0.0.1:8765/claims/CLM001/bill.pdf"),
            "http://127.0.0.1:8765/claims/CLM001/bill.pdf",
        )

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
    )
    def test_untrusted_origins_and_paths_are_rejected(self):
        for value in (
            "http://example.com/claim.pdf",
            "http://127.0.0.1:8766/claim.pdf",
            "http://127.0.0.1:8765/claim.pdf?redirect=1",
            "https://127.0.0.1:8765/claim.pdf",
        ):
            with self.subTest(value=value), self.assertRaises(IntakeError):
                validate_file_url(value)

    def test_cross_document_name_and_date_conflicts_are_review_findings(self):
        docs = [
            {
                "file_id": "f1",
                "classification": "discharge",
                "pages": [(1, "Patient Name: Rina Patel\nAdmission Date: 01/01/2026")],
            },
            {
                "file_id": "f2",
                "classification": "bill",
                "pages": [(1, "Patient Name: Meena Rao\nAdmission Date: 03/01/2026\nGrand Total: 100")],
            },
        ]
        facts, details, _ = extract_facts(docs, ["h1", "h2"])
        self.assertIn("CONFLICTING_FIELD", facts.evidence_conflicts)
        self.assertIn("NAME_AGE_MISMATCH", facts.reason_codes)
        kinds = {item["kind"] for item in details["cross_document_findings"]}
        self.assertIn("patient_name", kinds)
        self.assertIn("admission_date", kinds)

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
            "EVAL_FILE_INTERNAL_BASE_URL": "http://file-server:8765",
            "EVAL_FILE_INTERNAL_ALLOWED_HOSTS": "file-server",
        },
    )
    @patch(
        "copilot.ingestion.socket.getaddrinfo",
        side_effect=[
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8765))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.20.0.4", 8765))],
        ],
    )
    def test_compose_mapping_pins_to_only_explicit_local_service(self, _dns):
        destination = pinned_destination(
            "http://127.0.0.1:8765/CLM001/bill.pdf"
        )
        self.assertEqual(
            destination,
            ("file-server", 8765, "172.20.0.4", "/CLM001/bill.pdf"),
        )


if __name__ == "__main__":
    unittest.main()
