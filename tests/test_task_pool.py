"""Offline scheduling and data-directory regression checks."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from task_pool import AdjustableExecutor, validate_parallel


class PoolTests(unittest.TestCase):
    def test_resize_up_releases_waiting_task_and_down_keeps_running_work(self):
        pool = AdjustableExecutor(1)
        first_started, second_started = threading.Event(), threading.Event()
        release_first, release_second = threading.Event(), threading.Event()
        third_started = threading.Event()
        try:
            first = pool.submit(lambda: (first_started.set(), release_first.wait(5)))
            self.assertTrue(first_started.wait(2))
            second = pool.submit(lambda: (second_started.set(), release_second.wait(5)))
            self.assertFalse(second_started.wait(.05))
            pool.resize(2)
            self.assertTrue(second_started.wait(2))
            pool.resize(1)
            third = pool.submit(third_started.set)
            release_first.set()
            first.result(2)
            self.assertFalse(third_started.wait(.05))
            release_second.set()
            second.result(2)
            third.result(2)
            self.assertTrue(third_started.is_set())
        finally:
            release_first.set()
            release_second.set()
            pool.shutdown(cancel_futures=True)

    def test_shutdown_cancels_queue_and_propagates_exceptions(self):
        pool = AdjustableExecutor(1)
        running, release = threading.Event(), threading.Event()
        first = pool.submit(lambda: (running.set(), release.wait(5)))
        self.assertTrue(running.wait(2))
        queued = pool.submit(lambda: "not run")
        pool.shutdown(wait=False, cancel_futures=True)
        self.assertTrue(queued.cancelled())
        release.set()
        first.result(2)
        pool.shutdown()
        with self.assertRaises(RuntimeError):
            pool.submit(lambda: None)
        pool = AdjustableExecutor(1)
        try:
            def fail():
                raise ValueError("fixture")
            with self.assertRaises(ValueError):
                pool.submit(fail).result(2)
        finally:
            pool.shutdown()

    def test_parallel_validation(self):
        for value in (1, "5", 32):
            self.assertEqual(validate_parallel(value), int(value))
        for value in (True, 0, 33, "2.5", 2.5, None, [], float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_parallel(value)

    def test_all_state_folders_use_configured_data_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(app, "CFG", {"_data_dir": directory}):
            managers = [cls(1) for cls in (app.RebindManager, app.RotateManager, app.CockpitManager, app.LogoutManager)]
            try:
                root = Path(directory)
                self.assertEqual(managers[0].work_dir, root / "work")
                self.assertEqual(managers[0]._accounts_file(), root / "accounts.txt")
                self.assertEqual(managers[1].recovery_dir, root / "work/2fa-recovery")
                self.assertEqual(managers[2].out_dir, root / "work/cockpit")
                self.assertEqual(managers[3].work_dir, root / "work/logout")
            finally:
                for manager in managers:
                    manager.executor.shutdown()


if __name__ == "__main__":
    unittest.main()
