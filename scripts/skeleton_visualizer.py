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

from transport import ZenohTransport


# Joints arrive in skeleton detection's target_width x target_height pixels
# (iot/modules/skeleton_detection/config/skeleton_detection.yaml), drawn 1:1.
WIDTH, HEIGHT = 800, 600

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
            with self._lock:
                self._frame = frame
                self._received_at = time.monotonic()

    def get(self) -> tuple[dict | None, float]:
        with self._lock:
            return self._frame, self._received_at


def render(frame: dict | None, status: str) -> np.ndarray:
    canvas = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)

    def to_px(x: float, y: float) -> tuple[int, int]:
        return int(round(x)), int(round(y))

    for person in (frame or {}).get("persons", []):
        colour = person_colour(int(person.get("person_id", 0)))
        joints = person.get("joints") or []

        for start, end in person.get("connections") or []:
            if not (0 <= start < len(joints) and 0 <= end < len(joints)):
                continue
            if joints[start][2] <= 0.0 or joints[end][2] <= 0.0:
                continue
            cv2.line(canvas, to_px(*joints[start][:2]), to_px(*joints[end][:2]), colour, 2, cv2.LINE_AA)

        for x, y, confidence in joints:
            if confidence > 0.0:
                cv2.circle(canvas, to_px(x, y), 4, colour, -1, cv2.LINE_AA)

        bbox = person.get("bbox")
        if bbox and len(bbox) == 4:
            label_x, label_y = to_px(bbox[0], bbox[1])
            cv2.putText(
                canvas, f"id {person.get('person_id')}", (label_x, max(label_y - 6, 14)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, colour, 1, cv2.LINE_AA,
            )

    cv2.putText(canvas, status, (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (160, 160, 160), 1, cv2.LINE_AA)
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
