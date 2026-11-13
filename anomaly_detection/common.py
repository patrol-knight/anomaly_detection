import math
import statistics
from collections import defaultdict
from dataclasses import dataclass

from temporal.frames import parse_map_frame, to_ns, to_seconds

# Algorithm hyperparameters. Not user-facing config.
STALE_SEC = 5.0
MIN_POSITION_JOINTS = 3  # Finite-XYZ joints needed for a person's map XY; fewer means "position unknown".

STALE_NS = to_ns(STALE_SEC)

# Per-evaluation outcome of one (person, type), recorded for the AI-confirmation state only. It never feeds
# back into a detector. NORMAL needs enough valid data: missing or occluded data is UNKNOWN, not normal.
OUTCOME_ACTIVE = "active"    # the window passed the rule
OUTCOME_NORMAL = "normal"    # evaluated on enough valid data and the rule did not pass
OUTCOME_UNKNOWN = "unknown"  # not judged: too little history, too little valid data, or absent now
NORMAL_MIN_VALID_FRACTION = 0.80  # valid observations needed in the window for a NORMAL outcome


# --- Detector input: one normalized V1.1 frame as the detectors see it ---

@dataclass(frozen=True)
class DetectorPerson:
    """One stable-ID person of a normalized frame."""

    person_id: int
    score: float
    joints: tuple             # 17 x (X, Y, Z, confidence), map frame, metres; XYZ None = missing
    position: tuple | None    # (x, y) map metres from map_xy(), or None when unknown


@dataclass(frozen=True)
class DetectorFrame:
    ts_ns: int                # Normalized grid timestamp (source time)
    persons: tuple


def joint_finite(joint) -> bool:
    """X, Y and Z are all finite numbers. No confidence gating: that is done upstream."""
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in joint[:3])


def map_xy(joints) -> tuple | None:
    """Per-axis median map XY over the finite-XYZ joints; None with fewer than MIN_POSITION_JOINTS."""
    valid = [j for j in joints if joint_finite(j)]
    if len(valid) < MIN_POSITION_JOINTS:
        return None
    return statistics.median(j[0] for j in valid), statistics.median(j[1] for j in valid)


def parse_normalized_frame(raw: dict) -> DetectorFrame:
    """A NormalizedFrameQueue frame (V1.1 schema) -> DetectorFrame. Raises ValueError on a bad frame."""
    frame = parse_map_frame(raw)
    return DetectorFrame(
        ts_ns=frame.ts_ns,
        persons=tuple(DetectorPerson(p.person_id, p.score, p.joints, map_xy(p.joints)) for p in frame.persons),
    )


# --- Detector output ---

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
    """person_id -> [(ts_ns, DetectorPerson), ...], oldest first."""
    tracks = defaultdict(list)
    for frame in frames:
        for person in frame.persons:
            tracks[person.person_id].append((frame.ts_ns, person))
    return tracks


def current_position(track: list, now_ns: int) -> tuple | None:
    """The person's map XY in the frame being evaluated (ts == now_ns), or None if absent or unknown.

    Never falls back to an older observation: a published position is always the current one.
    """
    ts_ns, person = track[-1]
    return person.position if ts_ns == now_ns else None


def update_active(active: dict, person_id: int, event: AnomalyEvent | None) -> bool:
    """active[person_id] holds the latest observation while active; event=None means inactive.
    Debounce: True only on an inactive -> active transition."""
    if event is None:
        active.pop(person_id, None)
        return False
    was_active = person_id in active
    active[person_id] = event
    return not was_active


def apply_decision(active: dict, person_id: int, passed: bool, make) -> AnomalyEvent | None:
    """Window decision -> active state. Returns the event on an inactive -> active transition.

    passed=False clears the person. passed=True needs the current map XY: `make()` returns the event,
    or None when the current frame has no known position. Then nothing changes: a new event waits for
    the next evaluation that has a position (it is not lost), and an active one keeps its last event.
    """
    if not passed:
        update_active(active, person_id, None)
        return None
    event = make()
    if event is None:
        return None
    return event if update_active(active, person_id, event) else None


def window_outcome(passed: bool, valid: int, total: int, present_now: bool) -> str:
    """ACTIVE when the rule passed; NORMAL only with >= NORMAL_MIN_VALID_FRACTION valid data and the person
    present in the evaluated frame; otherwise UNKNOWN."""
    if passed:
        return OUTCOME_ACTIVE
    if present_now and total > 0 and valid >= NORMAL_MIN_VALID_FRACTION * total:
        return OUTCOME_NORMAL
    return OUTCOME_UNKNOWN


def forget_stale(last_seen_ns: dict, now_ns: int) -> list:
    """Drop and return person IDs not seen for longer than STALE_SEC."""
    stale = [pid for pid, ts in last_seen_ns.items() if now_ns - ts > STALE_NS]
    for pid in stale:
        del last_seen_ns[pid]
    return stale
