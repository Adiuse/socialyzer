#!/usr/bin/env python3
import unittest
from reel_mcp.errors import classify_fetch_failure


class ErrorClassificationTests(unittest.TestCase):
    def check_code(self, raw, expected):
        err = classify_fetch_failure(raw)
        self.assertEqual(err.code, expected, msg=f"{raw!r} -> {err.code}: {err.message}")
        return err

    def test_http_429_is_rate_limited_not_private(self):
        err = self.check_code("HTTP Error 429: Too Many Requests", "rate_limited")
        self.assertIn("does not establish", err.message.lower())
        self.assertNotIn("most likely from a private account", err.message.lower())
        self.assertNotIn("most likely deleted", err.message.lower())

    def test_tls_handshake_timeout_is_distinct(self):
        self.check_code("_ssl.c:984: The handshake operation timed out", "tls_handshake_timeout")

    def test_http_404_is_not_claimed_deleted(self):
        err = self.check_code("HTTP Error 404: Not Found", "http_not_found")
        self.assertIn("does not prove", err.message)

    def test_http_403_is_distinct(self):
        self.check_code("HTTP Error 403: Forbidden", "http_forbidden")

    def test_http_401_is_distinct(self):
        self.check_code("HTTP Error 401: Unauthorized", "authentication_required")

    def test_tls_certificate_error(self):
        self.check_code("certificate verify failed: unable to get local issuer certificate", "tls_certificate_error")

    def test_dns_error(self):
        self.check_code("Temporary failure in name resolution", "dns_error")

    def test_network_unreachable(self):
        self.check_code("[Errno 101] Network is unreachable", "network_unreachable")

    def test_private_account_requires_explicit_evidence(self):
        self.check_code("This account is private", "private_account")

    def test_login_wall_is_distinct(self):
        self.check_code("Login required to view this content", "login_required")

    def test_unknown_error_stays_unknown(self):
        self.check_code("Extractor returned an unexpected response", "fetch_failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
