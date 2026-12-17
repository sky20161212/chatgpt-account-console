"""Offline access-control regressions using a loopback server without account workers."""
import base64
import http.client
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from lan_access import AccessPolicy


class AccessPolicyTests(unittest.TestCase):
    def test_authority_syntax(self):
        policy = AccessPolicy("0.0.0.0", password="synthetic-password-only", allowed_hosts=["nas.home"])
        self.assertTrue(policy.allows_host("nas.home:18000", 8000))
        for authority in ("nas.home:", "nas.home:0", "nas.home:65536", "nas.home\x00", "[nas.home]",
                          "nas.home:80:80", "nas.home/other", "other.invalid", "nas.home,other.invalid"):
            with self.subTest(authority=authority):
                self.assertFalse(policy.allows_host(authority, 8000))

    def test_password_and_secret_file_are_removed_from_worker_environment(self):
        with patch.dict(os.environ, {"CONSOLE_PASSWORD": "fixture-only", "CONSOLE_PASSWORD_FILE": "fixture.txt"}):
            child = app._py_env({"console_password_file": "override.txt", "FIXTURE_MARKER": "present"})
            self.assertEqual(child["FIXTURE_MARKER"], "present")
            self.assertFalse({"CONSOLE_PASSWORD", "CONSOLE_PASSWORD_FILE"} & {key.upper() for key in child})
            self.assertEqual(os.environ["CONSOLE_PASSWORD"], "fixture-only")


class AccessHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.AppHandler)
        cls.server.access_policy = AccessPolicy(password="synthetic-password-only")
        cls.host = f"127.0.0.1:{cls.server.server_port}"
        cls.auth = "Basic " + base64.b64encode(b"admin:synthetic-password-only").decode("ascii")
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 3)
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def post_headers(self, headers):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.putrequest("POST", "/fixture", skip_host=True)
            for name, value in headers:
                client.putheader(name, value)
            client.endheaders()
            response = client.getresponse()
            response.read()
            self.assertTrue(response.will_close)
            return response.status
        finally:
            client.close()

    def test_authentication_precedes_body_read(self):
        fields = [("Host", self.host), ("Content-Type", "application/json"), ("Content-Length", "4194304")]
        self.assertEqual(self.post_headers(fields), 401)
        self.assertEqual(self.post_headers(fields + [("Authorization", "Basic !!!")]), 401)
        self.assertEqual(self.post_headers(fields + [("Authorization", self.auth)] * 2), 401)

    def test_origin_and_host_must_be_unambiguous(self):
        fields = [("Host", self.host), ("Authorization", self.auth), ("Content-Type", "application/json")]
        for extra in ([("Host", self.host)], [("Origin", "")], [("Origin", "https://external.invalid")],
                      [("Origin", f"http://{self.host}"), ("Origin", "https://external.invalid")],
                      [("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")]):
            with self.subTest(extra=extra):
                self.assertEqual(self.post_headers(fields + extra), 403)
        self.assertEqual(self.post_headers(fields + [("Origin", f"http://{self.host}")]), 404)

    def test_body_framing(self):
        fields = [("Host", self.host), ("Authorization", self.auth), ("Content-Type", "application/json")]
        for extra in ([("Content-Length", "0")] * 2, [("Content-Length", "-1")],
                      [("Content-Length", "4194305")], [("Transfer-Encoding", "chunked")]):
            with self.subTest(extra=extra):
                self.assertEqual(self.post_headers(fields + extra), 400)


if __name__ == "__main__":
    unittest.main()
