"""Encrypted, durable history adapter for the four in-memory task managers."""
from __future__ import annotations

import functools
import hashlib
import json
import os
import secrets
from pathlib import Path
import threading
import time

from recovery_store import EncryptedStore
from task_history import SUMMARY_FIELDS, TERMINAL_STATUSES, TaskHistoryStore


_PRIVATE_FIELDS = frozenset({
    "password", "totp_secret", "new_client_id", "new_refresh_token", "_proxy",
    "proxy", "_password", "_totp", "old_secret", "client_secret",
})
_RESULT_FIELDS = ("new_secret", "cockpit_json")
_WRITE_WARNING = "任务历史保存失败，请保留当前结果并检查数据目录。"


def _failed_account(task, kind):
    """Original account input, used only by the explicit failed-account export."""
    if task.get("status") != "failed" or (kind == "rotate" and task.get("new_secret")):
        return None
    values = (task.get("old_email") if kind == "rebind" else task.get("email"),
              task.get("password"), task.get("totp_secret"))
    if any(not isinstance(value, str) or not value for value in values):
        return None
    return list(values)


def _failed_fingerprint(task):
    keys = ("status", "email", "old_email", "password", "totp_secret", "new_secret", "created", "started", "finished", "step", "message")
    return hashlib.sha256(json.dumps([task.get(key) for key in keys], ensure_ascii=True,
                                    sort_keys=True).encode("utf-8")).hexdigest()


class HistoryUnavailable(RuntimeError):
    """A safe public error; detailed backend exceptions remain chained."""


def _result(value):
    """Copy export results without importing login material into the archive."""
    if isinstance(value, dict):
        return {key: _result(item) for key, item in value.items()
                if str(key).lower() not in _PRIVATE_FIELDS}
    if isinstance(value, (list, tuple)):
        return [_result(item) for item in value]
    return value


def _secret_values(task):
    secrets = set()

    def collect(value):
        if isinstance(value, str) and value:
            secrets.add(value)
            secrets.add(json.dumps(value, ensure_ascii=True)[1:-1])
            secrets.add(json.dumps(value, ensure_ascii=False)[1:-1])
        elif isinstance(value, dict):
            for key, item in value.items():
                if (str(key).lower() in _PRIVATE_FIELDS or "token" in str(key).lower()
                        or "secret" in str(key).lower()):
                    collect(item)
                elif isinstance(item, (dict, list, tuple)):
                    collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)

    for key in _PRIVATE_FIELDS | {"new_secret"}:
        collect(task.get(key))
    collect(task.get("cockpit_json"))
    return sorted(secrets, key=len, reverse=True)


def _redact(text, secrets):
    text = str(text or "")
    for secret in secrets:
        text = text.replace(secret, "[已隐藏]")
    return text


class HistoryService:
    """Keep pageable archives out of RAM; persist only public metadata/results."""

    def __init__(self, data_dir, memory_limit=100):
        if isinstance(memory_limit, bool) or not isinstance(memory_limit, int) or memory_limit < 0:
            raise ValueError("memory_limit must be a non-negative integer")
        self.root = Path(data_dir) / "work" / "history"
        self.memory_limit = memory_limit
        self.warning = ""
        self._lock = threading.RLock()
        self._managers = {}
        self._executing = set()
        self._unpersisted = set()
        self._persisted_state = {}
        self._failed_exports = {}
        try:
            self.store = TaskHistoryStore(self.root)
            self.crypto = EncryptedStore(self.root / "keys")
            # A missing Fernet key must never silently create a replacement for
            # an existing database (the generic recovery store only sees files).
            existing = next((self.store.page(kind, page_size=1)["tasks"]
                             for kind in ("rebind", "rotate", "cockpit", "logout")
                             if self.store.count(kind)), None)
            if existing:
                if os.name != "nt" and not (self.crypto.root / ".recovery-key").is_file():
                    raise HistoryUnavailable("任务历史加密密钥缺失，原数据已保留。")
                record = self.store.get(existing[0]["kind"], existing[0]["id"], include_payload=True)
                self.crypto._unprotect(record["payload"])
            self.store.mark_interrupted()
        except Exception:
            if hasattr(self, "store"):
                self.store.close()
            raise HistoryUnavailable("任务历史无法安全打开，原数据已保留。") from None

    def _warn(self, manager=None):
        self.warning = _WRITE_WARNING
        if manager is not None:
            manager._history_warning = self.warning

    def _summary(self, task, manager=None):
        summary = {key: task[key] for key in SUMMARY_FIELDS if key in task}
        secrets = _secret_values(task)
        for key in ("step", "message", "recovery_warning"):
            if key in summary:
                summary[key] = _redact(summary[key], secrets)
        summary["has_credentials"] = bool(task.get("password") and task.get("totp_secret"))
        summary["has_secret"] = bool(task.get("new_secret"))
        summary["has_json"] = bool(task.get("cockpit_json"))
        if manager is not None and getattr(manager, "recovery_warning", ""):
            summary["recovery_warning"] = _redact(manager.recovery_warning, secrets)
        return summary

    def _public(self, kind, task, archived, manager=None):
        row = self._summary(task, manager)
        row.update(id=task["id"], kind=kind, archived=archived,
                   can_retry=bool(not archived and task.get("password")
                                  and task.get("totp_secret") and not task.get("_missing")
                                  and task.get("status") in TERMINAL_STATUSES))
        # Summary flags refer to encrypted results even when payload is omitted.
        if archived:
            row["has_secret"] = bool(task.get("has_secret"))
            row["has_json"] = bool(task.get("has_json"))
            row["has_credentials"] = False
        row["has_result"] = row["has_json"]
        return row

    def attach(self, kind, manager):
        if kind not in ("rebind", "rotate", "cockpit", "logout"):
            raise ValueError("Invalid manager kind")
        with self._lock:
            if kind in self._managers:
                if self._managers[kind] is manager:
                    return manager
                raise ValueError("A manager is already attached for this kind")
            self._managers[kind] = manager
            manager._history_service = self
            manager._history_kind = kind
            manager._history_warning = ""
            with manager.lock:
                ids = list(manager.tasks)
            for task_id in ids:
                if self.store.is_deleted(kind, task_id):
                    with manager.lock:
                        manager.tasks.pop(task_id, None)
                        manager.order[:] = [item for item in manager.order if item != task_id]
                    continue
                persisted = self.store.get_summary(kind, task_id)
                with manager.lock:
                    restored = manager.tasks.get(task_id, {})
                    recovery_result = (kind == "rotate" and restored.get("new_secret")
                                       and restored.get("status") in ("pending_activation", "success"))
                if persisted and persisted.get("status") == "interrupted" and not recovery_result:
                    with manager.lock:
                        task = manager.tasks.get(task_id)
                        if task is not None:
                            for key in ("status", "step", "message", "needs_confirmation",
                                        "interrupted_from_status"):
                                if key in persisted:
                                    task[key] = persisted[key]
                self.capture(manager, task_id)
            original_run = manager._run

            @functools.wraps(original_run)
            def recorded_run(task_id, *args, **kwargs):
                identity = (kind, task_id)
                with self._lock:
                    self._executing.add(identity)
                try:
                    try:
                        if not self.capture(manager, task_id, mark_running=True):
                            return None
                    except Exception:
                        with manager.lock:
                            task = manager.tasks.get(task_id)
                            if task is not None:
                                task.update(status="failed", step="历史保存失败，任务未执行",
                                            message=_WRITE_WARNING, finished=time.time())
                        return None
                    try:
                        return original_run(task_id, *args, **kwargs)
                    except BaseException:
                        with manager.lock:
                            task = manager.tasks.get(task_id)
                            if task is not None and task.get("status") in ("queued", "running"):
                                task.update(status="failed", step="任务异常中止",
                                            message="任务异常中止，请检查服务端日志。", finished=time.time())
                        raise
                finally:
                    try:
                        self.capture(manager, task_id)
                    except Exception:
                        self._warn(manager)
                    with self._lock:
                        self._executing.discard(identity)
                        self._prune(kind, manager)

            manager._run = recorded_run
            self._prune(kind, manager)
        return manager

    def capture(self, manager, task_id, mark_running=False):
        kind = manager._history_kind
        with self._lock:
            with manager.lock:
                task = manager.tasks.get(task_id)
                if task is None:
                    return False
                snapshot = dict(task)
            if mark_running:
                snapshot.update(status="running", started=snapshot.get("started") or time.time())
            try:
                summary = self._summary(snapshot, manager)
                payload = {key: _result(snapshot[key]) for key in _RESULT_FIELDS if snapshot.get(key)}
                account = _failed_account(snapshot, kind)
                if account is not None:
                    # Kept separate from normal result reads/retry credentials.
                    payload["failed_account"] = account
                plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                previous = self.store.get(kind, task_id, include_payload=True)
                protected = None
                if previous is not None:
                    try:
                        if self.crypto._unprotect(previous["payload"]) == plain:
                            protected = previous["payload"]
                    except Exception:
                        pass
                if protected is None:
                    protected = self.crypto._protect(plain)
                saved = self.store.upsert(kind, task_id, summary, protected)
                if saved:
                    self._persisted_state[(kind, task_id)] = (snapshot.get("status"), snapshot.get("finished"))
                self._unpersisted.discard((kind, task_id))
                return saved
            except Exception:
                self._unpersisted.add((kind, task_id))
                self._warn(manager)
                raise HistoryUnavailable(_WRITE_WARNING) from None

    def after_future(self, manager, task_id, future):
        if not future.cancelled():
            return
        with manager.lock:
            task = manager.tasks.get(task_id)
            if task is None or task.get("status") != "queued":
                return
            task.update(status="cancelled", step="任务已取消", message="排队任务已取消。", finished=time.time())
        try:
            self.capture(manager, task_id)
        except Exception:
            self._warn(manager)
        with self._lock:
            self._prune(manager._history_kind, manager)

    def rejected(self, manager, task_id, previous):
        try:
            if previous is None:
                self.store.discard_unsubmitted(manager._history_kind, task_id)
                with self._lock:
                    self._unpersisted.discard((manager._history_kind, task_id))
                    self._persisted_state.pop((manager._history_kind, task_id), None)
            else:
                self.capture(manager, task_id)
        except Exception:
            self._warn(manager)
            raise

    def _prune(self, kind, manager):
        # Queued/active/uncertain tasks are never candidates, regardless of size.
        with manager.lock:
            terminal = [task_id for task_id in manager.order
                        if manager.tasks.get(task_id, {}).get("status") in TERMINAL_STATUSES
                        and (kind, task_id) not in self._executing
                        and (kind, task_id) not in self._unpersisted
                        and self._persisted_state.get((kind, task_id)) == (
                            manager.tasks[task_id].get("status"), manager.tasks[task_id].get("finished"))]
            evict = set(terminal[:max(0, len(terminal) - self.memory_limit)])
            for task_id in evict:
                manager.tasks.pop(task_id, None)
                self._persisted_state.pop((kind, task_id), None)
            manager.order[:] = [task_id for task_id in manager.order if task_id not in evict]

    def page(self, kind, page=1, page_size=20, query="", status="", include_exported=True):
        with self._lock:
            result = self.store.page(kind, page, page_size, query, status, include_exported)
            manager = self._managers.get(kind)
            live = {}
            if manager is not None:
                with manager.lock:
                    live = {row["id"]: dict(manager.tasks[row["id"]]) for row in result["tasks"]
                            if row["id"] in manager.tasks}
            result["tasks"] = [dict(self._public(kind, live.get(row["id"], row),
                                            row["id"] not in live, manager), failed_exported=row.get("failed_exported", False))
                               for row in result["tasks"]]
            result["history_warning"] = result["warning"] = self.warning
            return result

    def prepare_failed_export(self, kind, query="", include_exported=False):
        with self._lock:
            rows = []
            page = 1
            while True:
                result = self.store.page(kind, page=page, page_size=100, query=query,
                                         status="failed", include_exported=include_exported)
                rows.extend(result["tasks"])
                if page >= result["pages"]:
                    break
                page += 1
            lines, seen, references = [], set(), []
            skipped = duplicates = 0
            manager = self._managers.get(kind)
            for row in rows:
                if (kind, row["id"]) in self._executing:
                    skipped += 1
                    continue
                live = None
                if manager is not None:
                    with manager.lock:
                        if row["id"] in manager.tasks:
                            live = dict(manager.tasks[row["id"]])
                if live is not None and live.get("status") != "failed":
                    skipped += 1
                    continue
                snapshot = self.store.failed_snapshot(kind, row["id"])
                if snapshot is None:
                    skipped += 1
                    continue
                record, signature = snapshot
                account = _failed_account(live, kind) if live is not None else None
                if live is not None and account is None:
                    skipped += 1
                    continue
                if account is None:
                    try:
                        payload = json.loads(self.crypto._unprotect(record["payload"]))
                        account = payload.get("failed_account") if isinstance(payload, dict) else None
                    except Exception:
                        self._warn(manager)
                        raise HistoryUnavailable("失败账号数据暂时无法解密，原数据已保留。") from None
                if (not isinstance(account, list) or len(account) != 3
                        or any(not isinstance(value, str) or not value or "----" in value
                               or any(char in value for char in "\r\n\0") for value in account)):
                    skipped += 1
                    continue
                line = "----".join(account)
                if line.split("----") != account:
                    skipped += 1
                    continue
                if line in seen:
                    duplicates += 1
                else:
                    seen.add(line)
                    lines.append(line)
                references.append({"kind": kind, "id": row["id"], "signature": signature,
                                   "live_fingerprint": _failed_fingerprint(live) if live is not None else None})
            now = time.monotonic()
            self._failed_exports = {key: value for key, value in self._failed_exports.items() if value["expires"] > now}
            while len(self._failed_exports) >= 16:
                self._failed_exports.pop(next(iter(self._failed_exports)))
            export_id = secrets.token_urlsafe(24) if lines else ""
            if export_id:
                self._failed_exports[export_id] = {"expires": now + 900, "references": references}
            return {"text": "\n".join(lines) + ("\n" if lines else ""),
                    "filename": f"failed-accounts-{kind}.txt", "count": len(lines),
                    "total_failed": len(rows), "skipped_count": skipped,
                    "duplicate_count": duplicates, "export_id": export_id}

    def dismiss_failed_export(self, export_id):
        with self._lock:
            pending = self._failed_exports.get(export_id)
            if pending is None or pending["expires"] <= time.monotonic():
                self._failed_exports.pop(export_id, None)
                raise ValueError("导出记录已过期，请重新导出。")
            references = []
            for reference in pending["references"]:
                if (reference["kind"], reference["id"]) in self._executing:
                    continue
                manager = self._managers.get(reference["kind"])
                if manager is not None:
                    with manager.lock:
                        live = manager.tasks.get(reference["id"])
                        if live is not None and (live.get("status") != "failed"
                                                 or (reference["live_fingerprint"] is not None
                                                     and _failed_fingerprint(live) != reference["live_fingerprint"])):
                            continue
                references.append(reference)
            hidden = self.store.mark_failed_exported(references)
            # Keep a short-lived receipt so an uncertain successful POST can be retried.
            return {"hidden": hidden}

    def get_task(self, kind, task_id, include_payload=True):
        with self._lock:
            manager = self._managers.get(kind)
            if manager is not None:
                with manager.lock:
                    snapshot = dict(manager.tasks[task_id]) if task_id in manager.tasks else None
                if snapshot is not None:
                    if include_payload:
                        snapshot.update(archived=False)
                        return snapshot
                    return self._public(kind, snapshot, False, manager)
            record = self.store.get(kind, task_id, include_payload=include_payload)
            if record is None:
                return None
            protected = record.pop("payload", None)
            result = self._public(kind, record, True)
            if include_payload:
                try:
                    payload = json.loads(self.crypto._unprotect(protected))
                    if not isinstance(payload, dict):
                        raise ValueError("Invalid history payload")
                    result.update({key: _result(payload[key]) for key in _RESULT_FIELDS if key in payload})
                except Exception:
                    self._warn(manager)
                    raise HistoryUnavailable("历史结果暂时无法解密，原数据已保留。") from None
                result.setdefault("new_secret", "")
                result.setdefault("cockpit_json", None)
                result.update(password="", totp_secret="", new_client_id="", new_refresh_token="")
            return result

    def all_tasks(self, kind, include_payload=False):
        with self._lock:
            ids = []
            page = 1
            while True:
                result = self.store.page(kind, page=page, page_size=100)
                ids.extend(row["id"] for row in result["tasks"])
                if page >= result["pages"]:
                    break
                page += 1
            manager = self._managers.get(kind)
            if manager is not None:
                known = set(ids)
                with manager.lock:
                    ids.extend(task_id for task_id in manager.order if task_id not in known)
            return [task for task_id in ids
                    if (task := self.get_task(kind, task_id, include_payload)) is not None]

    def preview(self, kind, query="", status=""):
        return self.store.cleanup_preview(kind, query, status)

    cleanup_preview = preview

    def cleanup(self, kind, ids):
        # The HTTP submission lock also spans this call, preventing retry races.
        with self._lock:
            manager = self._managers.get(kind)
            protected = set()
            if manager is not None:
                with manager.lock:
                    protected = {task_id for task_id in ids if task_id in manager.tasks
                                 and (manager.tasks[task_id].get("status") not in TERMINAL_STATUSES
                                      or (kind, task_id) in self._executing)}
            allowed = [task_id for task_id in ids if task_id not in protected]
            deleted = self.store.delete_completed(kind, allowed)
            removed = {task_id for task_id in allowed if self.store.is_deleted(kind, task_id)}
            if manager is not None:
                with manager.lock:
                    for task_id in removed:
                        manager.tasks.pop(task_id, None)
                        self._persisted_state.pop((kind, task_id), None)
                    manager.order[:] = [task_id for task_id in manager.order if task_id not in removed]
            return {"deleted": deleted, "skipped": len(set(ids)) - deleted,
                    "total": self.store.count(kind)}

    def flush(self):
        return self.store.flush()

    def close(self):
        with self._lock:
            self.store.close()
