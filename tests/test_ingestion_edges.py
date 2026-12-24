from __future__ import annotations

import os
import socket
import unittest
from unittest.mock import patch

from copilot.ingestion import IntakeError, pinned_destination, validate_file_url


class IngestionEdgeTests(unittest.TestCase):
    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765/claims",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
    )
    @patch(
        "copilot.ingestion.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8765))],
    )
    def test_path_outside_configured_base_is_rejected(self, _dns):
        with self.assertRaises(IntakeError) as raised:
            validate_file_url("http://127.0.0.1:8765/other/bill.pdf")
        self.assertEqual(str(raised.exception), "file_url_path_not_allowlisted")

        accepted = validate_file_url("http://127.0.0.1:8765/claims/CLM001/bill.pdf")
        self.assertTrue(accepted.endswith("/claims/CLM001/bill.pdf"))

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
    )
    def test_userinfo_is_rejected(self):
        with self.assertRaises(IntakeError) as raised:
            validate_file_url("http://user:pass@127.0.0.1:8765/bill.pdf")
        self.assertEqual(str(raised.exception), "file_url_not_allowlisted")

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
    )
    @patch("copilot.ingestion.socket.getaddrinfo", side_effect=OSError("dns down"))
    def test_dns_failure_is_mapped(self, _dns):
        with self.assertRaises(IntakeError) as raised:
            validate_file_url("http://127.0.0.1:8765/bill.pdf")
        self.assertEqual(str(raised.exception), "file_server_dns_failed")

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
    )
    @patch("copilot.ingestion.socket.getaddrinfo", return_value=[])
    def test_empty_dns_answers_are_rejected(self, _dns):
        with self.assertRaises(IntakeError) as raised:
            validate_file_url("http://127.0.0.1:8765/bill.pdf")
        self.assertEqual(str(raised.exception), "file_server_dns_empty")

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://localhost:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "localhost",
        },
    )
    @patch(
        "copilot.ingestion.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 8765))],
    )
    def test_localhost_resolving_to_private_ip_is_rejected(self, _dns):
        with self.assertRaises(IntakeError) as raised:
            validate_file_url("http://localhost:8765/bill.pdf")
        self.assertEqual(str(raised.exception), "file_server_dns_changed")

    @patch.dict(
        os.environ,
        {
            "EVAL_FILE_BASE_URL": "http://127.0.0.1:8765",
            "EVAL_FILE_ALLOWED_HOSTS": "127.0.0.1",
        },
        clear=False,
    )
    @patch(
        "copilot.ingestion.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8765))],
    )
    def test_pinned_destination_without_internal_mapping(self, _dns):
        host, port, ip, path = pinned_destination("http://127.0.0.1:8765/CLM001/a.pdf")
        self.assertEqual((host, port, ip, path), ("127.0.0.1", 8765, "127.0.0.1", "/CLM001/a.pdf"))


if __name__ == "__main__":
    unittest.main()
