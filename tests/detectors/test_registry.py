import itertools

import pytest

from anomaly_detection import AnomalyEvent, AnomalyRegistry, compute_degrade_sec

DEVICE = "iot-01"


def obs(anomaly_type, person_id=7, ts=100.0, x=1.0, y=2.0, confidence=0.9, device_id=DEVICE):
    return AnomalyEvent(anomaly_type, device_id, person_id, ts, x, y, confidence)


@pytest.fixture
def registry():
    ids = (f"00000000-0000-4000-8000-{n:012d}" for n in itertools.count(1))
    clock = itertools.count(1_759_000_000.0, 10.0)  # Host wall time, deliberately unlike source ts.
    return AnomalyRegistry(new_id=lambda: next(ids), clock=lambda: next(clock))


# --- degrade policy ---

@pytest.mark.parametrize("anomaly_type, at_080, at_100", [
    ("loitering", 3.0, 4.0),
    ("trespassing", 5.0, 10.0),
    ("lying_down", 15.0, 30.0),
])
def test_degrade_maps_confidence_linearly_per_type(anomaly_type, at_080, at_100):
    assert compute_degrade_sec({anomaly_type: 0.80}) == pytest.approx(at_080)
    assert compute_degrade_sec({anomaly_type: 0.90}) == pytest.approx((at_080 + at_100) / 2)
    assert compute_degrade_sec({anomaly_type: 1.00}) == pytest.approx(at_100)


def test_degrade_clamps_confidence_to_080_100():
    assert compute_degrade_sec({"trespassing": 0.5}) == pytest.approx(5.0)
    assert compute_degrade_sec({"trespassing": 1.5}) == pytest.approx(10.0)


def test_merged_degrade_is_max_of_per_type_values_not_of_max_confidence():
    # lying 0.82 -> 16.5 s, trespassing 0.95 -> 8.75 s. From the max confidence alone, lying would give 26.25 s.
    assert compute_degrade_sec({"lying_down": 0.82, "trespassing": 0.95}) == pytest.approx(16.5)
    assert compute_degrade_sec({"loitering": 1.0, "trespassing": 0.8}) == pytest.approx(5.0)


# --- lifecycle ---

def test_first_active_type_creates_one_event(registry):
    created = registry.sync(DEVICE, [obs("lying_down")])
    assert created == [(DEVICE, 7)]
    entry = registry.active[(DEVICE, 7)]
    assert entry.anomaly_id.endswith("000000000001") and not entry.resolved
    assert entry.detected_at == 1_759_000_000.0  # host wall clock, not the source timestamp 100.0
    assert registry.payload((DEVICE, 7))["types"] == ["lying_down"]


def test_types_come_and_go_under_one_uuid_until_none_remain(registry):
    registry.sync(DEVICE, [obs("lying_down")])
    anomaly_id, detected_at = registry.active[(DEVICE, 7)].anomaly_id, registry.active[(DEVICE, 7)].detected_at

    assert registry.sync(DEVICE, [obs("lying_down"), obs("loitering")]) == []
    assert registry.payload((DEVICE, 7))["types"] == ["loitering", "lying_down"]
    assert registry.sync(DEVICE, [obs("lying_down")]) == []
    payload = registry.payload((DEVICE, 7))
    assert (payload["anomaly_id"], payload["detected_at"], payload["types"]) == (anomaly_id, detected_at, ["lying_down"])

    assert registry.sync(DEVICE, []) == []
    assert registry.active == {} and registry.payloads() == []

    assert registry.sync(DEVICE, [obs("lying_down")]) == [(DEVICE, 7)]
    assert registry.active[(DEVICE, 7)].anomaly_id != anomaly_id


def test_two_types_in_the_same_sync_become_one_event(registry):
    assert registry.sync(DEVICE, [obs("trespassing"), obs("lying_down")]) == [(DEVICE, 7)]
    assert registry.payload((DEVICE, 7))["types"] == ["lying_down", "trespassing"]


def test_types_are_sorted_regardless_of_activation_order(registry):
    registry.sync(DEVICE, [obs("trespassing")])
    registry.sync(DEVICE, [obs("trespassing"), obs("loitering"), obs("lying_down")])
    assert registry.payload((DEVICE, 7))["types"] == ["loitering", "lying_down", "trespassing"]


def test_merged_fields(registry):
    registry.sync(DEVICE, [
        obs("lying_down", ts=100.4, x=1.0, y=1.0, confidence=0.82),
        obs("trespassing", ts=100.6, x=2.0, y=3.0, confidence=0.95),  # newest
        obs("loitering", ts=100.0, x=9.0, y=9.0, confidence=0.85),
    ])
    payload = registry.payload((DEVICE, 7))
    assert payload == {
        "anomaly_id": registry.active[(DEVICE, 7)].anomaly_id,
        "detected_at": 1_759_000_000.0,
        "source_device_id": DEVICE,
        "types": ["loitering", "lying_down", "trespassing"],
        "x": 2.0,
        "y": 3.0,
        "confidence": 0.95,
        "degrade_sec": pytest.approx(16.5),
    }


def test_people_and_devices_are_separate_events(registry):
    assert registry.sync(DEVICE, [obs("lying_down", 1), obs("lying_down", 2), obs("loitering", 2)]) == [
        (DEVICE, 1), (DEVICE, 2)]
    assert registry.sync("iot-02", [obs("lying_down", 1, device_id="iot-02")]) == [("iot-02", 1)]
    assert len({e.anomaly_id for e in registry.active.values()}) == 3
    # Syncing one device never touches another device's events.
    registry.sync(DEVICE, [])
    assert list(registry.active) == [("iot-02", 1)]


def test_drop_device(registry):
    registry.sync(DEVICE, [obs("lying_down", 1)])
    registry.sync("iot-02", [obs("lying_down", 1, device_id="iot-02")])
    registry.drop_device(DEVICE)
    assert list(registry.active) == [("iot-02", 1)]


# --- resolution ---

def test_resolved_event_keeps_tracking_but_is_never_published_until_it_ends(registry):
    registry.sync(DEVICE, [obs("lying_down", 1), obs("lying_down", 2)])
    resolved_id = registry.active[(DEVICE, 1)].anomaly_id

    assert registry.resolve(resolved_id) is True
    assert registry.active[(DEVICE, 1)].resolved
    assert [p["anomaly_id"] for p in registry.payloads()] == [registry.active[(DEVICE, 2)].anomaly_id]

    # Still tracked: a new type joins the same suppressed event instead of creating a new one.
    assert registry.sync(DEVICE, [obs("lying_down", 1), obs("loitering", 1), obs("lying_down", 2)]) == []
    entry = registry.active[(DEVICE, 1)]
    assert (entry.anomaly_id, entry.resolved, sorted(entry.observations)) == (resolved_id, True, ["loitering", "lying_down"])
    assert resolved_id not in [p["anomaly_id"] for p in registry.payloads()]

    # Ends: the resolved state goes with it, and the next event is new and published.
    registry.sync(DEVICE, [obs("lying_down", 2)])
    assert (DEVICE, 1) not in registry.active
    assert registry.sync(DEVICE, [obs("lying_down", 1), obs("lying_down", 2)]) == [(DEVICE, 1)]
    assert registry.active[(DEVICE, 1)].anomaly_id != resolved_id and not registry.active[(DEVICE, 1)].resolved
    assert len(registry.payloads()) == 2


def test_resolving_an_unknown_id_is_ignored(registry):
    registry.sync(DEVICE, [obs("lying_down")])
    assert registry.resolve("6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b") is False
    assert not registry.active[(DEVICE, 7)].resolved
