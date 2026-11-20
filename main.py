#!/usr/bin/env python3

import math
import os
import time
import logging
import threading
from collections import deque
from queue import Queue

import argparse
import yaml

from transport import ZenohTransport, new_anomaly_id
from anomaly_detection import (
    AnomalyRegistry, LoiteringDetector, LyingDownDetector, TrespassingDetector, parse_normalized_frame,
    parse_restricted_zones,
)
from anomaly_detection import camera_health, loitering, lying_down, trespassing
from anomaly_detection.ai_confirmation import (
    ClaudeReviewer, ReviewDispatcher, UnavailableReviewer, key_file_path, load_api_key,
)
from anomaly_detection.common import STALE_NS
from anomaly_detection.evidence import (
    EVIDENCE_SKELETON_SEC, POSITION_TYPES, geofence_hash, position_evidence, skeleton_evidence,
)
from anomaly_detection.position_history import PositionHistory
from anomaly_detection.registry import TRACK_HOLD_SEC
from temporal import NormalizedFrameQueue, RawTemporalBuffer, ResamplerRouter, UnknownDeviceError, parse_resampler_config
from temporal.frames import NS_PER_SEC, parse_map_frame, to_ns

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
DEFAULT_RESAMPLER_CONFIG = os.path.join(CONFIG_DIR, "temporal_resampler.yaml")
DEFAULT_GEOFENCE_CONFIG = os.path.join(CONFIG_DIR, "geofences.yaml")

# Full-skeleton history per device: the detectors' windows (2 s) plus the AI evidence look-back (5 s), 8 s.
HISTORY_SEC = 8.0
assert HISTORY_SEC >= max(lying_down.WINDOW_SEC, trespassing.WINDOW_SEC, 1.0 / loitering.EVAL_HZ,
                          EVIDENCE_SKELETON_SEC)
REFRESH_HZ = 1.0                # Wall clock: re-publish every unresolved active anomaly.
SILENT_DEVICE_SEC = 5.0         # Wall clock without raw frames before a device's state is dropped.
DEVICE_STATE_MAX_AGE_SEC = 2.0  # Older device state skips the V1.2 FOV filter for that frame.
MAINTENANCE_SEC = 0.5           # Wall clock: longest wait for a frame; AI results, retries, silent devices and
                                # the view are handled at least this often, even with no skeleton input.
FRAME_QUEUE_MAX = 64            # Receiver -> main loop hand-off; when full the oldest frame is dropped.
DROP_LOG_SEC = 30.0             # Wall clock: at most one "frames dropped" line per this period.
RECEIVER_JOIN_SEC = 2.0         # Shutdown: wait this long for the receiver thread once the transport is closed.
SOURCE_RESET_SEC = 5.0          # A raw frame this far behind its device's newest source time = clock reset.
CAMERA_REFRESH_HZ = camera_health.REFRESH_HZ  # Wall clock: re-publish every unresolved camera fault (4 Hz).
DEVICE_OFFLINE_SEC = SILENT_DEVICE_SEC  # Wall clock without any device state: the device itself is offline.
PUBLISH_LOG_SEC = 10.0          # How long the view lists a recent publish.
PUBLISH_LOG_MAX = 32


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


class Rate(object):
    """True at most once per period of whatever clock `now` comes from."""

    def __init__(self, period) -> None:
        self.period = period
        self.next = None

    def due(self, now) -> bool:
        if self.next is not None and now < self.next:
            return False
        self.next = now + self.period
        return True


class Cadence(object):
    """Like Rate, but on a fixed schedule: late ticks do not push later ones back, so a period of 0.25 s over
    irregular loop ticks still averages 4 per second. After a gap longer than one period it restarts from `now`."""

    def __init__(self, period: float) -> None:
        self.period = period
        self.next: float | None = None

    def due(self, now: float) -> bool:
        if self.next is not None and now < self.next:
            return False
        late = self.next is None or now - self.next >= self.period
        self.next = now + self.period if late else self.next + self.period
        return True

    def wait(self, now: float, longest: float) -> float:
        """Seconds until the next due time, at most `longest`."""
        return longest if self.next is None else min(longest, max(0.0, self.next - now))


class Periodic(object):
    """Runs a detector at a fixed rate of normalized source time (not wall clock)."""

    def __init__(self, detector, hz: float) -> None:
        self.detector = detector
        self.rate = Rate(round(NS_PER_SEC / hz))

    def run(self, history: RawTemporalBuffer, now_ns: int) -> list:
        return self.detector.detect(history, now_ns) if self.rate.due(now_ns) else []


class DeviceDetectors(object):
    """One device's read-only normalized-frame history and its detectors. person_id is per device.

    Two histories of the same resampled frames, both in fixed source-time windows: the full DetectorFrames
    for HISTORY_SEC (detectors + skeleton evidence) and a light map-XY PositionHistory (loitering evidence).
    """

    def __init__(self, device_id: str, zones: dict, target_fps: int) -> None:
        self.device_id = device_id
        self.zones = zones
        self.target_fps = target_fps
        # History holds DetectorFrames (map-frame joints + derived XY) in the resampler's ordered buffer.
        self.history = RawTemporalBuffer(retention_sec=HISTORY_SEC)
        self.positions = PositionHistory()
        self.latest_ns: int | None = None
        self.latest_positions: dict[int, tuple] = {}  # person_id -> map XY in the latest frame (known only)
        self._last_seen_ns: dict[int, int] = {}
        self.lying_down = Periodic(LyingDownDetector(device_id), lying_down.EVAL_HZ)
        self.trespassing = Periodic(TrespassingDetector(device_id, zones, target_fps), trespassing.EVAL_HZ)
        self.loitering = Periodic(LoiteringDetector(device_id), loitering.EVAL_HZ)

    def update(self, normalized_frame: dict) -> list:
        """Returns rising-edge events (for logging); the registry syncs against active_observations().
        Source time must increase; the caller starts a new device session when it does not."""
        frame = parse_normalized_frame(normalized_frame)
        if self.latest_ns is not None and frame.ts_ns <= self.latest_ns:
            raise ValueError("normalized timestamps went backwards: start a new device session")
        self.latest_ns = frame.ts_ns
        self.history.append(frame)
        self.history.prune()
        self.positions.append(frame)
        self.latest_positions = {p.person_id: p.position for p in frame.persons if p.position is not None}
        for person in frame.persons:
            self._last_seen_ns[person.person_id] = frame.ts_ns
        lying_events = self.lying_down.run(self.history, frame.ts_ns)
        trespassing_events = self.trespassing.run(self.history, frame.ts_ns)
        loitering_events = self.loitering.run(self.history, frame.ts_ns)
        return lying_events + trespassing_events + loitering_events

    def outcomes(self) -> list:
        """(person_id, type, ts_ns, outcome) of every evaluation made on the latest frame."""
        return [
            (person_id, anomaly_type, ts_ns, outcome)
            for anomaly_type, periodic in (("lying_down", self.lying_down), ("trespassing", self.trespassing),
                                           ("loitering", self.loitering))
            for person_id, (ts_ns, outcome) in periodic.detector.last_outcome.items()
            if ts_ns == self.latest_ns
        ]

    def tracked_persons(self) -> set:
        """Person IDs seen within the detectors' STALE_SEC (source time)."""
        return set(self._last_seen_ns)

    def forget_stale_persons(self) -> list:
        """Person IDs not seen for longer than the detectors' STALE_SEC (source time); forgotten here too."""
        stale = [pid for pid, ts in self._last_seen_ns.items() if self.latest_ns - ts > STALE_NS]
        for pid in stale:
            del self._last_seen_ns[pid]
        return stale

    def evidence(self, key):
        """Immutable evidence snapshot for a new episode, ending at the frame that started it."""
        if key.anomaly_type in POSITION_TYPES:
            return position_evidence(key.anomaly_type, self.device_id, key.person_id, self.positions,
                                     self.latest_ns, self.target_fps)
        zones = self.zones if key.anomaly_type == "trespassing" else None
        return skeleton_evidence(key.anomaly_type, self.device_id, key.person_id, self.history, self.latest_ns,
                                 self.target_fps, zones)

    def active_observations(self) -> list:
        """Latest observation of every currently active (person, type), across all three detectors."""
        return [
            event
            for periodic in (self.lying_down, self.trespassing, self.loitering)
            for event in periodic.detector.active.values()
        ]


def publish(transport: ZenohTransport, payload: dict, rejected: set | None = None) -> bool:
    """`rejected` (optional): anomaly_ids whose rejection was already logged; each is logged once."""
    try:
        transport.publish_anomaly(**payload)
        return True
    except ValueError as exc:  # Contract violation: skip this anomaly, keep the others running.
        if rejected is None or payload["anomaly_id"] not in rejected:
            if rejected is not None:
                rejected.add(payload["anomaly_id"])
            print(f"[main] not publishing {payload['anomaly_id']}: {exc}")
        return False


class CameraHealthInput(object):
    """`devices/{id}/state` -> the registry's camera faults. The transport's callback only queues each state
    (Zenoh's thread) and wakes the main loop; every state is evaluated on the main thread in arrival order.

    Independent of skeleton frames: works with no person, before any skeleton frame and after the skeleton
    stream stops. A device whose states stop for DEVICE_OFFLINE_SEC is offline and its fault ends with it.
    """

    def __init__(self, transport, wake=None) -> None:
        self._states: Queue = Queue()
        self._wake = wake
        self.last_state_at: dict[str, float] = {}   # device_id -> clock() of its latest state (any content)
        self._last_xy: dict[str, tuple] = {}        # device_id -> latest valid pose XY
        self._malformed_logged: set = set()
        self.refresh = Cadence(1.0 / CAMERA_REFRESH_HZ)
        self.last_sent: dict[str, float] = {}       # anomaly_id -> clock() of its latest publish attempt
        transport.on_device_state(self._on_state)

    def _on_state(self, state: dict) -> None:  # Zenoh's thread: keep it short.
        self._states.put(state)
        if self._wake is not None:
            self._wake()

    def process(self, registry: AnomalyRegistry, now: float) -> list:
        """Apply every queued state, then end the faults of offline devices. Returns [(change, device_id)],
        change in created / changed / recovered / offline."""
        changes = []
        while not self._states.empty():
            state = self._states.get_nowait()
            device_id = state["device_id"]
            self.last_state_at[device_id] = now  # Any state shows the device is online, even a skipped one.
            xy = camera_health.tower_xy(state)
            if xy is not None:
                self._last_xy[device_id] = xy
            try:
                reasons = camera_health.evaluate(state)
            except ValueError as exc:
                if device_id not in self._malformed_logged:
                    self._malformed_logged.add(device_id)
                    print(f"[main] {device_id}: skipping malformed camera health ({exc}); logged once per device")
                continue
            if reasons is None:
                continue  # No usable measurement: the last valid judgment stands.
            change = registry.camera_health(device_id, reasons, self._last_xy.get(device_id))
            if change is not None:
                changes.append((change, device_id))
        for device_id in [d for d in registry.cameras if now - self.last_state_at.get(d, now) > DEVICE_OFFLINE_SEC]:
            registry.camera_offline(device_id)
            changes.append(("offline", device_id))
        current = {f.anomaly_id for f in registry.cameras.values()}
        self.last_sent = {i: t for i, t in self.last_sent.items() if i in current}
        return changes

    def refresh_payloads(self, registry: AnomalyRegistry, now: float) -> list:
        """At the 4 Hz cadence: every unresolved camera fault, except one just sent on creation (less than half a
        period ago), so a fault created right before a refresh slot is not sent twice."""
        if not self.refresh.due(now):
            return []
        return [p for p in registry.camera_payloads()
                if now - self.last_sent.get(p["anomaly_id"], -math.inf) >= self.refresh.period / 2.0]

    def wait(self, registry: AnomalyRegistry, now: float, longest: float) -> float:
        """How long the main loop may block: until the next 4 Hz camera refresh while one is being published."""
        return self.refresh.wait(now, longest) if registry.camera_payloads() else longest


def forget_silent_devices(last_seen: dict, devices: dict, registry: AnomalyRegistry, now: float) -> None:
    """A device silent for SILENT_DEVICE_SEC stops refreshing; if it returns, it starts from scratch."""
    for device_id in [d for d, seen in last_seen.items() if now - seen > SILENT_DEVICE_SEC]:
        del last_seen[device_id]
        devices.pop(device_id, None)
        registry.drop_device(device_id)
        print(f"[main] {device_id} silent for over {SILENT_DEVICE_SEC:.0f}s, dropped its detector state and anomalies"
              " (tracked trespassing events stay at their last position until their hold ends)")


STREAM_END = object()  # Frame-source result: the skeleton stream has ended (transport closed).


class SkeletonReceiver(object):
    """Reads `transport.subscribe_skeletons()` on its own thread into a bounded queue for the main loop.

    The transport's generator blocks until a frame arrives, so the main loop cannot read it directly and still
    handle AI results while the stream is silent. This thread only moves decoded frames into a deque of
    FRAME_QUEUE_MAX (oldest dropped when full, like the transport's own ring); it never touches the registry,
    detectors or view. The main loop waits on it at most `timeout` seconds per get().

    The thread ends when the stream ends, i.e. when the transport is closed (that undeclares the subscriber
    and ends its iterator), or at the next frame after stop(). It is a daemon so it can never keep the
    process alive; the owner closes the transport and then join()s it.
    """

    def __init__(self, transport, maxlen: int = FRAME_QUEUE_MAX) -> None:
        self._frames = transport.subscribe_skeletons()  # Subscribe on the caller's thread: errors surface here.
        self._items: deque = deque(maxlen=maxlen)
        self._ready = threading.Condition()
        self._stop = threading.Event()
        self._ended = False
        self._woken = False
        self._error: BaseException | None = None
        self.dropped = 0
        self._dropped_logged = 0
        self._drop_logged_at: float | None = None
        self._thread = threading.Thread(target=self._run, name="skeleton-receiver", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            for frame in self._frames:
                if self._stop.is_set():
                    break
                with self._ready:
                    if len(self._items) == self._items.maxlen:
                        self.dropped += 1
                    self._items.append(frame)
                    self._ready.notify()
        except BaseException as exc:  # Handed to the main loop, which re-raises it as before.
            self._error = exc
        finally:
            with self._ready:
                self._ended = True
                self._ready.notify_all()

    def get(self, timeout: float):
        """The oldest queued frame; None if none arrived within `timeout`; STREAM_END once the stream ended
        and the queue is drained. Re-raises an error from the stream. Main thread only."""
        with self._ready:
            self._ready.wait_for(lambda: self._items or self._ended or self._woken, timeout=timeout)
            self._woken = False
            item = self._items.popleft() if self._items else (STREAM_END if self._ended else None)
            dropped = self.dropped
        self._log_drops(dropped)
        if item is STREAM_END and self._error is not None:
            raise self._error
        return item

    def _log_drops(self, dropped: int) -> None:
        now = time.monotonic()
        if dropped > self._dropped_logged and (self._drop_logged_at is None or now - self._drop_logged_at >= DROP_LOG_SEC):
            print(f"[main] main loop fell behind: dropped {dropped - self._dropped_logged} oldest skeleton frame(s)")
            self._dropped_logged, self._drop_logged_at = dropped, now

    def wake(self) -> None:
        """Make a waiting get() return now (None if no frame is queued). Any thread."""
        with self._ready:
            self._woken = True
            self._ready.notify_all()

    def stop(self) -> None:
        """Ask the thread to end; it does at its next frame, or when the transport is closed."""
        self._stop.set()

    def join(self, timeout: float) -> bool:
        """True once the thread has ended."""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


class IteratorReceiver(object):
    """Synchronous frame source for replays and tests whose iterator drives a fake clock: no thread, no
    read-ahead. A None item from the iterator stands for an idle wait with no input."""

    def __init__(self, frames) -> None:
        self._frames = iter(frames)

    def get(self, timeout: float):
        return next(self._frames, STREAM_END)

    def stop(self) -> None:
        pass

    def join(self, timeout: float) -> bool:
        return True


def source_clock_reset(router, raw_frame: dict) -> bool:
    """True when a configured device's raw timestamp is SOURCE_RESET_SEC behind its newest one. Without a
    reset the resampler would reject every frame until the source clock caught up again."""
    resampler = router.resamplers.get(raw_frame.get("device_id"))
    latest = resampler.latest_ns if resampler is not None else None
    return latest is not None and to_ns(raw_frame["timestamp"]) < latest - to_ns(SOURCE_RESET_SEC)


class PublishLog(object):
    """Recent publishes for the local view only: anomaly_id -> (clock time, types). Bounded in time and size."""

    def __init__(self) -> None:
        self._entries: dict = {}

    def record(self, payload: dict, now: float) -> None:
        self._entries.pop(payload["anomaly_id"], None)
        self._entries[payload["anomaly_id"]] = (now, tuple(payload["types"]), payload["confidence"])
        self.prune(now)

    def prune(self, now: float) -> None:
        for anomaly_id in [a for a, e in self._entries.items() if now - e[0] > PUBLISH_LOG_SEC]:
            del self._entries[anomaly_id]
        while len(self._entries) > PUBLISH_LOG_MAX:
            self._entries.pop(next(iter(self._entries)))

    def snapshot(self) -> tuple:
        return tuple((a, *e) for a, e in self._entries.items())

    def __len__(self) -> int:
        return len(self._entries)


def default_reviewer(key_file: str | None = None):
    """The Claude reviewer from the key file (read once, never printed); without a usable key, a reviewer
    that fails every review locally with the reason, so detection and publishing carry on unchanged."""
    path = key_file_path(key_file)
    key, problem = load_api_key(path)
    if key is None:
        print(f"[main] AI confirmation disabled by a local configuration problem: {problem} ({path}). "
              "Rule-based detection and publishing continue; no API request is sent and every event stays "
              "pending with 'API failed'")
        return UnavailableReviewer(problem)
    return ClaudeReviewer(key)


def run(transport: ZenohTransport, config: dict, zones: dict, clock=time.monotonic, visualize: bool = False,
        reviewer=None, view=None, receiver=None) -> None:
    """Main loop on a connected transport. Everything here runs on the caller's thread; `clock` is a
    monotonic wall clock (also used for the AI queue, retries and the view's display timers).

    Skeleton frames come from `receiver` (default: a SkeletonReceiver thread on `transport`). The loop waits
    at most MAINTENANCE_SEC for a frame, so AI results, retries, silent-device cleanup and the view advance
    with no skeleton input. Only this thread modifies the registry. run() returns when the stream ends; on
    any exit it stops the receiver, whose thread ends once the caller closes the transport.

    visualize=True opens the live 3D view in its own process; it only ever reads copies of the latest
    state, so detection never waits for it and keeps running when its window is closed. `view` may pass an
    already started Visualizer instead.

    `reviewer` is the AI reviewer (main() passes the Claude one). run() itself never reads the key: without
    a reviewer every review fails locally and nothing is sent.
    """
    settings  = parse_resampler_config(config)  # Fails at startup on a missing or invalid device entry.
    if visualize and view is None:
        from visualization import start_visualizer  # GUI-free import; Qt is loaded in the viewer process only.
        view = start_visualizer(transport, settings, zones, state_max_age_sec=DEVICE_STATE_MAX_AGE_SEC)
    dispatcher = ReviewDispatcher(reviewer or UnavailableReviewer("no reviewer configured"))
    try:
        if receiver is None:
            receiver = SkeletonReceiver(transport)
        _loop(transport, settings, zones, clock, view, dispatcher, receiver)
    finally:
        if receiver is not None:
            receiver.stop()
        dispatcher.close()
        if view is not None:
            view.close()


def _process_device_frame(frame: dict, devices: dict, registry: AnomalyRegistry, dispatcher, zones: dict,
                          settings, clock) -> list:
    """Detectors + registry + AI submission for one normalized frame. Returns newly created event keys."""
    device_id = frame["device_id"]
    detectors = devices.get(device_id)
    if detectors is not None and detectors.latest_ns is not None and to_ns(frame["timestamp"]) <= detectors.latest_ns:
        print(f"[main] {device_id} source time went backwards: new device session, old events dropped")
        detectors = None
    if detectors is None:
        registry.start_session(device_id)
        detectors = devices[device_id] = DeviceDetectors(device_id, zones, settings.target_fps)
    try:
        detectors.update(frame)
    except Exception as exc:  # Normalized frames come from our own resampler: a bug either side.
        print(f"[main] internal error in the detectors for {device_id!r} "
              f"at t={frame.get('timestamp')!r}: {exc!r}")
        raise
    detectors.forget_stale_persons()
    # Only persons still tracked here: a detector may hold a stale person's last observation until its own
    # next evaluation, and that must not re-create an episode for someone who has left.
    tracked = detectors.tracked_persons()
    observations = [o for o in detectors.active_observations() if o.person_id in tracked]
    created = registry.sync(device_id, observations, detectors.outcomes(), tracked=tracked,
                            positions=(detectors.latest_ns, detectors.latest_positions))
    for key in registry.take_new_episodes():
        # Snapshot now, on this thread; the worker never reads a live buffer.
        registry.apply_ai_update(dispatcher.submit(key, detectors.evidence(key), clock()))
    return created


def _apply_ai(dispatcher, registry: AnomalyRegistry, now: float) -> None:
    for update in dispatcher.maintain(now, registry.is_live):
        line = registry.apply_ai_update(update)
        if line is not None:
            k = update.episode
            print(f"[main] {line}: {k.anomaly_type} person {k.person_id} from {k.device_id}: {update.detail}")


def _loop(transport: ZenohTransport, settings, zones: dict, clock, view, dispatcher, receiver) -> None:
    queue     = NormalizedFrameQueue(maxlen=settings.queue_maxlen)
    # One independent resampler per configured device. V1.2: each accepted raw frame looks up its
    # device state once (in-memory cache, non-blocking) for the person FOV filter.
    router    = ResamplerRouter(
        settings, queue,
        state_provider=lambda device_id: transport.device_state(device_id, max_age_sec=DEVICE_STATE_MAX_AGE_SEC),
    )
    registry  = AnomalyRegistry(new_id=new_anomaly_id, mono=clock)
    registry.geofence_hash = geofence_hash(zones)  # Static zones; trespassing results are bound to this hash.
    refresh   = Rate(1.0 / REFRESH_HZ)
    resolved  = Queue()                    # anomaly_ids pushed from Zenoh's thread, applied here
    published = PublishLog()
    devices: dict[str, DeviceDetectors] = {}
    last_seen: dict[str, float] = {}       # device_id -> clock() at its last raw frame

    transport.on_anomaly_resolved(lambda feedback: resolved.put(feedback["anomaly_id"]))
    cameras   = CameraHealthInput(transport, wake=getattr(receiver, "wake", None))
    rejected: set = set()                  # anomaly_ids whose publish the transport rejected (logged once)
    # Keeps this process alive on its own until the stream ends. get() returns None after MAINTENANCE_SEC
    # without input (sooner for a device state or a due 4 Hz camera refresh), so results, retries, silent
    # devices, camera health and the view keep being handled.
    while True:
        raw_frame = receiver.get(cameras.wait(registry, clock(), MAINTENANCE_SEC))
        if raw_frame is STREAM_END:
            return
        now = clock()
        # Before this frame is processed, so a device returning from silence can't revive old events.
        forget_silent_devices(last_seen, devices, registry, now)
        # Before any human publish below, so a new fault suspends that device's events in this same cycle.
        _apply_camera_health(transport, registry, cameras, published, rejected, now)
        if raw_frame is None:  # Idle tick: AI results, retries, timeouts and the view still advance.
            _apply_ai(dispatcher, registry, now)
            _finish_cycle(transport, registry, resolved, refresh, published, view, now, cameras, rejected)
            continue
        if view is not None:
            view.anomalies(registry, published.snapshot())
        try:
            parse_map_frame(raw_frame)  # Wire contract check only; the resampler parses it again.
        except ValueError as exc:
            print(f"[main] dropping malformed skeleton frame: {exc}")
            continue
        if source_clock_reset(router, raw_frame):
            device_id = raw_frame["device_id"]
            print(f"[main] {device_id} source time jumped back over {SOURCE_RESET_SEC:.0f}s: "
                  "new device session, its resampler, history and anomalies start from scratch")
            router.reset(device_id)
            devices.pop(device_id, None)
            registry.drop_device(device_id)
        try:
            router.push(raw_frame)
        except UnknownDeviceError as exc:
            print(f"[main] rejecting skeleton frame: {exc}")
            continue
        except Exception as exc:  # Input already validated: this is a bug, not bad data.
            print(f"[main] internal error in the temporal resampler for {raw_frame.get('device_id')!r}: {exc!r}")
            raise
        last_seen[raw_frame["device_id"]] = now

        for frame in queue.drain():
            created = _process_device_frame(frame, devices, registry, dispatcher, zones, settings, clock)
            if view is not None:
                view.frame(frame)  # Exactly what the detectors just consumed (read-only).
            for key in created:
                payload = registry.payload(key)  # New event: publish now, not at the next refresh.
                if registry.suspended(key[0]):
                    print(f"[main] new anomaly {payload['anomaly_id']} {payload['types']} person {key[1]} from "
                          f"{key[0]}: not published while {key[0]}'s camera is unhealthy")
                elif publish(transport, payload):
                    published.record(payload, now)
                    print(f"[main] new anomaly {payload['anomaly_id']} {payload['types']} person {key[1]} from {key[0]}")
        _apply_ai(dispatcher, registry, now)  # Starts newly queued reviews without waiting for the next tick.
        _finish_cycle(transport, registry, resolved, refresh, published, view, now, cameras, rejected)


def human_payloads(registry: AnomalyRegistry, device_id: str | None = None) -> list:
    """Refresh payloads of the human events AD may send now: every unresolved one whose source device's camera
    is not unhealthy (optionally of one device only). The registry keeps the suspended ones up to date."""
    return [p for p in registry.payloads() if not registry.suspended(p["source_device_id"])
            and (device_id is None or p["source_device_id"] == device_id)]


def _apply_camera_health(transport, registry: AnomalyRegistry, cameras: CameraHealthInput, published: PublishLog,
                         rejected: set, now: float) -> None:
    for change, device_id in cameras.process(registry, now):
        fault = registry.cameras.get(device_id)
        if change == "created":
            reasons = camera_health.reason_text(fault.reasons)
            print(f"[main] {device_id} camera unhealthy ({reasons}): event {fault.anomaly_id}, no AI review; "
                  f"its human anomalies are not published until the camera recovers")
            payload = registry.camera_payload(fault)  # Publish now, not at the next 4 Hz refresh.
            if payload is None:
                print(f"[main] {device_id} has no pose yet: camera event published once it reports one")
            else:
                cameras.last_sent[payload["anomaly_id"]] = now
                if publish(transport, payload, rejected):
                    published.record(payload, now)
        elif change == "changed":
            print(f"[main] {device_id} camera unhealthy, reasons now {camera_health.reason_text(fault.reasons)} "
                  f"(same event {fault.anomaly_id})")
        else:
            print(f"[main] {device_id} camera " + ("recovered" if change == "recovered" else
                  f"event ended: no device state for {DEVICE_OFFLINE_SEC:g}s (device offline)") +
                  ": publication of its human anomalies resumes")
            # Resume now with the same ids and latest positions, not at the next 1 Hz refresh.
            for payload in human_payloads(registry, device_id):
                if publish(transport, payload):
                    published.record(payload, now)


def _finish_cycle(transport, registry: AnomalyRegistry, resolved: Queue, refresh: Rate, published: PublishLog,
                  view, now: float, cameras: CameraHealthInput | None = None, rejected: set | None = None) -> None:
    published.prune(now)
    while not resolved.empty():
        anomaly_id = resolved.get_nowait()
        if registry.resolve(anomaly_id):
            print(f"[main] {anomaly_id} resolved by the operator, no longer publishing it")
    # Runs on idle ticks too, so a hold ends on time even when the device sends nothing at all.
    for key in registry.expire(now):
        print(f"[main] {key.anomaly_type} tracking of person {key.person_id} from {key.device_id} ended: "
              f"not observed for {TRACK_HOLD_SEC:g}s")

    if refresh.due(now):
        for payload in human_payloads(registry):
            if publish(transport, payload):
                published.record(payload, now)
    if cameras is not None:
        for payload in cameras.refresh_payloads(registry, now):
            cameras.last_sent[payload["anomaly_id"]] = now
            if publish(transport, payload, rejected):
                published.record(payload, now)
    if view is not None:
        view.anomalies(registry, published.snapshot())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    parser.add_argument("--visualize", action="store_true",
                        help="open the live 3D view (needs requirements-visualize.txt and a display)")
    parser.add_argument("--claude-api-key-file", default=None,
                        help="file holding the Claude API key: one key line, # comments and blank lines "
                             "ignored (default: $CLAUDE_API_KEY_FILE, else config/claude_api_key in this "
                             "repository)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    config    = load_config(args.resampler_config)
    zones     = parse_restricted_zones(load_config(args.geofence_config))
    transport = ZenohTransport(router=args.zenoh_router)
    receiver = None

    try:
        transport.connect()
        print(f"[main] connected to {args.zenoh_router}, {len(zones)} restricted zone(s), waiting for skeleton frames")
        receiver = SkeletonReceiver(transport)
        run(transport, config, zones, visualize=args.visualize, reviewer=default_reviewer(args.claude_api_key_file),
            receiver=receiver)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()  # Ends the skeleton subscription, and with it the receiver thread.
        if receiver is not None:
            receiver.stop()
            if not receiver.join(RECEIVER_JOIN_SEC):
                print(f"[main] skeleton receiver thread still running {RECEIVER_JOIN_SEC:g}s after close (daemon)")


if __name__ == "__main__":
    main()
