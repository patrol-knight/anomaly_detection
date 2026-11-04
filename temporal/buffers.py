import threading
from bisect import bisect_left, bisect_right, insort
from collections import deque
from operator import attrgetter

from .frames import RawFrame, to_ns

# Algorithm hyperparameters. Not user-facing config.
RAW_RETENTION_SEC = 1.0

_ts = attrgetter("ts_ns")


class RawTemporalBuffer:
    """Timestamp-ordered raw frames of one device, kept for RAW_RETENTION_SEC of source time."""

    def __init__(self, retention_sec: float = RAW_RETENTION_SEC) -> None:
        self._retention_ns = to_ns(retention_sec)
        self._frames: list = []
        self._lock = threading.Lock()

    def append(self, frame: RawFrame) -> bool:
        """Insert in timestamp order. Returns False if the frame is older than the retention cutoff."""
        with self._lock:
            if self._frames and frame.ts_ns < self._frames[-1].ts_ns - self._retention_ns:
                return False
            insort(self._frames, frame, key=_ts)
            return True

    def prune(self) -> None:
        """Drop frames older than latest - retention. A frame exactly at the cutoff is kept."""
        with self._lock:
            if self._frames:
                cutoff = self._frames[-1].ts_ns - self._retention_ns
                del self._frames[:bisect_left(self._frames, cutoff, key=_ts)]

    def has_timestamp(self, ts_ns: int) -> bool:
        with self._lock:
            i = bisect_left(self._frames, ts_ns, key=_ts)
            return i < len(self._frames) and self._frames[i].ts_ns == ts_ns

    def snapshot(self, start_ns: int, end_ns: int) -> tuple:
        """Immutable copy of frames with start_ns <= ts_ns <= end_ns."""
        with self._lock:
            lo = bisect_left(self._frames, start_ns, key=_ts)
            hi = bisect_right(self._frames, end_ns, key=_ts)
            return tuple(self._frames[lo:hi])

    @property
    def latest_ns(self) -> int | None:
        with self._lock:
            return self._frames[-1].ts_ns if self._frames else None

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)


class NormalizedFrameQueue:
    """Bounded output queue shared by all devices' resamplers."""

    def __init__(self, maxlen: int = 128) -> None:
        self._frames: deque = deque()
        self._maxlen = maxlen
        self._dropped = 0
        self._lock = threading.Lock()

    def put(self, frame: dict) -> None:
        with self._lock:
            # Drop oldest to keep real-time data fresh.
            if len(self._frames) >= self._maxlen:
                self._frames.popleft()
                self._dropped += 1
            self._frames.append(frame)

    def get(self) -> dict | None:
        with self._lock:
            return self._frames.popleft() if self._frames else None

    def drain(self) -> list:
        with self._lock:
            frames = list(self._frames)
            self._frames.clear()
            return frames

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)
