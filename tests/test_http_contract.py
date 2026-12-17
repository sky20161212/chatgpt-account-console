"""Local HTTP contracts: no upstream services or real account data."""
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


class PortTests(unittest.TestCase):
    def test_directory_lock_excludes_second_instance_and_releases(self):
        with tempfile.TemporaryDirectory() as root:
            with app.RuntimeDirectoryLock(root):
                with self.assertRaises(RuntimeError):
                    with app.RuntimeDirectoryLock(root):
                        self.fail("Second instance acquired the same directory")
            with app.RuntimeDirectoryLock(root):
                pass

    def test_port_types_and_bounds(self):
        for value, expected in ((None, 8000), ("", 8000), (8000, 8000), (" +18001 ", 18001), (65535, 65535)):
            self.assertEqual(app.validate_port(value), expected)
        for value in (True, False, 0, 65536, -1, 1.5, " ", "1e4", "１２３", [], {}, "8_000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.validate_port(value)

    def test_config_accepts_bom_and_rejects_invalid_port(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "config.json"
            path.write_text('{"port": "18001"}', encoding="utf-8-sig")
            self.assertEqual(app.load_config(path)["port"], 18001)
            path.write_text('{"port": false}', encoding="utf-8")
            with self.assertRaises(ValueError):
                app.load_config(path)


class CredentialHttpTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        env = patch.multiple(app, ROOT=Path(root.name), CFG={"proxy": "direct"})
        env.start()
        self.addCleanup(env.stop)
        self.rotate = app.RotateManager(1)
        self.addCleanup(self.rotate.executor.shutdown)
        self.rotate.tasks["a" * 12] = {
            "id": "a" * 12, "email": "test@example.invalid", "password": "synthetic-password",
            "new_secret": "SYNTHETIC-NEW-KEY", "status": "success", "step": "success",
            "message": "done", "created": 0, "started": 0, "finished": 1,
        }
        self.rotate.order.append("a" * 12)
        handler = type("FixtureHandler", (app.AppHandler,), {
            "rotate_manager": self.rotate, "log_message": lambda *args: None,
            "manager": SimpleNamespace(list_tasks=lambda **kwargs: [], breaker=SimpleNamespace(open=False)),
        })
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, path, method="GET", payload=None, headers=None):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(method, path, body=json.dumps(payload) if payload is not None else None,
                           headers=headers or {})
            response = client.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            client.close()

    def test_poll_redacted_and_explicit_copy_preserved(self):
        status, headers, payload = self.request("/api/rotate/tasks")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("SYNTHETIC-NEW-KEY", json.dumps(payload))
        self.assertNotIn("synthetic-password", json.dumps(payload))
        status, _, payload = self.request("/api/task/credentials", "POST",
            {"kind": "rotate", "task_id": "a" * 12}, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["new_secret"], "SYNTHETIC-NEW-KEY")
        status, _, exported = self.request("/api/rotate/export")
        self.assertEqual(status, 200)
        self.assertIn("SYNTHETIC-NEW-KEY", exported["text"])

    def test_external_origin_and_non_json_cannot_copy(self):
        body = {"kind": "rotate", "task_id": "a" * 12}
        status, _, _ = self.request("/api/task/credentials", "POST", body,
            {"Content-Type": "application/json", "Origin": "https://external.invalid"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("/api/task/credentials", "POST", body,
            {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_failed_task_does_not_expose_credentials(self):
        self.rotate.tasks["a" * 12]["status"] = "failed"
        status, _, _ = self.request("/api/task/credentials", "POST",
            {"kind": "rotate", "task_id": "a" * 12}, {"Content-Type": "application/json"})
        self.assertEqual(status, 404)

    def test_nonlocal_host_cannot_read_exports(self):
        status, _, payload = self.request("/api/rotate/export", headers={"Host": "external.invalid"})
        self.assertEqual(status, 403)
        self.assertNotIn("SYNTHETIC-NEW-KEY", json.dumps(payload))

    def test_brand_icon_has_svg_type_and_preserves_host_protection(self):
        icon = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48"/>'
        assets = app.ROOT / "assets"
        assets.mkdir()
        (assets / "app.svg").write_bytes(icon)
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request("GET", "/assets/app.svg")
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "image/svg+xml; charset=utf-8")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.read(), icon)
        finally:
            client.close()
        self.assertEqual(self.request("/assets/app.svg", headers={"Host": "external.invalid"})[0], 403)
        self.assertEqual(self.request("/assets/../config.json")[0], 404)


if __name__ == "__main__":
    unittest.main()
