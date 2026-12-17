"""Offline HTTP admission, persistence failures, and task registration rollback."""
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
from task_pool import TaskGroup, QueueFull


class ServiceLimitsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_path = self.root / "config.json"
        self.config_path.write_text('{"max_parallel":1,"max_total_parallel":1,"max_queued_tasks":2}', encoding="utf-8")
        self.group = TaskGroup(1, 2)
        self.settings = patch.multiple(app, ROOT=self.root, TASK_GROUP=self.group,
            CFG={"_config_path": str(self.config_path), "proxy": "direct", "max_parallel": 1,
                 "max_total_parallel": 1, "max_queued_tasks": 2})
        self.settings.start()
        self.managers = [cls(1) for cls in (app.RebindManager, app.RotateManager, app.CockpitManager, app.LogoutManager)]
        self.executed = []
        for manager in self.managers:
            manager._run = lambda task_id: self.executed.append(task_id)
        handler = type("CapacityFixture", (app.AppHandler,), dict(zip(
            ("manager", "rotate_manager", "cockpit_manager", "logout_manager"), self.managers)))
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.task_group = self.group
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.release = threading.Event()

    def tearDown(self):
        self.release.set()
        self.group.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.settings.stop()
        self.temporary.cleanup()

    def post(self, path, body):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            client.close()

    def occupy_worker(self):
        started = threading.Event()
        self.managers[0].executor.submit(lambda: (started.set(), self.release.wait(5)))
        self.assertTrue(started.wait(2))

    def test_batch_is_rejected_entirely_and_remaining_capacity_still_works(self):
        self.occupy_worker()
        self.managers[0].executor.submit(lambda: None)
        status, headers, body = self.post("/api/rotate/submit_batch", {"tasks": [{}, {}]})
        self.assertEqual(status, 429)
        self.assertEqual(headers["Retry-After"], "5")
        self.assertEqual(body["code"], "queue_full")
        self.assertEqual(self.managers[1].tasks, {})
        self.assertEqual(self.group.snapshot()["reserved"], 0)
        status, _, body = self.post("/api/rotate/submit", {})
        self.assertEqual(status, 200)
        self.assertIn(body["task_id"], self.managers[1].tasks)
        self.assertEqual(self.group.snapshot()["queued"], 2)

    def test_direct_rejected_submission_does_not_leave_phantom_task(self):
        self.occupy_worker()
        for _ in range(2):
            self.managers[0].executor.submit(lambda: None)
        with self.assertRaises(QueueFull):
            self.managers[3].submit({})
        self.assertEqual(self.managers[3].tasks, {})
        self.assertEqual(self.managers[3].order, [])

    def test_worker_start_failure_does_not_leave_phantom_task(self):
        manager = self.managers[3]
        with patch.object(manager.executor, "submit", side_effect=RuntimeError("synthetic-thread-start-failure")):
            with self.assertRaises(RuntimeError):
                manager.submit({})
        self.assertEqual(manager.tasks, {})
        self.assertEqual(manager.order, [])

    def test_rejected_retry_restores_original_failed_record(self):
        self.occupy_worker()
        for _ in range(2):
            self.managers[0].executor.submit(lambda: None)
        manager = self.managers[3]
        record = {"id": "fixture", "status": "failed", "step": "prior-step", "message": "prior-error",
                  "device_count": 7, "raw_code": "prior-code", "started": 1, "finished": 2}
        manager.tasks["fixture"] = dict(record)
        manager.order.append("fixture")
        status, _, _ = self.post("/api/logout/retry", {"task_id": "fixture"})
        self.assertEqual(status, 429)
        self.assertEqual(manager.tasks["fixture"], record)

    def test_retry_batch_saturation_does_not_modify_failed_records(self):
        self.occupy_worker()
        self.managers[0].executor.submit(lambda: None)
        manager = self.managers[3]
        for task_id in ("one", "two"):
            manager.tasks[task_id] = {"id": task_id, "status": "failed", "message": "prior-error"}
            manager.order.append(task_id)
        status, _, _ = self.post("/api/logout/retry", {"all_failed": True})
        self.assertEqual(status, 429)
        self.assertEqual([manager.tasks[task_id]["status"] for task_id in manager.order], ["failed", "failed"])

    def test_shutdown_closes_every_queue_before_waiting_for_running_work(self):
        self.occupy_worker()
        self.post("/api/rotate/submit", {})
        self.post("/api/cockpit/submit", {})
        self.group.shutdown(wait=False, cancel_futures=True)
        status, _, body = self.post("/api/logout/submit", {})
        self.assertEqual(status, 503)
        self.assertEqual(body["code"], "service_stopping")
        self.assertEqual(self.group.snapshot()["queued"], 0)
        self.assertEqual(self.executed, [])
        self.release.set()
        self.group.shutdown()
        self.assertEqual(self.executed, [])
        self.assertEqual(self.managers[3].tasks, {})

    def test_save_failure_keeps_memory_scheduler_and_original_file(self):
        before = self.config_path.read_bytes()
        with patch.object(app, "update_json_object", side_effect=OSError("synthetic-write-failure")):
            status, _, body = self.post("/api/settings", {
                "max_parallel": 2, "max_total_parallel": 2, "max_queued_tasks": 3})
        self.assertEqual(status, 400)
        self.assertIn("当前运行设置未改变", body["error"])
        self.assertEqual(app.CFG["max_parallel"], 1)
        self.assertEqual(self.group.snapshot()["max_running"], 1)
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_successful_save_updates_all_pools_global_limit_and_disk(self):
        status, _, _ = self.post("/api/settings", {
            "max_parallel": 2, "max_total_parallel": 3, "max_queued_tasks": 4})
        self.assertEqual(status, 200)
        self.assertEqual(self.group.snapshot()["max_running"], 3)
        self.assertEqual(self.group.snapshot()["max_queued"], 4)
        self.assertEqual([manager.executor._limit for manager in self.managers], [2] * 4)
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(data["max_total_parallel"], 3)
        self.assertEqual(data["max_queued_tasks"], 4)

    def test_malformed_batch_rejects_before_registering_any_task(self):
        status, _, _ = self.post("/api/rotate/submit_batch", {"tasks": [{}, {"email": 123}]})
        self.assertEqual(status, 400)
        self.assertEqual(self.managers[1].tasks, {})

    def test_config_parse_failure_is_visible_and_original_bytes_are_preserved(self):
        self.config_path.write_bytes(b'{"incomplete":')
        with self.assertRaises(ValueError):
            app.load_config(self.config_path)
        self.assertEqual(self.config_path.read_bytes(), b'{"incomplete":')


if __name__ == "__main__":
    unittest.main()
