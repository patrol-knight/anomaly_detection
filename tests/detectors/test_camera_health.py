"""Device-level camera_unhealthy: evaluation, registry identity, 4 Hz publication, AI bypass, per-device
suspension of human publication, operator resolution, recovery and viewer state. Local mocks only."""

import threading
import time
import typing

import pytest

import main
from anomaly_detection import camera_health as ch
from anomaly_detection import registry as registry_module
from anomaly_detection.ai_confirmation import dispatcher as dispatcher_module
from anomaly_detection.registry import AnomalyRegistry
from tests.detectors.test_pipeline import CONFIG, ZONES, FakeTransport, normalized
from transport import messages
from transport.messages import AnomalyState
from visualization import bridge, scene

A, B = "iot-01", "iot-02"
POSE = {A: (10.0, -3.0), B: (-6.0, 4.0)}
STATE_PERIOD = 0.5   # the bridge sends device states at 2 Hz
TICK = 0.05          # idle tick spacing in scripts (the real loop wakes itself for the 4 Hz refresh)
CAMERA = "camera_unhealthy"
INSTALLED_ACCEPTS_CAMERA = CAMERA in typing.get_args(messages.AnomalyType)


def health(valid=True, occluded=False, overexposed=False, depth=False):
    return {"has_sufficient_samples": valid, "occluded": occluded, "overexposed": overexposed,
            "depth_degraded": depth}


HEALTHY = health()
MISSING = object()


def state(device_id, camera_health=MISSING, pose=True):
    status = {"fov_deg": 69.0, "fov_range_m": 15.0}
    if camera_health is not MISSING:
        status["camera_health"] = camera_health
    x, y = POSE[device_id]
    return {"device_id": device_id, "timestamp": 1_763_000_000.0, "status": status,
            "pose": {"frame_id": "map", "x": x, "y": y, "yaw": 0.0} if pose else None}


# --- evaluation (pure) ---

def test_absent_null_and_insufficient_samples_are_skipped_whatever_the_flags():
    assert ch.evaluate(state(A)) is None
    assert ch.evaluate(state(A, None)) is None
    assert ch.evaluate({"device_id": A, "status": None}) is None
    assert ch.evaluate(state(A, health(valid=False, occluded=True, overexposed=True, depth=True))) is None


def test_valid_measurement_is_the_or_of_three_flags_in_a_fixed_order():
    assert ch.evaluate(state(A, HEALTHY)) == ()
    assert ch.evaluate(state(A, health(occluded=True))) == ("occluded",)
    assert ch.evaluate(state(A, health(depth=True, occluded=True))) == ("occluded", "depth_degraded")
    assert ch.evaluate(state(A, health(occluded=True, overexposed=True, depth=True))) == ch.FLAGS
    assert ch.reason_text(("occluded", "depth_degraded")) == "Occluded · Depth degraded"


@pytest.mark.parametrize("bad", ["yes", {"has_sufficient_samples": 1}, {"has_sufficient_samples": True,
                                                                         "occluded": None}])
def test_malformed_camera_health_raises(bad):
    with pytest.raises(ValueError):
        ch.evaluate(state(A, bad))


def test_tower_xy_needs_a_map_pose():
    assert ch.tower_xy(state(A, HEALTHY)) == POSE[A]
    assert ch.tower_xy(state(A, HEALTHY, pose=False)) is None


# --- registry ---

@pytest.fixture
def reg():
    ids = iter(f"00000000-0000-4000-8000-{n:012d}" for n in range(1, 100))
    return AnomalyRegistry(new_id=lambda: next(ids), clock=lambda: 1_763_000_000.0, mono=lambda: 0.0)


def test_one_id_per_continuous_fault_and_a_new_one_after_recovery(reg):
    assert reg.camera_health(A, ("occluded",), POSE[A]) == "created"
    first = reg.cameras[A].anomaly_id
    assert reg.camera_health(A, ("occluded",), POSE[A]) is None
    assert reg.camera_health(A, ("occluded", "depth_degraded"), POSE[A]) == "changed"
    assert reg.cameras[A].anomaly_id == first and reg.suspended(A) and not reg.suspended(B)
    assert reg.camera_payloads() == [{
        "anomaly_id": first, "detected_at": 1_763_000_000.0, "source_device_id": A, "types": [CAMERA],
        "x": POSE[A][0], "y": POSE[A][1], "confidence": 1.0, "degrade_sec": 0.5}]
    assert reg.take_new_episodes() == [] and reg.episodes == {} and reg.active == {}   # no person, no AI
    assert reg.camera_health(A, (), POSE[A]) == "recovered" and not reg.suspended(A)
    assert reg.camera_health(A, ("overexposed",), POSE[A]) == "created"
    assert reg.cameras[A].anomaly_id != first


def test_operator_resolution_keeps_the_fault_and_ignores_old_ids(reg):
    reg.camera_health(A, ("occluded",), POSE[A])
    old = reg.cameras[A].anomaly_id
    assert reg.resolve(old)
    assert reg.camera_payloads() == [] and reg.suspended(A)
    assert reg.camera_health(A, ("occluded",), POSE[A]) is None and reg.cameras[A].anomaly_id == old
    reg.camera_health(A, ("overexposed",), POSE[A])                # reasons still follow the measurement
    assert reg.cameras[A].reasons == ("overexposed",) and reg.cameras[A].resolved
    reg.camera_health(A, (), POSE[A])
    reg.camera_health(A, ("occluded",), POSE[A])
    new = reg.cameras[A].anomaly_id
    assert new != old and not reg.resolve(old) and not reg.cameras[A].resolved
    assert [p["anomaly_id"] for p in reg.camera_payloads()] == [new]


def test_skeleton_session_end_does_not_touch_the_fault(reg):
    reg.camera_health(A, ("occluded",), POSE[A])
    reg.drop_device(A)
    reg.start_session(A)
    assert reg.suspended(A)


# --- pipeline: main.run with an instrumented publisher ---

class Recorder(FakeTransport):
    """Records every publish_anomaly() call AD makes. Human payloads go through the real transport (full
    contract validation, fake session). The camera payload is checked against the same contract with only its
    type swapped, because the installed schema has no `camera_unhealthy` (see the test below)."""

    def __init__(self, script):
        super().__init__(script)
        self.sent = []

    def publish_anomaly(self, **payload):
        if payload["types"] == [CAMERA] and not INSTALLED_ACCEPTS_CAMERA:
            AnomalyState(**{**payload, "types": ["trespassing"], "updated_at": time.time()})
        else:
            super().publish_anomaly(**payload)
        self.sent.append((round(self.clock.now, 3), dict(payload)))
        return payload

    def camera(self):
        return [(t, p) for t, p in self.sent if p["types"] == [CAMERA]]

    def human(self, device_id=None):
        return [(t, p) for t, p in self.sent if p["types"] != [CAMERA]
                and (device_id is None or p["source_device_id"] == device_id)]


@pytest.fixture
def submissions(monkeypatch):
    """Every AI submission main makes (dispatcher.submit), whatever the reviewer does with it."""
    calls = []
    real = dispatcher_module.ReviewDispatcher.submit

    def submit(self, episode, evidence, now):
        calls.append(episode)
        return real(self, episode, evidence, now)

    monkeypatch.setattr(dispatcher_module.ReviewDispatcher, "submit", submit)
    return calls


def run(script, monkeypatch, transport_class=Recorder):
    holder = {}
    real = main.AnomalyRegistry
    monkeypatch.setattr(main, "AnomalyRegistry", lambda *a, **k: holder.setdefault("r", real(*a, **k)))
    transport = transport_class(lambda tr: script(tr, holder))
    main.run(transport, CONFIG, ZONES, clock=transport.clock)
    return transport, holder["r"]


def timeline(t0, t1, health_of, frames_of=None, fps=20):
    """Ticks every TICK s of wall time (== source time). States for each device in `health_of(t)` every
    STATE_PERIOD s (a dict device -> camera_health, MISSING or None); skeleton frames from `frames_of(t)`
    (device -> persons) at `fps`, or idle ticks. Yields (t, raw_frame | None, states)."""
    steps = round((t1 - t0) / TICK)
    frame_every = round(1.0 / fps / TICK) if fps else None
    for k in range(steps):
        t = round(t0 + k * TICK, 6)
        on_state = abs(t / STATE_PERIOD - round(t / STATE_PERIOD)) < 1e-6
        states = [state(d, h) for d, h in (health_of(t) or {}).items()] if on_state else []
        frames = frames_of(t) if frames_of and frame_every and k % frame_every == 0 else {}
        yield t, frames, states


def drive(transport, scene, steps, seen=None, probe=None):
    index = 0
    for t, frames, states in steps:
        for s in states:
            transport.send_state(s)
        if probe is not None:
            probe(t)
        if not frames:
            yield t, None
            continue
        for device_id, persons in frames.items():
            index += 1
            yield t, normalized(scene, t, persons, device_id, index)


def test_fault_without_any_skeleton_input_publishes_at_once_then_at_4_hz(scene, monkeypatch, submissions):
    def script(transport, holder):
        yield from drive(transport, scene, timeline(0.0, 2.0, lambda t: {A: HEALTHY}))
        yield from drive(transport, scene, timeline(2.0, 5.0, lambda t: {A: health(occluded=True)}))

    transport, registry = run(script, monkeypatch)
    sent = transport.camera()
    assert sent[0][0] == 2.0                                    # the tick the first unhealthy state arrived
    times = [t for t, _ in sent]
    assert all(b - a == pytest.approx(0.25, abs=1e-6) for a, b in zip(times, times[1:]))
    assert len(sent) == 12                                      # 2.00, 2.25, ..., 4.75
    assert {p["anomaly_id"] for _, p in sent} == {registry.cameras[A].anomaly_id}
    assert all(p == {**sent[0][1]} for _, p in sent)            # same id, detected_at, position, every field
    p = sent[0][1]
    assert (p["source_device_id"], p["x"], p["y"], p["confidence"], p["degrade_sec"]) == (A, *POSE[A], 1.0, 0.5)
    assert submissions == [] and transport.human() == []


def test_invalid_or_missing_measurements_never_create_a_fault(scene, monkeypatch, capsys):
    bad = [MISSING, None, health(valid=False, occluded=True, overexposed=True, depth=True), {"occluded": True}]

    def script(transport, holder):
        yield from drive(transport, scene, timeline(0.0, 4.0, lambda t: {A: bad[int(t) % len(bad)]}))

    transport, registry = run(script, monkeypatch)
    assert transport.camera() == [] and registry.cameras == {}
    assert capsys.readouterr().out.count("skipping malformed camera health") == 1


def test_skipped_states_during_a_fault_change_nothing(scene, monkeypatch):
    plan = [(1.0, health(occluded=True, overexposed=True)), (3.0, None), (4.0, MISSING),
            (5.0, health(valid=False)), (6.0, health(valid=False, depth=True))]

    def health_of(t):
        return {A: next((h for start, h in reversed(plan) if t >= start), HEALTHY)}

    def script(transport, holder):
        yield from drive(transport, scene, timeline(0.0, 7.0, health_of))

    transport, registry = run(script, monkeypatch)
    sent = transport.camera()
    assert sent[0][0] == 1.0 and sent[-1][0] == 6.75 and len(sent) == 24     # refresh never paused
    assert len({p["anomaly_id"] for _, p in sent}) == 1
    assert registry.cameras[A].reasons == ("occluded", "overexposed")        # a skip never changes reasons


def person(scene, pid, x, y=0.0):
    return scene.person(pid, x=x, y=y)


def test_suspension_is_per_device_and_recovery_resumes_survivors_only(scene, monkeypatch, submissions):
    """A: P5 triggers trespassing and keeps walking (survives), P6 triggers and leaves the view (its 8 s hold
    ends during the fault), P8 first triggers during the fault. B: P7 is never affected."""
    monkeypatch.setattr(registry_module, "TRACK_HOLD_SEC", 8.0)
    seen = {}

    def health_of(t):
        if 4.0 <= t < 14.0:
            if t >= 9.5:
                return {A: health(valid=False), B: HEALTHY}                    # skip: still unhealthy
            if t >= 9.0:
                return {A: None, B: HEALTHY}                                   # skip: still unhealthy
            return {A: health(occluded=True, depth=t >= 8.0), B: HEALTHY}
        return {A: HEALTHY, B: HEALTHY}

    def frames_of(t):
        a = [person(scene, 5, 2.0 if t < 3.0 else min(8.0, 2.0 + 0.6 * (t - 3.0)))]
        if t < 3.0:
            a.append(person(scene, 6, 1.0, 0.5))
        if t >= 5.0:
            a.append(person(scene, 8, 3.0, -0.5))
        return {A: a, B: [person(scene, 7, 3.0, 0.5)]}

    def probe(t):
        r = seen.get("r")
        if r is not None and t == 12.0:
            seen["views"] = bridge.anomaly_views(r)
            seen["faults"] = bridge.camera_views(r)
            seen["p5_x"] = r.payload((A, 5))["x"]

    def script(transport, holder):
        def p(t):
            seen["r"] = holder.get("r")
            probe(t)
        yield from drive(transport, scene, timeline(0.0, 16.0, health_of, frames_of), probe=p)

    transport, registry = run(script, monkeypatch)
    ids_before = {p["anomaly_id"]: p for t, p in transport.human(A) if t < 4.0}
    p5_id = next(i for i, p in ids_before.items() if p["x"] > 1.5)
    p6_id = next(i for i, p in ids_before.items() if p["x"] < 1.5)

    # A's human events: nothing from the fault to the recovery tick, neither immediate nor refresh.
    assert [t for t, _ in transport.human(A) if 4.0 <= t < 14.0] == []
    # B is untouched: refreshed at 1 Hz throughout.
    assert len([t for t, _ in transport.human(B) if 4.0 <= t < 14.0]) >= 9
    # Kept and updated locally while suspended: P5 followed, P8 created, both drawn, flagged suspended.
    assert seen["p5_x"] > 6.0
    views = {(v.device_id, v.person_id): v for v in seen["views"]}
    assert views[(A, 5)].suspended and views[(A, 8)].suspended and not views[(B, 7)].suspended
    assert (A, 6) not in views                                                # its hold ended during the fault
    assert [(f.device_id, f.reasons, f.resolved) for f in seen["faults"]] == [(A, ("occluded", "depth_degraded"),
                                                                               False)]
    # Camera event: one id across the reason change and both skipped states, 4 Hz until recovery.
    camera = transport.camera()
    assert len({p["anomaly_id"] for _, p in camera}) == 1
    assert camera[0][0] == 4.0 and camera[-1][0] == 13.75 and len(camera) == 40
    # Recovery at 14.0: survivors resume at once with their original ids and latest positions.
    resumed = {p["anomaly_id"]: p for t, p in transport.human(A) if t == 14.0}
    assert p5_id in resumed and resumed[p5_id]["x"] == pytest.approx(8.0)
    p8_ids = {p["anomaly_id"] for t, p in transport.human(A) if t >= 14.0} - set(ids_before)
    assert len(p8_ids) == 1 and p8_ids <= set(resumed)                        # P8: first publish ever
    assert p6_id not in {p["anomaly_id"] for t, p in transport.human(A) if t >= 4.0}
    assert registry.cameras == {}
    # AI: one submission per human episode, none for the camera.
    assert all(k.anomaly_type != CAMERA for k in submissions)
    assert sorted((k.device_id, k.person_id) for k in submissions if k.anomaly_type == "trespassing") == [
        (A, 5), (A, 6), (A, 8), (B, 7)]


def test_operator_resolution_during_a_fault_and_a_delayed_old_resolution(scene, monkeypatch):
    seen = {}

    def health_of(t):
        if 1.0 <= t < 5.0 or t >= 6.0:
            return {A: health(occluded=True, overexposed=t >= 3.0)}
        return {A: HEALTHY}

    def frames_of(t):
        return {A: [person(scene, 5, 2.0)]}

    def script(transport, holder):
        def probe(t):
            r = holder.get("r")
            if t == 2.0:
                seen["first"] = r.cameras[A].anomaly_id
                transport.resolve({"anomaly_id": seen["first"], "resolution": "true_positive", "resolved_at": 1.0})
            if t == 4.0:
                seen["faults"] = bridge.camera_views(r)
                seen["suspended"] = r.suspended(A)
            if t == 6.5:
                seen["second"] = r.cameras[A].anomaly_id
                transport.resolve({"anomaly_id": seen["first"], "resolution": "true_positive", "resolved_at": 1.0})
        yield from drive(transport, scene, timeline(0.0, 8.0, health_of, frames_of), probe=probe)

    transport, registry = run(script, monkeypatch)
    first = [t for t, p in transport.camera() if p["anomaly_id"] == seen["first"]]
    assert first[0] == 1.0 and max(first) < 2.0                              # stopped at the resolving tick
    assert [(f.anomaly_id, f.resolved, f.reasons) for f in seen["faults"]] == [
        (seen["first"], True, ("occluded", "overexposed"))]                   # ring kept, reasons current
    assert seen["suspended"] and [t for t, _ in transport.human(A) if 1.0 <= t < 5.0] == []
    assert any(t == 5.0 for t, _ in transport.human(A))                       # recovery resumes A at once
    assert seen["second"] != seen["first"]
    second = [t for t, p in transport.camera() if p["anomaly_id"] == seen["second"]]
    assert second[0] == 6.0 and second[-1] == 7.75 and len(second) == 8      # old resolution ignored
    assert {p["anomaly_id"] for _, p in transport.camera()} == {seen["first"], seen["second"]}


def test_skeleton_silence_keeps_the_fault_and_state_silence_ends_it(scene, monkeypatch, capsys):
    def health_of(t):
        return {A: health(depth=True)} if t < 10.0 else {}                    # states stop at 10 s

    def frames_of(t):
        return {A: [person(scene, 5, 9.0, 9.0)]} if t < 1.0 else {}           # skeletons stop at 1 s

    def script(transport, holder):
        yield from drive(transport, scene, timeline(0.0, 18.0, health_of, frames_of))

    transport, registry = run(script, monkeypatch)
    times = [t for t, _ in transport.camera()]
    assert times[0] == 0.0 and len({p["anomaly_id"] for _, p in transport.camera()}) == 1
    assert times[-1] == 14.5 and registry.cameras == {}                        # last state 9.5 s, offline after 5 s
    out = capsys.readouterr().out
    assert "silent for over" in out and "device offline" in out


def test_installed_transport_contract_for_the_camera_event(scene, monkeypatch, capsys):
    """Through the unmodified transport: what reaches the (fake) Zenoh session. The installed schema lists
    only the three human types, so the camera publish is rejected locally and logged once per event, and AD
    keeps running. If the schema gains `camera_unhealthy`, the same run publishes it at 4 Hz."""
    def script(transport, holder):
        yield from drive(transport, scene, timeline(0.0, 3.0, lambda t: {A: health(occluded=True), B: HEALTHY},
                                                    lambda t: {B: [person(scene, 7, 3.0)]}))

    transport, registry = run(script, monkeypatch, transport_class=FakeTransport)
    camera_puts = [p for _, p in transport.published() if p["types"] == [CAMERA]]
    out = capsys.readouterr().out
    if INSTALLED_ACCEPTS_CAMERA:
        assert len(camera_puts) == 12
    else:
        assert camera_puts == [] and out.count(f"not publishing {registry.cameras[A].anomaly_id}") == 1
        assert "Input should be 'lying_down', 'loitering' or 'trespassing'" in out
    assert [p for _, p in transport.published() if p["source_device_id"] == B]   # humans unaffected


@pytest.mark.real_receiver
def test_receiver_wake_returns_a_waiting_get_early():
    gate = threading.Event()

    class Blocking:
        def subscribe_skeletons(self):
            def frames():
                gate.wait(5.0)
                return
                yield
            return frames()

    receiver = main.SkeletonReceiver(Blocking())
    threading.Timer(0.1, receiver.wake).start()
    started = time.monotonic()
    assert receiver.get(3.0) is None and time.monotonic() - started < 1.0
    gate.set()
    receiver.join(2.0)


def test_cadence_keeps_a_fixed_schedule():
    cadence = main.Cadence(0.25)
    due = [t / 100 for t in range(0, 200, 3) if cadence.due(t / 100)]
    assert len(due) == 8 and all(0.21 <= b - a <= 0.27 for a, b in zip(due, due[1:]))


def test_camera_fault_label_and_ring():
    fault = scene.CameraFaultView(A, "id", ("occluded", "depth_degraded"), *POSE[A], False, 0.0)
    assert scene.camera_fault_lines(fault) == ("Camera Unhealthy", "Occluded · Depth degraded")
    resolved = scene.CameraFaultView(A, "id", ("overexposed",), *POSE[A], True, 0.0)
    assert scene.camera_fault_lines(resolved) == ("Camera Unhealthy  (Resolved)", "Overexposed")
    ring = scene.camera_ring(fault, 0.0)
    assert ring.shape[1] == 3 and abs(ring[:, 0].mean() - POSE[A][0]) < 0.1
    assert scene.camera_ring(scene.CameraFaultView(A, "id", ("occluded",), None, None, False, 0.0), 0.0) is None


def test_a_fault_created_just_before_a_refresh_slot_is_not_sent_twice(scene, monkeypatch):
    def script(transport, holder):
        for k in range(40):                                                   # idle ticks on the 4 Hz grid
            yield k * 0.05, None
        transport.send_state(state(A, health(overexposed=True)))
        yield 1.9999, None                                                    # created 0.1 ms before the 2.0 slot
        for k in range(40, 60):
            yield k * 0.05, None

    transport, registry = run(script, monkeypatch)
    assert [t for t, _ in transport.camera()] == [2.0, 2.25, 2.5, 2.75]       # 1.9999 (ms rounding), no 2.0 repeat
