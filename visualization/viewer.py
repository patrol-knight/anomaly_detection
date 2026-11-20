"""The 3D window (viewer process only: imports Qt, pyqtgraph and OpenGL).

One map-frame scene, metres, equal XYZ scale: ground grid, map origin axes, geofences, each camera's
icon and horizontal FOV sector, and every device's processed skeletons. A side panel lists devices
and the registry's anomalies. Started by visualization.bridge; never import this from the detector.
"""

import math
import time

import numpy as np
import pyqtgraph as pg
import pyqtgraph.opengl as gl
from OpenGL import GL
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from anomaly_detection.camera_health import CAMERA_UNHEALTHY, CONFIDENCE as CAMERA_CONFIDENCE, DEGRADE_SEC as CAMERA_DEGRADE_SEC
from . import scene

TICK_MS = 50                  # Render tick (20 Hz). Snapshots arriving faster are simply replaced.
DEFAULT_ELEVATION_DEG = 40.0  # Default oblique top-down view.
DEFAULT_AZIMUTH_DEG = -110.0  # Camera south-west of the scene centre, looking north-east.
FIT_MARGIN = 1.15
GRID_MARGIN_M = 2

GROUND_Z, FILL_Z, OUTLINE_Z, LABEL_Z = 0.0, 0.005, 0.015, 0.05
FOV_FILL = (0.30, 0.60, 1.00, 0.10)
FOV_EDGE = (0.40, 0.70, 1.00, 0.85)
FOV_EDGE_STALE = (0.40, 0.70, 1.00, 0.35)
CAMERA_COLOUR = (0.55, 0.80, 1.00, 1.0)
ZONE_FILL = (1.00, 0.45, 0.20, 0.07)
ZONE_EDGE = (1.00, 0.55, 0.25, 0.90)
ANOMALY_RGB = (255, 70, 70)
TEXT_SECONDARY = (175, 185, 200)
# Ground fills: blended, but no depth test/write, so overlapping FOV sectors and geofences never z-fight
# and never hide anything; they are drawn right after the grid (depth values -6/-5) and under the rest.
GROUND_FILL_GL = {
    GL.GL_DEPTH_TEST: False, GL.GL_BLEND: True, GL.GL_CULL_FACE: False,
    "glBlendFunc": (GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA),
}
HELP = ("Left-drag: rotate   |   Middle-drag, right-drag or Ctrl+left-drag: pan   |   Wheel: zoom\n"
        "R: reset to the default view   |   F: fit the whole scene (keeps the angle)")


def _html(text) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _rgb255(rgb) -> tuple:
    return tuple(int(round(255 * c)) for c in rgb[:3])


class SceneView(gl.GLViewWidget):
    """GLViewWidget that reports user interaction and also pans with the right button."""

    interacted = QtCore.Signal()

    def mousePressEvent(self, ev):
        super().mousePressEvent(ev)
        self.interacted.emit()

    def wheelEvent(self, ev):
        super().wheelEvent(ev)
        self.interacted.emit()

    def mouseMoveEvent(self, ev):
        if ev.buttons() == QtCore.Qt.MouseButton.RightButton:
            lpos = ev.position() if hasattr(ev, "position") else ev.localPos()
            diff = lpos - getattr(self, "mousePos", lpos)
            self.mousePos = lpos
            self.pan(diff.x(), diff.y(), 0, relative="view-upright")
            return
        super().mouseMoveEvent(ev)


class PersonItems(object):
    """GL items of one displayed (device_id, person_id): skeleton in its own colour, plus one ground ring and
    one label per anomaly type, each coloured by that type's own AI state (never a shared colour)."""

    LABEL_ANGLE_DEG = {"lying_down": -35.0, "trespassing": -90.0, "loitering": -145.0}

    def __init__(self, view: gl.GLViewWidget, font: QtGui.QFont, bold: QtGui.QFont) -> None:
        self.bones = gl.GLLinePlotItem(mode="lines", width=3, antialias=True)
        self.joints = gl.GLScatterPlotItem(size=5, pxMode=True)
        self.label = gl.GLTextItem(font=font)
        self.rings = {t: gl.GLLinePlotItem(mode="line_strip", width=4, antialias=True) for t in scene.RING_RADIUS_M}
        self.tags = {t: gl.GLTextItem(font=bold) for t in scene.RING_RADIUS_M}
        self.items = (self.bones, self.joints, self.label, *self.rings.values(), *self.tags.values())
        for depth, item in zip((5, 6, 10, 4, 4, 4, 10, 10, 10), self.items):
            item.setDepthValue(depth)
            view.addItem(item)

    def update(self, key, person, colour, anomaly, now: float) -> None:
        points, segments, anchor, ground = scene.person_geometry(person)
        type_views = {tv.anomaly_type: tv for tv in (anomaly.type_views if anomaly is not None else ())}
        shown = {t: tv for t, tv in type_views.items() if scene.type_visible(tv, now)}
        rgba = (*colour, 1.0)
        self.bones.setData(pos=segments if len(segments) else np.zeros((0, 3)), color=rgba,
                           width=5 if shown else 3)
        self.bones.setVisible(len(segments) > 0)
        self.joints.setData(pos=points if len(points) else np.zeros((0, 3)), color=rgba, size=6 if shown else 5)
        self.joints.setVisible(len(points) > 0)

        self.label.setVisible(anchor is not None)
        if anchor is not None:
            resolved = "  (operator resolved)" if anomaly is not None and anomaly.resolved else ""
            self.label.setData(pos=anchor, text=f"{key[0]} / P{key[1]}{resolved}", color=_rgb255(colour))

        draw_rings(self.rings, self.tags, shown, ground, now)

    def remove(self, view: gl.GLViewWidget) -> None:
        for item in self.items:
            view.removeItem(item)


def draw_rings(rings: dict, tags: dict, shown: dict, ground, now: float) -> None:
    """One ground ring and tag per shown type around `ground` (map XY), coloured by that type's AI state."""
    angles = np.linspace(0.0, 2.0 * math.pi, 61)
    for anomaly_type, ring in rings.items():
        tv = shown.get(anomaly_type)
        tag = tags[anomaly_type]
        visible = tv is not None and ground is not None
        ring.setVisible(visible)
        tag.setVisible(visible)
        if not visible:
            continue
        rgb = scene.type_rgb(tv, now)
        radius = scene.RING_RADIUS_M[anomaly_type]
        ring.setData(pos=np.column_stack([ground[0] + radius * np.cos(angles), ground[1] + radius * np.sin(angles),
                                          np.full(len(angles), OUTLINE_Z + 0.01)]), color=(*rgb, 1.0))
        a = math.radians(PersonItems.LABEL_ANGLE_DEG[anomaly_type])
        tag.setData(pos=(ground[0] + (radius + 0.08) * math.cos(a), ground[1] + (radius + 0.08) * math.sin(a),
                         LABEL_Z), text=f"{scene.TYPE_SHORT[anomaly_type]} {tv.ai_status.upper()}",
                    color=_rgb255(rgb))


class MarkerItems(object):
    """Rings of a person whose skeleton is not drawn (left the view, device silent or session ended): at the
    registry's last observed map XY, same colours, plus a small label and a cross on that point."""

    def __init__(self, view: gl.GLViewWidget, font: QtGui.QFont, bold: QtGui.QFont) -> None:
        self.rings = {t: gl.GLLinePlotItem(mode="line_strip", width=4, antialias=True) for t in scene.RING_RADIUS_M}
        self.tags = {t: gl.GLTextItem(font=bold) for t in scene.RING_RADIUS_M}
        self.cross = gl.GLLinePlotItem(mode="lines", width=2, antialias=True)
        self.label = gl.GLTextItem(font=font)
        self.items = (*self.rings.values(), *self.tags.values(), self.cross, self.label)
        for item in self.items:
            item.setDepthValue(10 if isinstance(item, gl.GLTextItem) else 4)
            view.addItem(item)

    def update(self, anomaly, now: float) -> None:
        shown = {tv.anomaly_type: tv for tv in anomaly.type_views if scene.type_visible(tv, now)}
        ground = (anomaly.x, anomaly.y)
        draw_rings(self.rings, self.tags, shown, ground, now)
        rgb = next((scene.type_rgb(tv, now) for tv in shown.values()), (0.7, 0.7, 0.7))
        h, z = 0.15, OUTLINE_Z + 0.01
        self.cross.setData(pos=np.array([[ground[0] - h, ground[1], z], [ground[0] + h, ground[1], z],
                                         [ground[0], ground[1] - h, z], [ground[0], ground[1] + h, z]]),
                           color=(*rgb, 1.0))
        state = "session ended" if anomaly.detached else "not visible"
        self.label.setData(pos=(ground[0], ground[1] + 1.15, LABEL_Z),
                           text=f"{anomaly.device_id} / P{anomaly.person_id} last seen ({state})", color=_rgb255(rgb))

    def remove(self, view: gl.GLViewWidget) -> None:
        for item in self.items:
            view.removeItem(item)


class CameraFaultItems(object):
    """A device's camera fault: a green ring on the ground around the tower's base and one label line with the
    title and every current reason. Drawn from the registry copy (whether or not AD publishes the event)."""

    def __init__(self, view: gl.GLViewWidget, title_font: QtGui.QFont) -> None:
        self.ring = gl.GLLinePlotItem(mode="line_strip", width=6, antialias=True)
        self.label = gl.GLTextItem(font=title_font)
        self.items = (self.ring, self.label)
        for depth, item in zip((4, 11), self.items):
            item.setDepthValue(depth)
            view.addItem(item)

    def update(self, fault: scene.CameraFaultView) -> None:
        ring = scene.camera_ring(fault, OUTLINE_Z + 0.02)
        for item in self.items:
            item.setVisible(ring is not None)
        if ring is None:
            return
        rgb = _rgb255(scene.CAMERA_RING_RGB)
        self.ring.setData(pos=ring, color=(*scene.CAMERA_RING_RGB, 1.0))
        # One line (no stacking that depends on the zoom), above the tower's camera icon and its own label: never
        # on the ground where people are drawn.
        self.label.setData(pos=(fault.x, fault.y, scene.CAMERA_ICON_Z_M + 1.6),
                           text=" — ".join(scene.camera_fault_lines(fault)), color=rgb)

    def remove(self, view: gl.GLViewWidget) -> None:
        for item in self.items:
            view.removeItem(item)


class CameraItems(object):
    """GL items of one camera: icon at CAMERA_ICON_Z_M, mast, label, FOV fill and outline on the ground."""

    def __init__(self, view: gl.GLViewWidget, camera: scene.CameraView, fresh: bool, font: QtGui.QFont) -> None:
        self.camera, self.fresh = camera, fresh
        vertexes, faces = scene.sector_mesh(camera, FILL_Z)
        self.fill = gl.GLMeshItem(meshdata=gl.MeshData(vertexes=vertexes, faces=faces), color=FOV_FILL,
                                  smooth=False, shader=None, glOptions=GROUND_FILL_GL, drawEdges=False)
        self.outline = gl.GLLinePlotItem(pos=scene.sector_outline(camera, OUTLINE_Z), mode="line_strip", width=2,
                                         antialias=True, color=FOV_EDGE if fresh else FOV_EDGE_STALE)
        square, triangle = scene.camera_icon(camera)
        self.square = gl.GLLinePlotItem(pos=square, mode="line_strip", width=3, antialias=True, color=CAMERA_COLOUR)
        self.triangle = gl.GLLinePlotItem(pos=triangle, mode="line_strip", width=3, antialias=True,
                                          color=CAMERA_COLOUR)
        self.mast = gl.GLLinePlotItem(pos=np.array([[camera.x, camera.y, GROUND_Z],
                                                    [camera.x, camera.y, scene.CAMERA_ICON_Z_M]]),
                                      mode="lines", width=1, antialias=True, color=(0.55, 0.80, 1.0, 0.5))
        self.label = gl.GLTextItem(pos=(camera.x, camera.y, scene.CAMERA_ICON_Z_M + 0.35), font=font,
                                   color=_rgb255(CAMERA_COLOUR),
                                   text=f"{camera.device_id}  ({camera.x:.2f}, {camera.y:.2f})")
        self.items = (self.fill, self.outline, self.square, self.triangle, self.mast, self.label)
        self._stale = None
        for depth, item in zip((-5, 0, 1, 1, 0, 10), self.items):
            item.setDepthValue(depth)
            view.addItem(item)

    def set_stale(self, stale: bool) -> None:
        if stale != self._stale:
            self._stale = stale
            c = self.camera
            self.label.setData(text=f"{c.device_id}  ({c.x:.2f}, {c.y:.2f})" + ("  STALE" if stale else ""))

    def remove(self, view: gl.GLViewWidget) -> None:
        for item in self.items:
            view.removeItem(item)


class ViewerWindow(QtWidgets.QMainWindow):
    def __init__(self, conn, init: dict) -> None:
        super().__init__()
        self._conn = conn
        self._fov = init["devices"]                 # device_id -> {"fov_deg", "fov_range_m"} (filter's config)
        self._zones = init["zones"]
        self._stale_sec = init["stale_sec"]
        self._state_max_age_sec = init["state_max_age_sec"]
        self._snapshot = {"frames": {}, "anomalies": (), "states": {}, "published": (), "notices": (),
                          "camera_faults": ()}
        self._last_ai_html = None
        self._last_publish_html = None
        self._colours = scene.ColourAllocator()
        self._persons: dict = {}                    # (device_id, person_id) -> PersonItems
        self._markers: dict = {}                    # (detached, device_id, person_id, anomaly_id) -> MarkerItems
        self._cameras: dict = {}                    # device_id -> CameraItems
        self._camera_faults: dict = {}              # device_id -> CameraFaultItems
        self._user_moved = False
        self._fitted_bounds = None
        self._grid_bounds = None
        self._camera_status: dict = {}
        self._closing = False
        self._last_tables = None

        self.setWindowTitle("Anomaly Detection 3D")
        self.resize(1600, 920)
        self._font = QtGui.QFont("DejaVu Sans", 10)
        self._bold = QtGui.QFont("DejaVu Sans", 11, QtGui.QFont.Weight.Bold)
        self._fault_font = QtGui.QFont("DejaVu Sans", 13, QtGui.QFont.Weight.Bold)

        self.view = SceneView()
        self.view.setBackgroundColor((18, 20, 26))
        self.view.interacted.connect(self._on_interacted)
        self._build_static_scene()

        self.setCentralWidget(self._build_layout())
        self.status = QtWidgets.QLabel()
        self.status.setWordWrap(True)
        self.statusBar().addWidget(self.status, 1)
        shortcut = getattr(QtGui, "QShortcut", None) or QtWidgets.QShortcut  # Qt6 / Qt5
        for key, slot in (("R", self.reset_view), ("F", self.fit_scene)):
            shortcut(QtGui.QKeySequence(key), self).activated.connect(slot)

        self.reset_view()
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(TICK_MS)

    # --- layout ---

    def _build_layout(self) -> QtWidgets.QWidget:
        side = QtWidgets.QWidget()
        side.setMinimumWidth(560)
        layout = QtWidgets.QVBoxLayout(side)
        buttons = QtWidgets.QHBoxLayout()
        for text, slot in (("Reset view  [R]", self.reset_view), ("Fit scene  [F]", self.fit_scene)):
            button = QtWidgets.QPushButton(text)
            button.clicked.connect(slot)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        help_label = QtWidgets.QLabel(HELP.replace("   |   ", "\n"))
        help_label.setStyleSheet("color: gray;")
        layout.addWidget(help_label)

        layout.addWidget(QtWidgets.QLabel("<b>Devices</b>"))
        self.devices_table = self._table(["Device", "Skeletons", "Camera / FOV"])
        layout.addWidget(self.devices_table, 1)
        self.anomaly_title = QtWidgets.QLabel()
        layout.addWidget(self.anomaly_title)
        self.anomaly_table = self._table(["Type", "Device", "Person", "Conf", "AI", "Since", "Skeleton", "State",
                                          "Degrade", "ID"])
        layout.addWidget(self.anomaly_table, 2)
        layout.addWidget(QtWidgets.QLabel("<b>AI confirmation</b> (local only, never published)"))
        self.ai_panel = self._text_panel()
        layout.addWidget(self.ai_panel, 4)
        layout.addWidget(QtWidgets.QLabel("<b>Publish status</b> (anomalies/{id}/state, this process)"))
        self.publish_panel = self._text_panel()
        layout.addWidget(self.publish_panel, 2)

        splitter = QtWidgets.QSplitter()
        splitter.addWidget(self.view)
        splitter.addWidget(side)
        splitter.setStretchFactor(0, 1)
        splitter.setSizes([1000, 580])
        return splitter

    @staticmethod
    def _text_panel() -> QtWidgets.QTextBrowser:
        panel = QtWidgets.QTextBrowser()
        panel.setReadOnly(True)
        panel.setLineWrapMode(QtWidgets.QTextEdit.LineWrapMode.WidgetWidth)  # wrap, never truncate
        panel.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        panel.setStyleSheet("QTextBrowser { background: #14161c; color: #d8dce4; border: 1px solid #333; }")
        return panel

    @staticmethod
    def _table(headers) -> QtWidgets.QTreeWidget:
        table = QtWidgets.QTreeWidget()
        table.setHeaderLabels(headers)
        table.setRootIsDecorated(False)
        table.setUniformRowHeights(True)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        return table

    def _build_static_scene(self) -> None:
        self.grid = gl.GLGridItem(color=(255, 255, 255, 40))
        self.grid.setSpacing(1, 1, 1)
        self.grid.setDepthValue(-10)
        self.view.addItem(self.grid)

        for axis, rgba, name in ((0, (1, 0.3, 0.3, 1), "X"), (1, (0.3, 1, 0.3, 1), "Y"), (2, (0.4, 0.6, 1, 1), "Z")):
            end = np.zeros(3)
            end[axis] = 1.0
            line = gl.GLLinePlotItem(pos=np.array([[0, 0, 0.002], end + [0, 0, 0.002]]), mode="lines", width=4,
                                     antialias=True, color=rgba)
            label = gl.GLTextItem(pos=end * 1.12, text=name, font=self._bold, color=_rgb255(rgba))
            for item in (line, label):
                item.setDepthValue(2)
                self.view.addItem(item)
        origin = gl.GLTextItem(pos=(0.08, -0.35, 0.0), text="map origin (0, 0)", font=self._font, color=TEXT_SECONDARY)
        self.view.addItem(origin)

        for name, polygon in self._zones.items():
            ring = np.array([[x, y, OUTLINE_Z] for x, y in polygon + polygon[:1]])
            outline = gl.GLLinePlotItem(pos=ring, mode="line_strip", width=2, antialias=True, color=ZONE_EDGE)
            outline.setDepthValue(0)
            self.view.addItem(outline)
            faces = scene.triangulate(polygon)
            if faces:
                vertexes = np.array([[x, y, FILL_Z] for x, y in polygon])
                fill = gl.GLMeshItem(meshdata=gl.MeshData(vertexes=vertexes, faces=np.array(faces, dtype=np.int32)),
                                     color=ZONE_FILL, smooth=False, shader=None, glOptions=GROUND_FILL_GL)
                fill.setDepthValue(-6)
                self.view.addItem(fill)
            cx, cy = np.mean(np.array(polygon), axis=0)
            label = gl.GLTextItem(pos=(cx, cy, LABEL_Z), text=name, font=self._font, color=_rgb255(ZONE_EDGE))
            label.setDepthValue(10)
            self.view.addItem(label)

    # --- view control ---

    def _on_interacted(self) -> None:
        self._user_moved = True

    def _bounds(self) -> tuple:
        return scene.scene_bounds([c.camera for c in self._cameras.values()], self._zones)

    def _set_grid(self, bounds: tuple) -> None:
        xmin, xmax = math.floor(bounds[0]) - GRID_MARGIN_M, math.ceil(bounds[1]) + GRID_MARGIN_M
        ymin, ymax = math.floor(bounds[2]) - GRID_MARGIN_M, math.ceil(bounds[3]) + GRID_MARGIN_M
        self.grid.setSize(xmax - xmin, ymax - ymin, 1)
        self.grid.resetTransform()
        self.grid.translate((xmin + xmax) / 2.0, (ymin + ymax) / 2.0, GROUND_Z)

    def _fit(self, bounds: tuple) -> None:
        xmin, xmax, ymin, ymax = bounds
        centre = pg.Vector((xmin + xmax) / 2.0, (ymin + ymax) / 2.0, 0.5)
        radius = 0.5 * math.sqrt((xmax - xmin) ** 2 + (ymax - ymin) ** 2 + 2.0 ** 2)
        hfov = math.radians(self.view.opts["fov"])
        aspect = max(self.view.height(), 1) / max(self.view.width(), 1)
        half = min(hfov / 2.0, math.atan(math.tan(hfov / 2.0) * aspect))
        self.view.setCameraPosition(pos=centre, distance=FIT_MARGIN * radius / math.sin(half))
        self._fitted_bounds = bounds

    def reset_view(self) -> None:
        """Default oblique view over the whole known scene; later scene growth is auto-fitted again."""
        self.view.opts["fov"] = 60
        self.view.setCameraPosition(elevation=DEFAULT_ELEVATION_DEG, azimuth=DEFAULT_AZIMUTH_DEG)
        self._fit(self._bounds())
        self._user_moved = False

    def fit_scene(self) -> None:
        """Re-fit the whole known scene, keeping the current viewing angle."""
        self._fit(self._bounds())

    # --- data ---

    def _receive(self) -> None:
        latest = None
        try:
            while self._conn.poll():
                kind, data = self._conn.recv()
                if kind == "snapshot":
                    latest = data
            if latest is not None:
                self._snapshot = latest
                self._conn.send(("ack", None))
        except (EOFError, OSError):
            self._closing = True  # The detector exited or closed us.
            self.close()

    def _tick(self) -> None:
        self._receive()
        if self._closing:
            return
        now = time.monotonic()
        problems = self._update_cameras()
        bounds = self._bounds()
        if bounds != self._grid_bounds:
            self._set_grid(bounds)
            self._grid_bounds = bounds
        if not self._user_moved and bounds != self._fitted_bounds:
            self._fit(bounds)  # Only until the user first moves the view; afterwards F does it.
        if self._user_moved and not scene.contains(self._fitted_bounds, bounds):
            problems.append("Scene has grown since the view was fitted: press F to fit it.")
        statuses, visible = self._update_persons(now)
        problems += self._update_camera_faults()
        self._update_tables(statuses, visible, now)
        self._update_ai_panels(now)
        problems += [f"{d}: skeletons cleared, {s}." for d, (s, stale) in statuses.items() if stale]
        for device_id, items in self._cameras.items():
            items.set_stale(statuses.get(device_id, ("", False))[1])
        self.status.setText("   ".join(problems) if problems else "OK")

    def _update_cameras(self) -> list:
        problems = []
        self._camera_status = {}
        for device_id, config in self._fov.items():
            entry = self._snapshot["states"].get(device_id) or {"state": None, "fresh": False}
            camera, reason = scene.camera_view(device_id, entry["state"], config["fov_deg"], config["fov_range_m"])
            current = self._cameras.get(device_id)
            if camera is None:
                if current is not None:
                    current.remove(self.view)
                    del self._cameras[device_id]
                problems.append(f"{device_id}: camera/FOV not drawn ({reason}).")
                self._camera_status[device_id] = f"not drawn: {reason}"
                continue
            if current is None or current.camera != camera or current.fresh != entry["fresh"]:
                if current is not None:
                    current.remove(self.view)
                self._cameras[device_id] = CameraItems(self.view, camera, entry["fresh"], self._font)
            text = (f"({camera.x:.2f}, {camera.y:.2f}) yaw {math.degrees(camera.yaw):.1f}° "
                    f"FOV {camera.fov_deg:g}°/{camera.fov_range_m:g} m")
            if not entry["fresh"]:
                text += " (state old: filter off)"
                problems.append(f"{device_id}: device state older than {self._state_max_age_sec:g} s, so the FOV "
                                "filter is currently skipped for it (fail-open); FOV drawn faded.")
            self._camera_status[device_id] = text
        return problems

    def _update_camera_faults(self) -> list:
        faults = {f.device_id: f for f in self._snapshot.get("camera_faults", ())}
        for device_id in [d for d in self._camera_faults if d not in faults]:
            self._camera_faults.pop(device_id).remove(self.view)
        problems = []
        for device_id, fault in faults.items():
            items = self._camera_faults.get(device_id)
            if items is None:
                items = self._camera_faults[device_id] = CameraFaultItems(self.view, self._fault_font)
            items.update(fault)
            where = "" if fault.x is not None else " (no pose: ring not drawn)"
            problems.append(f"{device_id}: Camera Unhealthy ({' · '.join(scene.camera_fault_lines(fault)[1:])})"
                            f"{' - resolved by the operator' if fault.resolved else ''}{where}; AD is not "
                            "publishing this device's human anomalies.")
        return problems

    def _update_persons(self, now: float) -> tuple:
        anomalies = scene.anomaly_index(self._snapshot["anomalies"])
        statuses, wanted = {}, {}
        device_ids = list(dict.fromkeys([*self._fov, *self._snapshot["frames"]]))
        for device_id in device_ids:
            persons, status, stale = scene.device_persons(self._snapshot["frames"].get(device_id), now,
                                                          self._stale_sec)
            statuses[device_id] = (status, stale)
            for person in persons:
                wanted[(device_id, person.get("person_id"))] = person

        for key in [k for k in self._persons if k not in wanted]:
            self._persons.pop(key).remove(self.view)
        for key, person in wanted.items():
            items = self._persons.get(key)
            if items is None:
                items = self._persons[key] = PersonItems(self.view, self._font, self._bold)
            items.update(key, person, self._colours.colour(key, wanted.keys()), anomalies.get(key), now)

        # Shown types of anyone whose skeleton is not drawn stay at the registry's last observed XY.
        markers = {}
        for a in self._snapshot["anomalies"]:
            if (not a.detached and (a.device_id, a.person_id) in wanted) or not any(
                    scene.type_visible(tv, now) for tv in a.type_views):
                continue
            markers[(a.detached, a.device_id, a.person_id, a.anomaly_id)] = a
        for key in [k for k in self._markers if k not in markers]:
            self._markers.pop(key).remove(self.view)
        for key, a in markers.items():
            items = self._markers.get(key)
            if items is None:
                items = self._markers[key] = MarkerItems(self.view, self._font, self._bold)
            items.update(a, now)
        return statuses, set(wanted)

    def _update_tables(self, statuses: dict, visible: set, now: float) -> None:
        wall = time.time()
        device_rows = [(d, s, self._camera_status.get(d, "")) for d, (s, _) in statuses.items()]
        anomaly_rows = []
        for a in sorted(self._snapshot["anomalies"], key=lambda a: (a.device_id, a.person_id)):
            ai = {tv.anomaly_type: tv.ai_status for tv in a.type_views}
            for anomaly_type, confidence in a.confidences:
                anomaly_rows.append((
                    anomaly_type, a.device_id, str(a.person_id), f"{confidence:.2f}", ai.get(anomaly_type, "-"),
                    f"{max(0.0, wall - a.detected_at):.0f} s",
                    "visible" if not a.detached and (a.device_id, a.person_id) in visible else "not visible",
                    "resolved" if a.resolved else ("suspended" if a.suspended else "published"),
                    f"{a.degrade_sec:.1f} s", a.anomaly_id[:8],
                ))
        for f in self._snapshot.get("camera_faults", ()):
            anomaly_rows.append((
                CAMERA_UNHEALTHY, f.device_id, "-", f"{CAMERA_CONFIDENCE:.2f}", "bypassed",
                f"{max(0.0, wall - f.detected_at):.0f} s", "-", "resolved" if f.resolved else "published",
                f"{CAMERA_DEGRADE_SEC:.1f} s", f.anomaly_id[:8],
            ))
        tables = (device_rows, anomaly_rows)
        if tables == self._last_tables:
            return
        self._last_tables = tables
        self._fill(self.devices_table, device_rows)
        self._fill(self.anomaly_table, anomaly_rows, highlight=True)
        count = sum(1 for a in self._snapshot["anomalies"] if a.types)
        faults = len(self._snapshot.get("camera_faults", ()))
        self.anomaly_title.setText(f"<b>Published anomalies</b> (registry): {count} person(s), "
                                   f"{len(anomaly_rows) - faults} type(s)"
                                   + (f", {faults} camera fault(s)" if faults else ""))

    def _update_ai_panels(self, now: float) -> None:
        rows, hidden = scene.ai_rows(self._snapshot["anomalies"], self._snapshot.get("notices", ()), now)
        parts = []
        for device_id, person_id, anomaly_type, status, hint, reason, rgb in rows:
            colour = "#%02x%02x%02x" % _rgb255(rgb)
            label = "NOTE" if status == "notice" else status.upper()
            line = (f"<div style='margin-bottom:6px'><b>{_html(device_id)} / P{person_id}</b> · "
                    f"{_html(anomaly_type)} · <b style='color:{colour}'>{label}</b>")
            if hint:
                line += f" <span style='color:#9aa3b2'>— {_html(hint)}</span>"
            if reason:
                line += f"<br><i style='color:{colour}'>{_html(reason)}</i>"
            parts.append(line + "</div>")
        if hidden:
            parts.append(f"<div style='color:#9aa3b2'>+{hidden} more</div>")
        html = "".join(parts) or "<span style='color:#9aa3b2'>no anomaly under review</span>"
        if html != self._last_ai_html:
            self._last_ai_html = html
            self.ai_panel.setHtml(html)

        lines = []
        for anomaly_id, at, types, confidence in sorted(self._snapshot.get("published", ()), key=lambda e: -e[1]):
            age = now - at
            state = "publishing" if age <= 1.6 else f"not published for {age:.0f} s"
            lines.append(f"<div><b>{anomaly_id[:8]}</b> types=[{_html(', '.join(types))}] conf {confidence:.2f} "
                         f"<span style='color:#9aa3b2'>— {state}</span></div>")
        html = "".join(lines[:6]) or "<span style='color:#9aa3b2'>nothing published recently</span>"
        if html != self._last_publish_html:
            self._last_publish_html = html
            self.publish_panel.setHtml(html)

    @staticmethod
    def _fill(table: QtWidgets.QTreeWidget, rows, highlight: bool = False) -> None:
        table.clear()
        for row in rows:
            item = QtWidgets.QTreeWidgetItem(list(row))
            if highlight:
                item.setForeground(0, QtGui.QBrush(QtGui.QColor(*ANOMALY_RGB)))
            table.addTopLevelItem(item)
        for column in range(table.columnCount()):
            table.resizeColumnToContents(column)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)


def run(conn, init: dict) -> None:
    """Viewer process main: open the window, tell the detector, run the Qt loop until it is closed."""
    pg.setConfigOptions(antialias=True)
    app = pg.mkQApp("Anomaly Detection 3D")
    window = ViewerWindow(conn, init)
    window.show()
    app.processEvents()
    window.reset_view()  # Now that the widget has its real size.
    conn.send(("ready", None))
    app.exec()
