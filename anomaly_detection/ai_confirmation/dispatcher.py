"""Bounded, non-blocking scheduling of AI reviews.

    main thread                                   AI worker thread (one asyncio loop)
    ───────────                                   ──────────────────────────────────
    submit() ─► queue (≤ QUEUE_MAX, FIFO)
    maintain() every ~0.5 s:
      collect finished attempts  ◄──────────────  review coroutine, hard deadline REQUEST_TIMEOUT_SEC
      cancel dead / expired tasks ─── cancel ──►  (asyncio cancellation closes the HTTP request)
      move due retries back to the queue
      start queued tasks while running < MAX_IN_FLIGHT ──► run_coroutine_threadsafe
      return AIUpdates  ─► registry (main thread applies them)

The worker never touches the registry: it only returns results. A slot is freed only when the attempt's
coroutine's asyncio task has really finished, so cancelled or timed-out attempts can never push the real
concurrency above MAX_IN_FLIGHT, and no extra threads are created per request.
"""

import asyncio
import itertools
import threading
from dataclasses import dataclass, field

from .client import AUTH, REQUEST_TIMEOUT_SEC, RETRYABLE, ReviewError, classify

MAX_IN_FLIGHT = 2
QUEUE_MAX = 16             # waiting tasks (queued + retry-waiting); a full queue rejects, never blocks
QUEUE_TTL_SEC = 20.0       # a task waiting longer than this for a slot is cancelled
RETRY_DELAY_SEC = 10.0
MAX_RETRIES = 1
AUTH_BLOCK_SEC = 300.0     # after an auth/permission/404 failure, fail locally instead of sending

# AIUpdate.kind values (local pending sub-states and final results).
QUEUED, REQUESTING, RETRY_WAIT, FAILED, CANCELLED = "queued", "requesting", "retry_wait", "failed", "cancelled"
INSUFFICIENT, CONFIRM, DENY = "insufficient", "confirm", "deny"


@dataclass(frozen=True)
class AIUpdate:
    episode: tuple          # registry episode key
    attempt_id: int | None  # None before the first attempt started
    kind: str
    detail: str
    at: float               # monotonic
    retry_at: float | None = None


@dataclass
class _Task:
    episode: tuple
    evidence: object
    enqueued_at: float
    retries_left: int = MAX_RETRIES
    ready_at: float = 0.0


@dataclass
class _Attempt:
    task: _Task
    attempt_id: int
    handle: "AttemptHandle"
    cancel_reason: str | None = field(default=None)


class AttemptHandle(object):
    """Main-thread view of one attempt on the worker loop. `done()` only once the asyncio task has finished
    (done callbacks run even for a task cancelled before its first step)."""

    def __init__(self, loop) -> None:
        self._loop = loop
        self._finished = threading.Event()
        self._task = None
        self._cancel_requested = False
        self.cancelled = False
        self.exception = None
        self.result = None

    def done(self) -> bool:
        return self._finished.is_set()

    def cancel(self) -> None:
        self._cancel_requested = True
        self._loop.call_soon_threadsafe(self._cancel_on_loop)

    # --- worker loop side ---

    def _cancel_on_loop(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def _attach(self, task) -> None:
        self._task = task
        task.add_done_callback(self._on_done)
        if self._cancel_requested:
            task.cancel()

    def _on_done(self, task) -> None:
        if task.cancelled():
            self.cancelled = True
        elif task.exception() is not None:
            self.exception = task.exception()
        else:
            self.result = task.result()
        self._task = None  # Drop the task (and with it the evidence) as soon as it is finished.
        self._finished.set()


class AsyncioWorker(object):
    """One daemon thread running one asyncio loop. Coroutines get a hard deadline."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="ai-review-loop", daemon=True)
        self._thread.start()

    def start(self, coroutine_factory, timeout_sec: float) -> AttemptHandle:
        handle = AttemptHandle(self._loop)

        def schedule():
            handle._attach(self._loop.create_task(asyncio.wait_for(coroutine_factory(), timeout_sec)))

        self._loop.call_soon_threadsafe(schedule)
        return handle

    def call(self, coroutine, timeout_sec: float = 5.0):
        """Run one coroutine to completion from the main thread (shutdown helpers)."""
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout_sec)

    def stop(self, timeout_sec: float = 5.0) -> None:
        async def cancel_all():
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        if not self._thread.is_alive():
            return
        try:
            self.call(cancel_all(), timeout_sec)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout_sec)
        if not self._thread.is_alive():
            self._loop.close()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


class ReviewDispatcher(object):
    """Main-thread scheduler. Not thread-safe by design: only the main loop calls it."""

    def __init__(self, reviewer, worker=None, timeout_sec: float = REQUEST_TIMEOUT_SEC) -> None:
        self._reviewer = reviewer
        self._worker = worker or AsyncioWorker()
        self._timeout_sec = timeout_sec
        self._queue: list = []          # _Task, FIFO
        self._waiting: list = []        # _Task waiting for its retry time
        self._running: list = []        # _Attempt (including ones being cancelled)
        self._attempt_ids = itertools.count(1)
        self._auth_block_until = None
        self._auth_reason = ""
        self.attempts_started = 0

    # --- main loop API ---

    def submit(self, episode: tuple, evidence, now: float) -> AIUpdate:
        if len(self._queue) + len(self._waiting) >= QUEUE_MAX:
            return AIUpdate(episode, None, FAILED, f"API failed: queue full ({QUEUE_MAX} waiting)", now)
        self._queue.append(_Task(episode, evidence, now))
        return AIUpdate(episode, None, QUEUED, "queued", now)

    def maintain(self, now: float, is_live) -> list:
        """Collect results, cancel dead or expired work, schedule retries, start tasks. `is_live(episode)`
        says whether the registry still wants a result for that episode."""
        updates = []
        self._collect(now, is_live, updates)
        self._cancel_dead(now, is_live, updates)
        for task in [t for t in self._waiting if t.ready_at <= now]:
            self._waiting.remove(task)
            task.enqueued_at = now
            self._queue.insert(0, task)
        self._start(now, updates)
        return updates

    def close(self) -> None:
        for attempt in self._running:
            attempt.handle.cancel()
        self._queue.clear()
        self._waiting.clear()
        try:
            self._worker.call(self._reviewer.aclose())
        except Exception:
            pass
        self._worker.stop()
        self._running.clear()

    # --- introspection (tests, long-run checks) ---

    @property
    def queued(self) -> int:
        return len(self._queue)

    @property
    def retry_waiting(self) -> int:
        return len(self._waiting)

    @property
    def in_flight(self) -> int:
        return len(self._running)

    # --- internals ---

    def _collect(self, now: float, is_live, updates: list) -> None:
        for attempt in [a for a in self._running if a.handle.done()]:
            self._running.remove(attempt)
            task, aid, handle = attempt.task, attempt.attempt_id, attempt.handle
            if attempt.cancel_reason is not None:
                continue  # Already reported when it was cancelled.
            if handle.cancelled:
                updates.append(AIUpdate(task.episode, aid, FAILED, "API failed: request cancelled", now))
                continue
            exc = handle.exception
            if exc is None:
                result = handle.result
                updates.append(AIUpdate(task.episode, aid, result.outcome, result.explanation, now))
                continue
            error = classify(exc)
            if error.category == RETRYABLE and task.retries_left > 0 and is_live(task.episode):
                task.retries_left -= 1
                task.ready_at = now + RETRY_DELAY_SEC
                self._waiting.append(task)
                updates.append(AIUpdate(task.episode, aid, RETRY_WAIT, f"{error.message}; retry in "
                                        f"{RETRY_DELAY_SEC:g} s", now, retry_at=task.ready_at))
                continue
            if error.category == AUTH:
                self._auth_block_until = now + AUTH_BLOCK_SEC
                self._auth_reason = error.message
            updates.append(AIUpdate(task.episode, aid, FAILED, f"API failed: {error.message}", now))

    def _cancel_dead(self, now: float, is_live, updates: list) -> None:
        for attempt in self._running:
            if attempt.cancel_reason is None and not is_live(attempt.task.episode):
                attempt.cancel_reason = "event ended"
                attempt.handle.cancel()  # Cancels the asyncio task: the HTTP request is closed.
                updates.append(AIUpdate(attempt.task.episode, attempt.attempt_id, CANCELLED,
                                        "cancelled: event ended", now))
        for task in list(self._waiting):
            if not is_live(task.episode):
                self._waiting.remove(task)
                updates.append(AIUpdate(task.episode, None, CANCELLED, "cancelled: event ended", now))
        for task in list(self._queue):
            if not is_live(task.episode):
                self._queue.remove(task)
                updates.append(AIUpdate(task.episode, None, CANCELLED, "cancelled: event ended", now))
            elif now - task.enqueued_at > QUEUE_TTL_SEC:
                self._queue.remove(task)
                updates.append(AIUpdate(task.episode, None, CANCELLED,
                                        f"API failed: queued over {QUEUE_TTL_SEC:g} s", now))

    def _start(self, now: float, updates: list) -> None:
        while self._queue and len(self._running) < MAX_IN_FLIGHT:
            task = self._queue.pop(0)
            if self._auth_block_until is not None and now < self._auth_block_until:
                updates.append(AIUpdate(task.episode, None, FAILED,
                                        f"API failed: {self._auth_reason} (not sent)", now))
                continue
            aid = next(self._attempt_ids)
            review = self._reviewer.review
            handle = self._worker.start(lambda evidence=task.evidence: review(evidence), self._timeout_sec)
            self._running.append(_Attempt(task, aid, handle))
            self.attempts_started += 1
            updates.append(AIUpdate(task.episode, aid, REQUESTING, "requesting", now))
