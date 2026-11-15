#!/usr/bin/env python3
"""Realtime viewer for one device's Temporal Resampler output.

Raw devices/{device_id}/skeleton frames go through the real temporal resampler,
set up as main.py does (ResamplerRouter with this device's entry from
config/temporal_resampler.yaml and the V1.2 device-state FOV filter); the
latest normalized frame (map-frame joints) is drawn by scripts.skeleton_visualizer's
render, for side-by-side comparison. Run from the repo root:
    .venv/bin/python3 -m scripts.resampled_skeleton_visualizer --device-id iot-01
"""

import os
import sys
import time
import argparse
import threading

import cv2
import numpy as np

from main import DEFAULT_RESAMPLER_CONFIG, DEVICE_STATE_MAX_AGE_SEC, load_config
from scripts import skeleton_visualizer
from temporal import NormalizedFrameQueue, ResamplerConfig, ResamplerRouter, UnknownDeviceError, parse_resampler_config
from temporal.frames import parse_map_frame
from transport import ZenohTransport


def resampler_settings(path: str, device_id: str) -> ResamplerConfig:
    """Validated resampler config; like main.py, a device without its own entry is rejected."""
    settings = parse_resampler_config(load_config(path))
    if device_id not in settings.devices:
        raise UnknownDeviceError(device_id)
    return settings


class LatestNormalizedFrame(object):
    def __init__(self, transport: ZenohTransport, device_id: str, settings: ResamplerConfig) -> None:
        self._frames = transport.subscribe_skeletons(device_id)
        self._queue = NormalizedFrameQueue(maxlen=settings.queue_maxlen)
        # Same construction as main._loop, so the frames shown are the ones the detectors would get.
        self._router = ResamplerRouter(
            settings, self._queue,
            state_provider=lambda d: transport.device_state(d, max_age_sec=DEVICE_STATE_MAX_AGE_SEC),
        )
        self._lock = threading.Lock()
        self._frame: dict | None = None
        self._received_at = 0.0
        self.error: BaseException | None = None  # Set if the resampler failed on a valid frame.
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            for raw_frame in self._frames:
                try:
                    parse_map_frame(raw_frame)  # Wire contract check, as in main.py.
                except ValueError as exc:
                    print(f"[resampled-visualizer] dropping malformed skeleton frame: {exc}", flush=True)
                    continue
                self._router.push(raw_frame)
                frames = self._queue.drain()
                if frames:
                    with self._lock:
                        self._frame = frames[-1]
                        self._received_at = time.monotonic()
        except BaseException as exc:  # Input was validated: a resampler bug. Surface it, don't hide it.
            self.error = exc
            raise

    def get(self) -> tuple[dict | None, float]:
        with self._lock:
            return self._frame, self._received_at


def render(frame: dict | None, status: str) -> np.ndarray:
    # Normalized frames use the raw map-frame schema ([X, Y, Z, confidence], null XYZ when missing).
    return skeleton_visualizer.render(frame, status)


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

    try:
        settings = resampler_settings(args.resampler_config, args.device_id)
    except UnknownDeviceError as exc:
        sys.exit(f"[resampled-visualizer] {exc} (add it to {args.resampler_config})")
    window = f"resampled skeleton: {args.device_id}"
    transport = ZenohTransport(router=args.zenoh_router)
    try:
        transport.connect()
        print(f"[resampled-visualizer] connected to {args.zenoh_router}, watching {args.device_id}")
        latest = LatestNormalizedFrame(transport, args.device_id, settings)
        cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)

        while True:
            if latest.error is not None:
                raise RuntimeError("temporal resampler stopped") from latest.error
            frame, status = frame_status(*latest.get(), args.device_id, args.stale_sec, settings.target_fps)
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
