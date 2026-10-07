#!/usr/bin/env python3
"""Fake anomaly source for end-to-end testing -- see experiment/README.md.

Watches every IoT tower's state (device_id, x, y, yaw) over Zenoh and
simulates anomaly events near them, the way a real detector would:

- every live anomaly is refreshed every `degrade_sec / 3`, like a detector
  that keeps seeing the event;
- every --interval-sec, one random action changes the scene (create a new
  anomaly, move one, change its confidence/types/degrade_sec, or stop
  refreshing it so it degrades naturally);
- an anomaly the operator resolves on mission_manager is never published
  again.

Random scene until Ctrl+C:
    .venv/bin/pyth$ZENOH_ROUTER` or on3 -m experiment.experiment --zenoh-router tcp/localhost:7447

One anomaly, kept alive until resolved or Ctrl+C:
    .venv/bin/python3 -m experiment.experiment --once

One anomaly that stops refreshing 30 s after it appears (dispatch a robot
before that, to check an investigated anomaly survives expiry):
    .venv/bin/python3 -m experiment.experiment --once --stop-after-sec 30
"""

import os
import json
import math
import time
import random
import logging
import argparse
import threading
from dataclasses import dataclass

from transport import ZenohTransport, new_anomaly_id

logger = logging.getLogger(__name__)

ANOMALY_TYPES = ("lying_down", "loitering", "trespassing")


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


class TowerPositionSampler(object):
    def __init__(self, range_m: float, fov_deg: float) -> None:
        self._range_m = range_m
        self._fov_rad = math.radians(fov_deg)
        self._lock = threading.Lock()
        self._towers: dict[str, dict] = {}

    def on_iot_state(self, state: dict) -> None:
        with self._lock:
            self._towers[state["device_id"]] = state

    def sample(self) -> tuple[str, float, float] | None:
        """A random (device_id, x, y) inside a random tower's field of view."""
        with self._lock:
            if not self._towers:
                return None
            tower = random.choice(list(self._towers.values()))

        r = self._range_m * math.sqrt(random.random())
        theta = tower["yaw"] + random.uniform(-self._fov_rad / 2.0, self._fov_rad / 2.0)
        return tower["device_id"], tower["x"] + r * math.cos(theta), tower["y"] + r * math.sin(theta)

    def wait_for_tower(self, timeout_sec: float, poll_interval_sec: float = 0.2) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            with self._lock:
                if self._towers:
                    return True
            time.sleep(poll_interval_sec)
        return False


@dataclass
class SimAnomaly:
    anomaly_id: str
    detected_at: float
    device_id: str
    types: list[str]
    x: float
    y: float
    confidence: float
    degrade_sec: float
    refreshing: bool = True
    last_published_at: float = 0.0
    expires_at: float = 0.0

    def fields(self) -> dict:
        return {
            "anomaly_id": self.anomaly_id,
            "detected_at": self.detected_at,
            "source_device_id": self.device_id,
            "types": self.types,
            "x": self.x,
            "y": self.y,
            "confidence": self.confidence,
            "degrade_sec": self.degrade_sec,
        }


class Scene(object):
    def __init__(self, transport: ZenohTransport, sampler: TowerPositionSampler, args: argparse.Namespace) -> None:
        self._transport = transport
        self._sampler = sampler
        self._args = args
        self._lock = threading.Lock()
        self._anomalies: dict[str, SimAnomaly] = {}
        self._resolved: set[str] = set()

        self.actions = {
            "create": self.create,
            "move": self.move,
            "confidence": self.change_confidence,
            "types": self.change_types,
            "degrade": self.change_degrade,
            "stop": self.stop,
        }

    def on_resolved(self, feedback: dict) -> None:
        anomaly_id = feedback["anomaly_id"]
        if self._args.ignore_resolve:
            with self._lock:
                ours = anomaly_id in self._anomalies
            if ours:
                print(f"[experiment] {_short(anomaly_id)} resolved as {feedback['resolution']}, ignored (--ignore-resolve)")
            return
        with self._lock:
            anomaly = self._anomalies.pop(anomaly_id, None)
            if anomaly is None:
                return  # not ours, or already gone
            self._resolved.add(anomaly_id)
        print(f"[experiment] {_short(anomaly_id)} resolved as {feedback['resolution']}, never publishing it again")

    def has_any(self) -> bool:
        """True while any anomaly is still refreshing or not yet expired."""
        with self._lock:
            return bool(self._anomalies)

    def refresh_due(self, now: float) -> None:
        """Refreshes every refreshing anomaly whose last publish is older
        than degrade_sec / 3, and forgets stopped ones that have expired."""
        with self._lock:
            anomalies = list(self._anomalies.values())
        for anomaly in anomalies:
            if not anomaly.refreshing:
                if now >= anomaly.expires_at:
                    with self._lock:
                        self._anomalies.pop(anomaly.anomaly_id, None)
                    print(f"[experiment] {_short(anomaly.anomaly_id)} should now be gone from mission_manager")
                continue
            if self._args.stop_after_sec is not None and now - anomaly.detected_at >= self._args.stop_after_sec:
                self._stop(anomaly, "--stop-after-sec reached")
                continue
            if now - anomaly.last_published_at >= anomaly.degrade_sec / 3.0:
                self._publish(anomaly, "refresh", quiet=True)

    def run_random_action(self, enabled: list[str]) -> None:
        name = random.choice(enabled)
        self.actions[name]()

    def create(self) -> None:
        with self._lock:
            live = sum(a.refreshing for a in self._anomalies.values())
        if live >= self._args.max_live:
            print(f"[experiment] create skipped: already {live} live anomalies (--max-live)")
            return
        sample = self._sampler.sample()
        if sample is None:
            print("[experiment] create skipped: no IoT tower seen yet")
            return
        device_id, x, y = sample
        anomaly = SimAnomaly(
            anomaly_id=new_anomaly_id(),
            detected_at=time.time(),
            device_id=device_id,
            types=self._random_types(),
            x=x,
            y=y,
            confidence=self._random_confidence(),
            degrade_sec=self._random_degrade(),
        )
        with self._lock:
            self._anomalies[anomaly.anomaly_id] = anomaly
        self._publish(anomaly, "create")

    def move(self) -> None:
        anomaly = self._pick_live()
        if anomaly is not None:
            anomaly.x += random.uniform(-self._args.move_m, self._args.move_m)
            anomaly.y += random.uniform(-self._args.move_m, self._args.move_m)
            self._publish(anomaly, "move")

    def change_confidence(self) -> None:
        anomaly = self._pick_live()
        if anomaly is not None:
            anomaly.confidence = self._random_confidence()
            self._publish(anomaly, "confidence")

    def change_types(self) -> None:
        anomaly = self._pick_live()
        if anomaly is not None:
            anomaly.types = self._random_types()
            self._publish(anomaly, "types")

    def change_degrade(self) -> None:
        anomaly = self._pick_live()
        if anomaly is not None:
            anomaly.degrade_sec = self._random_degrade()
            self._publish(anomaly, "degrade")

    def stop(self) -> None:
        anomaly = self._pick_live()
        if anomaly is not None:
            self._stop(anomaly, "stop")

    def _stop(self, anomaly: SimAnomaly, reason: str) -> None:
        anomaly.refreshing = False
        print(
            f"[experiment] {_short(anomaly.anomaly_id)} {reason}: no more refreshes, "
            f"should degrade in {anomaly.expires_at - time.time():.0f}s"
        )

    def _pick_live(self) -> SimAnomaly | None:
        """A random refreshing anomaly, or None after creating one instead
        when there is nothing to act on."""
        with self._lock:
            live = [a for a in self._anomalies.values() if a.refreshing]
        if live:
            return random.choice(live)
        self.create()
        return None

    def _publish(self, anomaly: SimAnomaly, reason: str, quiet: bool = False) -> None:
        with self._lock:
            if anomaly.anomaly_id in self._resolved or anomaly.anomaly_id not in self._anomalies:
                return
        self._transport.publish_anomaly(**anomaly.fields())
        now = time.time()
        anomaly.last_published_at = now
        anomaly.expires_at = max(anomaly.expires_at, now + anomaly.degrade_sec)  # same rule as mission_manager
        if not quiet:
            print(
                f"[experiment] {_short(anomaly.anomaly_id)} {reason}: {anomaly.types} near {anomaly.device_id} "
                f"at ({anomaly.x:.2f}, {anomaly.y:.2f}) confidence={anomaly.confidence:.2f} "
                f"degrade_sec={anomaly.degrade_sec:.0f}"
            )

    def _random_types(self) -> list[str]:
        return random.sample(ANOMALY_TYPES, random.randint(1, len(ANOMALY_TYPES)))

    def _random_confidence(self) -> float:
        return random.uniform(self._args.min_confidence, self._args.max_confidence)

    def _random_degrade(self) -> float:
        return random.uniform(self._args.min_degrade_sec, self._args.max_degrade_sec)


def _short(anomaly_id: str) -> str:
    return anomaly_id[:8]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--once", action="store_true", help="Create one anomaly and keep it alive until resolved or Ctrl+C")
    parser.add_argument(
        "--actions", default="create,move,confidence,types,degrade,stop",
        help="Comma-separated random actions to enable",
    )
    parser.add_argument("--interval-sec", type=float, default=10.0, help="Delay between random actions")
    parser.add_argument("--max-live", type=int, default=3, help="Max anomalies being refreshed at once")
    parser.add_argument("--range-m", type=float, default=3.0, help="Max distance from the tower")
    parser.add_argument(
        "--fov-deg", type=float, default=90.0,
        help="Width of the sector centred on the tower's yaw (360 = anywhere around it)",
    )
    parser.add_argument("--move-m", type=float, default=1.0, help="Max step per axis for the move action")
    parser.add_argument("--min-confidence", type=float, default=0.6)
    parser.add_argument("--max-confidence", type=float, default=0.99)
    parser.add_argument("--min-degrade-sec", type=float, default=15.0)
    parser.add_argument("--max-degrade-sec", type=float, default=60.0)
    parser.add_argument("--wait-timeout-sec", type=float, default=10.0, help="How long to wait for the first IoT tower state")
    parser.add_argument("--seed", type=int, default=None, help="Random seed, for a reproducible scene")
    parser.add_argument(
        "--stop-after-sec", type=float, default=None,
        help="Stop refreshing each anomaly this long after it was created, so it degrades",
    )
    parser.add_argument(
        "--ignore-resolve", action="store_true",
        help="Keep refreshing resolved anomalies, as if their feedback was lost",
    )
    args = parser.parse_args()

    if args.seed is not None:
        random.seed(args.seed)

    transport = ExperimentTransport(router=args.zenoh_router)
    sampler = TowerPositionSampler(args.range_m, args.fov_deg)
    scene = Scene(transport, sampler, args)

    enabled = [name.strip() for name in args.actions.split(",") if name.strip()]
    unknown = sorted(set(enabled) - set(scene.actions))
    if unknown or not enabled:
        parser.error(f"--actions must be a non-empty subset of {', '.join(scene.actions)} (got unknown: {unknown})")

    try:
        transport.connect()
        transport.subscribe_iot_states(sampler.on_iot_state)
        transport.on_anomaly_resolved(scene.on_resolved)
        print(f"[experiment] connected to {args.zenoh_router}, watching IoT tower states")

        if not sampler.wait_for_tower(args.wait_timeout_sec):
            print(f"[experiment] no IoT tower seen within {args.wait_timeout_sec:.0f}s, giving up")
            raise SystemExit(1)

        scene.create()
        next_action_at = time.time() + args.interval_sec
        while True:
            now = time.time()
            scene.refresh_due(now)
            if args.once:
                if not scene.has_any():
                    break
            elif now >= next_action_at:
                scene.run_random_action(enabled)
                next_action_at = now + args.interval_sec
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
