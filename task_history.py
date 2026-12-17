"""Private SQLite task history with opaque, caller-encrypted payloads.

Only public, allowlisted summary fields are stored as JSON. Callers must redact
messages and encrypt payload bytes before passing them here. No credentials or
encryption keys are handled by this module. Importable and usable as a CLI:
``python task_history.py DIRECTORY --kind rotate --page 1 --query example``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time


STATUSES = ("queued", "running", "awaiting_code", "pending_activation",
            "interrupted", "success", "failed", "cancelled")
TERMINAL_STATUSES = ("success", "failed", "cancelled")
SUMMARY_FIELDS = frozenset({
    "email", "old_email", "new_email", "status", "step", "message",
    "created", "started", "finished", "mail_mode", "has_credentials",
    "has_secret", "has_json", "session_email", "at_masked", "device_count",
    "account_id", "recovery_warning", "interrupted_from_status",
    "needs_confirmation",
})
_BOOLEAN_FIELDS = {"has_credentials", "has_secret", "has_json", "needs_confirmation"}
_UNSET = object()


class TaskHistoryError(RuntimeError):
    """History cannot safely be opened or used; existing files are preserved."""


def _identity(kind, task_id=_UNSET):
    if not isinstance(kind, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", kind):
        raise ValueError("Invalid task kind")
    if task_id is not _UNSET and (not isinstance(task_id, str) or not task_id
                               or len(task_id) > 128 or "\0" in task_id):
        raise ValueError("Invalid task id")


def _integer(value, name, minimum, maximum=None):
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}")
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    if not isinstance(value, int) or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"Invalid {name}")
    return value


class TaskHistoryStore:
    """Durable, serialized SQLite access. No automatic expiration or cleanup."""

    def __init__(self, directory):
        self._lock = threading.RLock()
        self._connection = None
        given = Path(os.path.abspath(os.fspath(directory)))
        self._reject_links(given)
        given.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = given
        self.path = self.root / "task-history.sqlite3"
        if os.name != "nt":
            os.chmod(self.root, 0o700)
        self._check_paths()
        existed = self.path.exists()
        if not existed:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                existed = True
            else:
                os.close(fd)
        if existed and self.path.stat().st_size == 0:
            raise TaskHistoryError("Task history is empty or damaged; original file preserved")
        connection = None
        try:
            self._secure_files()
            connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.create_function("task_snapshot_signature", 2,
                lambda summary, payload: hashlib.sha256(summary.encode("utf-8") + b"\0" + bytes(payload)).hexdigest(),
                deterministic=True)
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise TaskHistoryError("Task history is damaged; original file preserved")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise TaskHistoryError("Unsupported task history version; original file preserved")
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
                raise TaskHistoryError("Task history requires SQLite WAL mode")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA secure_delete=ON")
            with connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS tasks (
                    kind TEXT NOT NULL, id TEXT NOT NULL, status TEXT NOT NULL,
                    email TEXT NOT NULL, new_email TEXT NOT NULL,
                    step TEXT NOT NULL, message TEXT NOT NULL, created REAL NOT NULL,
                    summary TEXT NOT NULL, payload BLOB NOT NULL,
                    PRIMARY KEY (kind, id))""")
                connection.execute("CREATE INDEX IF NOT EXISTS tasks_kind_created ON tasks(kind, created DESC)")
                connection.execute("CREATE INDEX IF NOT EXISTS tasks_kind_status ON tasks(kind, status)")
                connection.execute("""CREATE TABLE IF NOT EXISTS tombstones (
                    kind TEXT NOT NULL, id TEXT NOT NULL, deleted REAL NOT NULL,
                    PRIMARY KEY (kind, id))""")
                connection.execute("""CREATE TABLE IF NOT EXISTS failed_export_marks (
                    kind TEXT NOT NULL, id TEXT NOT NULL, signature TEXT NOT NULL,
                    PRIMARY KEY (kind, id))""")
                connection.execute("PRAGMA user_version=1")
            self._connection = connection
            self._secure_files()
        except Exception as exc:
            if connection is not None:
                connection.close()
            if isinstance(exc, TaskHistoryError):
                raise
            raise TaskHistoryError("Cannot open task history; original file preserved") from exc

    @staticmethod
    def _reject_links(path):
        for item in (path, *path.parents):
            if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
                raise TaskHistoryError("Task history paths must not contain symbolic links")

    def _check_paths(self):
        self._reject_links(self.root)
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.path) + suffix)
            self._reject_links(path)
            if path.exists() and not stat.S_ISREG(path.stat().st_mode):
                raise TaskHistoryError("Task history files must be regular files")

    def _secure_files(self):
        self._check_paths()
        if os.name != "nt":
            for suffix in ("", "-wal", "-shm", "-journal"):
                path = Path(str(self.path) + suffix)
                if path.exists():
                    os.chmod(path, 0o600)

    def _db(self):
        if self._connection is None:
            raise TaskHistoryError("Task history is closed")
        self._check_paths()
        return self._connection

    @staticmethod
    def _summary(kind, task_id, summary):
        if not isinstance(summary, dict):
            raise ValueError("Task summary must be an object")
        result = {key: value for key, value in summary.items() if key in SUMMARY_FIELDS}
        result.update(kind=kind, id=task_id)
        if result.get("status") not in STATUSES:
            raise ValueError("Invalid task status")
        for key in SUMMARY_FIELDS - _BOOLEAN_FIELDS - {"created", "started", "finished", "device_count"}:
            if key in result and not isinstance(result[key], str):
                raise ValueError(f"Invalid summary field: {key}")
        for key in _BOOLEAN_FIELDS:
            if key in result and not isinstance(result[key], bool):
                raise ValueError(f"Invalid summary flag: {key}")
        for key in ("created", "started", "finished"):
            value = result.setdefault(key, 0)
            if value is None:
                result[key] = 0
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"Invalid timestamp: {key}")
        if "device_count" in result:
            _integer(result["device_count"], "device count", 0)
        for key in ("email", "new_email", "step", "message"):
            result.setdefault(key, "")
        return result

    def upsert(self, kind, task_id, summary, payload):
        """Insert/update public metadata and encrypted bytes; tombstones win."""
        _identity(kind, task_id)
        if not isinstance(payload, bytes):
            raise ValueError("Payload must be caller-encrypted bytes")
        public = self._summary(kind, task_id, summary)
        encoded = json.dumps(public, ensure_ascii=False, allow_nan=False)
        with self._lock:
            db = self._db()
            with db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute("SELECT summary,payload FROM tasks WHERE kind=? AND id=?", (kind, task_id)).fetchone()
                if previous is not None and (previous["summary"] != encoded or bytes(previous["payload"]) != payload):
                    db.execute("DELETE FROM failed_export_marks WHERE kind=? AND id=?", (kind, task_id))
                # One statement makes the tombstone check atomic across connections.
                cursor = db.execute("""INSERT INTO tasks
                    (kind,id,status,email,new_email,step,message,created,summary,payload)
                    SELECT ?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS
                    (SELECT 1 FROM tombstones WHERE kind=? AND id=?)
                    ON CONFLICT(kind,id) DO UPDATE SET status=excluded.status,
                    email=excluded.email,new_email=excluded.new_email,step=excluded.step,
                    message=excluded.message,created=excluded.created,
                    summary=excluded.summary,payload=excluded.payload""",
                    (kind, task_id, public["status"], public["email"] or public.get("old_email", ""),
                     public["new_email"], public["step"], public["message"], public["created"],
                     encoded, payload, kind, task_id))
            self._secure_files()
            return cursor.rowcount == 1

    def get(self, kind, task_id, include_payload=False):
        _identity(kind, task_id)
        if not isinstance(include_payload, bool):
            raise ValueError("include_payload must be a boolean")
        with self._lock:
            columns = "summary,payload" if include_payload else "summary"
            row = self._db().execute(f"SELECT {columns} FROM tasks WHERE kind=? AND id=?",
                                     (kind, task_id)).fetchone()
            if row is None:
                return None
            result = json.loads(row["summary"])
            result["failed_exported"] = self._db().execute(
                "SELECT 1 FROM failed_export_marks m JOIN tasks t ON m.kind=t.kind AND m.id=t.id "
                "WHERE m.kind=? AND m.id=? AND m.signature=task_snapshot_signature(t.summary,t.payload)",
                (kind, task_id)).fetchone() is not None
            if include_payload:
                result["payload"] = bytes(row["payload"])
            return result

    def get_summary(self, kind, task_id):
        return self.get(kind, task_id)

    @staticmethod
    def _where(kind, query, status, terminal=False):
        _identity(kind)
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("Query must contain at most 200 characters")
        if not isinstance(status, str) or (status and status not in STATUSES):
            raise ValueError("Invalid task status filter")
        if terminal and status and status not in TERMINAL_STATUSES:
            raise ValueError("Only completed tasks may be cleaned")
        clauses, values = ["kind=?"], [kind]
        if status:
            clauses.append("status=?")
            values.append(status)
        elif terminal:
            clauses.append("status IN ('success','failed','cancelled')")
        if query:
            # instr is a literal substring search: %, _ and backslashes have no
            # wildcard meaning. Lowercase ASCII emails retain familiar matching.
            clauses.append("(" + " OR ".join(f"instr(lower({field}),lower(?))>0"
                           for field in ("email", "new_email", "id", "message", "step")) + ")")
            values.extend([query] * 5)
        return " AND ".join(clauses), values

    def page(self, kind, page=1, page_size=20, query="", status="", include_exported=True):
        page = _integer(page, "page", 1)
        page_size = _integer(page_size, "page size", 1, 100)
        where, values = self._where(kind, query, status)
        if not isinstance(include_exported, bool):
            raise ValueError("include_exported must be a boolean")
        if not include_exported:
            where += " AND NOT EXISTS (SELECT 1 FROM failed_export_marks m WHERE m.kind=tasks.kind AND m.id=tasks.id AND m.signature=task_snapshot_signature(tasks.summary,tasks.payload))"
        with self._lock:
            db = self._db()
            # Keep count, rows and statistics in one snapshot across processes.
            with db:
                db.execute("BEGIN")
                total = db.execute("SELECT COUNT(*) FROM tasks WHERE " + where, values).fetchone()[0]
                pages = max(1, (total + page_size - 1) // page_size)
                page = min(page, pages)
                rows = db.execute("SELECT summary, EXISTS(SELECT 1 FROM failed_export_marks m WHERE m.kind=tasks.kind AND m.id=tasks.id AND m.signature=task_snapshot_signature(tasks.summary,tasks.payload)) AS failed_exported FROM tasks WHERE " + where
                                  + " ORDER BY created DESC,rowid DESC LIMIT ? OFFSET ?",
                                  [*values, page_size, (page - 1) * page_size]).fetchall()
                stats = dict.fromkeys(STATUSES, 0)
                stats.update({row[0]: row[1] for row in db.execute(
                    "SELECT status,COUNT(*) FROM tasks WHERE " + where + " GROUP BY status", values)})
                stats["total"] = total
                all_stats = dict.fromkeys(STATUSES, 0)
                all_stats.update({row[0]: row[1] for row in db.execute(
                    "SELECT status,COUNT(*) FROM tasks WHERE kind=? GROUP BY status", (kind,))})
                all_stats["total"] = sum(all_stats.values())
            return {"tasks": [dict(json.loads(row[0]), failed_exported=bool(row[1])) for row in rows], "total": total,
                    "page": page, "page_size": page_size, "pages": pages, "stats": stats,
                    "all_stats": all_stats}

    @staticmethod
    def _record_signature(row):
        return hashlib.sha256(row["summary"].encode("utf-8") + b"\0" + bytes(row["payload"])).hexdigest()

    def record_signature(self, kind, task_id):
        _identity(kind, task_id)
        with self._lock:
            row = self._db().execute("SELECT status,summary,payload FROM tasks WHERE kind=? AND id=?", (kind, task_id)).fetchone()
            return self._record_signature(row) if row is not None and row["status"] == "failed" else None

    def failed_snapshot(self, kind, task_id):
        """Return the data and its receipt signature from one database read."""
        _identity(kind, task_id)
        with self._lock:
            row = self._db().execute("SELECT summary,payload FROM tasks WHERE kind=? AND id=? AND status='failed'",
                                     (kind, task_id)).fetchone()
            if row is None:
                return None
            return dict(json.loads(row["summary"]), payload=bytes(row["payload"])), self._record_signature(row)

    def mark_failed_exported(self, references):
        """Hide only unchanged failed snapshots; keep their history and payload."""
        for reference in references:
            _identity(reference["kind"], reference["id"])
        with self._lock:
            db = self._db()
            hidden = 0
            with db:
                db.execute("BEGIN IMMEDIATE")
                for reference in references:
                    key = reference["kind"], reference["id"]
                    row = db.execute("SELECT status,summary,payload FROM tasks WHERE kind=? AND id=?", key).fetchone()
                    if row is None or row["status"] != "failed" or self._record_signature(row) != reference["signature"]:
                        continue
                    db.execute("INSERT OR REPLACE INTO failed_export_marks(kind,id,signature) VALUES(?,?,?)",
                               (*key, reference["signature"]))
                    hidden += 1
            self._secure_files()
            return hidden

    def count(self, kind, query="", status=""):
        where, values = self._where(kind, query, status)
        with self._lock:
            return self._db().execute("SELECT COUNT(*) FROM tasks WHERE " + where, values).fetchone()[0]

    def mark_interrupted(self):
        """Atomically mark pre-restart queued/running tasks for confirmation."""
        with self._lock:
            db = self._db()
            with db:
                db.execute("BEGIN IMMEDIATE")
                rows = db.execute("SELECT kind,id,status,summary FROM tasks WHERE status IN ('queued','running')").fetchall()
                for row in rows:
                    summary = json.loads(row["summary"])
                    summary.update(status="interrupted", interrupted_from_status=row["status"],
                                   needs_confirmation=True, step="重启后待确认",
                                   message="服务重启，任务执行结果待确认；请核对后再重试。")
                    db.execute("UPDATE tasks SET status=?,step=?,message=?,summary=? WHERE kind=? AND id=?",
                               ("interrupted", summary["step"], summary["message"],
                                json.dumps(summary, ensure_ascii=False), row["kind"], row["id"]))
            self._secure_files()
            return len(rows)

    def cleanup_preview(self, kind, query="", status="", limit=1000):
        limit = _integer(limit, "cleanup limit", 1, 1000)
        where, values = self._where(kind, query, status, terminal=True)
        with self._lock:
            db = self._db()
            with db:
                db.execute("BEGIN")
                total = db.execute("SELECT COUNT(*) FROM tasks WHERE " + where, values).fetchone()[0]
                ids = [row[0] for row in db.execute("SELECT id FROM tasks WHERE " + where
                       + " ORDER BY created DESC,rowid DESC LIMIT ?", [*values, limit])]
            return {"ids": ids, "count": len(ids), "total": total}

    def delete_completed(self, kind, ids):
        """Delete only still-terminal IDs and persist tombstones in the same tx."""
        _identity(kind)
        if not isinstance(ids, (list, tuple)) or len(ids) > 1000:
            raise ValueError("Cleanup must specify at most 1000 task IDs")
        for task_id in ids:
            _identity(kind, task_id)
        with self._lock:
            db = self._db()
            deleted = 0
            with db:
                db.execute("BEGIN IMMEDIATE")
                for task_id in dict.fromkeys(ids):
                    row = db.execute("SELECT status FROM tasks WHERE kind=? AND id=?", (kind, task_id)).fetchone()
                    if row is None or row[0] not in TERMINAL_STATUSES:
                        continue
                    db.execute("INSERT OR IGNORE INTO tombstones(kind,id,deleted) VALUES(?,?,?)",
                               (kind, task_id, time.time()))
                    deleted += db.execute("DELETE FROM tasks WHERE kind=? AND id=?", (kind, task_id)).rowcount
                    db.execute("DELETE FROM failed_export_marks WHERE kind=? AND id=?", (kind, task_id))
            self._secure_files()
            return deleted

    def is_deleted(self, kind, task_id):
        _identity(kind, task_id)
        with self._lock:
            return self._db().execute("SELECT 1 FROM tombstones WHERE kind=? AND id=?",
                                     (kind, task_id)).fetchone() is not None

    def discard_unsubmitted(self, kind, task_id):
        """Roll back a new queued record after the executor rejected admission.

        The caller must only use this for a fresh ID that never reached an
        executor. Unlike user cleanup, this does not create a tombstone.
        """
        _identity(kind, task_id)
        with self._lock:
            db = self._db()
            with db:
                cursor = db.execute("DELETE FROM tasks WHERE kind=? AND id=? AND status='queued'",
                                    (kind, task_id))
            self._secure_files()
            return cursor.rowcount == 1

    def flush(self):
        """Checkpoint committed WAL data, e.g. before a coordinated backup."""
        with self._lock:
            result = tuple(self._db().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
            self._secure_files()
            return result

    checkpoint = flush

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--kind", required=True)
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--page-size", type=int, default=20)
    parser.add_argument("--query", default="")
    parser.add_argument("--status", default="")
    args = parser.parse_args()
    with TaskHistoryStore(args.directory) as store:
        print(json.dumps(store.page(args.kind, args.page, args.page_size, args.query, args.status),
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
