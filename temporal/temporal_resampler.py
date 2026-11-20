from dataclasses import replace
from typing import Callable

from . import fov, joint_repair
from .buffers import NormalizedFrameQueue, RawTemporalBuffer
from .config import DeviceConfig, ResamplerConfig, UnknownDeviceError
from .frames import map_output, parse_map_frame
from .interpolation import exact_persons, interpolate_persons, with_stable_ids
from .timeline import TargetTimeline, starts_new_segment
from .track_stabilization import stable_ids

# device_id -> latest device-state dict (transport.device_state), or None when unavailable.
StateProvider = Callable[[str], "dict | None"]


class TemporalResampler:
    """Resamples one device's map-frame skeleton stream onto a uniform source-time grid (V1.1 + V1.2 FOV).

    Synchronous. On every push(), in this order:
      0. (V1.2) once the frame is accepted into the raw buffer, look up the device state once and
         store the frame's person FOV keep-mask; any state problem stores no mask (V1.1 behaviour);
      1. finalize the stable IDs of raw frames whose future ID evidence (+R) has arrived;
      2. emit every grid target whose context (+2R: right endpoint + its ID evidence) has arrived,
         from the observations the keep-masks leave visible;
      3. prune raw frames older than latest - retention (inclusive), retention >= 3R.
    Every finalized target is emitted, with persons=[] when nobody qualifies.

    V1.3 (temporal/joint_repair.py, master switch JOINT_REPAIR_ENABLED): inside step 2, the raw
    observations a target actually uses (exact frame, or each joint's interpolation endpoints) are
    repaired from raw references within the target's horizon [target + 2R - retention, target + R],
    and every output person is then limited to the sphere around its fixed median centre.
    """

    def __init__(self, device_id: str, target_fps: int, output_queue: NormalizedFrameQueue,
                 device_config: DeviceConfig, state_provider: StateProvider | None = None) -> None:
        self.device_id = device_id
        self._radius_ns = device_config.radius_ns
        self._retention_ns = device_config.retention_ns
        self._buffer = RawTemporalBuffer(retention_sec=device_config.raw_buffer_retention_ms / 1000)
        self._timeline = TargetTimeline(target_fps)
        self._queue = output_queue
        self._next_frame_index = 0
        self._stable_ids: dict = {}  # raw frame ts_ns -> stable ID per person (None = dropped)
        self.duplicates = 0
        # V1.2: without a provider there is no FOV filtering at all (pure V1.1).
        self._state_provider = state_provider
        self._fov_deg = device_config.fov_deg
        self._fov_range_m = device_config.fov_range_m
        self._fov_keep: dict = {}  # raw frame ts_ns -> keep flag per person; absent = no filtering
        self._fov_warnings = fov.SkipWarnings(device_id)
        # V1.3: per raw person-frame sphere (pure function of the raw frame + its final stable IDs).
        self._spheres: dict = {}  # raw frame ts_ns -> {stable ID: Sphere}
        self._repair_stats = joint_repair.RepairStats(device_id)

    @property
    def latest_ns(self) -> int | None:
        """Newest buffered raw source timestamp, or None before the first frame."""
        return self._buffer.latest_ns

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
        self._store_fov_keep(frame)

        latest_ns = self._buffer.latest_ns
        self._finalize_ids(latest_ns)
        emitted = 0
        for target_ns in self._timeline.due_targets(latest_ns, self.lookahead_ns):
            self._queue.put(self._build(target_ns))
            emitted += 1
        self._prune()
        return emitted

    def _store_fov_keep(self, frame) -> None:
        """V1.2: exactly one device-state lookup per accepted frame; the mask aligns with frame.persons."""
        if self._state_provider is None:
            return
        try:
            state = self._state_provider(self.device_id)
        except Exception as exc:  # Fail-open: the transport's problem must not stop resampling.
            self._fov_warnings.skipped(f"device state lookup failed ({exc!r})")
            return
        pose, reason = fov.camera_pose(self.device_id, state)
        if pose is None:
            self._fov_warnings.skipped(reason)
            return
        self._fov_keep[frame.ts_ns] = fov.keep_mask(frame.persons, pose, self._fov_deg, self._fov_range_m)
        self._fov_warnings.applied()

    def _visible_persons(self, frame) -> list:
        """Stable-ID persons of one raw frame that interpolation may use (V1.1 when the frame has no mask)."""
        persons, ids = frame.persons, self._stable_ids[frame.ts_ns]
        keep = self._fov_keep.get(frame.ts_ns)
        if keep is not None:
            persons = tuple(p for p, k in zip(persons, keep) if k)
            ids = tuple(i for i, k in zip(ids, keep) if k)
        return with_stable_ids(persons, ids)

    def _finalize_ids(self, latest_ns: int) -> None:
        window = self._buffer.snapshot(float("-inf"), latest_ns)  # Everything not yet pruned.
        for frame in window:  # Time order, so results do not depend on how many become ready at once.
            if frame.ts_ns not in self._stable_ids and frame.ts_ns + self._radius_ns <= latest_ns:
                self._stable_ids[frame.ts_ns] = stable_ids(frame, window, self._radius_ns)

    def _build(self, target_ns: int) -> dict:
        frames = self._buffer.snapshot(target_ns - self._radius_ns, target_ns + self._radius_ns)
        exact = next((f for f in frames if f.ts_ns == target_ns), None)
        if not joint_repair.JOINT_REPAIR_ENABLED:  # Exact V1.2 path.
            if exact is not None:
                persons = exact_persons(self._visible_persons(exact))
            else:
                observations = [(f.ts_ns, p) for f in frames for p in self._visible_persons(f)]
                persons = interpolate_persons(observations, target_ns, self._radius_ns)
        else:
            ctx = self._repair_context(target_ns)
            record = self._repair_stats.record_raw
            if exact is not None:
                visible = self._visible_persons(exact)
                visible = [joint_repair.repaired_person(ctx, exact.ts_ns, p, range(len(p.joints)), record)
                           for p in visible]
                persons = exact_persons(visible)
            else:
                observations = [(f.ts_ns, p) for f in frames for p in self._visible_persons(f)]
                observations = joint_repair.repair_interpolation_endpoints(
                    observations, target_ns, self._radius_ns, ctx, record)
                persons = interpolate_persons(observations, target_ns, self._radius_ns)
            persons = [joint_repair.limit_output_person(p, self._repair_stats.record_output) for p in persons]

        frame_index = self._next_frame_index
        self._next_frame_index += 1
        return map_output(self.device_id, target_ns, frame_index, persons)

    def _repair_context(self, target_ns: int) -> "joint_repair.RepairContext":
        """V1.3 reference horizon of one target: [target + 2R - retention, target + R].

        When the target is built (latest >= target + 2R) every raw frame up to target + R has its final
        stable ID, and no frame at or after target + 2R - retention has been pruned (the previous prune
        used a latest < target + 2R). Frames outside this horizon are never references, even if they
        happen to be buffered, so the result does not depend on call timing or emission order.
        """
        lo_ns = target_ns + self.lookahead_ns - self._retention_ns
        hi_ns = target_ns + self._radius_ns
        frames = [(f.ts_ns, self._visible_persons(f)) for f in self._buffer.snapshot(lo_ns, hi_ns)
                  if f.ts_ns in self._stable_ids]
        return joint_repair.RepairContext(frames, lo_ns, hi_ns, self._sphere)

    def _sphere(self, ts_ns: int, person) -> "joint_repair.Sphere":
        """Cached sphere of one raw person-frame (stable-ID visible person, raw joints)."""
        per_frame = self._spheres.setdefault(ts_ns, {})
        sphere = per_frame.get(person.person_id)
        if sphere is None:
            sphere = per_frame[person.person_id] = joint_repair.frame_sphere(person)
        return sphere

    def _prune(self) -> None:
        self._buffer.prune()
        latest_ns = self._buffer.latest_ns
        for ts_ns in [t for t in self._stable_ids if t < latest_ns - self._retention_ns]:
            del self._stable_ids[ts_ns]
        for ts_ns in [t for t in self._fov_keep if t < latest_ns - self._retention_ns]:
            del self._fov_keep[ts_ns]
        for ts_ns in [t for t in self._spheres if t < latest_ns - self._retention_ns]:
            del self._spheres[ts_ns]
        self._repair_stats.prune(latest_ns - self._retention_ns)
        self._repair_stats.maybe_log()


class ResamplerRouter:
    """One independent TemporalResampler per configured device, all feeding one shared queue.

    `state_provider` (V1.2) is shared by every device's resampler; None disables FOV filtering.
    """

    def __init__(self, config: ResamplerConfig, output_queue: NormalizedFrameQueue,
                 state_provider: StateProvider | None = None) -> None:
        self._config, self._queue, self._state_provider = config, output_queue, state_provider
        self.resamplers = {device_id: self._new(device_id) for device_id in config.devices}

    def _new(self, device_id: str) -> TemporalResampler:
        return TemporalResampler(device_id, self._config.target_fps, self._queue, self._config.devices[device_id],
                                 self._state_provider)

    def reset(self, device_id: str) -> None:
        """Fresh resampler for one configured device (e.g. after its source clock jumped backwards)."""
        self.resamplers[device_id] = self._new(device_id)

    def push(self, raw_frame: dict) -> int:
        """Route one raw frame. Raises UnknownDeviceError (no buffer allocated) for an unconfigured device."""
        if not isinstance(raw_frame, dict):
            raise ValueError(f"skeleton frame must be a JSON object, got {type(raw_frame).__name__}")
        device_id = raw_frame.get("device_id")
        resampler = self.resamplers.get(device_id)
        if resampler is None:
            raise UnknownDeviceError(device_id)
        return resampler.push(raw_frame)
