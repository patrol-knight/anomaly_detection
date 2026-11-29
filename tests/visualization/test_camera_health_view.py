"""The real 3D viewer window (Qt offscreen, in this process) draws a camera fault from the registry copy."""

import dataclasses
import time
from multiprocessing import Pipe

import pytest

from temporal import parse_resampler_config
from tests.detectors.test_pipeline import CONFIG, ZONES
from tests.visualization.test_visualization import gui
from visualization import bridge, scene

TOWER = (10.0, -3.0)


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    import pyqtgraph as pg
    from visualization import viewer

    pg.mkQApp("camera-health-test")
    parent, child = Pipe(duplex=True)
    w = viewer.ViewerWindow(child, bridge.viewer_init(parse_resampler_config(CONFIG), ZONES, 2.0))
    yield w, parent
    w._timer.stop()
    w.close()


def tracked_trespass(device_id, person_id, x, y, suspended):
    tv = scene.TypeView("trespassing", False, True, 0.9, 0.95, "confirm", "done", "", "", 0.0, 0.0, None,
                        tracked=True, observed_at=time.monotonic(), expires_at=time.monotonic() + 60.0)
    return scene.AnomalyView(device_id, person_id, "11111111-0000-4000-8000-000000000001", ("trespassing",),
                             (("trespassing", 0.95),), time.time(), False, x, y, 5.0, (tv,), suspended=suspended)


def send(w, parent, faults, anomalies=()):
    parent.send(("snapshot", {"frames": {}, "anomalies": tuple(anomalies), "states": {}, "published": (),
                              "notices": (), "camera_faults": tuple(faults)}))
    time.sleep(0.05)
    w._tick()


@gui
def test_ring_label_reasons_and_resolved_annotation_follow_the_registry(window):
    w, parent = window
    fault = scene.CameraFaultView("iot-01", "22222222-0000-4000-8000-000000000002", ("occluded", "depth_degraded"),
                                  *TOWER, False, time.time())
    human = tracked_trespass("iot-01", 5, 6.0, 1.0, suspended=True)
    send(w, parent, [fault], [human])                                     # empty FOV: no frames at all

    items = w._camera_faults["iot-01"]
    assert items.ring.visible() and items.label.text == "Camera Unhealthy — Occluded · Depth degraded"
    assert abs(items.ring.pos[:, 0].mean() - TOWER[0]) < 0.1 and abs(items.ring.pos[:, 1].mean() - TOWER[1]) < 0.1
    assert all(item in w.view.items for item in items.items)
    assert "Camera Unhealthy" in w.status.text()
    # The affected tower's human ring is still drawn (marker at the registry XY) and listed as suspended.
    assert list(w._markers) and next(iter(w._markers.values())).rings["trespassing"].visible()
    rows = [w.anomaly_table.topLevelItem(i) for i in range(w.anomaly_table.topLevelItemCount())]
    assert {(r.text(0), r.text(7)) for r in rows} == {("trespassing", "suspended"), ("camera_unhealthy", "published")}

    send(w, parent, [dataclasses.replace(fault, resolved=True)], [human])
    assert items.label.text == "Camera Unhealthy  (Resolved) — Occluded · Depth degraded" and items.ring.visible()

    send(w, parent, [], [tracked_trespass("iot-01", 5, 6.5, 1.0, suspended=False)])
    assert w._camera_faults == {} and not any(item in w.view.items for item in items.items)
    rows = [w.anomaly_table.topLevelItem(i) for i in range(w.anomaly_table.topLevelItemCount())]
    assert [(r.text(0), r.text(7)) for r in rows] == [("trespassing", "published")]
