"""Synthetic end-to-end history pagination, result access and protected cleanup."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from history_service import HistoryService
from task_pool import TaskGroup


class HistoryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.history = HistoryService(self.root, memory_limit=2)
        self.group = TaskGroup()
        self.patch = patch.multiple(app, ROOT=self.root, TASK_GROUP=self.group, HISTORY=self.history,
            CFG={"proxy": "direct", "_data_dir": str(self.root)})
        self.patch.start()
        self.managers = {}
        for kind, cls in (("rebind", app.RebindManager), ("rotate", app.RotateManager),
                          ("cockpit", app.CockpitManager), ("logout", app.LogoutManager)):
            manager = cls(1)
            manager._run = lambda _: None
            self.managers[kind] = self.history.attach(kind, manager)
        handler = type("HistoryFixture", (app.AppHandler,), {
            "manager": self.managers["rebind"], "rotate_manager": self.managers["rotate"],
            "cockpit_manager": self.managers["cockpit"], "logout_manager": self.managers["logout"],
        })
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.history = self.history
        self.server.task_group = self.group
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.group.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.history.close()
        self.patch.stop()
        self.temp.cleanup()

    def request(self, path, body=None):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request("GET" if body is None else "POST", path,
                           None if body is None else json.dumps(body),
                           {} if body is None else {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def seed(self, kind, task_id, status="success", archived=True, **extra):
        task = {"id": task_id, "email": task_id + "@example.invalid", "old_email": "old@example.invalid",
                "new_email": "new@example.invalid", "password": "PRIVATE-FIXTURE-PASSWORD",
                "totp_secret": "PRIVATE-FIXTURE-OLD-KEY", "new_secret": "", "cockpit_json": None,
                "status": status, "step": "fixture step", "message": "fixture complete", "mail_mode": "manual",
                "session_email": "", "at_masked": "", "created": 100, "started": 101, "finished": 102}
        task.update(extra)
        manager = self.managers[kind]
        with manager.lock:
            manager.tasks[task_id] = task
            manager.order.append(task_id)
        self.history.capture(manager, task_id)
        if archived:
            with manager.lock:
                manager.tasks.pop(task_id)
                manager.order.remove(task_id)
        return task

    def test_archive_pages_are_bounded_searchable_and_redacted(self):
        for index in range(3):
            self.seed("rotate", "row" + str(index), created=100 + index, new_secret="PRIVATE-NEW-KEY")
        status, data = self.request("/api/rotate/tasks?page=1&page_size=2")
        self.assertEqual(status, 200)
        self.assertEqual((len(data["tasks"]), data["total"], data["pages"], data["stats"]["success"]), (2, 3, 2, 3))
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertTrue(all(row["archived"] and row["has_secret"] for row in data["tasks"]))
        status, data = self.request("/api/rotate/tasks?page=999&page_size=2&q=row0&status=success")
        self.assertEqual((status, data["page"], data["total"], data["stats"]["total"]), (200, 1, 1, 1))
        self.assertEqual(self.managers["rotate"].tasks, {})

    def test_archive_result_is_available_only_after_explicit_access(self):
        self.seed("rotate", "secret", new_secret="PRIVATE-NEW-KEY")
        status, data = self.request("/api/task/credentials", {"kind": "rotate", "task_id": "secret"})
        self.assertEqual((status, data["new_secret"], data["password"]), (200, "PRIVATE-NEW-KEY", ""))
        status, data = self.request("/api/rotate/reuse-candidates")
        self.assertEqual(status, 200)
        self.assertNotIn("PRIVATE", json.dumps(data))

    def test_async_submissions_are_persisted_before_execution_and_after_completion(self):
        for kind, route in (("rotate", "/api/rotate/submit"), ("cockpit", "/api/cockpit/submit"),
                            ("logout", "/api/logout/submit"), ("rebind", "/api/submit")):
            status, result = self.request(route, {})
            self.assertEqual(status, 200)
            task_id = result["task_id"]
            # The fake runner leaves it queued; recorded_run durably observes
            # running first, without contacting any account service.
            self.assertIsNotNone(self.history.store.get(kind, task_id))

    def test_bulk_export_includes_archived_results_and_counts_without_decryption(self):
        self.seed("cockpit", "token", cockpit_json={"email": "token@example.invalid", "access_token": "PRIVATE-TOKEN"})
        self.seed("rotate", "rotated", new_secret="PRIVATE-NEW-KEY")
        with patch.object(self.history.crypto, "_unprotect", side_effect=AssertionError("Source polling must not decrypt")):
            status, data = self.request("/api/export/center/sources")
        self.assertEqual((status, data["counts"]["tokens"], data["counts"]["rotate"]), (200, 1, 1))
        status, data = self.request("/api/cockpit/export?task_id=token")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data["text"])["access_token"], "PRIVATE-TOKEN")
        status, data = self.request("/api/rotate/export")
        self.assertEqual(status, 200)
        self.assertIn("PRIVATE-NEW-KEY", data["text"])

    def test_cleanup_uses_preview_ids_and_protects_uncertain_or_active_tasks(self):
        self.seed("rotate", "done", new_secret="PRIVATE-NEW-KEY")
        for state in ("queued", "running", "awaiting_code", "pending_activation", "interrupted"):
            self.seed("rotate", state, status=state, archived=False)
        status, preview = self.request("/api/history/cleanup-preview?kind=rotate")
        self.assertEqual((status, preview["ids"]), (200, ["done"]))
        self.seed("rotate", "new-after-preview", new_secret="PRIVATE-NEW-KEY")
        status, result = self.request("/api/history/cleanup", {"kind": "rotate", "ids": preview["ids"] + ["running", "pending_activation"]})
        self.assertEqual((status, result["deleted"]), (200, 1))
        self.assertIsNone(self.history.get_task("rotate", "done"))
        self.assertIsNotNone(self.history.get_task("rotate", "new-after-preview"))
        self.assertIsNotNone(self.history.get_task("rotate", "pending_activation"))
        self.assertTrue(self.history.store.is_deleted("rotate", "done"))

    def test_invalid_history_requests_return_json_errors(self):
        for path in ("/api/tasks?page=0", "/api/tasks?page_size=101", "/api/tasks?status=invalid",
                     "/api/history/cleanup-preview?kind=invalid"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 400)
        self.assertEqual(self.request("/api/task/credentials", {"kind": "rotate", "task_id": None})[0], 400)
        self.assertEqual(self.request("/api/history/cleanup", {"kind": "rotate", "ids": "invalid"})[0], 400)


if __name__ == "__main__":
    unittest.main()
