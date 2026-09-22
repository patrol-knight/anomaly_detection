#!/usr/bin/env python3
"""Duplicates mission_manager/backend/tools/anomaly_simulator.py's demo,
built on the ZenohTransport SDK (see transport/) instead of raw zenoh calls.

Subscribes to IoT device positions over Zenoh and "detects" an anomaly at a
random position within a radius of one of them, publishing it the same way
a real detector would -- proves the transport/ZenohTransport wiring works
end-to-end before any real skeleton-based detection exists.

To build a real detector: copy this file to main.py, keep
ZenohTransport.publish_anomaly() as-is, and replace the random-offset logic
below with a call to ZenohTransport.subscribe_skeletons() (once that's
implemented) driving real detection logic instead of IoT-tower positions.

Default is one anomaly then exit -- a deterministic test scenario:
    .venv/bin/python3 example.py --zenoh-router tcp/localhost:7447

For a continuous background demo (a new anomaly every 15-45s, forever) use
--loop:
    .venv/bin/python3 example.py --loop
"""

import os
import json
import math
import time
import random
import logging
import argparse
import threading

from transport import ZenohTransport

logger = logging.getLogger(__name__)


class ExampleZenohTransport(ZenohTransport):
    """Adds subscribe_device_states() on top of ZenohTransport -- only this
    demo needs IoT device positions, so it doesn't belong on the production
    transport (main.py only ever needs subscribe_skeletons/publish_anomaly).
    """

    @staticmethod
    def device_state(device_id: str = "*") -> str:
        return f"devices/{device_id}/state"

    def subscribe_device_states(self, callback, device_id: str = "*") -> None:
        """Subscribes to devices/{device_id}/state and calls
        `callback(payload)` with the decoded JSON body per sample -- the
        same DeviceState shape mission_manager/backend/models/device.py
        defines (device_id, type, pose: {x, y, ...}, ...). A malformed
        payload is logged and dropped rather than raised into Zenoh's own
        callback thread.
        """
        session = self._require_session()

        def _on_sample(sample) -> None:
            try:
                payload = json.loads(bytes(sample.payload).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                logger.warning("Discarding malformed device-state payload: %s", exc)
                return
            callback(payload)

        subscriber = session.declare_subscriber(self.device_state(device_id), _on_sample)
        self._subscribers.append(subscriber)


class AnomalyDetector(object):
    def __init__(self, radius_m: float, min_confidence: float, max_confidence: float) -> None:
        self._radius_m = radius_m
        self._min_confidence = min_confidence
        self._max_confidence = max_confidence
        self._lock = threading.Lock()
        self._positions: dict[str, tuple[float, float]] = {}

    def on_device_state(self, payload: dict) -> None:
        if payload.get("type") != "iot":
            return
        pose = payload.get("pose") or {}
        device_id = payload.get("device_id")
        x, y = pose.get("x"), pose.get("y")
        if device_id is None or x is None or y is None:
            return
        with self._lock:
            self._positions[device_id] = (x, y)

    def detect(self) -> dict | None:
        """Returns a dummy finding {device_id, x, y, confidence} near a
        randomly-chosen known device, or None if no device has been seen
        yet. This is the method a real detector replaces."""
        with self._lock:
            if not self._positions:
                return None
            device_id = random.choice(list(self._positions))
            base_x, base_y = self._positions[device_id]

        dx, dy = self._random_offset(self._radius_m)
        confidence = random.uniform(self._min_confidence, self._max_confidence)
        return {
            "device_id": device_id,
            "x": base_x + dx,
            "y": base_y + dy,
            "confidence": confidence,
        }

    def wait_for_detection(self, timeout_sec: float, poll_interval_sec: float = 0.2) -> dict | None:
        """Polls self.detect() until it returns a finding or timeout_sec elapses."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            finding = self.detect()
            if finding is not None:
                return finding
            time.sleep(poll_interval_sec)
        return self.detect()  # one last try right at the deadline

    @staticmethod
    def _random_offset(radius_m: float) -> tuple[float, float]:
        """Uniform-random point within a disk of the given radius."""
        r = radius_m * math.sqrt(random.random())
        theta = random.uniform(0.0, 2.0 * math.pi)
        return r * math.cos(theta), r * math.sin(theta)

    @staticmethod
    def publish_finding(transport: ExampleZenohTransport, finding: dict) -> dict:
        return transport.publish_anomaly(
            finding["x"],
            finding["y"],
            "lying_down",
            finding["confidence"],
            source_device_id=finding["device_id"],
            description=f"Simulated anomaly detection (confidence={finding['confidence']:.2f})",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--radius-m", type=float, default=3.0, help="Max distance from the IoT device")
    parser.add_argument("--min-interval-sec", type=float, default=15.0)
    parser.add_argument("--max-interval-sec", type=float, default=45.0)
    parser.add_argument("--min-confidence", type=float, default=0.6)
    parser.add_argument("--max-confidence", type=float, default=0.99)
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run as a continuous background demo (a new anomaly every --min/max-interval-sec, "
        "forever) instead of the default: publish exactly one anomaly near a randomly-chosen "
        "IoT device, then exit.",
    )
    parser.add_argument(
        "--wait-timeout-sec",
        type=float,
        default=10.0,
        help="Single-shot mode only (the default, i.e. without --loop): how long to wait for at "
        "least one IoT device position before giving up.",
    )
    args = parser.parse_args()

    transport = ExampleZenohTransport(router=args.zenoh_router)
    detector  = AnomalyDetector(args.radius_m, args.min_confidence, args.max_confidence)

    try:
        transport.connect()
        transport.subscribe_device_states(detector.on_device_state)
        print(f"[example] connected to {args.zenoh_router}, watching IoT device positions")
        if not args.loop:
            finding = detector.wait_for_detection(args.wait_timeout_sec)
            if finding is None:
                print(f"[example] no IoT devices seen within {args.wait_timeout_sec:.0f}s, giving up")
                raise SystemExit(1)
            payload = detector.publish_finding(transport, finding)
            print(
                f"[example] published {payload['anomaly_id']} near {finding['device_id']} "
                f"at ({payload['x']:.2f}, {payload['y']:.2f}) confidence={payload['confidence']:.2f}"
            )
            print(payload["anomaly_id"])
            return

        while True:
            time.sleep(random.uniform(args.min_interval_sec, args.max_interval_sec))

            finding = detector.detect()
            if finding is None:
                print("[example] no IoT devices seen yet, skipping this round")
                continue

            payload = detector.publish_finding(transport, finding)
            print(
                f"[example] published {payload['anomaly_id']} near {finding['device_id']} "
                f"at ({payload['x']:.2f}, {payload['y']:.2f}) confidence={payload['confidence']:.2f}"
            )
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
