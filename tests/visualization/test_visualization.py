"""Live 3D view (`main.py --visualize`): scene model, detection-side bridge and main-loop wiring.

GUI-free except the tests marked `gui`, which need requirements-visualize.txt and run Qt offscreen.
"""

import importlib.util
import math
import os
import subprocess
import sys
import threading
import time
from multiprocessing import Pipe

import numpy as np
import pytest

import main
from anomaly_detection import AnomalyRegistry
from anomaly_detection.common import AnomalyEvent
from temporal import fov, parse_resampler_config
from tests.skeletons import COCO_CONNECTIONS, Scene
from tests.detectors.test_pipeline import CONFIG, ZONES, FakeTransport, stream
from visualization import bridge, scene as vs

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HAVE_GUI = all(importlib.util.find_spec(m) for m in ("pyqtgraph", "OpenGL")) and any(
    importlib.util.find_spec(b) for b in bridge.QT_BINDINGS)
gui = pytest.mark.skipif(not HAVE_GUI, reason="needs requirements-visualize.txt")


def state(device_id="iot-01", x=10.0, y=-4.0, yaw=0.5, **extra):
    return {"device_id": device_id, "type": "iot", "timestamp": 1.0,
            "pose": {"frame_id": "map", "x": x, "y": y, "yaw": yaw}, **extra}


def frame(device_id, persons, index=0):
    return {"device_id": device_id, "timestamp": 1.0, "frame_index": index, "persons": persons}


def person(pid, x=2.0, y=0.0):
    return Scene().person(pid, x=x, y=y)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


# --- per-device skeleton state: independent updates, empty frames, 2 s stale ---

def test_each_device_keeps_its_own_latest_frame():
    clock = Clock()
    latest = bridge.LatestState(clock)
    latest.post_frame(frame("iot-01", [person(1)], 0))
    for k in range(50):                                   # a fast device cannot evict the slow one
        latest.post_frame(frame("iot-02", [person(1), person(2)], k))
    frames, _ = latest.snapshot()
    assert set(frames) == {"iot-01", "iot-02"}
    assert frames["iot-02"].frame["frame_index"] == 49  # latest only, nothing queued
    persons, _, stale = vs.device_persons(frames["iot-01"], clock.now)
    assert [p["person_id"] for p in persons] == [1] and not stale

    latest.post_frame(frame("iot-01", [], 1))           # empty frame clears iot-01 at once ...
    frames, _ = latest.snapshot()
    assert vs.device_persons(frames["iot-01"], clock.now)[0] == []
    assert len(vs.device_persons(frames["iot-02"], clock.now)[0]) == 2  # ... and only iot-01


def test_device_goes_stale_after_2_s_of_local_monotonic_time():
    entry = vs.FrameEntry(frame("iot-01", [person(1)]), received=50.0, seq=1)
    assert len(vs.device_persons(entry, 52.0)[0]) == 1                   # exactly 2.0 s: still shown
    persons, status, stale = vs.device_persons(entry, 52.01)
    assert persons == [] and stale and status.startswith("stale")
    assert vs.device_persons(None, 52.0) == ([], "waiting for processed frames", False)


def test_posted_frame_is_neither_copied_nor_modified():
    raw = frame("iot-01", [person(1)])
    before = repr(raw)
    latest = bridge.LatestState()
    latest.post_frame(raw)
    vs.person_geometry(latest.snapshot()[0]["iot-01"].frame["persons"][0])
    assert repr(raw) == before and latest.snapshot()[0]["iot-01"].frame is raw


# --- skeleton geometry ---

def test_only_finite_xyz_joints_and_edges_with_both_ends_valid_are_drawn():
    p = person(3)
    p["joints"][13] = [None, None, None, 0.8]          # left knee missing: edges 15-13 and 13-11 go
    p["joints"][0] = [1.0, 2.0, 1.6, 0.0]              # zero confidence but finite: still drawn (no gating)
    p["connections"] = p["connections"] + [[0, 99]]    # out-of-range index: ignored
    points, segments, anchor, ground = vs.person_geometry(p)
    assert len(points) == 16
    edges = {tuple(e) for e in COCO_CONNECTIONS if 13 not in e}
    assert len(segments) == 2 * len(edges)
    drawn = {(tuple(segments[i]), tuple(segments[i + 1])) for i in range(0, len(segments), 2)}
    expected = {(tuple(p["joints"][a][:3]), tuple(p["joints"][b][:3])) for a, b in edges}
    assert drawn == expected
    assert anchor[2] == pytest.approx(max(points[:, 2]) + 0.25)
    assert ground is not None


def test_joints_are_drawn_where_the_pipeline_put_them():
    p = person(1, x=7.5, y=-3.0)
    points, _, _, _ = vs.person_geometry(p)
    np.testing.assert_allclose(points, np.array([j[:3] for j in p["joints"]]))  # no shift to the 1.2 m icon


def test_person_with_no_valid_joint_draws_nothing():
    p = person(1)
    p["joints"] = [[None, None, None, 0.5]] * 17
    points, segments, anchor, ground = vs.person_geometry(p)
    assert len(points) == len(segments) == 0 and anchor is None and ground is None


def test_colours_are_stable_and_distinct_while_on_screen():
    colours = vs.ColourAllocator()
    keys = [("iot-01", 7), ("iot-02", 7), ("iot-01", 8)]
    first = [colours.colour(k, keys) for k in keys]
    assert len(set(first)) == 3                                     # same person_id, other device: other colour
    assert [colours.colour(k, keys) for k in reversed(keys)] == first[::-1]


# --- cameras and FOV: same config and same convention as the filter ---

def test_fov_uses_the_filter_config_defaults_and_per_device_overrides(monkeypatch):
    settings = parse_resampler_config({"target_fps": 20, "queue_maxlen": 8, "devices": {
        "iot-01": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500},
        "iot-02": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500, "fov_deg": 70, "fov_range_m": 15.0},
    }})
    seen = {"init": bridge.viewer_init(settings, ZONES, 2.0)}
    assert seen["init"]["devices"] == {"iot-01": {"fov_deg": 120.0, "fov_range_m": 8.0},
                                       "iot-02": {"fov_deg": 70.0, "fov_range_m": 15.0}}
    assert seen["init"]["stale_sec"] == 2.0 and seen["init"]["state_max_age_sec"] == 2.0


def test_device_state_fov_fields_are_ignored():
    camera, _ = vs.camera_view("iot-01", state(status={"fov_deg": 69.0, "fov_range_m": 15.0}), 120.0, 8.0)
    assert (camera.fov_deg, camera.fov_range_m) == (120.0, 8.0)


@pytest.mark.parametrize("yaw", [0.0, math.pi / 2, -2.5, 3.0, 7.0])
@pytest.mark.parametrize("fov_deg", [60.0, 120.0, 270.0])
def test_drawn_sector_matches_the_filter(yaw, fov_deg):
    camera, _ = vs.camera_view("iot-01", state(yaw=yaw), fov_deg, 8.0)
    pose = (camera.x, camera.y, camera.yaw)
    vertexes, faces = vs.sector_mesh(camera, 0.0)
    for face in faces:                                   # every drawn triangle lies inside the filter's sector
        centroid = vertexes[face, :2].mean(axis=0)
        assert fov.in_fov(tuple(centroid), pose, fov_deg, 8.0)
    arc = vs.sector_arc(camera)
    for point in arc:                                    # the arc is the inclusive range boundary
        assert fov.in_fov(tuple(point), pose, fov_deg, 8.0)
        outside = camera.x + 1.01 * (point[0] - camera.x), camera.y + 1.01 * (point[1] - camera.y)
        assert not fov.in_fov(outside, pose, fov_deg, 8.0)
    for edge_angle in (yaw - math.radians(fov_deg) / 2 - 0.02, yaw + math.radians(fov_deg) / 2 + 0.02):
        just_outside = camera.x + 4 * math.cos(edge_angle), camera.y + 4 * math.sin(edge_angle)
        assert not fov.in_fov(just_outside, pose, fov_deg, 8.0)
    middle = camera.x + 4 * math.cos(yaw), camera.y + 4 * math.sin(yaw)
    assert fov.in_fov(middle, pose, fov_deg, 8.0)


def test_yaw_is_counter_clockwise_from_map_x():
    camera, _ = vs.camera_view("iot-01", state(x=0.0, y=0.0, yaw=math.pi / 2), 60.0, 8.0)
    square, triangle = vs.camera_icon(camera)
    assert triangle[:, 1].min() > square[:, 1].max() - 1e-9      # lens opens towards +Y (north)
    assert np.allclose(square[:, 2], vs.CAMERA_ICON_Z_M) and np.allclose(triangle[:, 2], 1.2)
    arc_mid = vs.sector_arc(camera)[len(vs.sector_arc(camera)) // 2]
    np.testing.assert_allclose(arc_mid, [0.0, 8.0], atol=1e-9)


def test_full_circle_fov_has_no_radial_edges():
    camera, _ = vs.camera_view("iot-01", state(), 360.0, 5.0)
    outline = vs.sector_outline(camera, 0.0)
    assert np.allclose(np.hypot(outline[:, 0] - camera.x, outline[:, 1] - camera.y), 5.0)


@pytest.mark.parametrize("bad, reason", [
    (None, "no device state received"),
    (state(pose=None) | {"pose": None}, "device pose missing"),
    ({**state(), "pose": {"frame_id": "odom", "x": 1.0, "y": 2.0, "yaw": 0.0}}, "invalid frame_id 'odom'"),
    ({**state(), "pose": {"frame_id": "map", "x": 1.0, "y": 2.0, "yaw": float("nan")}}, "invalid yaw"),
    ({**state(), "pose": {"frame_id": "map", "y": 2.0, "yaw": 0.0}}, "invalid x"),
    (state(device_id="iot-02"), "device id mismatch (state is for 'iot-02')"),
])
def test_missing_or_invalid_pose_draws_no_camera(bad, reason):
    assert vs.camera_view("iot-01", bad, 120.0, 8.0) == (None, reason)


def test_scene_bounds_cover_fovs_and_geofences_but_not_people():
    camera, _ = vs.camera_view("iot-01", state(x=20.0, y=5.0, yaw=0.0), 120.0, 8.0)
    xmin, xmax, ymin, ymax = vs.scene_bounds([camera], ZONES)
    assert xmin <= 0.0 and xmax == pytest.approx(28.0) and ymin <= 5.0 - 8 * math.sin(math.radians(60)) + 1e-9
    assert vs.scene_bounds([], {}) == (-5.0, 5.0, -5.0, 5.0)
    wide, _ = vs.camera_view("iot-01", state(x=0.0, y=0.0, yaw=0.0), 270.0, 8.0)
    assert vs.scene_bounds([wide], {}) == (-8.0, 8.0, -8.0, 8.0)


def test_geofence_triangulation_covers_concave_polygons():
    l_shape = [(0, 0), (4, 0), (4, 1), (1, 1), (1, 3), (0, 3)]
    triangles = vs.triangulate(l_shape)
    def tri_area(a, b, c):
        (ax, ay), (bx, by), (cx, cy) = l_shape[a], l_shape[b], l_shape[c]
        return abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) / 2

    area = sum(tri_area(*t) for t in triangles)
    assert len(triangles) == 4 and area == pytest.approx(6.0)
    assert len(vs.triangulate(list(reversed(l_shape)))) == 4
    assert vs.triangulate([(0, 0), (1, 1), (2, 2)]) == []


# --- anomalies: the registry's own state and identity ---

def event(anomaly_type, device_id="iot-01", person_id=7, confidence=0.9, ts=1.0):
    return AnomalyEvent(anomaly_type, device_id, person_id, ts, 1.5, -2.0, confidence)


def test_anomaly_views_follow_registry_updates_resolution_and_removal():
    ids = iter(f"id-{k}" for k in range(10))
    registry = AnomalyRegistry(new_id=lambda: next(ids), clock=lambda: 1000.0)
    registry.sync("iot-01", [event("lying_down", confidence=0.95), event("loitering", confidence=0.85, ts=2.0)])
    registry.sync("iot-02", [event("loitering", "iot-02", 7)])   # same person_id, other device: other anomaly
    (a, b) = bridge.anomaly_views(registry)
    assert (a.device_id, a.person_id, a.types) == ("iot-01", 7, ("loitering", "lying_down"))
    assert a.confidences == (("loitering", 0.85), ("lying_down", 0.95)) and a.anomaly_id == "id-0"
    assert (a.x, a.y, a.detected_at, a.resolved) == (1.5, -2.0, 1000.0, False)
    assert a.degrade_sec == registry.payload(("iot-01", 7))["degrade_sec"]
    index = vs.anomaly_index((a, b))
    assert index[("iot-01", 7)].types != index[("iot-02", 7)].types and ("iot-03", 7) not in index

    registry.resolve("id-0")                                       # resolved: still listed, flagged
    registry.sync("iot-01", [event("lying_down")])                 # type ended: list updates
    view = vs.anomaly_index(bridge.anomaly_views(registry))[("iot-01", 7)]
    assert view.types == ("lying_down",) and view.resolved
    registry.sync("iot-01", [])                                    # all types ended: gone
    registry.drop_device("iot-02")                                 # silent device: gone
    assert bridge.anomaly_views(registry) == ()


def test_anomaly_views_are_immutable_copies():
    registry = AnomalyRegistry(new_id=lambda: "id", clock=lambda: 1.0)
    registry.sync("iot-01", [event("lying_down")])
    views = bridge.anomaly_views(registry)
    registry.sync("iot-01", [event("lying_down"), event("trespassing")])
    assert views[0].types == ("lying_down",)
    with pytest.raises(Exception):
        views[0].types = ()


# --- detection side: never blocks on the viewer ---

class FakeProcess:
    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    kill = terminate


def make_visualizer(states=None):
    parent, child = Pipe(duplex=True)
    states = states or {}
    lookup = lambda device_id, max_age: states.get((device_id, max_age))
    return bridge.Visualizer(FakeProcess(), parent, ["iot-01", "iot-02"], lookup, 2.0), child


def test_sender_keeps_one_snapshot_in_flight_and_ships_only_the_latest():
    view, child = make_visualizer({("iot-01", None): state(), ("iot-01", 2.0): state()})
    child.send(("ready", None))
    kind, first = child.recv()
    assert kind == "snapshot" and first["frames"] == {}
    assert first["states"]["iot-01"]["fresh"] and first["states"]["iot-02"] == {"state": None, "fresh": False}
    started = time.monotonic()
    for k in range(200):                                    # main loop posts far faster than the viewer acks
        view.frame(frame("iot-01", [person(1)], k))
    assert time.monotonic() - started < 0.5                 # posting never waits for the viewer
    assert not child.poll(0.3)                              # nothing more is sent until the ack
    child.send(("ack", None))
    _, second = child.recv()
    assert second["frames"]["iot-01"].frame["frame_index"] == 199
    view.close()


def test_stale_device_state_is_reported_as_not_fresh():
    view, child = make_visualizer({("iot-01", None): state(), ("iot-01", 2.0): None})
    child.send(("ready", None))
    _, snapshot = child.recv()
    assert snapshot["states"]["iot-01"]["state"] == state() and not snapshot["states"]["iot-01"]["fresh"]
    view.close()


def test_closed_window_does_not_disturb_the_main_loop(capsys):
    view, child = make_visualizer()
    child.send(("ready", None))
    child.recv()
    child.close()                                           # the user closed the window
    view._thread.join(2)
    assert not view._thread.is_alive()
    view.frame(frame("iot-01", [person(1)]))                # still non-blocking, no exception
    view.close()
    assert "3D window closed. Detection continues." in capsys.readouterr().out


def test_viewer_start_error_is_reported_once(capsys):
    view, child = make_visualizer()
    child.send(("error", "no OpenGL"))
    view._thread.join(2)
    view.close()
    assert "could not open the 3D window: no OpenGL" in capsys.readouterr().out


def test_missing_gui_dependencies_or_display_disable_the_view_only(monkeypatch, capsys):
    settings = parse_resampler_config(CONFIG)
    monkeypatch.setattr(bridge.importlib.util, "find_spec", lambda name: None)
    assert bridge.start_visualizer(None, settings, ZONES, 2.0) is None
    out = capsys.readouterr().out
    assert "missing pyqtgraph, PyOpenGL, PySide6-Essentials" in out and "requirements-visualize.txt" in out

    monkeypatch.undo()
    monkeypatch.setattr(bridge, "missing_dependencies", lambda: [])
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bridge.sys, "platform", "linux")
    assert bridge.start_visualizer(None, settings, ZONES, 2.0) is None
    assert "no display" in capsys.readouterr().out


def test_default_run_imports_no_gui_toolkit():
    code = ("import sys, main, visualization; "
            "bad = [m for m in sys.modules if m.split('.')[0] in ('PySide6', 'PyQt5', 'PyQt6', 'pyqtgraph', 'OpenGL')]; "
            "assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], cwd=REPO, check=True)


# --- main loop wiring ---

class Recorder:
    """Stands in for the Visualizer with the same two main-loop methods."""

    def __init__(self):
        self.frames, self.views, self.closed = [], [], False

    def frame(self, f):
        self.frames.append(f)

    def anomalies(self, registry, published=()):
        self.views.append(bridge.anomaly_views(registry))

    def close(self):
        self.closed = True


def test_main_loop_posts_exactly_the_frames_the_detectors_consume(monkeypatch):
    recorder, consumed = Recorder(), []
    monkeypatch.setattr("visualization.start_visualizer", lambda *a, **k: recorder)
    original = main.DeviceDetectors.update
    monkeypatch.setattr(main.DeviceDetectors, "update",
                        lambda self, f: consumed.append(f) or original(self, f))
    s = Scene()

    def script(transport):
        yield from stream(s, 0, 4, lambda t: [s.person(7, x=8.0, pose="lying")], "iot-01")
        yield from stream(s, 4, 5, lambda t: [], "iot-01")

    transport = FakeTransport(script)
    main.run(transport, CONFIG, ZONES, clock=transport.clock, visualize=True)
    assert recorder.closed
    assert len(consumed) > 50 and all(a is b for a, b in zip(recorder.frames, consumed))
    assert len(recorder.frames) == len(consumed)
    lying = [v for v in recorder.views if v and v[0].types == ("lying_down",)]
    assert lying and lying[0][0].anomaly_id == transport.ids()[0]
    assert all(f["persons"] == [] for f in recorder.frames[-10:])  # empty frames are posted too (they clear)


def test_registry_changes_reach_the_view_without_processed_frames(monkeypatch):
    """A resolution applied on a raw frame that emits no normalized frame still updates the view."""
    recorder = Recorder()
    monkeypatch.setattr("visualization.start_visualizer", lambda *a, **k: recorder)
    s = Scene()

    def script(transport):
        yield from stream(s, 0, 4, lambda t: [s.person(7, x=8.0, pose="lying")])
        transport.resolve({"anomaly_id": transport.ids()[0], "resolution": "true_positive", "resolved_at": 1.0})
        before = len(recorder.frames)
        dup = next(stream(s, 3.95, 4.0, lambda t: [s.person(7, x=8.0, pose="lying")]))
        yield dup                                       # duplicate timestamp: no normalized frame
        assert len(recorder.frames) == before
        assert recorder.views[-1][0].resolved

    main.run(FakeTransport(script), CONFIG, ZONES, visualize=True)


def test_view_is_closed_when_the_loop_raises(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr("visualization.start_visualizer", lambda *a, **k: recorder)

    def script(transport):
        raise KeyboardInterrupt
        yield

    with pytest.raises(KeyboardInterrupt):
        main.run(FakeTransport(script), CONFIG, ZONES, visualize=True)
    assert recorder.closed


def test_visualize_defaults_to_off(monkeypatch):
    monkeypatch.setattr("visualization.start_visualizer", lambda *a, **k: pytest.fail("started"))
    main.run(FakeTransport(lambda t: iter(())), CONFIG, ZONES)


# --- real viewer process (Qt offscreen) ---

@gui
def test_closing_the_real_viewer_keeps_detection_running(monkeypatch, capsys):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    s = Scene()
    holder = {}
    real_start = bridge.start_visualizer

    def start(*args, **kwargs):
        holder["view"] = real_start(*args, **kwargs)
        return holder["view"]

    monkeypatch.setattr("visualization.start_visualizer", start)

    def script(transport):
        for item in stream(s, 0, 2, lambda t: [s.person(7, x=8.0, pose="lying")]):
            yield item
        view = holder["view"]
        time.sleep(3.0)                                  # let the window open and a few snapshots go through
        assert view._process.poll() is None              # the viewer is up
        view._process.terminate()                        # window gone (closed or crashed)
        view._process.wait(5)
        yield from stream(s, 2, 6, lambda t: [s.person(7, x=8.0, pose="lying")])

    transport = FakeTransport(script)
    main.run(transport, CONFIG, ZONES, clock=transport.clock, visualize=True)
    out = capsys.readouterr().out
    assert "3D window open" in out and "3D window closed. Detection continues." in out
    assert transport.ids() and max(at for at, _ in transport.published()) >= 5.0  # still publishing after
