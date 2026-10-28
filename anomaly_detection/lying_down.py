import math

from temporal.frames import to_ns

from .common import AnomalyEvent, forget_stale, make_event, tracks_by_person, update_active, vote_ratio

# Algorithm hyperparameters. Not user-facing config.
EVAL_HZ = 5.0
WINDOW_SEC = 2.0
RATIO_THRESHOLD = 0.80
MIN_BBOX_ASPECT = 1.2       # bbox width / height
MIN_TORSO_ANGLE_DEG = 60.0  # From vertical: 0 = upright, 90 = horizontal.

WINDOW_NS = to_ns(WINDOW_SEC)
ANOMALY_TYPE = "lying_down"

# COCO joint indices.
LEFT_SHOULDER, RIGHT_SHOULDER, LEFT_HIP, RIGHT_HIP = 5, 6, 11, 12


def _midpoint(a, b) -> tuple | None:
    # Normalized joints are [None, None, 0.0] when invalid.
    if None in (a[0], a[1], b[0], b[1]):
        return None
    return (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0


def torso_angle_deg(person) -> float | None:
    """Angle of the hip->shoulder midpoint vector from image vertical, or None without valid joints."""
    shoulders = _midpoint(person.joints[LEFT_SHOULDER], person.joints[RIGHT_SHOULDER])
    hips = _midpoint(person.joints[LEFT_HIP], person.joints[RIGHT_HIP])
    if shoulders is None or hips is None or shoulders == hips:
        return None
    return math.degrees(math.atan2(abs(shoulders[0] - hips[0]), abs(shoulders[1] - hips[1])))


def is_lying(person) -> bool | None:
    """Per-frame vote. None means the observation is invalid and must not count either way."""
    angle = torso_angle_deg(person)
    _, _, width, height = person.bbox
    if angle is None or height <= 0:
        return None
    return width / height > MIN_BBOX_ASPECT and angle > MIN_TORSO_ANGLE_DEG


class LyingDownDetector(object):
    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.active: dict[int, AnomalyEvent] = {}  # person_id -> latest active observation
        self._first_seen_ns: dict[int, int] = {}
        self._last_seen_ns: dict[int, int] = {}

    def detect(self, history, now_ns: int) -> list:
        """Evaluate the last WINDOW_SEC of the shared history (read-only) at source time now_ns."""
        events = []
        for person_id, track in tracks_by_person(history.snapshot(now_ns - WINDOW_NS, now_ns)).items():
            self._last_seen_ns[person_id] = track[-1][0]
            if now_ns - self._first_seen_ns.setdefault(person_id, track[0][0]) < WINDOW_NS:
                continue  # Not confirmed until a full WINDOW_SEC of history exists.
            ratio = vote_ratio(track, is_lying)
            if ratio is None:
                continue  # No valid observation: keep the current state.
            ts_ns, person = track[-1]
            event = make_event(ANOMALY_TYPE, self.device_id, person_id, ts_ns, person.position, ratio)
            if update_active(self.active, person_id, event if ratio >= RATIO_THRESHOLD else None):
                events.append(event)

        for person_id in forget_stale(self._last_seen_ns, now_ns):
            self.active.pop(person_id, None)
            self._first_seen_ns.pop(person_id, None)
        return events
