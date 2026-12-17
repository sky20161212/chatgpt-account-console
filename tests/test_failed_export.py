"""Failed-account export uses synthetic input and never contacts an upstream service."""
import http.client
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from history_service import HistoryService
from lan_access import AccessPolicy


class Manager:
    def __init__(self):
        self.tasks, self.order = {}, []
        self.lock = threading.RLock()
        self.breaker = type("Breaker", (), {"open": False})()
        self.recovery_warning = ""

    def _run(self, _):
        raise AssertionError("Tests must not execute account operations")

    def list_tasks(self):
        with self.lock:
            return [dict(task) for task in self.tasks.values()]


class FailedExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.history = HistoryService(self.root, memory_limit=2)
        self.addCleanup(self.history.close)
        self.managers = {kind: self.history.attach(kind, Manager())
                         for kind in ("rebind", "rotate", "cockpit", "logout")}

    def seed(self, task_id, kind="rotate", archived=False, **extra):
        task = {"id": task_id, "email": task_id + "@example.invalid", "old_email": "old@example.invalid",
                "status": "failed", "password": " fixture password ", "totp_secret": "JBSWY3DPEHPK3PXP",
                "created": 10, "started": 11, "finished": 12, "message": "Login failed", "step": "failed"}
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

    def test_all_queues_use_original_input_and_never_public_credentials(self):
        for kind in self.managers:
            self.seed("sample", kind, archived=True)
            exported = self.history.prepare_failed_export(kind)
            email = "old@example.invalid" if kind == "rebind" else "sample@example.invalid"
            self.assertEqual(exported["text"], email + "---- fixture password ----JBSWY3DPEHPK3PXP\n")
            self.assertEqual((exported["count"], exported["skipped_count"]), (1, 0))
            public = self.history.page(kind)
            self.assertNotIn("fixture password", json.dumps(public))
            self.assertNotIn("JBSWY3DPEHPK3PXP", json.dumps(public))
            archived = self.history.get_task(kind, "sample")
            self.assertEqual((archived["password"], archived["totp_secret"]), ("", ""))
            self.assertNotIn("failed_account", archived)
        self.history.flush()
        for file in self.history.root.glob("task-history.sqlite3*"):
            self.assertNotIn(b"fixture password", file.read_bytes())
            self.assertNotIn(b"JBSWY3DPEHPK3PXP", file.read_bytes())

    def test_deduplicates_complete_lines_and_keeps_incomplete_or_unsafe_rows(self):
        self.seed("one", email="same@example.invalid")
        self.seed("two", email="same@example.invalid")
        self.seed("missing", password="")
        self.seed("newline", password="line\nbreak")
        self.seed("delimiter", password="x----y")
        self.seed("success", status="success")
        self.seed("pending", status="pending_activation")
        self.seed("checkpoint", new_secret="uncertain-new-key")
        self.history._prune("rotate", self.managers["rotate"])
        result = self.history.prepare_failed_export("rotate")
        self.assertEqual((result["count"], result["duplicate_count"], result["skipped_count"]), (1, 1, 4))
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 8)
        self.assertEqual(self.history.dismiss_failed_export(result["export_id"])["hidden"], 2)
        visible = self.history.page("rotate", include_exported=False)
        self.assertEqual(visible["total"], 6)
        self.assertEqual(visible["stats"]["failed"], 4)
        self.assertEqual(self.history.page("rotate", include_exported=True)["total"], 8)

    def test_hidden_records_survive_restart_and_can_be_exported_again(self):
        self.seed("one", archived=True)
        prepared = self.history.prepare_failed_export("rotate")
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 1)
        self.history.dismiss_failed_export(prepared["export_id"])
        self.history.close()
        reopened = HistoryService(self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.page("rotate", include_exported=False)["total"], 0)
        self.assertTrue(reopened.page("rotate", include_exported=True)["tasks"][0]["failed_exported"])
        self.assertEqual(reopened.prepare_failed_export("rotate")["count"], 0)
        self.assertEqual(reopened.prepare_failed_export("rotate", include_exported=True)["text"], prepared["text"])

    def test_ambiguous_separator_boundary_keeps_the_original_record_visible(self):
        self.seed("ambiguous", password="original-password-")
        result = self.history.prepare_failed_export("rotate")
        self.assertEqual((result["count"], result["skipped_count"]), (0, 1))
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 1)

    def test_precise_snapshot_does_not_hide_retried_changed_or_new_failures(self):
        changed = self.seed("changed")
        retried = self.seed("retried")
        self.seed("unchanged")
        result = self.history.prepare_failed_export("rotate")
        changed["password"] = "different-password"
        retried["status"] = "running"
        self.seed("new-after-export")
        self.assertEqual(self.history.dismiss_failed_export(result["export_id"])["hidden"], 1)
        visible = self.history.page("rotate", include_exported=False)
        self.assertEqual({row["id"] for row in visible["tasks"]}, {"changed", "retried", "new-after-export"})

    def test_same_capture_stays_hidden_but_changed_capture_is_visible(self):
        task = self.seed("same")
        result = self.history.prepare_failed_export("rotate")
        self.history.dismiss_failed_export(result["export_id"])
        self.history.capture(self.managers["rotate"], "same")
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 0)
        task["message"] = "a new failure"
        self.history.capture(self.managers["rotate"], "same")
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 1)

    def test_cross_page_archive_and_search(self):
        for number in range(105):
            self.seed(f"row{number}", archived=True, created=number)
        result = self.history.prepare_failed_export("rotate", query="row")
        self.assertEqual(result["count"], 105)
        self.history.dismiss_failed_export(result["export_id"])
        self.seed("new-one", archived=True)
        remaining = self.history.page("rotate", page=5, page_size=20, include_exported=False)
        self.assertEqual((remaining["total"], remaining["page"], remaining["pages"]), (1, 1, 1))
        self.assertEqual(self.history.prepare_failed_export("rotate", query="row1", include_exported=True)["count"], 16)

    def test_receipts_expire_and_old_missing_credentials_are_reported(self):
        self.seed("old", archived=True, password="")
        result = self.history.prepare_failed_export("rotate")
        self.assertEqual((result["count"], result["skipped_count"], result["export_id"]), (0, 1, ""))
        self.seed("new", archived=True)
        result = self.history.prepare_failed_export("rotate")
        with patch("history_service.time.monotonic", return_value=10 ** 20):
            with self.assertRaises(ValueError):
                self.history.dismiss_failed_export(result["export_id"])
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 2)

    def test_schema_addition_opens_prior_v1_database(self):
        self.seed("old-schema", archived=True)
        self.history.close()
        with closing(sqlite3.connect(self.history.store.path)) as connection, connection:
            connection.execute("DROP TABLE failed_export_marks")
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
        reopened = HistoryService(self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.prepare_failed_export("rotate")["count"], 1)

    def test_old_writer_and_same_id_retry_invalidate_snapshot_mark(self):
        self.seed("changed", archived=True)
        prepared = self.history.prepare_failed_export("rotate")
        # Simulate a second, older process writing without knowledge of markers.
        with closing(sqlite3.connect(self.history.store.path)) as connection, connection:
            summary = json.loads(connection.execute("SELECT summary FROM tasks WHERE id='changed'").fetchone()[0])
            summary["message"] = "different failure"
            connection.execute("UPDATE tasks SET summary=? WHERE id='changed'", (json.dumps(summary),))
        self.assertEqual(self.history.dismiss_failed_export(prepared["export_id"])["hidden"], 0)
        prepared = self.history.prepare_failed_export("rotate")
        self.history.dismiss_failed_export(prepared["export_id"])
        with closing(sqlite3.connect(self.history.store.path)) as connection, connection:
            summary["finished"] += 1
            connection.execute("UPDATE tasks SET summary=? WHERE id='changed'", (json.dumps(summary),))
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 1)

    def test_active_execution_and_expired_receipts_cannot_clear_a_record(self):
        self.seed("finishing")
        self.history._executing.add(("rotate", "finishing"))
        self.assertEqual(self.history.prepare_failed_export("rotate")["count"], 0)
        self.history._executing.clear()
        prepared = self.history.prepare_failed_export("rotate")
        self.history._executing.add(("rotate", "finishing"))
        self.assertEqual(self.history.dismiss_failed_export(prepared["export_id"])["hidden"], 0)
        self.assertEqual(self.history.page("rotate", include_exported=False)["total"], 1)

    def test_http_access_controls_and_default_hidden_pagination(self):
        self.seed("one", archived=True)
        handler = type("FailedExportFixture", (app.AppHandler,), {"rotate_manager": self.managers["rotate"]})
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.history = self.history
        server.access_policy = AccessPolicy()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            def request(path, body=None, headers=None, headers_only=False):
                client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    encoded = None if body is None else json.dumps(body)
                    fields = dict(headers or ({"Content-Type": "application/json"} if body is not None else {}))
                    if headers_only:
                        fields["Content-Length"] = str(len(encoded.encode("utf-8")))
                    client.request("GET" if body is None else "POST", path,
                                   None if headers_only else encoded, fields)
                    response = client.getresponse()
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    return response.status, json.loads(response.read())
                finally:
                    client.close()
            status, prepared = request("/api/failed-accounts/export", {"kind": "rotate", "q": "one"})
            self.assertEqual((status, prepared["count"]), (200, 1))
            self.assertEqual(request("/api/rotate/tasks")[1]["total"], 1)
            self.assertEqual(request("/api/failed-accounts/dismiss", {"export_id": prepared["export_id"]})[1]["hidden"], 1)
            self.assertEqual(request("/api/rotate/tasks")[1]["total"], 0)
            self.assertEqual(request("/api/rotate/tasks?show_exported=1")[1]["total"], 1)
            self.assertEqual(request("/api/rotate/tasks?show_exported=bad")[0], 400)
            for body in ({}, {"kind": []}, {"kind": "rotate", "q": []}, {"kind": "rotate", "include_exported": 1}):
                self.assertEqual(request("/api/failed-accounts/export", body)[0], 400)
            for headers, expected in (({"Content-Type": "text/plain"}, 415),
                                      ({"Content-Type": "application/json", "Origin": "https://external.invalid"}, 403),
                                      ({"Content-Type": "application/json", "Host": "external.invalid"}, 403)):
                self.assertEqual(request("/api/failed-accounts/export", {"kind": "rotate"}, headers, headers_only=True)[0], expected)
            server.access_policy = AccessPolicy(password="synthetic-console-only")
            self.assertEqual(request("/api/failed-accounts/export", {"kind": "rotate"}, headers_only=True)[0], 401)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(3)


if __name__ == "__main__":
    unittest.main()
