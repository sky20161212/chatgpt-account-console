"""History integration uses synthetic tasks and performs no network operations."""
from concurrent.futures import Future
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from history_service import HistoryService, HistoryUnavailable


def task(task_id, status="success", **extra):
    value = {"id": task_id, "email": task_id + "@example.test", "status": status,
             "step": "synthetic step", "message": "synthetic message", "created": 10,
             "started": 11, "finished": 12, "password": "private-password",
             "totp_secret": "PRIVATEOLDTOTP", "new_secret": ""}
    value.update(extra)
    return value


class Manager:
    def __init__(self, *tasks):
        self.tasks = {item["id"]: item for item in tasks}
        self.order = list(self.tasks)
        self.lock = threading.Lock()
        self.calls = []

    def _run(self, task_id):
        self.calls.append(task_id)
        with self.lock:
            self.tasks[task_id]["status"] = "success"


class HistoryServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = self.make_service()

    def make_service(self, **kwargs):
        service = HistoryService(self.temp.name, **kwargs)
        self.addCleanup(service.close)
        return service

    def test_real_encryption_and_payload_allowlist_and_redaction(self):
        secret = "NEWPRIVATEBASE32"
        tokens = {"access_token": "private-access-token", "refresh_token": "private-refresh-token",
                  "nested": {"id_token": "private-id-token"}, "password": "private-password"}
        row = task("secret", new_secret=secret, cockpit_json=tokens, new_client_id="private-client",
                   new_refresh_token="private-mail-refresh", _proxy="http://proxy:private@host",
                   message="private-password PRIVATEOLDTOTP NEWPRIVATEBASE32 private-access-token private-client",
                   step="private-refresh-token private-id-token")
        manager = Manager(row)
        self.service.attach("rotate", manager)
        for public in (self.service.get_task("rotate", "secret", include_payload=False),
                       self.service.all_tasks("rotate", include_payload=False)[0],
                       self.service.page("rotate")["tasks"][0]):
            self.assertNotIn("password", public)
            self.assertNotIn("totp_secret", public)
            self.assertNotIn("new_secret", public)
            self.assertNotIn("cockpit_json", public)
        self.assertEqual(self.service.get_task("rotate", "secret")["password"], "private-password")
        record = self.service.store.get("rotate", "secret", include_payload=True)
        plain = self.service.crypto._unprotect(record.pop("payload"))
        payload = json.loads(plain)
        self.assertEqual(payload["new_secret"], secret)
        self.assertNotIn("password", payload["cockpit_json"])
        self.assertEqual(set(payload), {"new_secret", "cockpit_json"})
        for sensitive in ("private-password", "PRIVATEOLDTOTP", "private-client", "private-mail-refresh", "http://proxy"):
            self.assertNotIn(sensitive, plain.decode())
        encoded = json.dumps(record)
        for sensitive in (secret, "private-password", "PRIVATEOLDTOTP", "private-access-token", "private-id-token", "private-refresh-token"):
            self.assertNotIn(sensitive, encoded)
        self.service.flush()
        for path in self.service.root.glob("task-history.sqlite3*"):
            data = path.read_bytes()
            self.assertNotIn(secret.encode(), data)
            self.assertNotIn(b"private-password", data)
            self.assertNotIn(b"private-access-token", data)

    def test_restart_interrupted_and_archive_empty_credentials(self):
        manager = Manager(task("running", "running"), task("done", new_secret="new-value"))
        self.service.attach("rotate", manager)
        self.service.close()
        restarted = self.make_service()
        restored = Manager()
        restarted.attach("rotate", restored)
        self.assertEqual(restored.tasks, {})
        row = restarted.get_task("rotate", "running")
        self.assertEqual(row["status"], "interrupted")
        self.assertTrue(row["needs_confirmation"])
        self.assertFalse(row["can_retry"])
        self.assertEqual(row["password"], "")
        self.assertEqual(row["totp_secret"], "")
        self.assertEqual(restarted.get_task("rotate", "done")["new_secret"], "new-value")
        self.assertEqual(restored.calls, [])

    def test_restore_interrupted_rebind_but_keep_newer_rotate_checkpoint(self):
        rebind = Manager(task("rebind", "running"))
        rotate = Manager(task("rotate", "running"))
        self.service.attach("rebind", rebind)
        self.service.attach("rotate", rotate)
        self.service.close()
        restarted = self.make_service()
        pending = Manager(task("rebind", "awaiting_code", password="", totp_secret=""))
        recovered = Manager(task("rotate", "pending_activation", new_secret="checkpoint-secret"))
        restarted.attach("rebind", pending)
        restarted.attach("rotate", recovered)
        self.assertEqual(pending.tasks["rebind"]["status"], "interrupted")
        self.assertEqual(recovered.tasks["rotate"]["status"], "pending_activation")
        self.assertEqual(restarted.get_task("rotate", "rotate")["new_secret"], "checkpoint-secret")

    def test_pagination_search_stats_and_archive_flags(self):
        self.service.memory_limit = 1
        manager = Manager(task("one", new_secret="result-one"), task("two", "failed"),
                          task("three", cockpit_json={"access_token": "encrypted-token"}))
        self.service.attach("cockpit", manager)
        result = self.service.page("cockpit", page=1, page_size=1, query="example.test")
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["stats"]["success"], 2)
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertEqual(len(result["tasks"]), 1)
        archive = self.service.get_task("cockpit", "one", include_payload=False)
        self.assertTrue(archive["archived"])
        self.assertTrue(archive["has_secret"])
        self.assertFalse(archive["can_retry"])
        self.assertNotIn("new_secret", archive)
        self.assertTrue(self.service.get_task("cockpit", "three", False)["has_result"])
        rows = self.service.all_tasks("cockpit", include_payload=True)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(manager.tasks), 1)
        self.assertEqual(self.service.page("cockpit", query="two")["total"], 1)

    def test_cleanup_guards_live_and_uncertain_and_tombstones_restore(self):
        manager = Manager(task("done", new_secret="exported"), task("active", "running"),
                          task("await", "awaiting_code"), task("pending", "pending_activation"),
                          task("interrupt", "interrupted"), task("stale", "failed"))
        self.service.attach("rotate", manager)
        manager.tasks["stale"]["status"] = "queued"  # retry beats the stale DB summary
        preview = self.service.preview("rotate")
        self.assertEqual(set(preview["ids"]), {"done", "stale"})
        result = self.service.cleanup("rotate", list(manager.tasks))
        self.assertEqual(result["deleted"], 1)
        self.assertNotIn("done", manager.tasks)
        self.assertEqual(manager.tasks["stale"]["status"], "queued")
        self.assertTrue(self.service.store.is_deleted("rotate", "done"))
        self.service.close()
        restarted = self.make_service()
        old_recovery = Manager(task("done", new_secret="exported"))
        restarted.attach("rotate", old_recovery)
        self.assertEqual(old_recovery.tasks, {})
        self.assertIsNone(restarted.get_task("rotate", "done"))

    def test_bounded_terminal_cache_protects_executing_and_queued(self):
        self.service.memory_limit = 2
        terminal = [task(str(index)) for index in range(8)]
        manager = Manager(*terminal, task("queued", "queued"), task("running", "running"),
                          task("await", "awaiting_code"), task("pending", "pending_activation"))
        self.service._executing.add(("logout", "0"))
        self.service.attach("logout", manager)
        self.assertEqual(set(manager.tasks), {"0", "6", "7", "queued", "running", "await", "pending"})
        self.assertEqual(self.service.store.count("logout"), 12)

    def test_cancelled_future_persisted_and_normally_finished_future_ignored(self):
        manager = Manager(task("cancel", "queued"), task("normal", "queued"))
        self.service.attach("logout", manager)
        future = Future()
        future.cancel()
        self.service.after_future(manager, "cancel", future)
        self.assertEqual(self.service.store.get("logout", "cancel")["status"], "cancelled")
        normal = Future()
        normal.set_result(None)
        self.service.after_future(manager, "normal", normal)
        self.assertEqual(manager.tasks["normal"]["status"], "queued")

    def test_run_failure_to_persist_never_executes_and_raises_safe_capture_error(self):
        manager = Manager(task("new", "queued"))
        self.service.attach("logout", manager)
        with patch.object(self.service.store, "upsert", side_effect=OSError("private-password")):
            with self.assertRaises(HistoryUnavailable) as error:
                self.service.capture(manager, "new")
            self.assertNotIn("private-password", str(error.exception))
            manager._run("new")
        self.assertEqual(manager.calls, [])
        self.assertEqual(manager.tasks["new"]["status"], "failed")
        self.assertTrue(self.service.warning)
        self.assertTrue(manager._history_warning)

    def test_end_write_failure_keeps_real_result_and_unpersisted_memory(self):
        self.service.memory_limit = 0
        manager = Manager(task("new", "queued"))
        self.service.attach("logout", manager)
        real = self.service.store.upsert

        def write(kind, task_id, summary, payload):
            if summary["status"] == "success":
                raise OSError("synthetic disk full")
            return real(kind, task_id, summary, payload)

        with patch.object(self.service.store, "upsert", side_effect=write):
            manager._run("new")
        self.assertEqual(manager.calls, ["new"])
        self.assertEqual(manager.tasks["new"]["status"], "success")
        self.assertTrue(self.service.page("logout")["warning"])

    def test_exception_run_finishes_history_and_rethrows(self):
        manager = Manager(task("new", "queued"))

        def failure(task_id):
            raise ValueError("synthetic failure")

        manager._run = failure
        self.service.attach("logout", manager)
        with self.assertRaises(ValueError):
            manager._run("new")
        self.assertEqual(self.service.store.get("logout", "new")["status"], "failed")

    def test_rejected_new_task_removed_without_tombstone_and_retry_restored(self):
        previous = task("retry", "failed")
        manager = Manager(task("new", "queued"), task("retry", "queued"))
        self.service.attach("logout", manager)
        del manager.tasks["new"]
        manager.order.remove("new")
        self.service.rejected(manager, "new", None)
        self.assertIsNone(self.service.store.get("logout", "new"))
        self.assertFalse(self.service.store.is_deleted("logout", "new"))
        manager.tasks["retry"] = previous
        self.service.rejected(manager, "retry", previous)
        self.assertEqual(self.service.store.get("logout", "retry")["status"], "failed")

    def test_bulk_export_spans_database_pages_without_loading_cache(self):
        self.service.memory_limit = 0
        manager = Manager(*(task(f"task-{index}", new_secret=f"new-{index}") for index in range(105)))
        self.service.attach("rotate", manager)
        self.assertEqual(manager.tasks, {})
        self.assertEqual(len(self.service.all_tasks("rotate", include_payload=True)), 105)
        self.assertEqual(manager.tasks, {})
        self.assertEqual(self.service.get_task("rotate", "task-0")["new_secret"], "new-0")

    def test_manual_completion_cannot_be_evicted_before_final_persistence(self):
        self.service.memory_limit = 0
        manager = Manager(task("manual", "awaiting_code"))
        self.service.attach("rebind", manager)
        import app

        def operation():
            manager.tasks["manual"].update(status="success", finished=20)
            self.service._prune("rebind", manager)
            self.assertIn("manual", manager.tasks)
            return True, "done"

        self.assertEqual(app._tracked_manual(manager, "manual", operation), (True, "done"))
        self.assertEqual(self.service.store.get("rebind", "manual")["status"], "success")
        self.service._prune("rebind", manager)
        self.assertNotIn("manual", manager.tasks)

    def test_cancelled_task_cannot_be_evicted_before_final_persistence(self):
        self.service.memory_limit = 0
        manager = Manager(task("cancelled", "queued"))
        self.service.attach("logout", manager)
        cancelled = Future()
        cancelled.cancel()
        capture = self.service.capture

        def before_capture(*args, **kwargs):
            self.service._prune("logout", manager)
            self.assertIn("cancelled", manager.tasks)
            return capture(*args, **kwargs)

        with patch.object(self.service, "capture", side_effect=before_capture):
            self.service.after_future(manager, "cancelled", cancelled)
        self.assertEqual(self.service.store.get("logout", "cancelled")["status"], "cancelled")

    def test_running_marker_is_durable_before_business_function(self):
        manager = Manager(task("new", "queued"))

        def business(task_id):
            self.assertEqual(self.service.store.get("logout", task_id)["status"], "running")
            manager.tasks[task_id]["status"] = "success"

        manager._run = business
        self.service.attach("logout", manager)
        manager._run("new")
        self.assertEqual(self.service.store.get("logout", "new")["status"], "success")

    def test_corrupt_encrypted_payload_refuses_restart_without_replacing_data(self):
        manager = Manager(task("encrypted"))
        self.service.attach("rotate", manager)
        summary = self.service.store.get("rotate", "encrypted")
        self.service.store.upsert("rotate", "encrypted", summary, b"corrupt-encrypted-fixture")
        self.service.close()
        with self.assertRaises(HistoryUnavailable):
            self.make_service()
        with closing(sqlite3.connect(self.service.root / "task-history.sqlite3")) as db:
            payload = db.execute("SELECT payload FROM tasks WHERE kind='rotate' AND id='encrypted'").fetchone()[0]
        self.assertEqual(payload, b"corrupt-encrypted-fixture")

    @unittest.skipIf(os.name == "nt", "Fernet key storage is used on non-Windows hosts")
    def test_missing_fernet_key_is_not_regenerated_for_existing_database(self):
        manager = Manager(task("encrypted"))
        self.service.attach("rotate", manager)
        key = self.service.crypto.root / ".recovery-key"
        self.service.close()
        key.unlink()
        with self.assertRaises(HistoryUnavailable):
            self.make_service()
        self.assertFalse(key.exists())


if __name__ == "__main__":
    unittest.main()
