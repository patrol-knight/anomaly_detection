"""Per-device, lightweight map-XY history for AI confirmation (loitering evidence).

One entry per resampled frame, at the resampler's own rate (no extra down-sampling). Each entry keeps the
frame's source timestamp and, for every person in that frame, the position the detectors already computed
(`DetectorPerson.position`, None when unknown). Nothing is filled in: a person absent from a frame has no
entry there, and a frame the device never produced has no entry at all (the grid gap shows it).

Storage is per frame, not per person, so a person who leaves leaves no empty container behind: their
samples age out with the frames. The window is fixed in source time.
"""

from collections import deque

from temporal.frames import to_ns

POSITION_HISTORY_SEC = 40.0


class PositionHistory(object):
    """Fixed source-time window of (ts_ns, ((person_id, (x, y) | None), ...)) entries. Main thread only."""

    def __init__(self, retention_sec: float = POSITION_HISTORY_SEC) -> None:
        self._retention_ns = to_ns(retention_sec)
        self._frames: deque = deque()

    def append(self, frame) -> None:
        """`frame` is a DetectorFrame. Its timestamps must increase; the caller resets on a regression."""
        if self._frames and frame.ts_ns <= self._frames[-1][0]:
            raise ValueError("position history timestamps must increase")
        self._frames.append((frame.ts_ns, tuple((p.person_id, p.position) for p in frame.persons)))
        cutoff = frame.ts_ns - self._retention_ns
        while self._frames and self._frames[0][0] < cutoff:
            self._frames.popleft()

    def window(self, start_ns: int, end_ns: int) -> tuple:
        """Entries with start_ns <= ts_ns <= end_ns, oldest first. The entries themselves are immutable."""
        return tuple(entry for entry in self._frames if start_ns <= entry[0] <= end_ns)

    @property
    def oldest_ns(self) -> int | None:
        return self._frames[0][0] if self._frames else None

    def __len__(self) -> int:
        return len(self._frames)
