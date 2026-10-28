from .buffers import NormalizedFrameQueue, RawTemporalBuffer
from .frames import filter_valid_persons, parse_frame, to_output
from .interpolation import (
    INTERPOLATION_WINDOW_NS, exact_frame, exact_persons, has_bracketing_frames, interpolate_persons, window_frames,
)
from .timeline import TargetTimeline, starts_new_segment
from .track_stabilization import TRACK_ID_WINDOW_NS, stabilize_ids

# Future (and past) context a target needs: interpolation endpoints plus their ID evidence.
REQUIRED_LOOKAHEAD_NS = INTERPOLATION_WINDOW_NS + TRACK_ID_WINDOW_NS


class TemporalResampler:
    """Resamples one device's irregular skeleton stream onto a uniform source-time grid.

    Synchronous: push() emits every target whose future context has arrived and that raw frames support
    (exact hit, or frames on both sides) into the shared queue. Unsupported targets leave timestamp gaps.
    """

    def __init__(self, device_id: str, target_fps: int, output_queue: NormalizedFrameQueue) -> None:
        self.device_id = device_id
        self._buffer = RawTemporalBuffer()
        self._timeline = TargetTimeline(target_fps)
        self._queue = output_queue
        self._next_frame_index = 0

    def push(self, raw_frame: dict) -> int:
        """Ingest one raw frame. Returns how many normalized frames were emitted."""
        if raw_frame.get("device_id") != self.device_id:
            raise ValueError(f"resampler for {self.device_id!r} got frame from {raw_frame.get('device_id')!r}")

        frame = parse_frame(raw_frame)
        if starts_new_segment(self._buffer.latest_ns, frame.ts_ns):
            self._timeline.reset(frame.ts_ns)  # No backfill across a source gap.
        if not self._buffer.append(frame):
            return 0  # Older than the retention cutoff.

        emitted = 0
        for target_ns in self._timeline.due_targets(self._buffer.latest_ns, REQUIRED_LOOKAHEAD_NS):
            frame = self._build(target_ns)
            if frame is not None:
                self._queue.put(frame)
                emitted += 1
        self._buffer.prune()  # After emitting, so due targets still saw their full context.
        return emitted

    def _build(self, target_ns: int) -> dict | None:
        snapshot = self._buffer.snapshot(target_ns - REQUIRED_LOOKAHEAD_NS, target_ns + REQUIRED_LOOKAHEAD_NS)
        frames = filter_valid_persons(snapshot)

        exact = exact_frame(frames, target_ns)
        if exact is not None:
            persons = exact_persons(stabilize_ids(frames, [exact])[0])
        elif has_bracketing_frames(frames, target_ns):
            persons = interpolate_persons(stabilize_ids(frames, window_frames(frames, target_ns)), target_ns)
        else:
            return None  # No source data around this target: leave a timestamp gap, not persons=[].

        frame_index = self._next_frame_index
        self._next_frame_index += 1
        return to_output(self.device_id, target_ns, frame_index, persons)
