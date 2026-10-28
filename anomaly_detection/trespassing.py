import math

from temporal.frames import to_ns

from .common import AnomalyEvent, forget_stale, make_event, tracks_by_person, update_active, vote_ratio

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
    def __init__(self, device_id: str, zones: dict) -> None:
        self.device_id = device_id
        self.zones = zones
        self.active: dict[int, AnomalyEvent] = {}  # person_id -> latest active observation
        self._first_seen_ns: dict[int, int] = {}
        self._last_seen_ns: dict[int, int] = {}

    def in_restricted_zone(self, person) -> bool:
        return any(point_in_polygon(person.position[0], person.position[1], p) for p in self.zones.values())

    def detect(self, history, now_ns: int) -> list:
        """Evaluate the last WINDOW_SEC of the shared history (read-only) at source time now_ns."""
        events = []
        for person_id, track in tracks_by_person(history.snapshot(now_ns - WINDOW_NS, now_ns)).items():
            self._last_seen_ns[person_id] = track[-1][0]
            if now_ns - self._first_seen_ns.setdefault(person_id, track[0][0]) < WINDOW_NS:
                continue  # Not confirmed until a full WINDOW_SEC of history exists.
            ratio = vote_ratio(track, self.in_restricted_zone)
            ts_ns, person = track[-1]
            event = make_event(ANOMALY_TYPE, self.device_id, person_id, ts_ns, person.position, ratio)
            if update_active(self.active, person_id, event if ratio >= RATIO_THRESHOLD else None):
                events.append(event)

        for person_id in forget_stale(self._last_seen_ns, now_ns):
            self.active.pop(person_id, None)
            self._first_seen_ns.pop(person_id, None)
        return events
