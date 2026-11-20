import math

from temporal.frames import to_ns

from .common import (
    OUTCOME_UNKNOWN, AnomalyEvent, apply_decision, current_position, forget_stale, joint_finite, make_event,
    tracks_by_person, window_outcome,
)

# Algorithm hyperparameters. Not user-facing config.
EVAL_HZ = 5.0
WINDOW_SEC = 2.0
RATIO_THRESHOLD = 0.80
MAX_TORSO_ELEVATION_DEG = 30.0  # Torso angle above the map XY plane: 0 = horizontal, 90 = upright.
MIN_STOOP_DROP_M = 0.10         # Stoop: shoulders AND knees both at least this far below the hips.
DEGENERATE_TORSO_M = 1e-9       # A shorter hip -> shoulder vector has no direction.

WINDOW_NS = to_ns(WINDOW_SEC)
ANOMALY_TYPE = "lying_down"

# COCO joint indices.
LEFT_SHOULDER, RIGHT_SHOULDER, LEFT_HIP, RIGHT_HIP, LEFT_KNEE, RIGHT_KNEE = 5, 6, 11, 12, 13, 14


def _midpoint(a, b) -> tuple | None:
    if not (joint_finite(a) and joint_finite(b)):
        return None
    return tuple((a[k] + b[k]) / 2.0 for k in range(3))


def _knee_z(person) -> float | None:
    """Mean Z of the valid knees (one valid knee is enough), or None."""
    knees = [person.joints[i][2] for i in (LEFT_KNEE, RIGHT_KNEE) if joint_finite(person.joints[i])]
    return sum(knees) / len(knees) if knees else None


def torso_elevation_deg(person) -> float | None:
    """alpha = atan2(|v_z|, hypot(v_x, v_y)), v = shoulder midpoint - hip midpoint (map Z up).

    None without both shoulders and both hips, or for a zero-length torso.
    """
    shoulders = _midpoint(person.joints[LEFT_SHOULDER], person.joints[RIGHT_SHOULDER])
    hips = _midpoint(person.joints[LEFT_HIP], person.joints[RIGHT_HIP])
    if shoulders is None or hips is None:
        return None
    vx, vy, vz = (s - h for s, h in zip(shoulders, hips))
    horizontal = math.hypot(vx, vy)
    if math.hypot(horizontal, vz) <= DEGENERATE_TORSO_M:
        return None
    return math.degrees(math.atan2(abs(vz), horizontal))


def is_stooping(person) -> bool:
    """Shoulder midpoint and knee height both at least MIN_STOOP_DROP_M below the hip midpoint.

    Callers must have checked that both shoulders, both hips and at least one knee are valid.
    """
    shoulder_z = _midpoint(person.joints[LEFT_SHOULDER], person.joints[RIGHT_SHOULDER])[2]
    hip_z = _midpoint(person.joints[LEFT_HIP], person.joints[RIGHT_HIP])[2]
    return hip_z - shoulder_z >= MIN_STOOP_DROP_M and hip_z - _knee_z(person) >= MIN_STOOP_DROP_M


def is_lying(person) -> bool | None:
    """Per-frame vote. None = required joints missing (or degenerate torso): never positive, and the
    frame still counts in the window's denominator."""
    angle = torso_elevation_deg(person)
    if angle is None or _knee_z(person) is None:
        return None
    return angle <= MAX_TORSO_ELEVATION_DEG and not is_stooping(person)


class LyingDownDetector(object):
    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.active: dict[int, AnomalyEvent] = {}  # person_id -> latest active observation
        self._first_seen_ns: dict[int, int] = {}
        self._last_seen_ns: dict[int, int] = {}
        # person_id -> (ts_ns, OUTCOME_*) of its latest evaluation; read-only for AI confirmation.
        self.last_outcome: dict[int, tuple] = {}

    def detect(self, history, now_ns: int) -> list:
        """Evaluate the last WINDOW_SEC of the shared history (read-only) at source time now_ns."""
        events = []
        for person_id, track in tracks_by_person(history.snapshot(now_ns - WINDOW_NS, now_ns)).items():
            self._last_seen_ns[person_id] = track[-1][0]
            if now_ns - self._first_seen_ns.setdefault(person_id, track[0][0]) < WINDOW_NS:
                self.last_outcome[person_id] = (now_ns, OUTCOME_UNKNOWN)
                continue  # Not confirmed until a full WINDOW_SEC of history exists.
            votes = [is_lying(person) for _, person in track]
            if all(v is None for v in votes):
                self.last_outcome[person_id] = (now_ns, OUTCOME_UNKNOWN)
                continue  # No frame with the required joints: keep the current state.
            ratio = sum(v is True for v in votes) / len(votes)  # Missing-joint frames stay in the denominator.
            valid = sum(v is not None for v in votes)
            self.last_outcome[person_id] = (now_ns, window_outcome(
                ratio >= RATIO_THRESHOLD, valid, len(votes), track[-1][0] == now_ns))
            event = apply_decision(
                self.active, person_id, ratio >= RATIO_THRESHOLD,
                lambda: self._event(person_id, track, now_ns, ratio),
            )
            if event is not None:
                events.append(event)

        for person_id in forget_stale(self._last_seen_ns, now_ns):
            self.active.pop(person_id, None)
            self._first_seen_ns.pop(person_id, None)
            self.last_outcome.pop(person_id, None)
        return events

    def _event(self, person_id: int, track: list, now_ns: int, ratio: float) -> AnomalyEvent | None:
        position = current_position(track, now_ns)
        return None if position is None else make_event(ANOMALY_TYPE, self.device_id, person_id, now_ns, position, ratio)
