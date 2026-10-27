#!/usr/bin/env python3
"""Realtime viewer for one device's Temporal Resampler output.

Raw devices/{device_id}/skeleton frames go through the real TemporalResampler;
the latest normalized frame is drawn like scripts.skeleton_visualizer, for
side-by-side comparison. Run from the repo root:
    .venv/bin/python3 -m scripts.resampled_skeleton_visualizer --device-id iot-01
"""

import os
import math
import time
import argparse
import threading

import cv2
import numpy as np

from main import DEFAULT_RESAMPLER_CONFIG, load_config
from scripts.skeleton_visualizer import HEIGHT, WIDTH, person_colour
from temporal import NormalizedFrameQueue, TemporalResampler
from transport import ZenohTransport


class LatestNormalizedFrame(object):
    def __init__(self, transport: ZenohTransport, device_id: str, config: dict) -> None:
        self._frames = transport.subscribe_skeletons(device_id)
        self._queue = NormalizedFrameQueue(maxlen=config["queue_maxlen"])
        self._resampler = TemporalResampler(device_id, config["target_fps"], self._queue)
        self._lock = threading.Lock()
        self._frame: dict | None = None
        self._received_at = 0.0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        for raw_frame in self._frames:
            try:
                self._resampler.push(raw_frame)
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[resampled-visualizer] dropping malformed skeleton frame: {exc!r}")
                continue
            frames = self._queue.drain()
            if frames:
                with self._lock:
                    self._frame = frames[-1]
                    self._received_at = time.monotonic()

    def get(self) -> tuple[dict | None, float]:
        with self._lock:
            return self._frame, self._received_at


def to_px(x, y) -> tuple[int, int] | None:
    # Normalized joints may be [None, None, 0.0]; never hand those to OpenCV.
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y)):
        return None
    return int(round(x)), int(round(y))


def joint_px(joint) -> tuple[int, int] | None:
    if not joint or len(joint) != 3 or not isinstance(joint[2], (int, float)) or joint[2] <= 0.0:
        return None
    return to_px(joint[0], joint[1])


def render(frame: dict | None, status: str) -> np.ndarray:
    canvas = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)

    for person in (frame or {}).get("persons", []):
        colour = person_colour(int(person.get("person_id", 0)))
        points = [joint_px(joint) for joint in person.get("joints") or []]

        for start, end in person.get("connections") or []:
            if 0 <= start < len(points) and 0 <= end < len(points) and points[start] and points[end]:
                cv2.line(canvas, points[start], points[end], colour, 2, cv2.LINE_AA)

        for point in points:
            if point is not None:
                cv2.circle(canvas, point, 4, colour, -1, cv2.LINE_AA)

        bbox = person.get("bbox")
        label = to_px(bbox[0], bbox[1]) if bbox and len(bbox) == 4 else None
        if label is not None:
            cv2.putText(
                canvas, f"id {person.get('person_id')}", (label[0], max(label[1] - 6, 14)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, colour, 1, cv2.LINE_AA,
            )

    cv2.putText(canvas, status, (10, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (160, 160, 160), 1, cv2.LINE_AA)
    return canvas


def frame_status(
    frame: dict | None, received_at: float, device_id: str, stale_sec: float, target_fps
) -> tuple[dict | None, str]:
    """LatestNormalizedFrame.get() -> (frame to draw, status line); a stale frame is cleared."""
    if frame is None:
        return None, f"{device_id}: waiting for normalized frames"
    if time.monotonic() - received_at > stale_sec:
        return None, f"{device_id}: no normalized frames for {time.monotonic() - received_at:.0f}s"
    return frame, (
        f"{device_id}  normalized frame {frame.get('frame_index')}  "
        f"persons {len(frame.get('persons', []))}  @{target_fps}fps"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device-id", required=True, help="Device whose resampled skeletons to show, e.g. iot-01")
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    parser.add_argument("--stale-sec", type=float, default=1.0, help="Clear the view after this long without normalized frames")
    args = parser.parse_args()

    config = load_config(args.resampler_config)
    window = f"resampled skeleton: {args.device_id}"
    transport = ZenohTransport(router=args.zenoh_router)
    try:
        transport.connect()
        print(f"[resampled-visualizer] connected to {args.zenoh_router}, watching {args.device_id}")
        latest = LatestNormalizedFrame(transport, args.device_id, config)
        cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)

        while True:
            frame, status = frame_status(*latest.get(), args.device_id, args.stale_sec, config["target_fps"])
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
