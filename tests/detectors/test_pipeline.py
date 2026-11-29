import json

import pytest

from anomaly_detection import map_xy
from main import DeviceDetectors, Rate, publish, run
from temporal.frames import NS_PER_SEC
from transport import ZenohTransport, codec

ZONES = {"zone_1": [(0.0, -1.0), (4.0, -1.0), (4.0, 1.0), (0.0, 1.0)]}
# R = 100 ms keeps the resampler lookahead (2R) at 0.2 s, so creation lands in the first 0.5 s window.
DEVICE = {"raw_buffer_retention_ms": 300, "search_radius_ms": 100}
CONFIG = {"target_fps": 20, "queue_maxlen": 128, "devices": {"iot-01": DEVICE, "iot-02": DEVICE}}
CONTRACT_FIELDS = {
    "anomaly_id", "detected_at", "updated_at", "source_device_id", "frame_id",
    "types", "x", "y", "confidence", "degrade_sec",
}
PAYLOAD = {  # publish_anomaly() keyword arguments, as AnomalyRegistry.payload() builds them
    "anomaly_id": "6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b", "detected_at": 1759665600.0, "source_device_id": "iot-01",
    "types": ["lying_down"], "x": 1.5, "y": -2.0, "confidence": 0.9, "degrade_sec": 22.5,
}


def normalized(scene, t, persons, device_id="iot-01", index=0):
    return {"device_id": device_id, "timestamp": scene.ns(t) / NS_PER_SEC, "frame_index": index, "persons": persons}


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class FakeSession:
    def __init__(self, clock):
        self.clock, self.puts = clock, []

    def put(self, key, payload):
        self.puts.append((self.clock.now, key, json.loads(payload.decode("utf-8"))))


class FakeTransport(ZenohTransport):
    """The real ZenohTransport (keyword-only publish_anomaly, contract validation) on a fake Zenoh session."""

    def __init__(self, script):
        super().__init__()
        self.clock = Clock()
        self._session = FakeSession(self.clock)
        self._script = script
        self.resolve = None
        self.state_callbacks = []

    def on_anomaly_resolved(self, callback):
        self.resolve = callback

    def on_device_state(self, callback, device_id="*"):
        self.state_callbacks.append(callback)

    def send_state(self, state):
        """A devices/{id}/state sample, decoded by the real codec exactly as the Zenoh subscriber does."""
        decoded = codec.decode_device_state(json.dumps(state).encode("utf-8"))
        for callback in self.state_callbacks:
            callback(decoded)

    def subscribe_skeletons(self, device_id="*"):
        """script(transport) yields (wall_sec, raw_frame); the clock follows it."""
        for wall_sec, raw_frame in self._script(self):
            self.clock.now = wall_sec
            yield raw_frame

    def published(self):
        return [(at, payload) for at, _, payload in self._session.puts]

    def ids(self):
        return list(dict.fromkeys(p["anomaly_id"] for _, p in self.published()))


def run_script(script):
    transport = FakeTransport(script)
    run(transport, CONFIG, ZONES, clock=transport.clock)
    return transport


def stream(scene, t_start, t_end, persons_at, device_id="iot-01", fps=20):
    """Raw frames at `fps`, with wall time == source time since t=0."""
    for k in range(round(t_start * fps), round(t_end * fps)):
        t = k / fps
        yield t, normalized(scene, t, persons_at(t), device_id, k)


# --- detector input: shared map XY ---

def test_map_xy_is_the_per_axis_median_of_at_least_3_finite_joints():
    missing = [None, None, None, 0.2]
    joints = [[0.0, 9.0, 1.0, 0.9], [1.0, 0.0, 1.0, 0.1], [5.0, 1.0, 1.0, 0.9]] + [missing] * 14
    assert map_xy(joints) == (1.0, 1.0)   # per axis: median X = 1.0, median Y = 1.0 (no joint sits at (1, 1))
    assert map_xy(joints[:2] + [missing] * 15) is None                       # 2 finite joints: unknown
    joints[2] = [5.0, 1.0, float("nan"), 0.9]
    assert map_xy(joints) is None                                             # all of X, Y, Z must be finite
    four = [[0.0, 0.0, 0.0, 0.9], [1.0, 2.0, 0.0, 0.9], [2.0, 4.0, 0.0, 0.9], [3.0, 6.0, 0.0, 0.9]] + [missing] * 13
    assert map_xy(four) == (1.5, 3.0)                                         # even count: mean of the middle two


# --- detector bundle ---

def test_detectors_run_at_5_5_1_hz_of_source_time(scene):
    device = DeviceDetectors("iot-01", ZONES, 20)
    calls = {"lying_down": [], "trespassing": [], "loitering": []}
    for name in calls:
        periodic = getattr(device, name)
        periodic.detector.detect = lambda history, now_ns, name=name: calls[name].append(now_ns) or []
    for k in range(61):  # 3 s at 20 FPS
        device.update(normalized(scene, k / 20, [scene.person()], index=k))
    seconds = {name: [round((t - scene.ns(0)) / NS_PER_SEC, 2) for t in ts] for name, ts in calls.items()}
    assert seconds["lying_down"] == seconds["trespassing"] == [round(0.2 * i, 2) for i in range(16)]
    assert seconds["loitering"] == [0.0, 1.0, 2.0, 3.0]


def test_shared_history_is_bounded_to_8_seconds_and_read_non_destructively(scene):
    # 8 s: the detectors' 2 s windows plus the 5 s AI evidence look-back (detector windows are unchanged).
    device = DeviceDetectors("iot-01", ZONES, 20)
    for k in range(241):  # 12 s at 20 FPS
        device.update(normalized(scene, k / 20, [scene.person()], index=k))
    frames = device.history.snapshot(0, 10**20)
    assert len(frames) == 161 and frames[-1].ts_ns == scene.ns(12) and frames[0].ts_ns == scene.ns(4)
    assert len(device.history.snapshot(0, 10**20)) == 161  # evaluations did not consume frames
    assert len(device.positions) == 241  # 40 s position history, nothing pruned yet


def test_devices_keep_independent_detector_state(scene):
    a, b = DeviceDetectors("iot-01", ZONES, 20), DeviceDetectors("iot-02", ZONES, 20)
    events = []
    for k in range(41):
        events += a.update(normalized(scene, k / 20, [scene.person(1, pose="lying", x=8.0)], "iot-01", k))
        events += b.update(normalized(scene, k / 20, [scene.person(1, pose="upright", x=8.0)], "iot-02", k))
    assert [(e.device_id, e.person_id, e.anomaly_type) for e in events] == [("iot-01", 1, "lying_down")]
    assert b.lying_down.detector.active == {}
    assert [(e.person_id, e.anomaly_type) for e in a.active_observations()] == [(1, "lying_down")]


def test_active_observations_follow_the_latest_evaluation(scene):
    device = DeviceDetectors("iot-01", ZONES, 20)
    for k in range(61):  # lying inside zone_1, moving slowly
        device.update(normalized(scene, k / 20, [scene.person(1, pose="lying", x=1.0 + k / 100)], index=k))
    observations = {e.anomaly_type: e for e in device.active_observations()}
    assert sorted(observations) == ["lying_down", "trespassing"]
    assert observations["lying_down"].timestamp == pytest.approx(scene.ns(3.0) / NS_PER_SEC)  # last 5 Hz tick
    assert observations["lying_down"].x == pytest.approx(1.6)


def test_rate_is_due_at_most_once_per_period():
    rate = Rate(1.0)
    assert [t for t in (0.0, 0.5, 0.99, 1.0, 1.5, 2.2, 3.1) if rate.due(t)] == [0.0, 1.0, 2.2]


# --- main loop against the real transport contract ---

def test_merged_event_is_published_immediately_then_refreshed_at_1_hz(scene):
    def script(transport):
        # Person 7 lies inside zone_1 (lying_down + trespassing); person 8 lies outside it (lying_down only).
        yield from stream(scene, 0, 8, lambda t: [
            scene.person(7, x=2.0, y=0.5, pose="lying"), scene.person(8, x=8.0, y=0.0, pose="lying")])

    published = run_script(script).published()
    by_id = {}
    for at, payload in published:
        assert set(payload) == CONTRACT_FIELDS  # no old `type` / `status` / `description`
        assert payload["source_device_id"] == "iot-01" and payload["frame_id"] == "map"
        assert payload["degrade_sec"] > 0 and 0.8 <= payload["confidence"] <= 1.0
        by_id.setdefault(payload["anomaly_id"], []).append((at, payload))

    assert len(by_id) == 2  # one event per person, not per type
    merged, single = sorted(by_id.values(), key=lambda puts: puts[0][1]["x"])
    assert {tuple(p["types"]) for _, p in merged} == {("lying_down", "trespassing")}
    assert {tuple(p["types"]) for _, p in single} == {("lying_down",)}
    assert (merged[0][1]["x"], merged[0][1]["y"], merged[0][1]["degrade_sec"]) == (2.0, 0.5, 30.0)
    assert len({p["detected_at"] for _, p in merged}) == 1

    for puts in by_id.values():
        times = [at for at, _ in puts]
        # Created right at the first full 2 s window (+ resampler lookahead), not at the next refresh tick.
        assert 2.0 <= times[0] <= 2.5
        assert all(0.95 <= b - a <= 1.05 for a, b in zip(times[1:], times[2:]))  # refreshes at 1 Hz
        assert times[1:] == [3.0, 4.0, 5.0, 6.0, 7.0]  # creation + one refresh per wall second until t<8


def test_resolved_event_is_never_published_again_and_a_later_event_gets_a_new_id(scene):
    resolved_at = {}

    def script(transport):
        lying = lambda t: [scene.person(7, x=8.0, pose="lying")]
        upright = lambda t: [scene.person(7, x=8.0, pose="upright")]
        yield from stream(scene, 0, 4, lying)
        resolved_at["t"], (first_id,) = 4.0, transport.ids()
        transport.resolve({"anomaly_id": first_id, "resolution": "true_positive", "resolved_at": 1.0})
        yield from stream(scene, 4, 8, lying)      # still lying: tracked, not republished, no new id
        assert transport.ids() == [first_id]
        yield from stream(scene, 8, 11, upright)   # event ends
        yield from stream(scene, 11, 15, lying)    # comes back: new event

    transport = run_script(script)
    first_id, second_id = transport.ids()
    assert max(at for at, p in transport.published() if p["anomaly_id"] == first_id) < resolved_at["t"]
    assert min(at for at, p in transport.published() if p["anomaly_id"] == second_id) > 12.0  # 80% of 2 s lying again


def test_silent_device_stops_refreshing_and_starts_fresh_when_it_returns(scene):
    def script(transport):
        lying = lambda t: [scene.person(7, x=8.0, pose="lying")]
        yield from stream(scene, 0, 4, lying, "iot-01")
        yield from stream(scene, 4, 12, lambda t: [], "iot-02")  # iot-01 silent, iot-02 keeps the loop alive
        yield from stream(scene, 12, 16, lying, "iot-01")         # iot-01 returns with the same person id

    transport = run_script(script)
    first_id, second_id = transport.ids()
    first = [at for at, p in transport.published() if p["anomaly_id"] == first_id]
    second = [at for at, p in transport.published() if p["anomaly_id"] == second_id]
    assert 7.9 <= max(first) <= 9.0          # refreshed until 5 s of silence, then dropped
    assert min(second) >= 14.0               # fresh detector state: a new full 2 s window, new UUID


def test_malformed_input_is_dropped_and_internal_errors_are_reported_as_such(scene, capsys, monkeypatch):
    good = lambda t: [scene.person(7, x=8.0, pose="lying")]

    def script(transport):
        yield from stream(scene, 0, 1, good)
        legacy = scene.person(7)
        legacy["joints"] = [[100.0, 200.0, 0.9]] * 17                       # V1.0 [u, v, conf] triple
        yield 1.0, normalized(scene, 1.0, [legacy])
        yield 1.0, "not an object"
        yield from stream(scene, 1.05, 4, good)

    transport = run_script(script)
    log = capsys.readouterr().out
    assert log.count("dropping malformed skeleton frame") == 2 and "internal error" not in log
    assert len(transport.ids()) == 1                                          # valid frames still detected

    def broken(self, frame):
        raise KeyError("position")
    monkeypatch.setattr(DeviceDetectors, "update", broken)
    with pytest.raises(KeyError):
        run_script(lambda transport: stream(scene, 0, 1, good))
    assert "internal error in the detectors for 'iot-01'" in capsys.readouterr().out


def test_publish_sends_keyword_arguments_and_skips_contract_violations():
    transport = FakeTransport(lambda transport: iter(()))
    assert publish(transport, PAYLOAD) is True
    ((_, key, sent),) = transport._session.puts
    assert key == "anomalies/6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b/state" and set(sent) == CONTRACT_FIELDS
    assert publish(transport, {**PAYLOAD, "degrade_sec": 0.0}) is False  # rejected by the contract, not sent
    assert len(transport._session.puts) == 1


def test_publish_requires_connection():
    with pytest.raises(RuntimeError):
        publish(ZenohTransport(), PAYLOAD)
