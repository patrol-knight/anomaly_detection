#!/usr/bin/env python3
"""Live top-down view of person positions, geofences and published anomalies.

Subscribes to the raw devices/{device_id}/skeleton stream (the one
scripts.skeleton_visualizer shows, before the Temporal Resampler) and to every
anomalies/{anomaly_id}/state message, and prints each anomaly when it first
arrives or its types change (1 Hz refreshes are not printed). A marker stays
until the anomaly would expire on mission_manager (its degrade_sec).
The window plots each tracked person's latest map-frame XY (the detectors' own
map_xy: per-axis median of the finite-XYZ joints) against the
config/geofences.yaml zones, marked inside/outside with the trespassing
detector's own point_in_polygon. Display state only; detectors are untouched.
Run from the repo root:
    .venv/bin/python3 -m scripts.anomaly_visualizer --device-id iot-01
"""

import os
import json
import math
import time
import argparse
import threading
from datetime import datetime

import cv2
import numpy as np
import zenoh

from main import DEFAULT_GEOFENCE_CONFIG, load_config
from anomaly_detection import map_xy, parse_restricted_zones
from anomaly_detection.trespassing import point_in_polygon
from temporal.frames import parse_map_frame
from transport import ZenohTransport, keys


WIDTH, HEIGHT = 1000, 800
MARGIN_LEFT, MARGIN_RIGHT, MARGIN_TOP, MARGIN_BOTTOM = 56, 16, 66, 44
PAD_M = 1.0        # World margin around everything plotted.
MIN_SPAN_M = 4.0
TICK_STEPS_M = (0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0)
MAX_TICKS = 12

# BGR.
SURFACE = (251, 252, 252)
INK = (11, 11, 11)
INK_SECONDARY = (78, 81, 82)
GRID = (226, 228, 229)
AXIS = (160, 163, 165)
INSIDE = (59, 59, 208)    # Also the geofence colour: inside means "in the red zone".
OUTSIDE = (12, 163, 12)
ANOMALY = (167, 58, 74)

FONT = cv2.FONT_HERSHEY_SIMPLEX

# Contract fields from ZenohTransport.publish_anomaly, printed in this order; extras follow.
ANOMALY_FIELDS = (
    "types", "confidence", "x", "y", "source_device_id", "anomaly_id",
    "frame_id", "detected_at", "updated_at", "degrade_sec",
)


class AnomalyTransport(ZenohTransport):
    """ZenohTransport has no anomaly subscriber; add a read-only one, as experiment/ does for device state."""

    def subscribe_anomalies(self, callback, on_delete) -> None:
        session = self._require_session()

        def _on_sample(sample) -> None:
            key = str(sample.key_expr)
            if sample.kind == zenoh.SampleKind.DELETE:
                on_delete(key)
                return
            raw = bytes(sample.payload)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                print(f"[anomaly-visualizer] {key}  malformed anomaly payload ({exc}): {raw[:200]!r}", flush=True)
                return
            if not isinstance(payload, dict):
                print(f"[anomaly-visualizer] {key}  non-object anomaly payload: {payload!r}", flush=True)
                return
            callback(key, payload)

        subscriber = session.declare_subscriber(keys.anomaly_state("*"), _on_sample)
        self._subscribers.append(subscriber)


def is_finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def format_value(value) -> str:
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def print_anomaly(key: str, payload: dict) -> None:
    names = [n for n in ANOMALY_FIELDS if n in payload] + [n for n in payload if n not in ANOMALY_FIELDS]
    fields = "  ".join(f"{n}={format_value(payload[n])}" for n in names)
    stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    print(f"[anomaly-visualizer] {stamp} {key}  {fields}", flush=True)


class VisualizerState(object):
    """Latest valid XY per (device_id, person_id) and recent anomalies, written by the subscriber threads."""

    def __init__(self, stale_sec: float) -> None:
        self.stale_sec = stale_sec
        self._lock = threading.Lock()
        self._persons: dict[tuple[str, int], tuple[float, float, float]] = {}  # -> (x, y, received_at)
        self._anomalies: dict[str, tuple[dict, float]] = {}                     # zenoh key -> (payload, expires_at)
        self._last_frame: tuple[str, int, int, int, float] | None = None       # (device, index, persons, valid, at)

    def consume_skeletons(self, frames) -> None:
        for raw_frame in frames:
            try:
                frame = parse_map_frame(raw_frame)  # Same wire contract check as main.py.
                device_id = raw_frame.get("device_id")
                if not isinstance(device_id, str) or not device_id:
                    raise ValueError(f"device_id must be a non-empty string, got {device_id!r}")
            except ValueError as exc:
                print(f"[anomaly-visualizer] dropping malformed skeleton frame: {exc}", flush=True)
                continue
            # Untracked detections (person_id < 0) are never resampled or detected; a person needs
            # enough finite joints for a map XY, exactly as the detectors decide.
            positions = [(p.person_id, map_xy(p.joints)) for p in frame.persons if p.person_id >= 0]
            valid = [(person_id, xy) for person_id, xy in positions if xy is not None]
            now = time.monotonic()
            with self._lock:
                for person_id, (x, y) in valid:
                    self._persons[(device_id, person_id)] = (x, y, now)
                self._last_frame = (device_id, raw_frame.get("frame_index"), len(frame.persons), len(valid), now)

    def on_anomaly(self, key: str, payload: dict) -> None:
        degrade_sec = payload.get("degrade_sec")
        degrade_sec = degrade_sec if is_finite(degrade_sec) else 0.0
        with self._lock:
            previous, expires_at = self._anomalies.get(key, (None, 0.0))
            # Same rule as mission_manager: a refresh only ever extends the lifetime.
            self._anomalies[key] = (payload, max(expires_at, time.monotonic() + degrade_sec))
        if previous is None or previous.get("types") != payload.get("types"):
            print_anomaly(key, payload)

    def on_anomaly_delete(self, key: str) -> None:
        print(f"[anomaly-visualizer] {datetime.now().strftime('%H:%M:%S.%f')[:-3]} {key}  DELETE", flush=True)
        with self._lock:
            self._anomalies.pop(key, None)

    def snapshot(self) -> dict:
        """Prunes stale entries and returns ages (seconds) instead of receive times."""
        now = time.monotonic()
        with self._lock:
            for k in [k for k, (_, _, at) in self._persons.items() if now - at > self.stale_sec]:
                del self._persons[k]
            for k in [k for k, (_, expires_at) in self._anomalies.items() if now > expires_at]:
                del self._anomalies[k]
            last = self._last_frame
            return {
                "persons": [(d, pid, x, y, now - at) for (d, pid), (x, y, at) in sorted(self._persons.items())],
                "anomalies": [(payload, expires_at - now) for payload, expires_at in self._anomalies.values()],
                "last_frame": None if last is None else (*last[:4], now - last[4]),
            }


class View(object):
    """Map-frame metres -> canvas pixels; x right, y up, one scale on both axes."""

    def __init__(self, points: list) -> None:
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        # Snapping to whole metres keeps the view still while people move inside it.
        x0, x1 = math.floor(min(xs) - PAD_M), math.ceil(max(xs) + PAD_M)
        y0, y1 = math.floor(min(ys) - PAD_M), math.ceil(max(ys) + PAD_M)
        plot_w, plot_h = WIDTH - MARGIN_LEFT - MARGIN_RIGHT, HEIGHT - MARGIN_TOP - MARGIN_BOTTOM
        self.scale = min(plot_w / max(x1 - x0, MIN_SPAN_M), plot_h / max(y1 - y0, MIN_SPAN_M))
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        self.x0, self.x1 = cx - plot_w / self.scale / 2.0, cx + plot_w / self.scale / 2.0
        self.y0, self.y1 = cy - plot_h / self.scale / 2.0, cy + plot_h / self.scale / 2.0

    def px(self, x: float, y: float) -> tuple[int, int]:
        return (
            int(round(MARGIN_LEFT + (x - self.x0) * self.scale)),
            int(round(MARGIN_TOP + (self.y1 - y) * self.scale)),
        )


def put_text(canvas, text: str, org: tuple[int, int], colour=INK, scale: float = 0.45, box: bool = True) -> None:
    # A background box, not a thick outline pass: OpenCV 5 spaces thick glyphs differently, so outlines drift.
    if box:
        (w, h), baseline = cv2.getTextSize(text, FONT, scale, 1)
        cv2.rectangle(canvas, (org[0] - 2, org[1] - h - 2), (org[0] + w + 2, org[1] + baseline), SURFACE, -1)
    cv2.putText(canvas, text, org, FONT, scale, colour, 1, cv2.LINE_AA)


def put_label(canvas, text: str, anchor: tuple[int, int], dy: int, colour=INK) -> None:
    """Text right of a marker, flipped to its left when it would run off the canvas."""
    (w, _), _ = cv2.getTextSize(text, FONT, 0.45, 1)
    x = anchor[0] + 12
    if x + w > WIDTH - 4:
        x = anchor[0] - 12 - w
    put_text(canvas, text, (max(x, 2), anchor[1] + dy), colour)


def draw_x(canvas, centre: tuple[int, int], size: int, colour, thickness: int) -> None:
    cx, cy = centre
    cv2.line(canvas, (cx - size, cy - size), (cx + size, cy + size), colour, thickness, cv2.LINE_AA)
    cv2.line(canvas, (cx - size, cy + size), (cx + size, cy - size), colour, thickness, cv2.LINE_AA)


def draw_person_marker(canvas, centre: tuple[int, int], inside: bool) -> None:
    # Filled = inside, hollow ring = outside, so the status never rests on colour alone.
    cv2.circle(canvas, centre, 9, SURFACE, -1, cv2.LINE_AA)
    if inside:
        cv2.circle(canvas, centre, 7, INSIDE, -1, cv2.LINE_AA)
    else:
        cv2.circle(canvas, centre, 6, OUTSIDE, 3, cv2.LINE_AA)


def draw_anomaly_marker(canvas, centre: tuple[int, int]) -> None:
    cv2.circle(canvas, centre, 15, ANOMALY, 2, cv2.LINE_AA)
    draw_x(canvas, centre, 7, SURFACE, 5)
    draw_x(canvas, centre, 7, ANOMALY, 2)


def draw_axes(canvas, view: View) -> None:
    left, top = MARGIN_LEFT, MARGIN_TOP
    right, bottom = WIDTH - MARGIN_RIGHT, HEIGHT - MARGIN_BOTTOM
    span = max(view.x1 - view.x0, view.y1 - view.y0)
    step = next((s for s in TICK_STEPS_M if span / s <= MAX_TICKS), TICK_STEPS_M[-1])

    for i in range(math.ceil(view.x0 / step), math.floor(view.x1 / step) + 1):
        x = i * step
        px, _ = view.px(x, 0.0)
        cv2.line(canvas, (px, top), (px, bottom), AXIS if i == 0 else GRID, 1)
        label = f"{x:g}"
        (w, _), _ = cv2.getTextSize(label, FONT, 0.4, 1)
        put_text(canvas, label, (px - w // 2, bottom + 16), INK_SECONDARY, 0.4, box=False)

    for i in range(math.ceil(view.y0 / step), math.floor(view.y1 / step) + 1):
        y = i * step
        _, py = view.px(0.0, y)
        cv2.line(canvas, (left, py), (right, py), AXIS if i == 0 else GRID, 1)
        label = f"{y:g}"
        (w, h), _ = cv2.getTextSize(label, FONT, 0.4, 1)
        put_text(canvas, label, (left - 6 - w, py + h // 2), INK_SECONDARY, 0.4, box=False)

    cv2.rectangle(canvas, (left, top), (right, bottom), AXIS, 1)
    put_text(canvas, "x [m]", (right - 40, bottom + 36), INK_SECONDARY, box=False)
    put_text(canvas, "y [m]", (4, top - 8), INK_SECONDARY, box=False)

    origin = view.px(0.0, 0.0)
    cv2.drawMarker(canvas, origin, INK_SECONDARY, cv2.MARKER_CROSS, 12, 1, cv2.LINE_AA)
    put_text(canvas, "map origin", (origin[0] + 6, origin[1] + 16), INK_SECONDARY, 0.4)


def draw_geofences(canvas, view: View, zones: dict) -> None:
    overlay = canvas.copy()
    for polygon in zones.values():
        cv2.fillPoly(overlay, [np.array([view.px(x, y) for x, y in polygon], dtype=np.int32)], INSIDE, cv2.LINE_AA)
    cv2.addWeighted(overlay, 0.12, canvas, 0.88, 0.0, dst=canvas)

    for zone_id, polygon in zones.items():
        points = np.array([view.px(x, y) for x, y in polygon], dtype=np.int32)
        cv2.polylines(canvas, [points], True, INSIDE, 2, cv2.LINE_AA)
        # Below the bottom-left corner, where it is least likely to sit under a person's label.
        bottom_left = view.px(min(x for x, _ in polygon), min(y for _, y in polygon))
        put_text(canvas, f"geofence {zone_id}", (bottom_left[0] + 2, bottom_left[1] + 18))


def draw_legend(canvas) -> None:
    entries = ["inside geofence", "outside geofence", "anomaly (until degrade_sec)", "geofence"]
    width = 30 + max(cv2.getTextSize(e, FONT, 0.45, 1)[0][0] for e in entries) + 10
    x0, y0 = WIDTH - MARGIN_RIGHT - width - 8, MARGIN_TOP + 8
    cv2.rectangle(canvas, (x0, y0), (x0 + width, y0 + 8 + 22 * len(entries)), SURFACE, -1)
    cv2.rectangle(canvas, (x0, y0), (x0 + width, y0 + 8 + 22 * len(entries)), GRID, 1)
    for i, text in enumerate(entries):
        centre = (x0 + 16, y0 + 16 + 22 * i)
        if i == 0:
            draw_person_marker(canvas, centre, True)
        elif i == 1:
            draw_person_marker(canvas, centre, False)
        elif i == 2:
            draw_x(canvas, centre, 6, ANOMALY, 2)
        else:
            cv2.rectangle(canvas, (centre[0] - 8, centre[1] - 6), (centre[0] + 8, centre[1] + 6), INSIDE, 2)
        put_text(canvas, text, (x0 + 30, centre[1] + 5), box=False)


def render(snapshot: dict, zones: dict, args) -> np.ndarray:
    canvas = np.full((HEIGHT, WIDTH, 3), SURFACE, dtype=np.uint8)
    anomalies = [
        (payload, age) for payload, age in snapshot["anomalies"]
        if is_finite(payload.get("x")) and is_finite(payload.get("y"))
    ]
    points = [(0.0, 0.0)] + [v for polygon in zones.values() for v in polygon]
    points += [(x, y) for _, _, x, y, _ in snapshot["persons"]]
    points += [(payload["x"], payload["y"]) for payload, _ in anomalies]
    view = View(points)

    draw_axes(canvas, view)
    draw_geofences(canvas, view, zones)

    for payload, remaining in anomalies:
        centre = view.px(payload["x"], payload["y"])
        draw_anomaly_marker(canvas, centre)
        label = "+".join(payload.get("types") or [])
        if is_finite(payload.get("confidence")):
            label += f" {payload['confidence']:.2f}"
        put_label(canvas, f"{label}  expires in {remaining:.0f}s", centre, 28, ANOMALY)

    for device_id, person_id, x, y, age in snapshot["persons"]:
        inside_zones = [zone_id for zone_id, polygon in zones.items() if point_in_polygon(x, y, polygon)]
        centre = view.px(x, y)
        draw_person_marker(canvas, centre, bool(inside_zones))
        name = f"id {person_id}" if args.device_id else f"{device_id} id {person_id}"
        status = f"INSIDE {','.join(inside_zones)}" if inside_zones else "outside"
        label = f"{name}  ({x:.2f}, {y:.2f})  {status}"
        if age > 0.5:
            label += f"  {age:.1f}s old"
        put_label(canvas, label, centre, -6)

    draw_legend(canvas)

    source = keys.device_skeleton(args.device_id or "*")
    put_text(canvas, f"raw skeletons {source} + {keys.anomaly_state('*')}   map frame, x right / y up", (10, 20), INK, 0.5)
    last = snapshot["last_frame"]
    if last is None:
        status = "waiting for skeleton frames"
    else:
        device_id, frame_index, total, valid, age = last
        status = (
            f"last frame {device_id} #{frame_index}: {total} person(s), {total - valid} without valid XY, "
            f"{age:.1f}s ago   |   plotted: {len(snapshot['persons'])} person(s), {len(anomalies)} anomaly(ies)"
        )
    put_text(canvas, status, (10, 40), INK_SECONDARY, 0.45)
    return canvas


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device-id", default=None, help="Only plot skeleton positions from this device, e.g. iot-01 (default: all)")
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    parser.add_argument("--stale-sec", type=float, default=3.0, help="Drop a person after this long without a valid position")
    args = parser.parse_args()

    zones = parse_restricted_zones(load_config(args.geofence_config))
    state = VisualizerState(args.stale_sec)
    window = f"anomalies: {args.device_id or 'all devices'}"
    transport = AnomalyTransport(router=args.zenoh_router)
    try:
        transport.connect()
        print(
            f"[anomaly-visualizer] connected to {args.zenoh_router}, {len(zones)} restricted zone(s), "
            f"skeletons from {keys.device_skeleton(args.device_id or '*')}, anomalies from {keys.anomaly_state('*')}"
        )
        transport.subscribe_anomalies(state.on_anomaly, state.on_anomaly_delete)
        frames = transport.subscribe_skeletons(args.device_id or "*")
        threading.Thread(target=state.consume_skeletons, args=(frames,), daemon=True).start()
        cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)

        while True:
            cv2.imshow(window, render(state.snapshot(), zones, args))
            if cv2.waitKey(30) & 0xFF in (ord("q"), 27):
                break
            if cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                break
    except KeyboardInterrupt:
        pass
    finally:
        cv2.destroyAllWindows()
        transport.close()


if __name__ == "__main__":
    main()
