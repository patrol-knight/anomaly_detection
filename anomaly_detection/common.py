from collections import defaultdict
from dataclasses import dataclass

from temporal.frames import to_ns, to_seconds

# Algorithm hyperparameters. Not user-facing config.
STALE_SEC = 5.0

STALE_NS = to_ns(STALE_SEC)


@dataclass(frozen=True)
class AnomalyEvent:
    """One detector's latest observation of one active anomaly type for one person."""

    anomaly_type: str
    device_id: str
    person_id: int
    timestamp: float  # Source epoch seconds, same convention as skeleton frames.
    x: float
    y: float
    confidence: float


def make_event(anomaly_type: str, device_id: str, person_id: int, ts_ns: int, position, ratio: float) -> AnomalyEvent:
    return AnomalyEvent(anomaly_type, device_id, person_id, to_seconds(ts_ns), position[0], position[1], ratio)


def tracks_by_person(frames) -> dict:
    """person_id -> [(ts_ns, Person), ...], oldest first."""
    tracks = defaultdict(list)
    for frame in frames:
        for person in frame.persons:
            tracks[person.person_id].append((frame.ts_ns, person))
    return tracks


def vote_ratio(track: list, vote) -> float | None:
    """Positive / valid votes. vote(person) returns True, False, or None for an invalid observation."""
    votes = [v for v in (vote(person) for _, person in track) if v is not None]
    return sum(votes) / len(votes) if votes else None


def update_active(active: dict, person_id: int, event: AnomalyEvent | None) -> bool:
    """active[person_id] holds the latest observation while active; event=None means inactive.
    Debounce: True only on an inactive -> active transition."""
    if event is None:
        active.pop(person_id, None)
        return False
    was_active = person_id in active
    active[person_id] = event
    return not was_active


def forget_stale(last_seen_ns: dict, now_ns: int) -> list:
    """Drop and return person IDs not seen for longer than STALE_SEC."""
    stale = [pid for pid, ts in last_seen_ns.items() if now_ns - ts > STALE_NS]
    for pid in stale:
        del last_seen_ns[pid]
    return stale
