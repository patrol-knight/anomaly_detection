#!/usr/bin/env python3
"""One window showing one device's pipeline stages side by side:

    RAW INPUT | RESAMPLED SKELETON | ANOMALY DETECTION

Each panel is drawn by its standalone visualizer's own render(), fed by that
visualizer's own subscriber (scripts.skeleton_visualizer,
scripts.resampled_skeleton_visualizer, scripts.anomaly_visualizer), all in this
one process on one Zenoh session. Every subscriber only updates its latest
state, so a silent stream leaves its panel waiting without holding up the
others. Run from the repo root:
    .venv/bin/python3 -m scripts.pipeline_visualizer --device-id iot-01
"""

import os
import sys
import argparse
import threading

import cv2
import numpy as np

from main import DEFAULT_GEOFENCE_CONFIG, DEFAULT_RESAMPLER_CONFIG, load_config
from temporal import UnknownDeviceError
from anomaly_detection import parse_restricted_zones
from scripts import anomaly_visualizer, resampled_skeleton_visualizer, skeleton_visualizer
from transport import keys


WINDOW = "Anomaly Detection Pipeline"
BANNER_H, HEADER_H, SEPARATOR_W = 30, 34, 2

# BGR.
CHROME = (40, 40, 40)
CHROME_INK = (240, 240, 240)
CHROME_INK_SECONDARY = (160, 160, 160)

FONT = cv2.FONT_HERSHEY_SIMPLEX


def fit(image: np.ndarray, height: int) -> np.ndarray:
    """Scales to `height`, keeping the aspect ratio."""
    h, w = image.shape[:2]
    width = max(1, round(w * height / h))
    return cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA if height < h else cv2.INTER_LINEAR)


def draw_placeholder(panel: np.ndarray, text: str) -> None:
    """Centred message on a dark box, readable on both the dark and the light panels."""
    (w, h), baseline = cv2.getTextSize(text, FONT, 0.7, 2)
    x, y = (panel.shape[1] - w) // 2, (panel.shape[0] + h) // 2
    cv2.rectangle(panel, (x - 14, y - h - 12), (x + w + 14, y + baseline + 10), CHROME, -1)
    cv2.putText(panel, text, (x, y), FONT, 0.7, CHROME_INK, 2, cv2.LINE_AA)


def with_header(panel: np.ndarray, title: str) -> np.ndarray:
    header = np.full((HEADER_H, panel.shape[1], 3), CHROME, dtype=np.uint8)
    (w, h), _ = cv2.getTextSize(title, FONT, 0.65, 2)
    cv2.putText(header, title, ((header.shape[1] - w) // 2, (HEADER_H + h) // 2), FONT, 0.65, CHROME_INK, 2, cv2.LINE_AA)
    return np.vstack([header, panel])


def compose(panels: list[np.ndarray], device_id: str) -> np.ndarray:
    separator = np.full((panels[0].shape[0], SEPARATOR_W, 3), CHROME, dtype=np.uint8)
    row = np.hstack([part for panel in panels for part in (separator, panel)][1:])

    banner = np.full((BANNER_H, row.shape[1], 3), CHROME, dtype=np.uint8)
    cv2.putText(banner, f"device {device_id}", (10, 20), FONT, 0.55, CHROME_INK, 1, cv2.LINE_AA)
    hint = "q / Esc to quit"
    (w, _), _ = cv2.getTextSize(hint, FONT, 0.45, 1)
    cv2.putText(banner, hint, (row.shape[1] - w - 10, 20), FONT, 0.45, CHROME_INK_SECONDARY, 1, cv2.LINE_AA)
    return np.vstack([banner, row])


class Panel(object):
    """One titled panel. A render that raises shows an error message instead of closing the window."""

    def __init__(self, title: str, size: tuple[int, int]) -> None:
        self.title = title
        self._size = size  # (width, height) of the standalone canvas.
        self._last_error: str | None = None

    def draw(self, render, placeholder: str | None, height: int) -> np.ndarray:
        try:
            canvas = render()
            self._last_error = None
        except Exception as exc:
            if repr(exc) != self._last_error:
                print(f"[pipeline-visualizer] {self.title} render failed: {exc!r}", flush=True)
            self._last_error = repr(exc)
            canvas, placeholder = np.zeros((self._size[1], self._size[0], 3), dtype=np.uint8), "Render error"
        panel = fit(canvas, height)
        if placeholder:
            draw_placeholder(panel, placeholder)
        return with_header(panel, self.title)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device-id", required=True, help="Device whose pipeline to show, e.g. iot-01")
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    parser.add_argument("--stale-sec", type=float, default=1.0, help="Clear the skeleton panels after this long without frames")
    parser.add_argument("--person-stale-sec", type=float, default=3.0, help="Drop a person from the anomaly panel after this long without a valid position")
    parser.add_argument("--panel-height", type=int, default=480, help="Displayed height of each panel in pixels")
    args = parser.parse_args()

    try:
        resampler_settings = resampled_skeleton_visualizer.resampler_settings(args.resampler_config, args.device_id)
    except UnknownDeviceError as exc:
        sys.exit(f"[pipeline-visualizer] {exc} (add it to {args.resampler_config})")
    zones = parse_restricted_zones(load_config(args.geofence_config))
    raw_panel = Panel("RAW INPUT", (skeleton_visualizer.WIDTH, skeleton_visualizer.HEIGHT))
    resampled_panel = Panel("RESAMPLED SKELETON", (skeleton_visualizer.WIDTH, skeleton_visualizer.HEIGHT))
    anomaly_panel = Panel("ANOMALY DETECTION", (anomaly_visualizer.WIDTH, anomaly_visualizer.HEIGHT))

    transport = anomaly_visualizer.AnomalyTransport(router=args.zenoh_router)
    try:
        transport.connect()
        print(
            f"[pipeline-visualizer] connected to {args.zenoh_router}, skeletons from "
            f"{keys.device_skeleton(args.device_id)}, anomalies from {keys.anomaly_state('*')}"
        )
        raw = skeleton_visualizer.LatestFrame(transport, args.device_id)
        resampled = resampled_skeleton_visualizer.LatestNormalizedFrame(transport, args.device_id, resampler_settings)
        anomalies = anomaly_visualizer.VisualizerState(args.person_stale_sec)
        transport.subscribe_anomalies(anomalies.on_anomaly, anomalies.on_anomaly_delete)
        frames = transport.subscribe_skeletons(args.device_id)
        threading.Thread(target=anomalies.consume_skeletons, args=(frames,), daemon=True).start()
        cv2.namedWindow(WINDOW, cv2.WINDOW_AUTOSIZE)

        while True:
            raw_frame, raw_at = raw.get()
            frame, status = skeleton_visualizer.frame_status(raw_frame, raw_at, args.device_id, args.stale_sec)
            left = raw_panel.draw(
                lambda: skeleton_visualizer.render(frame, status),
                "Waiting for raw input..." if raw_frame is None else None, args.panel_height,
            )

            normalized_frame, normalized_at = resampled.get()
            normalized, normalized_status = resampled_skeleton_visualizer.frame_status(
                normalized_frame, normalized_at, args.device_id, args.stale_sec, resampler_settings.target_fps
            )
            if resampled.error is not None:  # Its thread already printed the traceback.
                normalized_placeholder = f"Resampler stopped: {type(resampled.error).__name__}"
            elif normalized_frame is None:
                normalized_placeholder = "Waiting for resampled skeleton..."
            else:
                normalized_placeholder = None
            middle = resampled_panel.draw(
                lambda: resampled_skeleton_visualizer.render(normalized, normalized_status),
                normalized_placeholder, args.panel_height,
            )

            snapshot = anomalies.snapshot()
            right = anomaly_panel.draw(
                lambda: anomaly_visualizer.render(snapshot, zones, args),
                "Waiting for anomaly data..." if snapshot["last_frame"] is None and not snapshot["anomalies"] else None,
                args.panel_height,
            )

            cv2.imshow(WINDOW, compose([left, middle, right], args.device_id))
            if cv2.waitKey(30) & 0xFF in (ord("q"), 27):
                break
            if cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                break
    except KeyboardInterrupt:
        pass
    finally:
        cv2.destroyAllWindows()
        transport.close()


if __name__ == "__main__":
    main()
