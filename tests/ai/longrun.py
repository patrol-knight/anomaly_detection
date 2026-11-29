"""Long-run driver for the AI-confirmation state (MOCK reviewer, simulated clock). Used by test_long_run.py
and by a longer manual run. People are SYNTHETIC: the small deterministic generator below (Segment, Person,
Sensor) builds map-frame COCO-17 skeletons from fixed body poses; it is test-only, not a demo tool."""

import asyncio
import gc
import math
import random
import threading
import time
import tracemalloc
import weakref

import main
from anomaly_detection.ai_confirmation import ReviewDispatcher, ReviewError, ReviewResult
from tests.skeletons import COCO_CONNECTIONS, LYING, UPRIGHT

BASE_S = 1_725_000_000.0

# Body-frame (forward, left, up) offsets in metres, COCO order: a stoop with the shoulders 0.15 m below the hips
# and the hips 0.45 m above the knees, so the lying-down rule's stoop check applies.
BENT = [
    (0.65, 0.00, 0.75), (0.62, 0.03, 0.78), (0.62, -0.03, 0.78), (0.58, 0.08, 0.78), (0.58, -0.08, 0.78),
    (0.45, 0.20, 0.80), (0.45, -0.20, 0.80), (0.45, 0.25, 0.55), (0.45, -0.25, 0.55), (0.45, 0.25, 0.30),
    (0.45, -0.25, 0.30), (0.00, 0.12, 0.95), (0.00, -0.12, 0.95), (0.00, 0.12, 0.50), (0.00, -0.12, 0.50),
    (0.00, 0.12, 0.05), (0.00, -0.12, 0.05),
]
POSES = {"walk": UPRIGHT, "stand": UPRIGHT, "down": LYING, "lie": LYING, "bend_in": BENT, "bent": BENT}


class Segment(object):
    """One stretch of a person's track: map XY moves linearly from `start` to `end` over [t0, t1) in one pose,
    facing `heading` (rad). `jitter` (m) adds uniform per-sample noise to the position (fidgeting)."""

    def __init__(self, t0, t1, start, end, heading, pose, jitter=0.0):
        self.t0, self.t1, self.start, self.end = t0, t1, start, end
        self.heading, self.pose, self.jitter = heading, POSES[pose], jitter


class Person(object):
    """A tracked person (raw tracker ID) following its segments; absent outside them."""

    def __init__(self, raw_id, segments, seed=0):
        self.raw_id, self.segments, self._rng = raw_id, segments, random.Random(seed)

    def joints_at(self, t, noise_rng):
        seg = next((s for s in self.segments if s.t0 <= t < s.t1), None)
        if seg is None:
            return None
        a = (t - seg.t0) / (seg.t1 - seg.t0)
        x = seg.start[0] + a * (seg.end[0] - seg.start[0]) + self._rng.uniform(-seg.jitter, seg.jitter)
        y = seg.start[1] + a * (seg.end[1] - seg.start[1]) + self._rng.uniform(-seg.jitter, seg.jitter)
        c, s = math.cos(seg.heading), math.sin(seg.heading)
        return [[x + f * c - l * s + noise_rng.gauss(0.0, 0.01), y + f * s + l * c + noise_rng.gauss(0.0, 0.01),
                 max(0.0, z + noise_rng.gauss(0.0, 0.01)), 0.9] for f, l, z in seg.pose]


class Sensor(object):
    """One device: raw devices/{id}/skeleton frames (map-frame XYZC joints) of the people present at time t."""

    def __init__(self, device_id, seed=0, rate_hz=15.0):
        self.device_id, self.rate_hz, self._rng, self._index = device_id, rate_hz, random.Random(seed), 0

    def frame(self, people, t):
        persons = []
        for p in people:
            joints = p.joints_at(t, self._rng)
            if joints is not None:
                persons.append({"person_id": p.raw_id, "score": 0.9, "joints": joints,
                                "connections": COCO_CONNECTIONS})
        self._index += 1
        return {"device_id": self.device_id, "timestamp": BASE_S + t, "frame_index": self._index,
                "persons": persons}

DEVICES = ("iot-01", "iot-02")
CONFIG = {"target_fps": 20, "queue_maxlen": 256,
          "devices": {d: {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500} for d in DEVICES}}
ZONES = {"zone_A": [(3.0, 0.5), (5.2, 0.5), (5.2, 2.6), (3.0, 2.6)]}


class RandomMockReviewer:
    """MOCK: confirm / deny / insufficient / retryable error / auth-free fatal / hang (-> timeout) / slow."""

    def __init__(self, seed=3):
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.calls = 0
        self.running = 0
        self.max_running = 0

    async def review(self, evidence):
        with self.lock:
            self.calls += 1
            self.running += 1
            self.max_running = max(self.max_running, self.running)
            r = self.rng.random()
        try:
            if r < 0.35:
                return ReviewResult("confirm", "mock")
            if r < 0.65:
                return ReviewResult("deny", "mock")
            if r < 0.72:
                return ReviewResult("insufficient", "mock")
            if r < 0.82:
                raise ReviewError("retryable", "temporary service error (HTTP 529)")
            if r < 0.87:
                raise ReviewError("fatal", "request rejected (HTTP 400)")
            if r < 0.95:
                await asyncio.sleep(3600)                 # slow API: cut by the dispatcher's timeout
            await asyncio.sleep(0.02)
            return ReviewResult("confirm", "mock slow")
        finally:
            with self.lock:
                self.running -= 1

    async def aclose(self):
        return None


def visitor(raw_id: int, t0: float, rng: random.Random) -> Person:
    """A new person (new raw ID) doing one random thing, then leaving the view."""
    kind = rng.choice(("walk", "lie", "zone", "loiter", "flicker", "bend"))
    a = (rng.uniform(5.5, 7.0), rng.uniform(-3.0, -1.0))
    spot = {"zone": (4.2, 1.5)}.get(kind, (rng.uniform(3.4, 5.5), rng.uniform(-2.5, 0.2)))
    h = math.atan2(spot[1] - a[1], spot[0] - a[0])
    seg = [Segment(t0, t0 + 2.5, a, spot, h, "walk")]
    t = t0 + 2.5
    if kind == "walk":
        seg.append(Segment(t, t + 3, spot, (spot[0] - 1.5, spot[1] + 1.0), h, "walk"))
        t += 3
    elif kind == "lie":
        seg += [Segment(t, t + 2.5, spot, spot, h, "down"), Segment(t + 2.5, t + 18, spot, spot, h, "lie")]
        t += 18
    elif kind == "zone":
        seg.append(Segment(t, t + 9, spot, spot, h, "stand"))
        t += 9
    elif kind == "loiter":
        seg.append(Segment(t, t + 40, spot, spot, h, "stand", 0.02))
        t += 40
    elif kind == "flicker":
        for k in range(8):
            seg.append(Segment(t, t + 1.5, spot, spot, h, "lie" if k % 2 == 0 else "stand"))
            t += 1.5
    else:
        seg += [Segment(t, t + 1, spot, spot, h, "bend_in"), Segment(t + 1, t + 12, spot, spot, h, "bent")]
        t += 12
    return Person(raw_id, seg, seed=raw_id)


def frames(duration: float, seed: int = 11):
    """(wall_t, raw_frame | None) for both devices, merged in time order, with reconnects, a source-clock reset
    on iot-01 halfway, and a 12 s silence of every device every 10 minutes."""
    rng = random.Random(seed)
    sensors = {d: Sensor(d, seed=seed + i, rate_hz=15.0) for i, d in enumerate(DEVICES)}
    people = {d: [] for d in DEVICES}
    next_id, next_visit = 100, {d: 0.0 for d in DEVICES}
    t, dt = 0.0, 1.0 / 15.0
    clock_offset = {d: 0.0 for d in DEVICES}
    reset_done = False
    while t < duration:
        silent_all = (t % 600.0) > 588.0                        # every device silent for 12 s
        for d in DEVICES:
            if t >= next_visit[d]:
                people[d].append(visitor(next_id, t, rng))
                next_id += 1
                next_visit[d] = t + rng.uniform(6.0, 14.0)
            people[d] = [p for p in people[d] if p.segments[-1].t1 > t - 1.0]
            if silent_all or (d == "iot-02" and (t % 300.0) > 292.0):   # iot-02 also reconnects every 5 min
                continue
            if d == "iot-01" and not reset_done and t >= duration / 2:
                clock_offset[d] -= 120.0                                # source clock jumps back 2 minutes
                reset_done = True
            if rng.random() < 0.03:
                continue                                                 # dropped raw frame
            frame = sensors[d].frame(people[d], t)
            frame["timestamp"] += clock_offset[d]
            yield t, frame
        t += dt
        if silent_all and int(t / 0.5) != int((t - dt) / 0.5):
            yield t, None                                                # idle tick while nothing arrives


class Probe(object):
    """Captures the live objects main.run creates, and samples their sizes."""

    def __init__(self, monkeypatch):
        self.registry = None
        self.dispatcher = None
        self.devices = weakref.WeakSet()
        self.publish_logs = weakref.WeakSet()
        self.samples = []
        real_registry, real_dd, real_log = main.AnomalyRegistry, main.DeviceDetectors, main.PublishLog
        probe = self

        def registry(*a, **k):
            probe.registry = real_registry(*a, **k)
            return probe.registry

        def dispatcher(reviewer):
            probe.dispatcher = ReviewDispatcher(reviewer, timeout_sec=0.05)
            return probe.dispatcher

        class DD(real_dd):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                probe.devices.add(self)

        class Log(real_log):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                probe.publish_logs.add(self)

        monkeypatch.setattr(main, "AnomalyRegistry", registry)
        monkeypatch.setattr(main, "ReviewDispatcher", dispatcher)
        monkeypatch.setattr(main, "DeviceDetectors", DD)
        monkeypatch.setattr(main, "PublishLog", Log)

    def sample(self, t: float) -> dict:
        r, d = self.registry, self.dispatcher
        live = [dd for dd in self.devices]
        det = 0
        for dd in live:
            for per in (dd.lying_down, dd.trespassing, dd.loitering):
                x = per.detector
                det += len(x.active) + len(x.last_outcome) + len(x._last_seen_ns) + len(getattr(x, "_samples", {}))
        gc.collect()
        s = {
            "t": t, "active": len(r.active), "episodes": len(r.episodes), "notices": len(r.notices),
            "sessions": len(r.sessions), "queued": d.queued, "retry": d.retry_waiting, "running": d.in_flight,
            "device_objs": len(live), "history": max((len(dd.history) for dd in live), default=0),
            "positions": max((len(dd.positions) for dd in live), default=0),
            "person_maps": max((len(dd._last_seen_ns) for dd in live), default=0), "detector_maps": det,
            "publish_log": max((len(x) for x in self.publish_logs), default=0),
            "threads": threading.active_count(),
            "traced_kb": tracemalloc.get_traced_memory()[0] // 1024 if tracemalloc.is_tracing() else None,
        }
        self.samples.append(s)
        return s


def run(monkeypatch, duration: float, sample_every: float = 60.0, seed: int = 11):
    """Drive main.run over `duration` simulated seconds. Returns (probe, transport, reviewer, wall seconds)."""
    from tests.detectors.test_pipeline import FakeTransport

    probe = Probe(monkeypatch)
    reviewer = RandomMockReviewer(seed)
    next_sample = [sample_every]

    def script(transport):
        for t, frame in frames(duration, seed):
            if t >= next_sample[0] and probe.registry is not None:
                probe.sample(t)
                next_sample[0] += sample_every
            if frame is None:
                time.sleep(0.001)
            yield t, frame

    transport = FakeTransport(script)
    started = time.monotonic()
    main.run(transport, CONFIG, ZONES, clock=transport.clock, reviewer=reviewer)
    return probe, transport, reviewer, time.monotonic() - started
