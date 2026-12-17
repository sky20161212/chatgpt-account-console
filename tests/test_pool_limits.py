"""Offline, event-controlled checks for shared task admission and scheduling."""
from concurrent.futures import CancelledError
import gc
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from task_pool import (AdjustableExecutor, QueueFull, ServiceStopping, TaskGroup,
                       validate_queue_limit, validate_total_parallel)


class SharedPoolTests(unittest.TestCase):
    def setUp(self):
        self.groups = []
        self.releases = []

    def tearDown(self):
        for release in self.releases:
            release.set()
        for group in self.groups:
            group.shutdown()

    def group(self, running=1, queued=20):
        group = TaskGroup(max_running=running, max_queued=queued)
        self.groups.append(group)
        return group

    def blocked(self, executor):
        started, release = threading.Event(), threading.Event()
        self.releases.append(release)
        future = executor.submit(lambda: (started.set(), release.wait(5)))
        self.assertTrue(started.wait(2))
        return future, release

    def test_multiple_pools_obey_one_running_limit_and_cross_pool_fifo(self):
        group = self.group(running=2)
        pools = [AdjustableExecutor(3, group) for _ in range(3)]
        first, release_first = self.blocked(pools[0])
        second, release_second = self.blocked(pools[1])
        order = []
        third_started, release_third = threading.Event(), threading.Event()
        self.releases.append(release_third)
        third = pools[2].submit(lambda: (order.append(3), third_started.set(), release_third.wait(5)))
        fourth = pools[0].submit(lambda: order.append(4))
        self.assertEqual(group.snapshot()["running"], 2)
        self.assertEqual(group.snapshot()["queued"], 2)
        self.assertFalse(third_started.wait(.03))
        release_first.set()
        first.result(2)
        self.assertTrue(third_started.wait(2))
        self.assertEqual(order, [3])
        self.assertFalse(fourth.done())
        release_second.set()
        second.result(2)
        fourth.result(2)
        release_third.set()
        third.result(2)
        self.assertEqual(order, [3, 4])

    def test_full_local_pool_does_not_block_another_pool(self):
        group = self.group(running=2)
        first_pool, second_pool = AdjustableExecutor(1, group), AdjustableExecutor(1, group)
        first, release = self.blocked(first_pool)
        older_started = threading.Event()
        older = first_pool.submit(older_started.set)
        younger = second_pool.submit(lambda: 7)
        self.assertEqual(younger.result(2), 7)
        self.assertFalse(older_started.is_set())
        release.set()
        first.result(2)
        older.result(2)

    def test_whole_batch_reservation_is_atomic_and_unused_tokens_release(self):
        group = self.group(queued=3)
        pool = AdjustableExecutor(1, group)
        self.blocked(pool)
        queued = pool.submit(lambda: None)
        before = group.snapshot()
        with self.assertRaises(QueueFull):
            with group.reserve(3):
                self.fail("over-capacity batch entered")
        self.assertEqual(group.snapshot(), before)
        with group.reserve(2):
            self.assertEqual(group.snapshot()["reserved"], 2)
            submitted = pool.submit(lambda: 9)
            with self.assertRaises(QueueFull):
                with group.reserve(2):
                    pass
            self.assertEqual(group.snapshot()["reserved"], 1)
        self.assertEqual(group.snapshot()["reserved"], 0)
        extra = pool.submit(lambda: None)
        with self.assertRaises(QueueFull):
            pool.submit(lambda: None)
        for future in (queued, submitted, extra):
            self.assertTrue(future.cancel())

    def test_reservation_body_does_not_block_worker_or_snapshot(self):
        group = self.group(queued=2)
        pool = AdjustableExecutor(1, group)
        with group.reserve(2):
            future = pool.submit(lambda: 42)
            # Completion while still inside reserve proves the context doesn't
            # retain the scheduling condition throughout its body.
            self.assertEqual(future.result(2), 42)
            snapshot = []
            observer = threading.Thread(target=lambda: snapshot.append(group.snapshot()))
            observer.start()
            observer.join(2)
            self.assertFalse(observer.is_alive())
            self.assertEqual(snapshot[0]["reserved"], 1)

    def test_concurrent_batches_cannot_partially_overbook_capacity(self):
        group = self.group(queued=3)
        pool = AdjustableExecutor(1, group)
        self.blocked(pool)
        begin = threading.Barrier(3)
        release = threading.Event()
        self.releases.append(release)
        decided = [threading.Event(), threading.Event()]
        outcomes = []
        def attempt(index):
            begin.wait(2)
            try:
                with group.reserve(2):
                    outcomes.append("reserved")
                    decided[index].set()
                    release.wait(3)
            except QueueFull:
                outcomes.append("full")
                decided[index].set()
        threads = [threading.Thread(target=attempt, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        begin.wait(2)
        try:
            self.assertTrue(all(event.wait(2) for event in decided))
            self.assertCountEqual(outcomes, ["reserved", "full"])
            self.assertEqual(group.snapshot()["reserved"], 2)
        finally:
            release.set()
            for thread in threads:
                thread.join(2)
        self.assertEqual(group.snapshot()["reserved"], 0)

    def test_nested_reservations_borrow_and_release_without_double_counting(self):
        group = self.group(queued=4)
        pool = AdjustableExecutor(1, group)
        self.blocked(pool)
        with group.reserve(3):
            with group.reserve(4):
                self.assertEqual(group.snapshot()["reserved"], 4)
                first = pool.submit(lambda: None)
            # The added inner token was consumed; all three outer tokens remain.
            self.assertEqual(group.snapshot()["reserved"], 3)
            with group.reserve(2):
                second = pool.submit(lambda: None)
            self.assertEqual(group.snapshot()["reserved"], 2)
        self.assertEqual(group.snapshot()["reserved"], 0)
        self.assertEqual(group.snapshot()["queued"], 2)
        first.cancel()
        second.cancel()

    def test_reservations_are_thread_local(self):
        group = self.group(queued=1)
        pool = AdjustableExecutor(1, group)
        self.blocked(pool)
        outcomes = []
        with group.reserve(1):
            def submit_other_thread():
                try:
                    pool.submit(lambda: None)
                except QueueFull:
                    outcomes.append("full")
            thread = threading.Thread(target=submit_other_thread)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(outcomes, ["full"])
            future = pool.submit(lambda: None)
        self.assertEqual(group.snapshot()["reserved"], 0)
        future.cancel()

    def test_cancellation_frees_queue_and_drops_arguments_before_running_finishes(self):
        class Payload:
            pass
        group = self.group(queued=1)
        pool = AdjustableExecutor(1, group)
        self.blocked(pool)
        payload = Payload()
        reference = weakref.ref(payload)
        future = pool.submit(lambda value: None, payload)
        del payload
        self.assertTrue(future.cancel())
        gc.collect()
        self.assertIsNone(reference())
        self.assertEqual(group.snapshot()["queued"], 0)
        replacement = pool.submit(lambda: None)
        self.assertTrue(replacement.cancel())
        with self.assertRaises(CancelledError):
            future.result()

    def test_cancel_and_completion_callbacks_run_outside_scheduling_lock(self):
        group = self.group()
        pool = AdjustableExecutor(1, group)
        first, release = self.blocked(pool)
        queued = pool.submit(lambda: None)
        results = []
        def callback(_):
            observed = threading.Event()
            thread = threading.Thread(target=lambda: (group.snapshot(), observed.set()))
            thread.start()
            results.append(observed.wait(2))
            thread.join(2)
        queued.add_done_callback(callback)
        self.assertTrue(queued.cancel())
        first.add_done_callback(callback)
        release.set()
        first.result(2)
        # Join workers to include synchronous completion callbacks in the check.
        group.shutdown()
        self.assertEqual(results, [True, True])

    def test_group_shutdown_cancels_all_pools_before_joining_any_running_task(self):
        group = self.group(running=2)
        pools = [AdjustableExecutor(1, group) for _ in range(2)]
        running = [self.blocked(pool) for pool in pools]
        unexpected = threading.Event()
        queued = [pool.submit(unexpected.set) for pool in pools]
        group.shutdown(wait=False)
        snapshot = group.snapshot()
        self.assertFalse(snapshot["accepting"])
        self.assertEqual(snapshot["queued"], 0)
        self.assertEqual(snapshot["running"], 2)
        self.assertTrue(all(future.cancelled() for future in queued))
        for future, release in running:
            release.set()
            future.result(2)
        group.shutdown()
        self.assertFalse(unexpected.is_set())
        for pool in pools:
            with self.assertRaises(ServiceStopping):
                pool.submit(lambda: None)

    def test_worker_callbacks_can_shutdown_each_others_pools(self):
        group = self.group(running=2)
        pools = [AdjustableExecutor(1, group) for _ in range(2)]
        running = [self.blocked(pool) for pool in pools]
        barrier = threading.Barrier(2)
        callbacks_done = [threading.Event(), threading.Event()]
        def callback(index):
            barrier.wait(2)
            pools[1 - index].shutdown()
            callbacks_done[index].set()
        for index, (future, _) in enumerate(running):
            future.add_done_callback(lambda _, index=index: callback(index))
        for _, release in running:
            release.set()
        self.assertTrue(all(event.wait(2) for event in callbacks_done))

    def test_reserved_tokens_cannot_submit_after_group_shutdown(self):
        group = self.group(queued=2)
        pool = AdjustableExecutor(1, group)
        with group.reserve(2):
            group.shutdown(wait=False)
            with self.assertRaises(ServiceStopping):
                pool.submit(lambda: None)
            with self.assertRaises(ServiceStopping):
                with group.reserve(0):
                    pass
        self.assertEqual(group.snapshot()["reserved"], 0)

    def test_limit_reduction_keeps_running_and_queued_work_and_does_not_start_extra(self):
        group = self.group(running=2, queued=4)
        pools = [AdjustableExecutor(2, group) for _ in range(2)]
        first, release_first = self.blocked(pools[0])
        second, release_second = self.blocked(pools[1])
        started = threading.Event()
        queued = [pools[index % 2].submit(lambda n: (started.set(), n)[1], index) for index in range(4)]
        group.resize(max_running=1, max_queued=1)
        for pool in pools:
            pool.resize(1)
        self.assertEqual(group.snapshot()["queued"], 4)
        with self.assertRaises(QueueFull):
            pools[0].submit(lambda: None)
        release_first.set()
        first.result(2)
        self.assertFalse(started.wait(.03))
        release_second.set()
        second.result(2)
        self.assertEqual([future.result(2) for future in queued], list(range(4)))

    def test_resize_up_wakes_eligible_worker_and_validates_limits_atomically(self):
        group = self.group(running=1)
        pools = [AdjustableExecutor(1, group) for _ in range(2)]
        first, release = self.blocked(pools[0])
        other = pools[1].submit(lambda: 8)
        before = group.snapshot()
        with self.assertRaises(ValueError):
            group.resize(max_running=2, max_queued=0)
        self.assertEqual(group.snapshot(), before)
        group.resize(max_running=2)
        self.assertEqual(other.result(2), 8)
        release.set()
        first.result(2)

    def test_worker_start_failure_rolls_back_queue_and_reservation(self):
        group = self.group(queued=1)
        pool = AdjustableExecutor(1, group)
        with group.reserve(1):
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("fixture")):
                with self.assertRaisesRegex(RuntimeError, "fixture"):
                    pool.submit(lambda: None)
            snapshot = group.snapshot()
            self.assertEqual(snapshot["queued"], 0)
            self.assertEqual(snapshot["reserved"], 1)
            self.assertEqual(pool.submit(lambda: 3).result(2), 3)

    def test_standalone_executor_remains_unbounded(self):
        pool = AdjustableExecutor(1)
        self.groups.append(pool.group)
        first, release = self.blocked(pool)
        queued = [pool.submit(lambda n: n, index) for index in range(220)]
        self.assertIsNone(pool.group.snapshot()["max_queued"])
        release.set()
        first.result(2)
        self.assertEqual([future.result(2) for future in queued], list(range(220)))

    def test_limit_validation_and_empty_reservation(self):
        for validate, upper in ((validate_total_parallel, 128), (validate_queue_limit, 10000)):
            for value in (1, str(upper), upper):
                self.assertEqual(validate(value), int(value))
            for value in (True, 0, upper + 1, 1.5, "1.0", None, [], float("inf")):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    validate(value)
        group = self.group()
        with group.reserve(0):
            self.assertEqual(group.snapshot()["reserved"], 0)
        for value in (True, -1, 1.5, "1"):
            with self.assertRaises(ValueError):
                group.reserve(value)


if __name__ == "__main__":
    unittest.main()
