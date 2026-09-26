#!/usr/bin/env python3
"""Fake anomaly source for end-to-end testing -- see experiment/README.md.

Subscribes to every IoT tower's state (device_id, x, y, yaw) over Zenoh,
picks a tower at random, and publishes an anomaly at a random point inside
that tower's field of view, exactly the way a real detector would. Robots
publishing on the same key are ignored.

Single shot (default) -- publish one anomaly, then exit:
    .venv/bin/python3 -m experiment.experiment --zenoh-router tcp/localhost:7447

Loop -- a new anomaly every --min/--max-interval-sec, until Ctrl+C:
    .venv/bin/python3 -m experiment.experiment --loop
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


class ExperimentTransport(ZenohTransport):
    @staticmethod
    def device_state(device_id: str = "*") -> str:
        return f"devices/{device_id}/state"

    def subscribe_iot_states(self, callback, device_id: str = "*") -> None:
        session = self._require_session()

        def _on_sample(sample) -> None:
            try:
                payload = json.loads(bytes(sample.payload).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                logger.warning("Discarding malformed device-state payload: %s", exc)
                return
            if not isinstance(payload, dict) or payload.get("type") != "iot":
                return

            pose = payload.get("pose")
            if not isinstance(pose, dict):
                return
            try:
                state = {
                    "device_id": str(payload["device_id"]),
                    "x": float(pose["x"]),
                    "y": float(pose["y"]),
                    "yaw": float(pose.get("yaw", 0.0)),
                }
            except (KeyError, TypeError, ValueError):
                logger.warning("Discarding IoT state with missing/invalid pose: %s", payload)
                return
            callback(state)

        subscriber = session.declare_subscriber(self.device_state(device_id), _on_sample)
        self._subscribers.append(subscriber)


class RandomAnomalySampler(object):
    def __init__(
        self, range_m: float, fov_deg: float, min_confidence: float, max_confidence: float
    ) -> None:
        self._range_m = range_m
        self._fov_rad = math.radians(fov_deg)
        self._min_confidence = min_confidence
        self._max_confidence = max_confidence
        self._lock = threading.Lock()
        self._towers: dict[str, dict] = {}

    def on_iot_state(self, state: dict) -> None:
        with self._lock:
            self._towers[state["device_id"]] = state

    def sample(self) -> dict | None:
        with self._lock:
            if not self._towers:
                return None
            tower = random.choice(list(self._towers.values()))

        r = self._range_m * math.sqrt(random.random())
        theta = tower["yaw"] + random.uniform(-self._fov_rad / 2.0, self._fov_rad / 2.0)
        return {
            "device_id": tower["device_id"],
            "x": tower["x"] + r * math.cos(theta),
            "y": tower["y"] + r * math.sin(theta),
            "confidence": random.uniform(self._min_confidence, self._max_confidence),
        }

    def wait_for_sample(self, timeout_sec: float, poll_interval_sec: float = 0.2) -> dict | None:
        """Polls sample() until a tower has been seen or timeout_sec elapses."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            finding = self.sample()
            if finding is not None:
                return finding
            time.sleep(poll_interval_sec)
        return self.sample()


def publish_finding(transport: ZenohTransport, finding: dict, anomaly_type: str) -> dict:
    payload = transport.publish_anomaly(
        finding["x"],
        finding["y"],
        anomaly_type,
        finding["confidence"],
        source_device_id=finding["device_id"],
        description=f"Simulated anomaly (confidence={finding['confidence']:.2f})",
    )
    print(
        f"[experiment] published {payload['anomaly_id']} ({anomaly_type}) near {finding['device_id']} "
        f"at ({payload['x']:.2f}, {payload['y']:.2f}) confidence={payload['confidence']:.2f}"
    )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--loop", action="store_true", help="Keep publishing until Ctrl+C instead of once")
    parser.add_argument("--anomaly-type", default="lying_down")
    parser.add_argument("--range-m", type=float, default=3.0, help="Max distance from the tower")
    parser.add_argument(
        "--fov-deg", type=float, default=90.0,
        help="Width of the sector centred on the tower's yaw (360 = anywhere around it)",
    )
    parser.add_argument("--min-confidence", type=float, default=0.6)
    parser.add_argument("--max-confidence", type=float, default=0.99)
    parser.add_argument("--min-interval-sec", type=float, default=15.0, help="Loop mode only")
    parser.add_argument("--max-interval-sec", type=float, default=45.0, help="Loop mode only")
    parser.add_argument(
        "--wait-timeout-sec", type=float, default=10.0,
        help="Single-shot mode only: how long to wait for the first IoT tower state",
    )
    args = parser.parse_args()

    transport = ExperimentTransport(router=args.zenoh_router)
    sampler   = RandomAnomalySampler(args.range_m, args.fov_deg, args.min_confidence, args.max_confidence)

    try:
        transport.connect()
        transport.subscribe_iot_states(sampler.on_iot_state)
        print(f"[experiment] connected to {args.zenoh_router}, watching IoT tower states")

        if not args.loop:
            finding = sampler.wait_for_sample(args.wait_timeout_sec)
            if finding is None:
                print(f"[experiment] no IoT tower seen within {args.wait_timeout_sec:.0f}s, giving up")
                raise SystemExit(1)
            publish_finding(transport, finding, args.anomaly_type)
            return

        while True:
            time.sleep(random.uniform(args.min_interval_sec, args.max_interval_sec))
            finding = sampler.sample()
            if finding is None:
                print("[experiment] no IoT tower seen yet, skipping this round")
                continue
            publish_finding(transport, finding, args.anomaly_type)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
