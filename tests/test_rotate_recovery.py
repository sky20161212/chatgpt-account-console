"""Offline regression tests for local 2FA recovery records and task polling."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "extras"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

import app
from gpt2fa import chatgpt_ops, rebind
import pyops
from recovery_store import EncryptedStore, RecoveryError


EMAIL = "example@example.invalid"
PASSWORD = "synthetic-password-for-recovery-test"
OLD_SECRET = "SYNTHETIC-OLD-RECOVERY-SEED"
NEW_SECRET = "JBSWY3DPEHPK3PXPMFRGGZDFMZTWQ2LK"


class RecoveryTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class RotateRecoveryTests(RecoveryTestCase):
    def setUp(self):
        super().setUp()
        settings = patch.multiple(app, ROOT=self.root, CFG={"proxy": "direct"})
        settings.start()
        self.addCleanup(settings.stop)
        self.manager = self.make_manager()
        self.payload = {
            "email": EMAIL,
            "password": PASSWORD,
            "totp_secret": OLD_SECRET,
            "proxy": "direct",
        }

    def make_manager(self):
        manager = app.RotateManager(1)
        self.addCleanup(manager.executor.shutdown)
        return manager

    def submit(self, child):
        with patch.object(app.subprocess, "run", side_effect=child) as run:
            task_id = self.manager.submit(self.payload)
            self.manager.executor.shutdown(wait=True)
        self.assertEqual(run.call_count, 1)
        return task_id

    def assert_task(self, manager, task_id, status, password):
        row, = manager.list_tasks()
        self.assertEqual(row["id"], task_id)
        self.assertEqual(row["status"], status)
        self.assertTrue(row["has_secret"])
        for name in ("password", "totp_secret", "new_secret"):
            self.assertNotIn(name, row)
        serialized = json.dumps(row)
        for secret in (PASSWORD, OLD_SECRET, NEW_SECRET):
            self.assertNotIn(secret, serialized)

        sensitive, = manager.list_tasks(include_sensitive=True)
        self.assertEqual(sensitive["password"], password)
        self.assertEqual(sensitive["new_secret"], NEW_SECRET)
        self.assertNotIn("totp_secret", sensitive)

    def assert_protected_checkpoint(self, task_id, status):
        directory = self.manager.recovery_dir
        path = directory / f"{task_id}.protected"
        raw = path.read_bytes()
        for secret in (PASSWORD, OLD_SECRET, NEW_SECRET):
            self.assertNotIn(secret.encode(), raw)
        saved = EncryptedStore(directory).read(task_id)
        self.assertEqual(saved["email"], EMAIL)
        self.assertEqual(saved["status"], status)
        self.assertEqual(saved["new_secret"], NEW_SECRET)
        self.assertNotIn("password", saved)
        self.assertNotIn("totp_secret", saved)

    def write_child_checkpoint(self, args, status):
        directory = args[args.index("--recovery-dir") + 1]
        task_id = args[args.index("--recovery-id") + 1]
        store = EncryptedStore(directory)
        prepared = store.read(task_id)
        self.assertEqual(prepared["status"], "prepared")
        store.write(task_id, dict(prepared, new_secret=NEW_SECRET, status=status))

    def test_success_is_encrypted_and_restored_after_restart(self):
        def child(args, **kwargs):
            self.write_child_checkpoint(args, "success")
            return subprocess.CompletedProcess(args, 0, '{"ok": true}', "")

        task_id = self.submit(child)
        self.assert_task(self.manager, task_id, "success", PASSWORD)
        self.assert_protected_checkpoint(task_id, "success")
        self.assert_task(self.make_manager(), task_id, "success", "")

    def test_pending_activation_is_restored_without_replaying_rotation(self):
        def child(args, **kwargs):
            result = {"ok": False, "message": "TLS connect error", "new_secret": NEW_SECRET}
            return subprocess.CompletedProcess(args, 1, json.dumps(result), "")

        task_id = self.submit(child)
        self.assert_task(self.manager, task_id, "pending_activation", PASSWORD)
        self.assert_protected_checkpoint(task_id, "pending_activation")
        self.assert_task(self.make_manager(), task_id, "pending_activation", "")

    def test_timeout_after_enrollment_preserves_candidate(self):
        def child(args, **kwargs):
            self.write_child_checkpoint(args, "pending_activation")
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        task_id = self.submit(child)
        self.assert_task(self.manager, task_id, "pending_activation", PASSWORD)
        self.assert_protected_checkpoint(task_id, "pending_activation")
        self.assert_task(self.make_manager(), task_id, "pending_activation", "")

    def test_same_email_deduplicates_queued_running_and_pending_tasks(self):
        release_queue = Event()
        child_started = Event()
        release_child = Event()
        duplicate = dict(self.payload, email=f" {EMAIL.upper()} ")
        self.manager.executor.submit(release_queue.wait)

        def child(args, **kwargs):
            child_started.set()
            release_child.wait()
            self.write_child_checkpoint(args, "pending_activation")
            return subprocess.CompletedProcess(args, 1, '{"ok":false}', "")

        with patch.object(app.subprocess, "run", side_effect=child) as run:
            try:
                task_id = self.manager.submit(self.payload)
                self.assertEqual(self.manager.submit(duplicate), task_id)
                release_queue.set()
                self.assertTrue(child_started.wait(timeout=10))
                self.assertEqual(self.manager.submit(duplicate), task_id)
            finally:
                release_queue.set()
                release_child.set()
                self.manager.executor.shutdown(wait=True)
            self.assert_task(self.manager, task_id, "pending_activation", PASSWORD)
            self.assertEqual(self.manager.submit(duplicate), task_id)
            restored = self.make_manager()
            self.assertEqual(restored.submit(duplicate), task_id)
            restored.executor.shutdown(wait=True)
            run.assert_called_once()

    def test_unwritable_recovery_storage_blocks_subprocess(self):
        with patch.object(EncryptedStore, "write", side_effect=PermissionError), \
                patch.object(app.subprocess, "run") as run:
            self.manager.submit(self.payload)
            self.manager.executor.shutdown(wait=True)

        run.assert_not_called()
        row, = self.manager.list_tasks()
        self.assertEqual(row["status"], "failed")
        self.assertFalse(row["has_secret"])

    def test_damaged_record_does_not_prevent_restoring_intact_record(self):
        intact_id, damaged_id = "0" * 12, "1" * 12
        store = EncryptedStore(self.manager.recovery_dir)
        store.write(intact_id, {"email": EMAIL, "status": "success", "new_secret": NEW_SECRET})
        damaged = store.root / f"{damaged_id}.protected"
        damaged.write_bytes(b"unreadable recovery record")

        with redirect_stderr(io.StringIO()):
            restored = self.make_manager()
        self.assert_task(restored, intact_id, "success", "")
        self.assertTrue(restored.recovery_warning)
        self.assertEqual(damaged.read_bytes(), b"unreadable recovery record")


class RotateCommandTests(RecoveryTestCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "records"
        self.record_id = "a" * 12
        self.output_path = self.root / "result.json"
        self.args = pyops.build_parser().parse_args([
            "rotate2fa", "--email", EMAIL, "--password", PASSWORD, "--totp", OLD_SECRET,
            "--recovery-dir", str(self.directory), "--recovery-id", self.record_id,
            "--out", str(self.output_path),
        ])

    def run_command(self, **kwargs):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(rebind, "rebind_account", **kwargs) as rotate:
            exit_code = pyops.cmd_rotate2fa(self.args)
        lines = output.getvalue().splitlines()
        return exit_code, json.loads(lines[-1]), lines[:-1], rotate

    def test_unwritable_recovery_storage_blocks_rebind(self):
        with patch.object(EncryptedStore, "write", side_effect=PermissionError):
            exit_code, result, _, rotate = self.run_command()
        rotate.assert_not_called()
        self.assertEqual(exit_code, 1)
        self.assertEqual(result["code"], "RECOVERY_UNAVAILABLE")

    def run_checkpoint_rotation(self, backend, expected_status):
        store = EncryptedStore(self.directory)
        checkpoints = []

        def rotate(**kwargs):
            self.assertEqual(store.read(self.record_id)["status"], "prepared")
            try:
                result = chatgpt_ops.rebind_totp(
                    backend,
                    require_fresh_pwd=False,
                    max_activation_attempts=1,
                    log=kwargs["log"],
                    on_enrolled=kwargs["on_enrolled"],
                    on_activated=kwargs["on_activated"],
                )
            except chatgpt_ops.RebindPendingActivation as exc:
                checkpoints.append(store.read(self.record_id))
                return rebind.RebindOutcome(
                    ok=False, email=EMAIL, new_secret=exc.secret,
                    error_code=exc.code, error=str(exc),
                )
            else:
                checkpoints.append(store.read(self.record_id))
                return rebind.RebindOutcome(ok=True, email=EMAIL, new_secret=result.new_secret)

        with patch.object(chatgpt_ops, "fresh_totp", return_value=("123456", 30)):
            exit_code, result, logs, rotate_call = self.run_command(side_effect=rotate)

        rotate_call.assert_called_once()
        checkpoint, = checkpoints
        self.assertEqual(checkpoint["status"], expected_status)
        self.assertEqual(checkpoint["new_secret"], NEW_SECRET)
        for secret in (PASSWORD, OLD_SECRET, NEW_SECRET):
            self.assertNotIn(secret, "\n".join(logs))
        return exit_code, result

    def test_recovery_callbacks_save_before_and_after_local_activation_mock(self):
        store = EncryptedStore(self.directory)
        backend = Mock(spec=chatgpt_ops.BackendClient)
        backend.totp_factors.return_value = []
        backend.enroll_totp.return_value = {
            "secret": NEW_SECRET,
            "session_id": "synthetic-enrollment-session",
        }

        def activate(session_id, code):
            checkpoint = store.read(self.record_id)
            self.assertEqual(checkpoint["status"], "pending_activation")
            self.assertEqual(checkpoint["new_secret"], NEW_SECRET)
            return True, {}

        backend.activate_totp.side_effect = activate
        exit_code, result = self.run_checkpoint_rotation(backend, "success")

        self.assertEqual(exit_code, 0)
        self.assertTrue(result["ok"])
        backend.activate_totp.assert_called_once_with("synthetic-enrollment-session", "123456")
        backend.mfa_info.assert_not_called()
        output = self.output_path.read_text(encoding="utf-8")
        for secret in (PASSWORD, OLD_SECRET, NEW_SECRET):
            self.assertNotIn(secret, output)
        self.assertEqual(json.loads(output)["recovery_id"], self.record_id)

    def test_verification_checkpoint_keeps_response_secrets_out_of_logs(self):
        backend = Mock(spec=chatgpt_ops.BackendClient)
        backend.totp_factors.return_value = []
        backend.enroll_totp.return_value = {
            "secret": NEW_SECRET,
            "session_id": "synthetic-enrollment-session",
        }
        backend.activate_totp.return_value = False, {"echo": NEW_SECRET}
        backend.mfa_info.return_value = {
            "mfa_enabled": True,
            "factors": {"totp": [{"id": "unrelated-synthetic-factor"}]},
        }

        exit_code, result = self.run_checkpoint_rotation(backend, "pending_activation")

        self.assertEqual(exit_code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "REBIND_PENDING_ACTIVATION")
        self.assertEqual(result["new_secret"], NEW_SECRET)
        self.assertFalse(self.output_path.exists())
        backend.activate_totp.assert_called_once()
        backend.mfa_info.assert_called_once()

    def test_enrollment_without_session_id_retains_candidate(self):
        backend = Mock(spec=chatgpt_ops.BackendClient)
        backend.totp_factors.return_value = [{"id": "synthetic-old-factor"}]
        backend.call.return_value = 200, {"totp": {"secret": NEW_SECRET}}
        backend.enroll_totp.side_effect = lambda: chatgpt_ops.BackendClient.enroll_totp(backend)

        exit_code, result = self.run_checkpoint_rotation(backend, "pending_activation")

        self.assertEqual(exit_code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "REBIND_PENDING_ACTIVATION")
        self.assertEqual(result["new_secret"], NEW_SECRET)
        backend.call.assert_called_once()
        backend.activate_totp.assert_not_called()


class RecoveryStoreTests(RecoveryTestCase):
    def setUp(self):
        super().setUp()
        self.store = EncryptedStore(self.root / "records")

    def test_tampered_record_is_not_overwritten(self):
        record_id = "b" * 12
        self.store.write(record_id, {"new_secret": NEW_SECRET})
        path = self.store.root / f"{record_id}.protected"
        original = path.read_bytes()
        corrupted = original[:-1]
        path.write_bytes(corrupted)

        with self.assertRaises(RecoveryError):
            self.store.read(record_id)
        with self.assertRaises(RecoveryError):
            self.store.write(record_id, {"new_secret": "replacement"})
        self.assertEqual(path.read_bytes(), corrupted)

    def test_traversal_cannot_access_or_replace_outside_file(self):
        outside = self.root / "outside.protected"
        outside.write_bytes(b"out of scope")

        with self.assertRaises(RecoveryError):
            self.store.read("../outside")
        with self.assertRaises(RecoveryError):
            self.store.write("../outside", {"new_secret": NEW_SECRET})
        self.assertEqual(outside.read_bytes(), b"out of scope")
        self.assertEqual(list(self.store.root.iterdir()), [])
