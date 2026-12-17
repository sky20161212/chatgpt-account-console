"""Resizable FIFO executors with optional shared concurrency and queue limits.

Reservations count against queue capacity until consumed or released. Reducing
limits never interrupts accepted work, even if it exceeds the new limits.
"""
from collections import deque
from concurrent.futures import Future
import threading


def _validate_int(value, maximum, message):
    if isinstance(value, bool):
        raise ValueError(message)
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(message) from None
    if str(number) != str(value).strip() or not 1 <= number <= maximum:
        raise ValueError(message)
    return number


def validate_parallel(value):
    return _validate_int(value, 32, "线程数必须是 1 到 32 之间的整数")


def validate_total_parallel(value):
    return _validate_int(value, 128, "总线程数必须是 1 到 128 之间的整数")


def validate_queue_limit(value):
    return _validate_int(value, 10000, "排队数必须是 1 到 10000 之间的整数")


class QueueFull(RuntimeError):
    """The entire requested batch cannot fit into the waiting queue."""


class ServiceStopping(RuntimeError):
    """The executor or its group no longer accepts submissions."""


class _Reservation:
    def __init__(self, group, count):
        self._group = group
        self._count = count
        self._tokens = []
        self._entered = False

    def __enter__(self):
        group = self._group
        with group._condition:
            if self._entered:
                raise RuntimeError("A reservation context cannot be reused")
            if not group._accepting:
                raise ServiceStopping("Cannot reserve after shutdown")
            stack = group._reservation_stack()
            available = sum(len(context._tokens) for context in stack)
            extra = max(0, self._count - available)
            if extra:
                group._check_capacity(extra)
            # Nested admission scopes borrow outer tokens to avoid counting the
            # same HTTP batch twice when a manager also reserves its batch.
            remaining = self._count
            for context in reversed(stack):
                take = min(remaining, len(context._tokens))
                if take:
                    self._tokens.extend(context._tokens[-take:])
                    del context._tokens[-take:]
                    remaining -= take
            self._tokens.extend([self] * extra)
            group._reserved += extra
            self._entered = True
            stack.append(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        group = self._group
        with group._condition:
            stack = group._reservation_stack()
            if not stack or stack[-1] is not self:
                raise RuntimeError("Reservation scopes must exit in nesting order")
            stack.pop()
            for owner in self._tokens:
                if owner is self:
                    group._reserved -= 1
                else:
                    owner._tokens.append(owner)
            self._tokens.clear()
            group._condition.notify_all()


class _QueuedFuture(Future):
    def __init__(self, group):
        super().__init__()
        self._group = group

    def cancel(self):
        group = self._group
        with group._condition:
            item = group._pending.pop(self, None)
            if item is not None:
                group._queue.remove(item)
                group._condition.notify_all()
        # Future.cancel invokes user callbacks synchronously: never under the
        # scheduling lock, including when cancellation frees queue capacity.
        return super().cancel()


class TaskGroup:
    """Share one FIFO and Condition across independently resizable executors.

    FIFO applies among tasks whose local executor has a free slot. A saturated
    local executor cannot block runnable work in another executor. Reservations
    occupy waiting capacity, not running slots.
    """
    def __init__(self, max_running=5, max_queued=200, *, _unbounded=False):
        self._max_running = None if _unbounded else validate_total_parallel(max_running)
        self._max_queued = None if _unbounded else validate_queue_limit(max_queued)
        self._condition = threading.Condition()
        self._queue = deque()
        self._pending = {}
        self._executors = set()
        self._running = 0
        self._reserved = 0
        self._accepting = True
        self._local = threading.local()

    def _reservation_stack(self):
        if not hasattr(self._local, "stack"):
            self._local.stack = []
        return self._local.stack

    def _check_capacity(self, count):
        if self._max_queued is not None and len(self._queue) + self._reserved + count > self._max_queued:
            raise QueueFull("Task queue capacity exceeded")

    def reserve(self, count):
        """Reserve a whole batch atomically; its body runs without group locks.

        Nested scopes borrow available outer tokens before reserving extra space.
        Submissions on this thread consume the innermost available token.
        """
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("Reservation count must be a non-negative integer")
        return _Reservation(self, count)

    def snapshot(self):
        with self._condition:
            return {"running": self._running, "queued": len(self._queue),
                    "reserved": self._reserved, "accepting": self._accepting,
                    "max_running": self._max_running, "max_queued": self._max_queued}

    def resize(self, max_running=None, max_queued=None):
        running = None if max_running is None else validate_total_parallel(max_running)
        queued = None if max_queued is None else validate_queue_limit(max_queued)
        with self._condition:
            if running is not None:
                self._max_running = running
            if queued is not None:
                self._max_queued = queued
            self._condition.notify_all()

    def _first_runnable(self):
        if self._max_running is not None and self._running >= self._max_running:
            return None
        for item in self._queue:
            executor = item[0]
            if executor._active < executor._limit:
                return item
        return None

    def _cancel_and_join(self, pending, workers, wait):
        for future in pending:
            future.cancel()
        # Joining peers from a callback can deadlock if another worker callback
        # is also shutting down. External callers still join all workers.
        with self._condition:
            on_worker = any(threading.current_thread() in executor._workers
                            for executor in self._executors)
        if wait and not on_worker:
            for worker in workers:
                worker.join()

    def shutdown(self, wait=True, cancel_futures=True):
        """Close all pools before cancelling or joining any individual pool."""
        with self._condition:
            self._accepting = False
            pending = []
            if cancel_futures:
                pending = [item[1] for item in self._queue]
                self._queue.clear()
                self._pending.clear()
            workers = []
            for executor in self._executors:
                executor._closed = True
                workers.extend(executor._workers)
            self._condition.notify_all()
        self._cancel_and_join(pending, workers, wait)


class AdjustableExecutor:
    def __init__(self, max_workers=5, group=None):
        self._limit = validate_parallel(max_workers)
        self._group = group if group is not None else TaskGroup(_unbounded=True)
        self._condition = self._group._condition
        self._workers = set()
        self._active = 0
        self._closed = False
        with self._condition:
            if not self._group._accepting:
                raise ServiceStopping("Cannot add an executor after shutdown")
            self._group._executors.add(self)

    @property
    def group(self):
        return self._group

    def _start_workers(self):
        queued = sum(item[0] is self for item in self._group._queue)
        desired = min(self._limit, self._active + queued)
        while len(self._workers) < desired:
            worker = threading.Thread(target=self._work, daemon=True, name="console-task")
            self._workers.add(worker)
            try:
                worker.start()
            except BaseException:
                self._workers.discard(worker)
                raise

    def submit(self, function, *args, **kwargs):
        group = self._group
        with self._condition:
            if self._closed or not group._accepting:
                raise ServiceStopping("Cannot submit after shutdown")
            reservation = next((context for context in reversed(group._reservation_stack())
                                if context._tokens), None)
            if reservation is None:
                group._check_capacity(1)
            future = _QueuedFuture(group)
            item = (self, future, function, args, kwargs)
            group._queue.append(item)
            group._pending[future] = item
            token_owner = None
            if reservation is not None:
                token_owner = reservation._tokens.pop()
                group._reserved -= 1
            try:
                self._start_workers()
            except BaseException:
                group._queue.remove(item)
                group._pending.pop(future, None)
                if reservation is not None:
                    reservation._tokens.append(token_owner)
                    group._reserved += 1
                self._condition.notify_all()
                raise
            self._condition.notify_all()
        return future

    def resize(self, max_workers):
        limit = validate_parallel(max_workers)
        with self._condition:
            self._limit = limit
            self._start_workers()
            self._condition.notify_all()

    def _work(self):
        group = self._group
        current = threading.current_thread()
        try:
            while True:
                with self._condition:
                    while True:
                        item = group._first_runnable()
                        if item is not None and item[0] is self:
                            group._queue.remove(item)
                            group._pending.pop(item[1], None)
                            self._active += 1
                            group._running += 1
                            break
                        own_pending = any(entry[0] is self for entry in group._queue)
                        if (self._closed and not own_pending) or len(self._workers) > self._limit:
                            self._workers.discard(current)
                            return
                        self._condition.wait()
                    _, future, function, args, kwargs = item
                    item = None
                result = error = None
                try:
                    execute = future.set_running_or_notify_cancel()
                    if execute:
                        try:
                            result = function(*args, **kwargs)
                        except BaseException as exc:
                            error = exc
                finally:
                    function = args = kwargs = None
                    with self._condition:
                        self._active -= 1
                        group._running -= 1
                        self._condition.notify_all()
                try:
                    if execute:
                        if error is not None:
                            future.set_exception(error)
                        else:
                            future.set_result(result)
                finally:
                    future = result = error = None
        finally:
            with self._condition:
                self._workers.discard(current)
                self._condition.notify_all()

    def shutdown(self, wait=True, cancel_futures=False):
        group = self._group
        with self._condition:
            self._closed = True
            pending = []
            if cancel_futures:
                for item in list(group._queue):
                    if item[0] is self:
                        group._queue.remove(item)
                        group._pending.pop(item[1], None)
                        pending.append(item[1])
            workers = list(self._workers)
            self._condition.notify_all()
        group._cancel_and_join(pending, workers, wait)
