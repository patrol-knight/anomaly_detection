from .buffers import RAW_RETENTION_SEC
from .frames import NS_PER_SEC, to_ns

# Algorithm hyperparameters. Not user-facing config.
DISCONTINUITY_SEC = RAW_RETENTION_SEC

DISCONTINUITY_NS = to_ns(DISCONTINUITY_SEC)


def starts_new_segment(latest_ns: int | None, ts_ns: int, discontinuity_ns: int = DISCONTINUITY_NS) -> bool:
    """True for the first frame, or after a source gap longer than discontinuity_ns."""
    return latest_ns is None or ts_ns - latest_ns > discontinuity_ns


class TargetTimeline:
    """Uniform source-time grid t_n = anchor + n / fps, in integer ns."""

    def __init__(self, target_fps: int) -> None:
        if not isinstance(target_fps, int) or target_fps <= 0:
            raise ValueError(f"target_fps must be a positive int, got {target_fps!r}")
        self.target_fps = target_fps
        self.anchor_ns: int | None = None
        self.index = 0

    def reset(self, anchor_ns: int) -> None:
        self.anchor_ns = anchor_ns
        self.index = 0

    def target_ns(self, index: int) -> int:
        # Computed from index, not accumulated, so the grid never drifts.
        return self.anchor_ns + index * NS_PER_SEC // self.target_fps

    def due_targets(self, latest_ns: int, lookahead_ns: int) -> list:
        """Consume and return every pending target whose future context has arrived."""
        due = []
        while self.anchor_ns is not None and self.target_ns(self.index) + lookahead_ns <= latest_ns:
            due.append(self.target_ns(self.index))
            self.index += 1
        return due
