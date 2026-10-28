import time
import uuid
from collections import defaultdict
from dataclasses import dataclass

from .common import AnomalyEvent

# Application policy, not transport policy. Not user-facing config.
# Grace period (min_sec, max_sec) per type, mapped linearly over [MIN_CONFIDENCE, 1.0].
DEGRADE_SEC_RANGE = {
    "lying_down": (15.0, 30.0),
    "trespassing": (5.0, 10.0),
    "loitering": (3.0, 4.0),
}
MIN_CONFIDENCE = 0.80  # Every detector only activates at a vote ratio >= 0.80.


def compute_degrade_sec(type_confidences: dict) -> float:
    """Each type's grace period grows linearly with its confidence; a merged event keeps the longest."""
    def per_type(anomaly_type: str, confidence: float) -> float:
        min_sec, max_sec = DEGRADE_SEC_RANGE[anomaly_type]
        normalized = (min(max(confidence, MIN_CONFIDENCE), 1.0) - MIN_CONFIDENCE) / (1.0 - MIN_CONFIDENCE)
        return min_sec + normalized * (max_sec - min_sec)

    return max(per_type(t, c) for t, c in type_confidences.items())


def new_uuid4() -> str:
    return str(uuid.uuid4())


@dataclass
class ActiveAnomaly:
    """One merged event for one (device_id, person_id). Published fields are derived, not stored."""

    anomaly_id: str
    detected_at: float                      # Host wall clock, set once when the event starts.
    observations: dict[str, AnomalyEvent]   # anomaly_type -> latest active observation
    resolved: bool = False                  # Operator resolved it: keep tracking, never publish again.


class AnomalyRegistry(object):
    """Process-wide active anomalies keyed by (device_id, person_id); owns UUIDs and merging.

    Level-triggered: sync() mirrors the detectors' current `.active` state, so detectors never
    need to report deactivation. Not thread-safe; use it from the main loop only.
    """

    def __init__(self, new_id=new_uuid4, clock=time.time) -> None:
        self.active: dict[tuple[str, int], ActiveAnomaly] = {}
        self._new_id = new_id
        self._clock = clock

    def sync(self, device_id: str, observations) -> list:
        """Mirror all of one device's active observations. Returns the keys of newly created events."""
        by_person = defaultdict(dict)
        for event in observations:
            by_person[event.person_id][event.anomaly_type] = event

        created = []
        for person_id, by_type in by_person.items():
            key = (device_id, person_id)
            entry = self.active.get(key)
            if entry is None:
                self.active[key] = ActiveAnomaly(self._new_id(), self._clock(), by_type)
                created.append(key)
            else:
                entry.observations = by_type  # Types come and go under the same UUID.

        # No active type left: forget the event and stop refreshing; the backend lets it degrade.
        for key in [k for k in self.active if k[0] == device_id and k[1] not in by_person]:
            del self.active[key]
        return created

    def drop_device(self, device_id: str) -> None:
        for key in [k for k in self.active if k[0] == device_id]:
            del self.active[key]

    def resolve(self, anomaly_id: str) -> bool:
        """Suppress the event with this id. False if it isn't ours or has already ended."""
        for entry in self.active.values():  # Small registry: a linear scan is enough.
            if entry.anomaly_id == anomaly_id:
                entry.resolved = True
                return True
        return False

    def payload(self, key: tuple) -> dict:
        """Keyword arguments for ZenohTransport.publish_anomaly()."""
        entry = self.active[key]
        types = sorted(entry.observations)
        newest = max((entry.observations[t] for t in types), key=lambda event: event.timestamp)
        confidences = {t: entry.observations[t].confidence for t in types}
        return {
            "anomaly_id": entry.anomaly_id,
            "detected_at": entry.detected_at,
            "source_device_id": key[0],
            "types": types,
            "x": newest.x,
            "y": newest.y,
            "confidence": max(confidences.values()),
            "degrade_sec": compute_degrade_sec(confidences),
        }

    def payloads(self) -> list:
        """Payloads of every unresolved active event, for the periodic refresh."""
        return [self.payload(key) for key, entry in self.active.items() if not entry.resolved]
