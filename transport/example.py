#!/usr/bin/env python3
"""Minimal end-to-end use of ZenohTransport -- see docs/zenoh_transport.md §8.

    python3 -m transport.example --zenoh-router tcp/localhost:7447

Flags anyone with every joint below LYING_MAX_HEIGHT_M as `lying_down`, plus
`trespassing` inside a restricted zone. The rules are only placeholders; the
point is how the transport is used:

- one anomaly_id per event, created by the detector when the event starts;
- the event is refreshed (same id, every field) while it lasts;
- when it ends, refreshes stop and mission_manager drops it after degrade_sec;
- once the operator resolves it, its id goes into a set and is never
  published again, while the event itself is still tracked;
- fetch_geofences() runs every GEOFENCE_REFRESH_SEC, not on every frame;
- device_state() gives the device's location, whose pose can be None.
"""

import os
import time
import argparse
from dataclasses import dataclass

from transport import ZenohTransport, new_anomaly_id

CONFIRM_SEC = 1.0                # the condition must hold this long (source time) before raising
LOST_SEC = 2.0                   # the event ends after this long (wall clock) without the condition
DEGRADE_SEC = 15.0               # grace period sent with every message
REFRESH_SEC = DEGRADE_SEC / 3.0  # refresh well inside the grace period (wall clock)
LYING_MAX_HEIGHT_M = 0.6         # map-frame Z no joint may exceed while lying down
GEOFENCE_REFRESH_SEC = 5.0       # how often to ask for the restricted zones (wall clock)
DEVICE_STATE_MAX_AGE_SEC = 2.0   # an older device state is treated as unknown
DEFAULT_GEOFENCE_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "geofences.yaml")


@dataclass
class Event:
    device_id: str
    started_at: float                 # source time the condition started -> detected_at
    x: float
    y: float
    confidence: float
    last_seen_at: float               # wall clock
    types: tuple[str, ...] = ("lying_down",)
    anomaly_id: str | None = None     # None until confirmed
    last_published_at: float = 0.0    # wall clock


def valid_joints(person: dict) -> list:
    """Joints are map-frame [x, y, z, confidence]; XYZ is null without depth."""
    return [joint for joint in person["joints"] if None not in joint[:3]]


def is_lying(person: dict) -> bool:
    joints = valid_joints(person)
    return bool(joints) and max(joint[2] for joint in joints) < LYING_MAX_HEIGHT_M


def ground_position(person: dict) -> tuple[float, float]:
    joints = valid_joints(person)
    return sum(j[0] for j in joints) / len(joints), sum(j[1] for j in joints) / len(joints)


def in_polygon(x: float, y: float, polygon: list) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def device_location(state: dict | None) -> str:
    if state is None:
        return "unknown"
    if state["pose"] is None:
        return "not localized"
    return f"({state['pose']['x']:.2f}, {state['pose']['y']:.2f})"


class EventTracker(object):
    """Owns every event, on the main thread. The only thing shared with
    Zenoh's thread is the set of resolved ids: set.add() and `in` are atomic,
    so it needs no lock."""

    def __init__(self, transport: ZenohTransport) -> None:
        self._transport = transport
        self._events: dict[tuple[str, int], Event] = {}   # (device_id, person_id) -> Event
        self._resolved_ids: set[str] = set()
        self._zones: dict = {}                            # zone_id -> {"frame_id", "polygon"}
        self._next_geofence_fetch = 0.0                   # wall clock
        transport.on_anomaly_resolved(self._on_resolved)

    def _on_resolved(self, feedback: dict) -> None:
        # Zenoh's thread. Feedback for anomalies we never published lands here too; harmless.
        self._resolved_ids.add(feedback["anomaly_id"])

    def update(self, frame: dict) -> None:
        now = time.time()

        if now >= self._next_geofence_fetch:
            self._zones = self._transport.fetch_geofences()["restricted_zones"]
            self._next_geofence_fetch = now + GEOFENCE_REFRESH_SEC

        for person in frame["persons"]:
            if not is_lying(person):
                continue
            key = (frame["device_id"], person["person_id"])
            x, y = ground_position(person)
            event = self._events.get(key)
            if event is None:
                event = Event(frame["device_id"], frame["timestamp"], x, y, person["score"], now)
                self._events[key] = event
            event.x, event.y, event.confidence, event.last_seen_at = x, y, person["score"], now
            trespassing = any(in_polygon(x, y, zone["polygon"]) for zone in self._zones.values())
            event.types = ("lying_down", "trespassing") if trespassing else ("lying_down",)
            self._publish_if_due(event, frame["timestamp"], now)

        # Ended events: stop refreshing and forget them, along with their
        # resolved id so the set doesn't grow forever.
        for key, event in list(self._events.items()):
            if now - event.last_seen_at > LOST_SEC:
                del self._events[key]
                if event.anomaly_id in self._resolved_ids:
                    self._resolved_ids.discard(event.anomaly_id)
                elif event.anomaly_id is not None:
                    print(f"[example] {event.anomaly_id[:8]} ended, will degrade in ~{DEGRADE_SEC:.0f}s")

    def _publish_if_due(self, event: Event, source_ts: float, now: float) -> None:
        if event.anomaly_id in self._resolved_ids:
            return  # resolved: keep tracking the event, never publish it again
        if event.anomaly_id is None:
            if source_ts - event.started_at < CONFIRM_SEC:
                return
            event.anomaly_id = new_anomaly_id()
        if now - event.last_published_at < REFRESH_SEC:
            return

        is_new = event.last_published_at == 0.0
        self._transport.publish_anomaly(
            anomaly_id=event.anomaly_id,
            detected_at=event.started_at,
            source_device_id=event.device_id,
            types=list(event.types),
            x=event.x,
            y=event.y,
            confidence=event.confidence,
            degrade_sec=DEGRADE_SEC,
        )
        event.last_published_at = now
        device = self._transport.device_state(event.device_id, max_age_sec=DEVICE_STATE_MAX_AGE_SEC)
        print(
            f"[example] {event.anomaly_id[:8]} {'new' if is_new else 'refresh'} {list(event.types)} "
            f"at ({event.x:.2f}, {event.y:.2f}), {event.device_id} at {device_location(device)}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    args = parser.parse_args()

    with ZenohTransport(router=args.zenoh_router, geofence_path=args.geofence_config) as transport:
        tracker = EventTracker(transport)
        print(f"[example] connected to {args.zenoh_router}, waiting for skeleton frames")
        try:
            for frame in transport.subscribe_skeletons():
                tracker.update(frame)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
