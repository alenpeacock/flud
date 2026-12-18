"""
FileOpMetrics.py -- instrumentation for file-level operations (store,
retrieve, manifest).  Two complementary mechanisms:

1. Per-operation stage timers.  A FileOpMetrics object is bound to the
   current asyncio context via `bind()`; instrumented code calls
   `stage("encrypt")` (a context manager) or `record_stage()` and the time is
   attributed to whichever operation is active.  Because asyncio tasks copy
   the context at creation (including tasks scheduled onto the node runtime
   via run_coroutine_threadsafe), nested work is attributed correctly.  When
   no operation is bound, instrumentation is a cheap no-op.

2. Node-wide transport counters (`TransportCounters`, node.counters):
   RPC requests by method, TCP connections created, bytes sent/received.
   Some traffic (e.g. batched record publishing, pack flushes) is shared
   between operations, so benchmarks take snapshots before/after a
   workload and report the delta.
"""

import contextlib
import contextvars
import threading
import time
from collections import Counter

_current = contextvars.ContextVar("flud_fileop_metrics", default=None)


class FileOpMetrics:
    def __init__(self, op_type, **context):
        self.op_type = op_type
        self.context = context
        self.started_at = time.time()
        self._t0 = time.perf_counter()
        self.duration_seconds = None
        self.status = "in_progress"
        self.error = None
        self.stages = Counter()      # stage name -> seconds (summed)
        self.stage_counts = Counter()
        self.counters = Counter()    # free-form counts (blocks, bytes, ...)
        self._lock = threading.Lock()

    # -- binding -----------------------------------------------------------
    @contextlib.contextmanager
    def bind(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    # -- recording -----------------------------------------------------------
    def record_stage(self, name, seconds):
        with self._lock:
            self.stages[name] += seconds
            self.stage_counts[name] += 1

    def incr(self, name, amount=1):
        with self._lock:
            self.counters[name] += amount

    def finish_success(self):
        self.status = "success"
        self._finish()
        return self

    def finish_failure(self, error):
        self.status = "failure"
        self.error = {"type": error.__class__.__name__, "message": str(error)}
        self._finish()
        return self

    def _finish(self):
        if self.duration_seconds is None:
            self.duration_seconds = time.perf_counter() - self._t0

    def to_dict(self):
        data = {
            "op_type": self.op_type,
            "context": self.context,
            "started_at": self.started_at,
            "duration_seconds": self.duration_seconds,
            "status": self.status,
            "stages": dict(self.stages),
            "stage_counts": dict(self.stage_counts),
            "counters": dict(self.counters),
        }
        if self.error is not None:
            data["error"] = self.error
        return data


def current():
    return _current.get()


@contextlib.contextmanager
def stage(name):
    """Time a block of code and attribute it to the bound operation (if
    any).  Safe to use from worker threads only if the context was copied
    (asyncio.to_thread does copy it)."""
    metrics = _current.get()
    if metrics is None:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        metrics.record_stage(name, time.perf_counter() - t0)


def incr(name, amount=1):
    metrics = _current.get()
    if metrics is not None:
        metrics.incr(name, amount)


class TransportCounters:
    """Thread-safe, node-wide transport counters.  Snapshot/diff based."""

    def __init__(self):
        self._lock = threading.Lock()
        self._c = Counter()

    def add(self, key, amount=1):
        with self._lock:
            self._c[key] += amount

    def snapshot(self):
        with self._lock:
            return Counter(self._c)

    @staticmethod
    def diff(after, before):
        out = {}
        for key in set(after) | set(before):
            delta = after.get(key, 0) - before.get(key, 0)
            if delta:
                out[key] = delta
        return out
