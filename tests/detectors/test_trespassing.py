import pytest

from main import DEFAULT_GEOFENCE_CONFIG, load_config
from anomaly_detection import TrespassingDetector, parse_restricted_zones
from anomaly_detection.trespassing import EVAL_HZ, point_in_polygon
FPS = 20  # Matches the scene fixture.

DEVICE_ID = "iot-01"  # Matches the scene fixture.
SQUARE = [(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)]
ZONES = {"zone_1": SQUARE}


def trespass_events(scene, frames, zones=ZONES):
    return scene.run(TrespassingDetector(DEVICE_ID, zones, FPS), frames, EVAL_HZ)


# --- geofence config ---

def test_shipped_geofence_config_parses():
    zones = parse_restricted_zones(load_config(DEFAULT_GEOFENCE_CONFIG))
    assert list(zones) == ["zone_1"]
    assert len(zones["zone_1"]) >= 3 and all(len(v) == 2 for v in zones["zone_1"])


def test_multiple_zones_parse_and_frame_id_defaults_to_map():
    config = {"restricted_zones": {
        "a": {"frame_id": "map", "polygon": [[0, 0], [1, 0], [0, 1]]},
        "b": {"polygon": [[5, 5], [6, 5], [6, 6], [5, 6]]},
    }}
    assert parse_restricted_zones(config) == {
        "a": [(0.0, 0.0), (1.0, 0.0), (0.0, 1.0)],
        "b": [(5.0, 5.0), (6.0, 5.0), (6.0, 6.0), (5.0, 6.0)],
    }


@pytest.mark.parametrize("config", [None, {}, {"restricted_zones": None}, {"restricted_zones": {}}])
def test_no_zones_configured(config):
    assert parse_restricted_zones(config) == {}


@pytest.mark.parametrize("zone", [
    {"frame_id": "camera_link", "polygon": [[0, 0], [1, 0], [0, 1]]},
    {"frame_id": "map", "polygon": [[0, 0], [1, 0]]},
    {"frame_id": "map", "polygon": [[0, 0], [1, 0], [float("nan"), 1]]},
])
def test_invalid_zone_is_rejected(zone):
    with pytest.raises(ValueError):
        parse_restricted_zones({"restricted_zones": {"bad": zone}})


# --- point in polygon ---

@pytest.mark.parametrize("point, inside", [
    ((2.0, 2.0), True),
    ((5.0, 2.0), False),
    ((-0.001, 2.0), False),
    ((4.0, 2.0), True),   # on an edge
    ((2.0, 0.0), True),   # on an edge
    ((4.0, 4.0), True),   # on a vertex
    ((0.0, 0.0), True),   # on a vertex
    ((4.0 + 1e-6, 2.0), False),
])
def test_point_in_polygon_boundary_counts_as_inside(point, inside):
    assert point_in_polygon(*point, SQUARE) is inside


def test_point_in_concave_polygon():
    u_shape = [(0, 0), (3, 0), (3, 3), (2, 3), (2, 1), (1, 1), (1, 3), (0, 3)]
    assert point_in_polygon(0.5, 2.0, u_shape)
    assert not point_in_polygon(1.5, 2.0, u_shape)  # inside the notch
    assert point_in_polygon(1.5, 0.5, u_shape)


# --- temporal detector ---

def test_outside_polygon_does_not_trigger(scene):
    assert trespass_events(scene, scene.stream(0, 5, lambda t: [scene.person(x=6.0, y=1.0)])) == []


def test_no_configured_zone_never_triggers(scene):
    assert trespass_events(scene, scene.stream(0, 3, lambda t: [scene.person(x=2.0, y=2.0)]), zones={}) == []


def test_inside_triggers_once_while_inside(scene):
    detector = TrespassingDetector(DEVICE_ID, ZONES, FPS)
    events = scene.run(detector, scene.stream(0, 6, lambda t: [scene.person(4, x=2.0, y=1.0)]), EVAL_HZ)
    assert len(events) == 1
    event = events[0]
    assert (event.anomaly_type, event.person_id, event.x, event.y, event.confidence) == ("trespassing", 4, 2.0, 1.0, 1.0)
    assert set(detector.active) == {4}


def window(scene, inside: int, outside: int, fps: int = FPS):
    """A full grid window at t=2.0: one frame at t=0 (sets first_seen) plus fps*2 cells in (0, 2].
    The last `inside` cells are inside zone_1, the cells before them outside."""
    cells = round(2 * fps)
    xs = [6.0] * (cells - inside - outside) + [6.0] * outside + [2.0] * inside
    frames = [scene.frame(0.0, [scene.person(x=6.0, y=2.0)])]
    frames += [scene.frame((k + 1) / fps, [scene.person(x=x, y=2.0)]) for k, x in enumerate(xs)]
    return scene.history(frames)


def test_80_percent_of_the_40_grid_cells_threshold(scene):
    assert TrespassingDetector(DEVICE_ID, ZONES, FPS).detect(window(scene, 31, 9), scene.ns(2.0)) == []
    (event,) = TrespassingDetector(DEVICE_ID, ZONES, FPS).detect(window(scene, 32, 8), scene.ns(2.0))
    assert event.confidence == pytest.approx(0.8)


def test_window_size_follows_the_configured_target_fps(scene):
    assert TrespassingDetector(DEVICE_ID, ZONES, 10).window_cells == 20
    assert TrespassingDetector(DEVICE_ID, ZONES, 10).detect(window(scene, 15, 5, fps=10), scene.ns(2.0)) == []
    (event,) = TrespassingDetector(DEVICE_ID, ZONES, 10).detect(window(scene, 16, 4, fps=10), scene.ns(2.0))
    assert event.confidence == pytest.approx(0.8)


def test_absent_cells_count_against_the_ratio(scene):
    # Inside the whole time but missing from 9 of the 40 cells: 31/40 < 0.8. Missing from 8: 32/40.
    def history(absent):
        frames = [scene.frame(0.0, [scene.person(x=2.0, y=2.0)])]
        frames += [scene.frame(k / 20, [scene.person(x=2.0, y=2.0)] if k > absent else []) for k in range(1, 41)]
        return scene.history(frames)

    assert TrespassingDetector(DEVICE_ID, ZONES, FPS).detect(history(9), scene.ns(2.0)) == []
    (event,) = TrespassingDetector(DEVICE_ID, ZONES, FPS).detect(history(8), scene.ns(2.0))
    assert event.confidence == pytest.approx(0.8)


UNKNOWN = tuple(range(2, 17))  # 2 finite joints left: map XY unknown


def test_unknown_position_cells_count_against_the_ratio(scene):
    def person(k, unknown):
        return [scene.person(x=2.0, y=2.0, missing=UNKNOWN if 0 < k <= unknown else ())]

    history = lambda unknown: scene.history([scene.frame(k / 20, person(k, unknown)) for k in range(41)])
    assert TrespassingDetector(DEVICE_ID, ZONES, FPS).detect(history(9), scene.ns(2.0)) == []
    assert len(TrespassingDetector(DEVICE_ID, ZONES, FPS).detect(history(8), scene.ns(2.0))) == 1


def test_whole_window_unknown_is_neither_an_alarm_nor_evidence_of_leaving(scene):
    detector = TrespassingDetector(DEVICE_ID, ZONES, FPS)
    inside = scene.history([scene.frame(k / 20, [scene.person(x=2.0, y=2.0)]) for k in range(61)])
    (event,) = detector.detect(inside, scene.ns(3.0))
    unknown = scene.history([scene.frame(4 + k / 20, [scene.person(x=2.0, y=2.0, missing=UNKNOWN)]) for k in range(41)])
    assert detector.detect(unknown, scene.ns(6.0)) == []
    assert detector.active == {1: event}             # kept, not refreshed with a made-up position
    fresh = TrespassingDetector(DEVICE_ID, ZONES, FPS)
    assert fresh.detect(unknown, scene.ns(6.0)) == [] and fresh.active == {}


def test_unknown_current_position_postpones_then_recovers(scene):
    detector = TrespassingDetector(DEVICE_ID, ZONES, FPS)
    frames = [scene.frame(k / 20, [scene.person(x=2.0, y=2.0)]) for k in range(40)]
    frames.append(scene.frame(2.0, [scene.person(x=2.0, y=2.0, missing=UNKNOWN)]))   # 39/40 inside
    history = scene.history(frames)
    assert detector.detect(history, scene.ns(2.0)) == [] and detector.active == {}
    for k in range(41, 45):
        history.append(scene.frame(k / 20, [scene.person(x=2.5, y=2.0)]))
    (event,) = detector.detect(history, scene.ns(2.2))
    assert (event.x, event.y, event.timestamp) == (2.5, 2.0, pytest.approx(scene.ns(2.2) / 1e9))
    assert detector.detect(history, scene.ns(2.2)) == []                              # deduplicated


def test_leaving_resets_and_reentering_triggers_again(scene):
    detector = TrespassingDetector(DEVICE_ID, ZONES, FPS)

    def position_at(t):
        return [scene.person(x=2.0 if t < 3 or t >= 7 else 6.0, y=2.0)]

    history, events = scene.history([]), []
    for frame in scene.stream(0, 10, position_at):
        history.append(frame)
        if round((frame.ts_ns - scene.ns(0)) / 1e6) % 200 == 0:
            events += detector.detect(history, frame.ts_ns)
        if frame.ts_ns == scene.ns(6):
            assert detector.active == {}
    assert len(events) == 2


def test_inside_any_of_several_zones_counts(scene):
    zones = {"a": SQUARE, "b": [(10.0, 0.0), (12.0, 0.0), (12.0, 2.0), (10.0, 2.0)]}
    events = trespass_events(scene, scene.stream(0, 3, lambda t: [scene.person(x=11.0, y=1.0)]), zones=zones)
    assert len(events) == 1


# --- full 2.0 s history requirement ---

@pytest.mark.parametrize("history_sec", [0.2, 0.5, 1.0, 1.8])
def test_short_history_never_confirms_even_when_always_inside(scene, history_sec):
    detector = TrespassingDetector(DEVICE_ID, ZONES, FPS)
    frames = scene.stream(0, history_sec, lambda t: [scene.person(x=2.0, y=2.0)])
    assert scene.run(detector, frames, EVAL_HZ) == []
    assert detector.active == {}


def test_confirms_once_full_2_second_history_exists(scene):
    events = trespass_events(scene, scene.stream(0, 2.0, lambda t: [scene.person(x=2.0, y=2.0)]))
    assert len(events) == 1 and events[0].confidence == 1.0
    assert round(events[0].timestamp - scene.ns(0) / 1e9, 3) == 2.0


def test_persistent_trespass_after_confirmation_publishes_once(scene):
    assert len(trespass_events(scene, scene.stream(0, 10, lambda t: [scene.person(x=2.0, y=2.0)]))) == 1
