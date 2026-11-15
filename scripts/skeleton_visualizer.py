#!/usr/bin/env python3
"""Realtime skeleton viewer for one device's devices/{device_id}/skeleton.

Run from the repo root:
    .venv/bin/python3 -m scripts.skeleton_visualizer --device-id iot-01
"""

import os
import time
import argparse
import threading

import cv2
import numpy as np

from temporal.frames import parse_map_frame
from transport import ZenohTransport


# Joints arrive as map-frame [x, y, z, confidence] in metres, drawn as a top
# view (X/Y) beside a front view (X/Z) on one shared scale.
WIDTH, HEIGHT = 800, 600
PANEL_WIDTH = WIDTH // 2
MIN_VIEW_SPAN_M = 4.0
VIEW_MARGIN_M = 0.5
GRID_COLOUR = (60, 60, 60)
LABEL_COLOUR = (160, 160, 160)

PALETTE = [
    (0, 255, 0), (255, 128, 0), (0, 128, 255), (255, 0, 255),
    (0, 255, 255), (255, 255, 0), (128, 0, 255), (0, 0, 255),
]

def person_colour(person_id: int) -> tuple[int, int, int]:
    return PALETTE[person_id % len(PALETTE)]


class LatestFrame(object):
    def __init__(self, transport: ZenohTransport, device_id: str) -> None:
        self._frames = transport.subscribe_skeletons(device_id)
        self._lock = threading.Lock()
        self._frame: dict | None = None
        self._received_at = 0.0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        for frame in self._frames:
            try:
                parse_map_frame(frame)  # Same wire contract check as main.py; the raw frame is drawn as is.
            except ValueError as exc:
                print(f"[visualizer] dropping malformed skeleton frame: {exc}", flush=True)
                continue
            with self._lock:
                self._frame = frame
                self._received_at = time.monotonic()

    def get(self) -> tuple[dict | None, float]:
        with self._lock:
            return self._frame, self._received_at


def valid_joint(joint) -> bool:
    return len(joint) == 4 and None not in joint[:3] and joint[3] is not None and joint[3] > 0.0


def view_of(points: list[tuple[float, float]]) -> tuple[float, float, float]:
    """(centre_a, centre_b, metres per panel width) fitting `points`. The centre
    snaps to whole metres, so a walking person moves across the view instead of
    the view following them."""
    a_values, b_values = [p[0] for p in points], [p[1] for p in points]
    centre_a = round((min(a_values) + max(a_values)) / 2.0)
    centre_b = round((min(b_values) + max(b_values)) / 2.0)
    aspect = HEIGHT / PANEL_WIDTH
    reach_a = max(abs(a - centre_a) for a in a_values) + VIEW_MARGIN_M
    reach_b = max(abs(b - centre_b) for b in b_values) + VIEW_MARGIN_M
    return centre_a, centre_b, max(MIN_VIEW_SPAN_M, 2.0 * reach_a, 2.0 * reach_b / aspect)


def draw_grid(panel: np.ndarray, centre: tuple[float, float], span: float, title: str) -> None:
    """One line per metre, labelled with `title` and the view centre."""
    scale = PANEL_WIDTH / span
    for metres in range(-int(span) - 1, int(span) + 2):
        x = int(round(PANEL_WIDTH / 2 + metres * scale))
        y = int(round(HEIGHT / 2 + metres * scale))
        cv2.line(panel, (x, 0), (x, HEIGHT), GRID_COLOUR, 1)
        cv2.line(panel, (0, y), (PANEL_WIDTH, y), GRID_COLOUR, 1)
    cv2.putText(
        panel, f"{title}  centre ({centre[0]:.0f}, {centre[1]:.0f}) m  grid 1 m", (10, HEIGHT - 12),
        cv2.FONT_HERSHEY_SIMPLEX, 0.45, LABEL_COLOUR, 1, cv2.LINE_AA,
    )


def draw_person(panel: np.ndarray, person: dict, axes: tuple[int, int], view: tuple[float, float, float]) -> None:
    """Draws one person projected onto two map axes (0 = X, 1 = Y, 2 = Z)."""
    centre_a, centre_b, span = view
    scale = PANEL_WIDTH / span
    colour = person_colour(int(person.get("person_id", 0)))
    joints = person.get("joints") or []

    def to_px(joint) -> tuple[int, int]:
        return (
            int(round(PANEL_WIDTH / 2 + (joint[axes[0]] - centre_a) * scale)),
            int(round(HEIGHT / 2 - (joint[axes[1]] - centre_b) * scale)),
        )

    for start, end in person.get("connections") or []:
        if not (0 <= start < len(joints) and 0 <= end < len(joints)):
            continue
        if valid_joint(joints[start]) and valid_joint(joints[end]):
            cv2.line(panel, to_px(joints[start]), to_px(joints[end]), colour, 2, cv2.LINE_AA)

    drawn = [to_px(joint) for joint in joints if valid_joint(joint)]
    for point in drawn:
        cv2.circle(panel, point, 3, colour, -1, cv2.LINE_AA)

    if drawn:
        label_x, label_y = min(drawn, key=lambda point: point[1])
        cv2.putText(
            panel, f"id {person.get('person_id')}", (label_x, max(label_y - 8, 14)),
            cv2.FONT_HERSHEY_SIMPLEX, 0.5, colour, 1, cv2.LINE_AA,
        )


def render(frame: dict | None, status: str) -> np.ndarray:
    canvas = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    top, front = canvas[:, :PANEL_WIDTH], canvas[:, PANEL_WIDTH:]
    persons = (frame or {}).get("persons", [])
    joints = [joint for person in persons for joint in person.get("joints") or [] if valid_joint(joint)]

    if joints:
        top_view = view_of([(joint[0], joint[1]) for joint in joints])
        front_view = view_of([(joint[0], joint[2]) for joint in joints])
        span = max(top_view[2], front_view[2])
        top_view, front_view = (*top_view[:2], span), (*front_view[:2], span)
        draw_grid(top, top_view[:2], span, "TOP X/Y")
        draw_grid(front, front_view[:2], span, "FRONT X/Z")
        for person in persons:
            draw_person(top, person, (0, 1), top_view)
            draw_person(front, person, (0, 2), front_view)

    cv2.line(canvas, (PANEL_WIDTH, 0), (PANEL_WIDTH, HEIGHT), LABEL_COLOUR, 1)
    cv2.putText(canvas, status, (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, LABEL_COLOUR, 1, cv2.LINE_AA)
    return canvas


def frame_status(frame: dict | None, received_at: float, device_id: str, stale_sec: float) -> tuple[dict | None, str]:
    """LatestFrame.get() -> (frame to draw, status line); a stale frame is cleared."""
    if frame is None:
        return None, f"{device_id}: waiting for frames"
    if time.monotonic() - received_at > stale_sec:
        return None, f"{device_id}: no frames for {time.monotonic() - received_at:.0f}s"
    return frame, f"{device_id}  frame {frame.get('frame_index')}  persons {len(frame.get('persons', []))}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device-id", required=True, help="Device whose skeletons to show, e.g. iot-01")
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--stale-sec", type=float, default=1.0, help="Clear the view after this long without frames")
    args = parser.parse_args()

    window = f"skeleton: {args.device_id}"
    transport = ZenohTransport(router=args.zenoh_router)
    try:
        transport.connect()
        print(f"[visualizer] connected to {args.zenoh_router}, watching {args.device_id}")
        latest = LatestFrame(transport, args.device_id)
        cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)

        while True:
            frame, status = frame_status(*latest.get(), args.device_id, args.stale_sec)
            cv2.imshow(window, render(frame, status))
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
