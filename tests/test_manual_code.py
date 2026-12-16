"""手动接码：重启持久化、会话 TTL、重发验证码、风控计数与码格式的离线单测。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "extras") not in sys.path:
    sys.path.insert(0, str(ROOT / "extras"))

import app  # noqa: E402
from gpt2fa import email_rebind  # noqa: E402


def _task(m, tid="a00000000001"):
    p = m.work_dir / f"rebind_{tid}.state.json"
    p.write_text(json.dumps({"access_token": "AT-SECRET", "cookies": [], "new_email": "new@example.com"}),
                 encoding="utf-8")
    t = {
        "id": tid, "old_email": "old@example.com", "new_email": "new@example.com",
        "password": "Pw-Secret", "totp_secret": "JBSWY3DPEHPK3PXP",
        "new_client_id": "cid-secret", "new_refresh_token": "rt-secret",
        "mail_mode": "manual", "status": "awaiting_code", "step": "等待填写验证码",
        "message": "验证码已发送到新邮箱，请填入验证码",
        "session_email": "", "at_masked": "", "created": time.time(), "started": time.time(),
        "finished": None, "_state_path": str(p), "_proxy": "", "_seq": 0,
    }
    m.tasks[tid] = t
    m.order.append(tid)
    return t


class ManualCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = patch.object(app, "ROOT", Path(self.tmp.name))
        root.start()
        self.addCleanup(root.stop)
        app.CFG = {
            "proxy": "direct", "delay_min_seconds": 0, "delay_max_seconds": 0,
            "circuit_breaker_limit": 2, "manual_code_ttl_seconds": 1800,
        }
        self.m = app.RebindManager(1)
        self.m.work_dir = Path(self.tmp.name)

    def test_code_format_allows_alphanumeric(self):
        self.assertTrue(email_rebind._valid_code("123456"))
        self.assertTrue(email_rebind._valid_code("AB12CD"))
        self.assertTrue(email_rebind._valid_code("a1b2c3d4e5f6"))
        self.assertFalse(email_rebind._valid_code("123"))
        self.assertFalse(email_rebind._valid_code("12345-6"))
        self.assertFalse(email_rebind._valid_code("x" * 13))

    def test_resend_protocol_calls_begin_with_new_email(self):
        calls = []

        class FakeSession:
            new_email = "new@example.com"

            def call(self, method, path, payload):
                calls.append((method, path, payload))
                return 200, {}, ""

        out = email_rebind.resend_email_rebind_code(FakeSession())
        self.assertEqual(out["new_email"], "new@example.com")
        self.assertEqual(calls, [("POST", email_rebind.CHANGE_EMAIL_BEGIN, {"email": "new@example.com"})])

        class FailSession(FakeSession):
            def call(self, method, path, payload):
                return 429, {}, "rate limited"

        with self.assertRaises(email_rebind.EmailRebindError) as ctx:
            email_rebind.resend_email_rebind_code(FailSession())
        self.assertEqual(ctx.exception.code, "BEGIN_FAILED")

    def test_pyops_has_resend_command(self):
        import pyops
        args = pyops.build_parser().parse_args(["rebind-resend", "--state", "x.json"])
        self.assertEqual(args.command, "rebind-resend")
        self.assertEqual(args.state, "x.json")

    def test_pending_roundtrip_hides_secrets(self):
        t = _task(self.m)
        self.m._save_pending()
        raw = (self.m.work_dir / "rebind_pending.json").read_text(encoding="utf-8")
        for secret in ("Pw-Secret", "JBSWY3DPEHPK3PXP", "cid-secret", "rt-secret", "AT-SECRET"):
            self.assertNotIn(secret, raw)

        m2 = app.RebindManager(1)
        m2.work_dir = Path(self.tmp.name)
        m2._restore_pending()
        self.assertIn(t["id"], m2.tasks)
        self.assertEqual(m2.tasks[t["id"]]["status"], "awaiting_code")
        self.assertEqual(m2.tasks[t["id"]]["password"], "")
        listed = {x["id"]: x for x in m2.list_tasks()}
        self.assertEqual(listed[t["id"]]["status"], "awaiting_code")
        self.assertFalse(listed[t["id"]]["has_credentials"])

    def test_default_list_hides_secrets(self):
        task = _task(self.m)
        row, = self.m.list_tasks()
        self.assertTrue(row["has_credentials"])
        self.assertFalse(any(key.startswith("_") for key in row))
        for key in ("password", "totp_secret", "new_client_id", "new_refresh_token"):
            self.assertNotIn(key, row)
        self.assertEqual(self.m.list_tasks(include_sensitive=True)[0]["password"], task["password"])

    def test_verify_excludes_resend_and_expiration(self):
        task = _task(self.m)
        barrier = threading.Barrier(2, timeout=4)
        done = threading.Event()
        def verify(*args):
            barrier.wait()
            if not done.wait(4):
                raise TimeoutError()
            return True, "", "", ""
        results = []
        with patch.object(self.m, "_exec_verify", side_effect=verify), patch.object(app.subprocess, "run") as run:
            thread = threading.Thread(target=lambda: results.append(self.m.verify(task["id"], "000000")))
            thread.start()
            try:
                barrier.wait()
                old = time.time() - 7200
                os.utime(task["_state_path"], (old, old))
                self.assertIn("正在处理", self.m.resend(task["id"])[1])
                self.assertFalse(self.m._expire_if_stale(task))
                run.assert_not_called()
            finally:
                done.set()
                thread.join(5)
        self.assertTrue(results[0][0])
        self.assertEqual(task["status"], "success")

    def test_parallel_pending_snapshots_keep_all_waiting_tasks(self):
        first = _task(self.m)
        barrier = threading.Barrier(2, timeout=4)
        release = threading.Event()
        replace = os.replace
        calls = []
        def delayed_replace(src, dst):
            calls.append(src)
            if len(calls) == 1:
                barrier.wait()
                if not release.wait(4):
                    raise TimeoutError()
            replace(src, dst)
        with patch.object(app.os, "replace", side_effect=delayed_replace):
            old_write = threading.Thread(target=self.m._save_pending)
            old_write.start()
            try:
                barrier.wait()
                second = _task(self.m, "b00000000002")
                new_write = threading.Thread(target=self.m._save_pending)
                new_write.start()
            finally:
                release.set()
                old_write.join(5)
            new_write.join(5)
        tasks = json.loads(self.m._pending_path().read_text(encoding="utf-8"))["tasks"]
        self.assertEqual([item["id"] for item in tasks], [first["id"], second["id"]])

    def test_snapshot_failure_visible(self):
        _task(self.m)
        with patch.object(app.os, "replace", side_effect=OSError("storage full")), patch("sys.stderr") as err:
            self.m._save_pending()
        self.assertIn("storage full", str(err.write.call_args_list))
        self.assertIn("保存失败", self.m.list_tasks()[0]["message"])
        self.assertFalse(list(self.m.work_dir.glob("*.tmp")))
        self.m._save_pending()
        self.assertNotIn("保存失败", self.m.list_tasks()[0]["message"])

    def test_auto_timeout_and_breaker_remove_state(self):
        for case in ("timeout", "breaker", "failed verification"):
            with self.subTest(case=case):
                task = _task(self.m)
                task["status"] = "running"
                self.m.breaker.open = case == "breaker"
                app.CFG["mail_wait_seconds"] = -1 if case == "timeout" else 2
                with patch.object(self.m, "_fetch_code_for_task", return_value=("000000", "")), \
                     patch.object(self.m, "_exec_verify", return_value=(False, "invalid", "VERIFY_FAILED", "")):
                    self.m._auto_verify(task["id"], task["_state_path"])
                self.assertEqual(task["status"], "failed")
                self.assertFalse(Path(task["_state_path"]).exists())

    def test_restore_confines_paths_and_cleans_expired_orphans(self):
        root = self.m.work_dir / "copy"
        root.mkdir()
        external = self.m.work_dir / "external.json"
        external.write_text("preserve", encoding="utf-8")
        self.m.work_dir = root
        orphan = root / "rebind_abc000000001.state.json"
        orphan.touch()
        old = time.time() - 7200
        os.utime(orphan, (old, old))
        trusted = root / "rebind_abc000000003.state.json"
        trusted.touch()
        payload = {"tasks": [
            {"id": "../external", "_state_path": str(external)},
            {"id": "abc000000002", "_state_path": str(external)},
            {"id": "abc000000003", "_state_path": str(external)},
        ]}
        self.m._pending_path().write_text(json.dumps(payload), encoding="utf-8")
        self.m._restore_pending()
        self.assertFalse(orphan.exists())
        self.assertEqual(external.read_text(encoding="utf-8"), "preserve")
        self.assertEqual(self.m.order, ["abc000000003"])
        self.assertEqual(Path(self.m.tasks["abc000000003"]["_state_path"]), trusted)

    def test_pending_restore_drops_missing_state(self):
        t = _task(self.m)
        self.m._save_pending()
        Path(t["_state_path"]).unlink()
        m2 = app.RebindManager(1)
        m2.work_dir = Path(self.tmp.name)
        m2._restore_pending()
        self.assertNotIn(t["id"], m2.tasks)

    def test_expire_stale_marks_failed_and_cleans_state(self):
        t = _task(self.m)
        self.m._save_pending()
        old = time.time() - 7200
        os.utime(t["_state_path"], (old, old))
        app.CFG["manual_code_ttl_seconds"] = 60
        listed = {x["id"]: x for x in self.m.list_tasks()}
        self.assertEqual(listed[t["id"]]["status"], "failed")
        self.assertEqual(listed[t["id"]]["raw_code"], "SESSION_EXPIRED")
        self.assertIn("会话已过期", listed[t["id"]]["message"])
        self.assertFalse(Path(t["_state_path"]).exists())
        data = json.loads((self.m.work_dir / "rebind_pending.json").read_text(encoding="utf-8"))
        self.assertEqual(data["tasks"], [])

    def test_verify_rejects_expired_session_before_running(self):
        t = _task(self.m)
        old = time.time() - 7200
        os.utime(t["_state_path"], (old, old))
        app.CFG["manual_code_ttl_seconds"] = 60
        with patch.object(self.m, "_exec_verify") as run:
            ok, msg = self.m.verify(t["id"], "123456")
        self.assertFalse(ok)
        self.assertIn("会话已过期", msg)
        run.assert_not_called()

    def test_verify_failure_counts_risk(self):
        t = _task(self.m)
        with patch.object(self.m, "_exec_verify",
                          return_value=(False, "触发上游限流（429）", "RATE_LIMITED", "HTTP 429 rate limited")):
            ok, _ = self.m.verify(t["id"], "123456")
        self.assertFalse(ok)
        self.assertEqual(self.m.breaker.consec, 1)
        self.assertEqual(self.m.tasks[t["id"]]["status"], "awaiting_code")

    def test_resend_success_keeps_awaiting_and_resets_message(self):
        t = _task(self.m)
        self.m._save_pending()
        proc = SimpleNamespace(stdout='{"ok": true, "resent": true, "new_email": "new@example.com"}',
                               stderr="", returncode=0)
        with patch.object(app.subprocess, "run", return_value=proc) as run:
            ok, msg = self.m.resend(t["id"])
        self.assertTrue(ok)
        self.assertIn("重新发送", msg)
        self.assertEqual(self.m.tasks[t["id"]]["status"], "awaiting_code")
        self.assertEqual(self.m.tasks[t["id"]]["step"], "等待填写验证码")
        self.assertIn("rebind-resend", run.call_args[0][0])

    def test_resend_failure_stays_retryable(self):
        t = _task(self.m)
        proc = SimpleNamespace(stdout='[error] BEGIN_FAILED: 重发验证码失败 HTTP 429\n{"ok": false, "code": "BEGIN_FAILED"}',
                               stderr="", returncode=1)
        with patch.object(app.subprocess, "run", return_value=proc):
            ok, msg = self.m.resend(t["id"])
        self.assertFalse(ok)
        self.assertEqual(self.m.tasks[t["id"]]["status"], "awaiting_code")
        self.assertEqual(self.m.tasks[t["id"]]["raw_code"], "BEGIN_FAILED")
        self.assertTrue(msg)

    def test_resend_rejects_non_awaiting(self):
        t = _task(self.m)
        self.m.tasks[t["id"]]["status"] = "success"
        ok, msg = self.m.resend(t["id"])
        self.assertFalse(ok)
        self.assertIn("状态不是等待验证码", msg)

    def test_ttl_setting_is_clamped(self):
        updates, _ = app.apply_settings({"manual_code_ttl_seconds": 10}, persist=False)
        self.assertEqual(updates["manual_code_ttl_seconds"], 60)
        updates, _ = app.apply_settings({"manual_code_ttl_seconds": 999999}, persist=False)
        self.assertEqual(updates["manual_code_ttl_seconds"], 86400)

    def test_explain_failure_for_expired_session(self):
        self.assertIn("过期", app.explain_failure("SESSION_EXPIRED", ""))
        self.assertIn("会话文件缺失", app.explain_failure("STATE_MISSING", ""))


if __name__ == "__main__":
    unittest.main()
