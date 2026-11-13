import math
from collections import deque

from temporal.frames import to_ns

from .common import (
    OUTCOME_ACTIVE, OUTCOME_NORMAL, OUTCOME_UNKNOWN, AnomalyEvent, apply_decision, forget_stale, make_event,
    tracks_by_person,
)

# Algorithm hyperparameters. Not user-facing config.
EVAL_HZ = 1.0
HISTORY_SEC = 30.0
RADIUS_M = 2.0
RATIO_THRESHOLD = 0.80

EVAL_PERIOD_NS = to_ns(1.0 / EVAL_HZ)
HISTORY_NS = to_ns(HISTORY_SEC)
ANOMALY_TYPE = "loitering"


class LoiteringDetector(object):
    """Keeps only (ts_ns, x, y) samples per person, never full frames."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.active: dict[int, AnomalyEvent] = {}  # person_id -> latest active observation
        self._samples: dict[int, deque] = {}
        self._first_seen_ns: dict[int, int] = {}
        self._last_seen_ns: dict[int, int] = {}
        # person_id -> (ts_ns, OUTCOME_*) of its latest evaluation; read-only for AI confirmation.
        self.last_outcome: dict[int, tuple] = {}

    def _store_latest_samples(self, history, now_ns: int) -> None:
        for person_id, track in tracks_by_person(history.snapshot(now_ns - EVAL_PERIOD_NS, now_ns)).items():
            ts_ns, person = track[-1]
            if person.position is None:
                continue  # Unknown map XY: no sample, so no made-up distance.
            samples = self._samples.setdefault(person_id, deque())
            if not samples or ts_ns > samples[-1][0]:
                samples.append((ts_ns, person.position[0], person.position[1]))
            self._first_seen_ns.setdefault(person_id, ts_ns)
            self._last_seen_ns[person_id] = ts_ns

    def _forget(self, person_id: int) -> None:
        self.active.pop(person_id, None)
        self._samples.pop(person_id, None)
        self._first_seen_ns.pop(person_id, None)
        self.last_outcome.pop(person_id, None)

    def detect(self, history, now_ns: int) -> list:
        """Store each person's latest TXY sample, then evaluate the last HISTORY_SEC of samples."""
        self._store_latest_samples(history, now_ns)
        for person_id in forget_stale(self._last_seen_ns, now_ns):
            self._forget(person_id)

        events = []
        for person_id, samples in self._samples.items():
            while samples and samples[0][0] < now_ns - HISTORY_NS:
                samples.popleft()
            # A just-seen person would trivially "stay" near its own anchor; judge full windows only.
            if not samples or now_ns - self._first_seen_ns[person_id] < HISTORY_NS:
                self.last_outcome[person_id] = (now_ns, OUTCOME_UNKNOWN)
                continue
            _, anchor_x, anchor_y = samples[0]
            ratio = sum(math.dist((x, y), (anchor_x, anchor_y)) <= RADIUS_M for _, x, y in samples) / len(samples)
            # NORMAL needs this evaluation's own sample (current XY known); an older sample is not evidence.
            self.last_outcome[person_id] = (now_ns, OUTCOME_ACTIVE if ratio >= RATIO_THRESHOLD
                                            else OUTCOME_NORMAL if samples[-1][0] == now_ns else OUTCOME_UNKNOWN)
            event = apply_decision(
                self.active, person_id, ratio >= RATIO_THRESHOLD,
                lambda: self._event(person_id, samples, now_ns, ratio),
            )
            if event is not None:
                events.append(event)
        return events

    def _event(self, person_id: int, samples: deque, now_ns: int, ratio: float) -> AnomalyEvent | None:
        ts_ns, x, y = samples[-1]
        if ts_ns != now_ns:
            return None  # No position in the current frame: never publish an older sample as current.
        return make_event(ANOMALY_TYPE, self.device_id, person_id, ts_ns, (x, y), ratio)
