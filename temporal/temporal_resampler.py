from dataclasses import replace

from .buffers import NormalizedFrameQueue, RawTemporalBuffer
from .config import DeviceConfig, ResamplerConfig, UnknownDeviceError
from .frames import map_output, parse_map_frame
from .interpolation import exact_persons, interpolate_persons, with_stable_ids
from .timeline import TargetTimeline, starts_new_segment
from .track_stabilization import stable_ids


class TemporalResampler:
    """Resamples one device's map-frame skeleton stream onto a uniform source-time grid (V1.1).

    Synchronous. On every push(), in this order:
      1. finalize the stable IDs of raw frames whose future ID evidence (+R) has arrived;
      2. emit every grid target whose context (+2R: right endpoint + its ID evidence) has arrived;
      3. prune raw frames older than latest - retention (inclusive), retention >= 3R.
    Every finalized target is emitted, with persons=[] when nobody qualifies.
    """

    def __init__(self, device_id: str, target_fps: int, output_queue: NormalizedFrameQueue,
                 device_config: DeviceConfig) -> None:
        self.device_id = device_id
        self._radius_ns = device_config.radius_ns
        self._retention_ns = device_config.retention_ns
        self._buffer = RawTemporalBuffer(retention_sec=device_config.raw_buffer_retention_ms / 1000)
        self._timeline = TargetTimeline(target_fps)
        self._queue = output_queue
        self._next_frame_index = 0
        self._stable_ids: dict = {}  # raw frame ts_ns -> stable ID per person (None = dropped)
        self.duplicates = 0

    @property
    def lookahead_ns(self) -> int:
        return 2 * self._radius_ns

    def push(self, raw_frame: dict) -> int:
        """Ingest one raw frame. Returns how many normalized frames were emitted."""
        if raw_frame.get("device_id") != self.device_id:
            raise ValueError(f"resampler for {self.device_id!r} got frame from {raw_frame.get('device_id')!r}")

        frame = parse_map_frame(raw_frame)
        # As in V1.0, a detection without a tracker identity (person_id < 0) is not resampled.
        frame = replace(frame, persons=tuple(p for p in frame.persons if p.person_id >= 0))
        if self._buffer.has_timestamp(frame.ts_ns):
            self.duplicates += 1
            return 0  # Same capture timestamp already buffered: the first copy is the observation.
        if starts_new_segment(self._buffer.latest_ns, frame.ts_ns, self._retention_ns):
            self._timeline.reset(frame.ts_ns)  # No backfill across a source gap.
        if not self._buffer.append(frame):
            return 0  # Older than the retention cutoff.

        latest_ns = self._buffer.latest_ns
        self._finalize_ids(latest_ns)
        emitted = 0
        for target_ns in self._timeline.due_targets(latest_ns, self.lookahead_ns):
            self._queue.put(self._build(target_ns))
            emitted += 1
        self._prune()
        return emitted

    def _finalize_ids(self, latest_ns: int) -> None:
        window = self._buffer.snapshot(float("-inf"), latest_ns)  # Everything not yet pruned.
        for frame in window:  # Time order, so results do not depend on how many become ready at once.
            if frame.ts_ns not in self._stable_ids and frame.ts_ns + self._radius_ns <= latest_ns:
                self._stable_ids[frame.ts_ns] = stable_ids(frame, window, self._radius_ns)

    def _build(self, target_ns: int) -> dict:
        frames = self._buffer.snapshot(target_ns - self._radius_ns, target_ns + self._radius_ns)
        exact = next((f for f in frames if f.ts_ns == target_ns), None)
        if exact is not None:
            persons = exact_persons(with_stable_ids(exact.persons, self._stable_ids[exact.ts_ns]))
        else:
            observations = [
                (f.ts_ns, p) for f in frames for p in with_stable_ids(f.persons, self._stable_ids[f.ts_ns])
            ]
            persons = interpolate_persons(observations, target_ns, self._radius_ns)

        frame_index = self._next_frame_index
        self._next_frame_index += 1
        return map_output(self.device_id, target_ns, frame_index, persons)

    def _prune(self) -> None:
        self._buffer.prune()
        latest_ns = self._buffer.latest_ns
        for ts_ns in [t for t in self._stable_ids if t < latest_ns - self._retention_ns]:
            del self._stable_ids[ts_ns]


class ResamplerRouter:
    """One independent TemporalResampler per configured device, all feeding one shared queue."""

    def __init__(self, config: ResamplerConfig, output_queue: NormalizedFrameQueue) -> None:
        self.resamplers = {
            device_id: TemporalResampler(device_id, config.target_fps, output_queue, device_config)
            for device_id, device_config in config.devices.items()
        }

    def push(self, raw_frame: dict) -> int:
        """Route one raw frame. Raises UnknownDeviceError (no buffer allocated) for an unconfigured device."""
        if not isinstance(raw_frame, dict):
            raise ValueError(f"skeleton frame must be a JSON object, got {type(raw_frame).__name__}")
        device_id = raw_frame.get("device_id")
        resampler = self.resamplers.get(device_id)
        if resampler is None:
            raise UnknownDeviceError(device_id)
        return resampler.push(raw_frame)
