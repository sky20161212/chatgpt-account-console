"""A FIFO executor whose concurrency can change without losing queued futures."""
from collections import deque
from concurrent.futures import Future
import threading


def validate_parallel(value):
    if isinstance(value, bool):
        raise ValueError("线程数必须是 1 到 32 之间的整数")
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("线程数必须是 1 到 32 之间的整数") from None
    if str(number) != str(value).strip() or not 1 <= number <= 32:
        raise ValueError("线程数必须是 1 到 32 之间的整数")
    return number


class AdjustableExecutor:
    def __init__(self, max_workers=5):
        self._limit = validate_parallel(max_workers)
        self._condition = threading.Condition()
        self._queue = deque()
        self._workers = set()
        self._active = 0
        self._closed = False

    def _start_workers(self):
        desired = min(self._limit, self._active + len(self._queue))
        while len(self._workers) < desired:
            worker = threading.Thread(target=self._work, daemon=True, name="console-task")
            self._workers.add(worker)
            worker.start()

    def submit(self, function, *args, **kwargs):
        future = Future()
        with self._condition:
            if self._closed:
                raise RuntimeError("Cannot submit after shutdown")
            self._queue.append((future, function, args, kwargs))
            self._start_workers()
            self._condition.notify_all()
        return future

    def resize(self, max_workers):
        limit = validate_parallel(max_workers)
        with self._condition:
            self._limit = limit
            self._start_workers()
            self._condition.notify_all()

    def _work(self):
        current = threading.current_thread()
        try:
            while True:
                with self._condition:
                    while not self._queue or self._active >= self._limit:
                        if self._closed and not self._queue:
                            self._workers.discard(current)
                            return
                        if len(self._workers) > self._limit:
                            self._workers.discard(current)
                            return
                        self._condition.wait()
                    future, function, args, kwargs = self._queue.popleft()
                    if not future.set_running_or_notify_cancel():
                        continue
                    self._active += 1
                try:
                    result = function(*args, **kwargs)
                except BaseException as exc:
                    future.set_exception(exc)
                else:
                    future.set_result(result)
                finally:
                    # Do not keep account input or large results on idle threads.
                    future = function = args = kwargs = result = None
                    with self._condition:
                        self._active -= 1
                        self._condition.notify_all()
        finally:
            with self._condition:
                self._workers.discard(current)
                self._condition.notify_all()

    def shutdown(self, wait=True, cancel_futures=False):
        pending = []
        with self._condition:
            self._closed = True
            if cancel_futures:
                while self._queue:
                    pending.append(self._queue.popleft()[0])
            workers = list(self._workers)
            self._condition.notify_all()
        # Future callbacks may re-enter the executor. Never invoke them while
        # holding its condition, and never join this pool from one of its workers.
        for future in pending:
            future.cancel()
        if wait and threading.current_thread() not in workers:
            for worker in workers:
                worker.join()
