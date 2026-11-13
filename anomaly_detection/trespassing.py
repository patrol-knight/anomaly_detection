import math

from temporal.frames import to_ns

from .common import (
    OUTCOME_UNKNOWN, AnomalyEvent, apply_decision, current_position, forget_stale, make_event, tracks_by_person,
    window_outcome,
)

# Algorithm hyperparameters. Not user-facing config.
EVAL_HZ = 5.0
WINDOW_SEC = 2.0
RATIO_THRESHOLD = 0.80

WINDOW_NS = to_ns(WINDOW_SEC)
ANOMALY_TYPE = "trespassing"
WORLD_FRAME_ID = "map"       # Person positions are map-frame XY.
BOUNDARY_TOLERANCE_M = 1e-9  # Points on an edge or vertex count as inside.


def parse_restricted_zones(config: dict | None) -> dict:
    """{zone_id: [(x, y), ...]} from the geofences.yaml `restricted_zones` mapping."""
    zones = {}
    for zone_id, zone in ((config or {}).get("restricted_zones") or {}).items():
        frame_id = zone.get("frame_id", WORLD_FRAME_ID)
        if frame_id != WORLD_FRAME_ID:
            raise ValueError(f"zone {zone_id!r}: frame_id must be {WORLD_FRAME_ID!r}, got {frame_id!r}")
        polygon = [(float(x), float(y)) for x, y in zone["polygon"]]
        if len(polygon) < 3 or not all(math.isfinite(v) for vertex in polygon for v in vertex):
            raise ValueError(f"zone {zone_id!r}: polygon needs at least 3 finite [x, y] vertices")
        zones[str(zone_id)] = polygon
    return zones


def _on_segment(px: float, py: float, a, b) -> bool:
    (x1, y1), (x2, y2) = a, b
    cross = (x2 - x1) * (py - y1) - (y2 - y1) * (px - x1)
    tol = BOUNDARY_TOLERANCE_M
    return (
        abs(cross) <= tol * math.hypot(x2 - x1, y2 - y1)  # Perpendicular distance <= tol.
        and min(x1, x2) - tol <= px <= max(x1, x2) + tol
        and min(y1, y2) - tol <= py <= max(y1, y2) + tol
    )


def point_in_polygon(x: float, y: float, polygon) -> bool:
    """Even-odd ray casting; the boundary counts as inside."""
    inside = False
    for a, b in zip(polygon, polygon[1:] + polygon[:1]):
        if _on_segment(x, y, a, b):
            return True
        (x1, y1), (x2, y2) = a, b
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


class TrespassingDetector(object):
    def __init__(self, device_id: str, zones: dict, target_fps: int) -> None:
        if not isinstance(target_fps, int) or isinstance(target_fps, bool) or target_fps <= 0:
            raise ValueError(f"target_fps must be a positive int, got {target_fps!r}")
        self.device_id = device_id
        self.zones = zones
        # Grid cells in one window (now - WINDOW_SEC, now] of the normalized stream: 40 at 20 FPS.
        self.window_cells = round(WINDOW_SEC * target_fps)
        self.active: dict[int, AnomalyEvent] = {}  # person_id -> latest active observation
        self._first_seen_ns: dict[int, int] = {}
        self._last_seen_ns: dict[int, int] = {}
        # person_id -> (ts_ns, OUTCOME_*) of its latest evaluation; read-only for AI confirmation.
        self.last_outcome: dict[int, tuple] = {}

    def in_restricted_zone(self, person) -> bool | None:
        """Inside any zone; None when the person's map XY is unknown."""
        if person.position is None:
            return None
        x, y = person.position
        return any(point_in_polygon(x, y, p) for p in self.zones.values())

    def detect(self, history, now_ns: int) -> list:
        """Evaluate the last WINDOW_SEC of the shared history (read-only) at source time now_ns."""
        events = []
        for person_id, track in tracks_by_person(history.snapshot(now_ns - WINDOW_NS, now_ns)).items():
            self._last_seen_ns[person_id] = track[-1][0]
            if now_ns - self._first_seen_ns.setdefault(person_id, track[0][0]) < WINDOW_NS:
                self.last_outcome[person_id] = (now_ns, OUTCOME_UNKNOWN)
                continue  # Not confirmed until a full WINDOW_SEC of history exists.
            # One vote per grid cell of (now - WINDOW, now]; absent or unknown cells are never positive.
            votes = [self.in_restricted_zone(person) for ts_ns, person in track if ts_ns > now_ns - WINDOW_NS]
            if all(v is None for v in votes):
                self.last_outcome[person_id] = (now_ns, OUTCOME_UNKNOWN)
                continue  # Position unknown for the whole window: no new alarm, and no evidence of leaving.
            ratio = min(sum(v is True for v in votes), self.window_cells) / self.window_cells
            valid = min(sum(v is not None for v in votes), self.window_cells)  # absent cells are not valid
            self.last_outcome[person_id] = (now_ns, window_outcome(
                ratio >= RATIO_THRESHOLD, valid, self.window_cells, track[-1][0] == now_ns))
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
