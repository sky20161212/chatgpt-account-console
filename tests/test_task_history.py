"""SQLite task history durability, cleanup and concurrency regressions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from task_history import STATUSES, TaskHistoryError, TaskHistoryStore


class TaskHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "private-history"
        self.store = TaskHistoryStore(self.root)
        self.addCleanup(lambda: self.store.close())

    def add(self, task_id, status="success", kind="rotate", **summary):
        public = {"status": status, "email": f"{task_id}@example.test",
                  "created": 100, "started": 101, "finished": 102,
                  "step": "done", "message": "synthetic"}
        public.update(summary)
        return self.store.upsert(kind, task_id, public, b"encrypted-fixture")

    def test_reopen_keeps_summary_and_explicit_opaque_payload(self):
        self.assertTrue(self.add("first", has_secret=True, password="never-store-password",
                                 totp_secret="never-store-totp", access_token="never-store-token",
                                 raw_code="never-store-otp"))
        self.assertEqual(self.store.flush()[0], 0)
        self.store.close()
        self.store = TaskHistoryStore(self.root)
        public = self.store.get("rotate", "first")
        self.assertEqual(public["id"], "first")
        self.assertTrue(public["has_secret"])
        self.assertNotIn("payload", public)
        for key in ("password", "totp_secret", "access_token", "raw_code"):
            self.assertNotIn(key, public)
        self.assertEqual(self.store.get("rotate", "first", True)["payload"], b"encrypted-fixture")
        self.assertEqual(self.store.get_summary("rotate", "first"), public)
        self.assertIsNone(self.store.get("rotate", "absent"))
        with closing(sqlite3.connect(self.store.path)) as db:
            summary, payload = db.execute("SELECT summary,payload FROM tasks").fetchone()
        self.assertNotIn("encrypted-fixture", summary)
        self.assertNotIn("never-store", summary)
        self.assertEqual(payload, b"encrypted-fixture")
        self.assertEqual(self.store._connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.store._connection.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_restart_interrupts_only_queued_running_and_leaves_payload_untouched(self):
        for status in STATUSES:
            self.add(status, status=status)
        self.store.close()
        self.store = TaskHistoryStore(self.root)
        self.assertEqual(self.store.mark_interrupted(), 2)
        self.assertEqual(self.store.mark_interrupted(), 0)
        for status in STATUSES:
            row = self.store.get("rotate", status, True)
            if status in ("queued", "running"):
                self.assertEqual(row["status"], "interrupted")
                self.assertEqual(row["interrupted_from_status"], status)
                self.assertTrue(row["needs_confirmation"])
                self.assertIn("待确认", row["message"])
            else:
                self.assertEqual(row["status"], status)
            self.assertEqual(row["payload"], b"encrypted-fixture")

    def test_page_clamps_and_search_is_literal_in_all_searchable_fields(self):
        for index in range(25):
            self.add(f"id-{index}", created=index, status="failed" if index % 2 else "success")
        first = self.store.page("rotate", page_size=10)
        self.assertEqual((first["total"], first["pages"], len(first["tasks"])), (25, 3, 10))
        self.assertEqual(first["tasks"][0]["id"], "id-24")
        last = self.store.page("rotate", page=999, page_size=10)
        self.assertEqual((last["page"], len(last["tasks"])), (3, 5))
        self.assertEqual(self.store.page("empty", page=999)["page"], 1)
        for field in ("email", "new_email", "step", "message"):
            self.add(field, **{field: r"PREFIX%_\'suffix"})
            results = self.store.page("rotate", query=r"%_\'")["tasks"]
            self.assertIn(field, [row["id"] for row in results])
        self.add("id%_\\'")
        self.assertEqual(self.store.count("rotate", query="id%_\\'"), 1)
        self.assertEqual(self.store.count("rotate", query="ID-24@EXAMPLE.TEST"), 1)
        self.assertEqual(self.store.count("rotate", query="' OR 1=1 --"), 0)
        self.assertEqual(self.store.count("rotate", query="%"), 5)

    def test_filtered_counts_stats_and_kind_isolation(self):
        self.add("match-one", "success")
        self.add("match-two", "failed")
        self.add("other", "running")
        self.add("match-one", "failed", kind="logout")
        result = self.store.page("rotate", query="match", status="failed")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["stats"]["total"], 1)
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertEqual(result["stats"]["success"], 0)
        self.assertEqual(result["stats"]["running"], 0)
        self.assertTrue(set(STATUSES) <= set(result["stats"]))
        self.assertEqual(result["all_stats"]["total"], 3)
        self.assertEqual(self.store.count("logout"), 1)

    def test_cleanup_protects_live_and_uncertain_records_and_tombstones_survive_reopen(self):
        for status in STATUSES:
            self.add(status, status=status)
        external = self.root.parent / "independent-recovery.protected"
        external.write_bytes(b"keep independent recovery")
        preview = self.store.cleanup_preview("rotate", limit=2)
        self.assertEqual((preview["count"], preview["total"]), (2, 3))
        self.assertEqual(len(preview["ids"]), 2)
        with self.assertRaises(ValueError):
            self.store.cleanup_preview("rotate", status="interrupted")
        self.assertEqual(self.store.cleanup_preview("rotate", query="success")["ids"], ["success"])
        # Status changed after preview: delete must recheck current state.
        self.add("success", "running")
        self.assertEqual(self.store.delete_completed("rotate", list(STATUSES) + ["failed"]), 2)
        self.assertFalse(self.store.is_deleted("rotate", "success"))
        for status in ("failed", "cancelled"):
            self.assertIsNone(self.store.get("rotate", status, True))
            self.assertTrue(self.store.is_deleted("rotate", status))
            self.assertFalse(self.add(status))
        self.store.close()
        self.store = TaskHistoryStore(self.root)
        self.assertFalse(self.add("failed"))
        self.assertTrue(self.store.is_deleted("rotate", "failed"))
        self.assertEqual(self.store.count("rotate"), len(STATUSES) - 2)
        self.assertTrue(self.add("failed", kind="logout"))
        self.assertEqual(external.read_bytes(), b"keep independent recovery")

    def test_parallel_upserts_reads_and_two_connections_do_not_lose_records(self):
        other = TaskHistoryStore(self.root)
        self.addCleanup(other.close)
        def update(index):
            store = other if index % 2 else self.store
            for revision in range(3):
                store.upsert("rotate", str(index), {"status": "running", "created": index,
                             "message": str(revision)}, b"encrypted")
                self.assertIsNotNone(store.get("rotate", str(index)))
            store.page("rotate", page_size=3)
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(update, range(48)))
        self.assertEqual(self.store.count("rotate"), 48)
        self.assertTrue(all(self.store.get("rotate", str(index))["message"] == "2" for index in range(48)))

    def test_discard_unsubmitted_only_rolls_back_queued_records_without_tombstones(self):
        for status in STATUSES:
            self.add(status, status=status)
        for status in STATUSES:
            self.assertEqual(self.store.discard_unsubmitted("rotate", status), status == "queued")
            self.assertFalse(self.store.is_deleted("rotate", status))
        self.assertIsNone(self.store.get("rotate", "queued"))
        self.assertTrue(self.add("queued", status="queued"))
        self.assertFalse(self.store.discard_unsubmitted("rotate", "absent"))
        with self.assertRaises(ValueError):
            self.store.discard_unsubmitted("rotate", None)

    def test_invalid_filters_metadata_and_cleanup_arguments(self):
        for kwargs in ({"page": 0}, {"page_size": 0}, {"page_size": 101}, {"page": True},
                       {"query": "x" * 201}, {"status": "bogus"}, {"query": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.page("rotate", **kwargs)
        for status in ("bogus", None, []):
            with self.assertRaises(ValueError):
                self.add("bad", status=status)
        for kwargs in ({"payload": "plain"}, {"summary": {"status": "success", "created": float("nan")}},
                       {"summary": {"status": "success", "has_secret": "private-secret"}}):
            params = {"kind": "rotate", "task_id": "bad", "summary": {"status": "success"}, "payload": b"encrypted"}
            params.update(kwargs)
            with self.assertRaises(ValueError):
                self.store.upsert(**params)
        with self.assertRaises(ValueError):
            self.store.get("rotate", "bad", "yes")
        for ids in ("success", ["x"] * 1001, [None]):
            with self.assertRaises(ValueError):
                self.store.delete_completed("rotate", ids)

    def test_corrupt_database_is_refused_without_replacing_original(self):
        self.store.close()
        corrupt = b"deliberately damaged sqlite history"
        self.store.path.write_bytes(corrupt)
        with self.assertRaises(TaskHistoryError):
            TaskHistoryStore(self.root)
        self.assertEqual(self.store.path.read_bytes(), corrupt)

    def test_close_is_idempotent_and_operations_refuse_closed_store(self):
        self.store.close()
        self.store.close()
        with self.assertRaises(TaskHistoryError):
            self.store.count("rotate")

    @unittest.skipIf(os.name == "nt", "POSIX permissions and symlink behavior")
    def test_private_directory_database_wal_and_shm_modes(self):
        self.add("first")
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.store.path) + suffix)
            self.assertTrue(path.exists())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation requires privileges")
    def test_symlink_directory_database_and_auxiliary_files_are_rejected(self):
        linked = self.root.parent / "linked"
        linked.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(TaskHistoryError):
            TaskHistoryStore(linked)
        with self.assertRaises(TaskHistoryError):
            TaskHistoryStore(linked / "child")
        self.store.close()
        target = self.root.parent / "target.sqlite3"
        self.store.path.rename(target)
        self.store.path.symlink_to(target)
        before = target.read_bytes()
        with self.assertRaises(TaskHistoryError):
            TaskHistoryStore(self.root)
        self.assertEqual(target.read_bytes(), before)
        self.store.path.unlink()
        target.rename(self.store.path)
        Path(str(self.store.path) + "-wal").symlink_to(target)
        with self.assertRaises(TaskHistoryError):
            TaskHistoryStore(self.root)


if __name__ == "__main__":
    unittest.main()
