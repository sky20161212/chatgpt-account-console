"""Offline TOTP contracts using RFC fixtures and synthetic task history."""
import base64
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from history_service import HistoryService
from lan_access import AccessPolicy


RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
FIXTURE_PASSWORD = "fixture-login-password"


class TOTPHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        environment = patch.multiple(app, ROOT=root, HISTORY=None, TASK_GROUP=None,
                                     CFG={"proxy": "direct", "_data_dir": str(root)})
        environment.start()
        cls.addClassCleanup(environment.stop)
        history = HistoryService(root)
        cls.addClassCleanup(history.close)
        manager = history.attach("rotate", app.RotateManager(1))
        cls.addClassCleanup(manager.executor.shutdown)
        for task_id, status, secret, archived in (
            ("live", "success", RFC_SECRET, False),
            ("archived", "success", RFC_SECRET, True),
            ("pending", "pending_activation", RFC_SECRET, False),
            ("pending-history", "pending_activation", RFC_SECRET, True),
            ("failed", "failed", RFC_SECRET, True),
            ("no-secret", "success", "", True),
            ("invalid-secret", "success", "invalid-key-fixture", True),
        ):
            task = {"id": task_id, "status": status, "email": f"{task_id}@example.invalid",
                    "new_secret": secret, "password": FIXTURE_PASSWORD, "created": 1, "finished": 2}
            with manager.lock:
                manager.tasks[task_id] = task
                manager.order.append(task_id)
            history.capture(manager, task_id)
            if archived:
                with manager.lock:
                    manager.tasks.pop(task_id)
                    manager.order.remove(task_id)
        handler = type("TOTPFixtureHandler", (app.AppHandler,), {"rotate_manager": manager})
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server.history = history
        cls.server.access_policy = AccessPolicy(password="fixture-console-password")
        cls.host = f"127.0.0.1:{cls.server.server_port}"
        cls.auth = "Basic " + base64.b64encode(b"admin:fixture-console-password").decode("ascii")
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 3)
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, payload=None, *, raw=None, headers=None, at=59.0, method="POST", headers_only=False):
        request_headers = {"Authorization": self.auth, "Content-Type": "application/json"}
        request_headers.update(headers or {})
        body = json.dumps(payload) if raw is None else raw
        if headers_only:
            # Rejected headers must be answered before a body is sent. Sending
            # into the closed Windows socket can race its rejection with a RST.
            request_headers["Content-Length"] = str(len(body.encode("utf-8") if isinstance(body, str) else body))
        with patch.object(app, "time", SimpleNamespace(time=lambda: at)):
            client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
            try:
                client.request(method, "/api/totp", None if method == "GET" or headers_only else body, request_headers)
                response = client.getresponse()
                return response.status, dict(response.getheaders()), json.loads(response.read())
            finally:
                client.close()

    def test_rfc6238_sha1_vectors_as_six_digits(self):
        for stamp, code in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
                            (1234567890, "005924"), (2000000000, "279037"), (20000000000, "353130")):
            with self.subTest(stamp=stamp):
                status, headers, body = self.request({"secret": RFC_SECRET}, at=float(stamp))
                self.assertEqual(status, 200)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(body, {"code": code, "server_time": float(stamp), "label": "",
                                        "valid_until": (stamp // 30 + 1) * 30, "digits": 6, "period": 30})
                self.assertIsInstance(body["server_time"], float)

    def test_boundary_and_base32_normalization(self):
        uri = "otpauth://totp/Test%3Aalice?secret=" + RFC_SECRET + "&issuer=Test&algorithm=sha1&digits=6&period=30"
        status, _, before = self.request({"secret": uri}, at=59.999)
        self.assertEqual((status, before["code"], before["valid_until"], before["label"]), (200, "287082", 60, ""))
        grouped = " - ".join(RFC_SECRET[index:index + 4].lower() for index in range(0, len(RFC_SECRET), 4))
        status, _, after = self.request({"secret": f"  {grouped}\n"}, at=60.0)
        self.assertEqual((status, after["server_time"], after["valid_until"]), (200, 60.0, 90))
        self.assertNotEqual(after["code"], before["code"])
        status, _, default_uri = self.request({"secret": "otpauth://totp/Test?secret=" + RFC_SECRET})
        self.assertEqual((status, default_uri["code"]), (200, "287082"))

    def test_uri_options_cannot_silently_change_totp(self):
        base_uri = "otpauth://totp/Test?secret=" + RFC_SECRET
        for uri in (base_uri.replace("//totp", "//hotp") + "&counter=1", base_uri + "&algorithm=SHA256",
                    base_uri + "&ALGORITHM=SHA512", base_uri + "&digits=8", base_uri + "&period=60",
                    base_uri + "&period=", base_uri + "&counter=1", base_uri + "&secret=" + RFC_SECRET,
                    base_uri + "&SECRET=" + RFC_SECRET, "otpauth://totp/Test?issuer=Test",
                    "otpauth://[invalid?secret=" + RFC_SECRET, base_uri + "&issuer=%FF"):
            with self.subTest(uri=uri):
                status, _, body = self.request({"secret": uri})
                self.assertEqual(status, 400)
                self.assertNotIn(RFC_SECRET, json.dumps(body))

    def test_invalid_requests_and_bounds(self):
        task = {"kind": "rotate", "task_id": "live"}
        for payload in ({}, [], None, "not-an-object", {"secret": ""}, {"secret": []}, {"secret": True},
                        {"secret": "00000000"}, {"secret": "ſſſſſſſſ"}, {"secret": "A" * 2049},
                        {"secret": RFC_SECRET, **task}, {"secret": RFC_SECRET, "extra": "field"},
                        {"kind": "rebind", "task_id": "live"}, {"kind": [], "task_id": "live"},
                        {**task, "task_id": None}, {**task, "task_id": "a" * 129},
                        {**task, "task_id": "a\x00"}, {**task, "task_id": "\ud800"}):
            with self.subTest(payload=payload):
                status, headers, body = self.request(payload)
                self.assertEqual(status, 400)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(set(body), {"error"})
                self.assertNotIn(RFC_SECRET, json.dumps(body))

        for raw in (b"", b"{broken", b"\xff", b'{"secret":"ONE","secret":"TWO"}', b" " * 32769,
                    b"[" * 10000 + b"]" * 10000):
            with self.subTest(raw_length=len(raw)):
                self.assertEqual(self.request(raw=raw)[0], 400)

    def test_task_results_use_only_successful_new_secrets(self):
        for task_id in ("live", "archived"):
            with self.subTest(task_id=task_id):
                status, _, body = self.request({"kind": "rotate", "task_id": task_id})
                self.assertEqual((status, body["code"], body["label"]), (200, "287082", f"{task_id}@example.invalid"))
                self.assertEqual(set(body), {"code", "period", "digits", "server_time", "valid_until", "label"})
                self.assertNotIn(RFC_SECRET, json.dumps(body))
                self.assertNotIn(FIXTURE_PASSWORD, json.dumps(body))
        for task_id in ("pending", "pending-history", "failed", "no-secret", "invalid-secret", "missing"):
            with self.subTest(task_id=task_id):
                status, _, body = self.request({"kind": "rotate", "task_id": task_id})
                self.assertEqual(status, 404)
                self.assertEqual(set(body), {"error"})
                for sensitive in (RFC_SECRET, FIXTURE_PASSWORD, task_id, "invalid-key-fixture"):
                    self.assertNotIn(sensitive, json.dumps(body))

    def test_live_task_is_available_without_history(self):
        with patch.object(self.server, "history", None):
            status, _, body = self.request({"kind": "rotate", "task_id": "live"})
        self.assertEqual((status, body["code"], body["label"]), (200, "287082", "live@example.invalid"))

    def test_totp_requires_existing_request_controls(self):
        payload = {"secret": RFC_SECRET}
        for headers, expected in (({"Authorization": ""}, 401), ({"Host": "external.invalid"}, 403),
                                  ({"Origin": "https://external.invalid"}, 403),
                                  ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Content-Type": "text/plain"}, 415)):
            with self.subTest(headers=headers):
                status, response_headers, body = self.request(payload, headers=headers, headers_only=True)
                self.assertEqual(status, expected)
                self.assertEqual(response_headers["Cache-Control"], "no-store")
                self.assertNotIn(RFC_SECRET, json.dumps(body))
        self.assertEqual(self.request(payload, headers={"Origin": f"http://{self.host}",
                                                       "Content-Type": "application/json; charset=utf-8"})[0], 200)
        self.assertEqual(self.request(payload, method="GET")[0], 404)


if __name__ == "__main__":
    unittest.main()
