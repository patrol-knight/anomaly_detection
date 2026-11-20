"""GUI-free scene model for the live 3D view: what to draw, from the pipeline's own data.

Nothing here filters, smooths or re-derives skeletons. Camera poses go through the FOV filter's own
`temporal.fov.camera_pose`, joint validity is the detectors' `joint_finite`, and anomaly identity is
the registry key `(device_id, person_id)`.
"""

import math
from dataclasses import dataclass

import numpy as np

from anomaly_detection.common import joint_finite, map_xy
from temporal import fov

# Display policy. Not user-facing config.
STALE_SEC = 2.0           # Local monotonic time without a processed frame before a device's skeletons go.
CAMERA_ICON_Z_M = 1.2     # Height the camera icon is drawn at. Display only: joints are never moved.
DEFAULT_HALF_SPAN_M = 5.0 # Scene extent around the map origin when no camera or geofence is known.
ARC_STEP_DEG = 3.0        # FOV arc tessellation.


# AI confirmation display policy (monotonic seconds since the AI decision). Not user-facing config.
DENY_SHOW_SEC = 10.0       # a denied type is shown red (blinking) this long, then hidden; suppression continues
CONFIRM_REASON_SEC = 5.0  # a confirm explanation is shown this long; the green marker stays until the event ends
NOTICE_SEC = 5.0          # short notices (ignored late result, publishing stopped, ...)
MAX_AI_ROWS = 8           # status rows in the side panel; the rest is summarised as "+N more"
BLINK_HZ = 4.0
LOST_HINT_SEC = 0.5       # a tracked person not observed for longer is shown as "last seen", held in place
RING_RADIUS_M = {"lying_down": 0.55, "trespassing": 0.80, "loitering": 1.05}  # one ring per type
TYPE_SHORT = {"lying_down": "LYING", "trespassing": "TRESPASS", "loitering": "LOITER"}
STATUS_RGB = {"pending": (0.62, 0.64, 0.68), "confirm": (0.25, 0.90, 0.35), "deny": (1.00, 0.22, 0.22)}

# Camera health display policy. Not user-facing config.
CAMERA_RING_RADIUS_M = 1.6        # around the tower's base; larger than every person ring
CAMERA_RING_RGB = (0.25, 0.90, 0.35)
CAMERA_TITLE = "Camera Unhealthy"


# --- What the main loop hands over (picklable, immutable) ---

@dataclass(frozen=True)
class TypeView:
    """One anomaly type of one person: rule state plus the local AI state (never published)."""

    anomaly_type: str
    rule_active: bool
    published: bool           # in the published `types` right now
    rule_score: float
    combined: float           # pending: rule score; confirm: rule + 0.5 * (1 - rule)
    ai_status: str            # pending | confirm | deny
    stage: str                # pending detail: new, queued, requesting, retry_wait, failed, cancelled, insufficient
    detail: str
    explanation: str
    stage_since: float        # monotonic
    decided_at: float | None  # monotonic
    retry_at: float | None    # monotonic
    tracked: bool = False             # trespassing: pending/confirmed, follows the person without its rule
    observed_at: float | None = None  # monotonic, last valid observation of the person (tracked only)
    expires_at: float | None = None   # monotonic, end of the hold after that observation (tracked only)


@dataclass(frozen=True)
class AnomalyView:
    """One person's anomaly state, copied on the detection thread. One per (device_id, person_id)."""

    device_id: str
    person_id: int
    anomaly_id: str           # "" when nothing is published for this person (e.g. every type denied)
    types: tuple              # sorted anomaly types, as published
    confidences: tuple        # ((type, confidence), ...) in `types` order (published combined scores)
    detected_at: float        # host wall clock (registry clock)
    resolved: bool            # operator resolved: tracked but no longer published
    x: float                  # newest observation, map metres (as published)
    y: float
    degrade_sec: float
    type_views: tuple = ()    # TypeView per rule-active or denied type, sorted by type
    detached: bool = False    # its device session ended: frozen at x, y; never matched to a live skeleton
    suspended: bool = False   # its device's camera is unhealthy: kept and drawn here, not published by AD


@dataclass(frozen=True)
class CameraFaultView:
    """One device's current camera fault (registry copy). Drawn at the tower's map XY while the fault lasts."""

    device_id: str
    anomaly_id: str
    reasons: tuple            # fault flags, camera_health.FLAGS order
    x: float | None           # tower map XY; None until the device reported a pose
    y: float | None
    resolved: bool            # operator resolved: no longer published, still drawn until the camera recovers
    detected_at: float        # host wall clock


def camera_fault_lines(fault: CameraFaultView) -> tuple:
    """(title, reasons) label lines next to the ring, e.g. ('Camera Unhealthy', 'Occluded · Depth degraded')."""
    from anomaly_detection.camera_health import reason_text

    title = CAMERA_TITLE + ("  (Resolved)" if fault.resolved else "")
    return title, reason_text(fault.reasons)


def camera_ring(fault: CameraFaultView, z: float, points: int = 97) -> np.ndarray | None:
    """Closed ring (N, 3) on the ground around the tower, or None without a position."""
    if fault.x is None or fault.y is None:
        return None
    angles = np.linspace(0.0, 2.0 * math.pi, points)
    return np.column_stack([fault.x + CAMERA_RING_RADIUS_M * np.cos(angles),
                            fault.y + CAMERA_RING_RADIUS_M * np.sin(angles), np.full(points, z)])


def type_visible(tv: TypeView, now: float) -> bool:
    """Marker shown? pending/confirm while the rule is active or the type is tracked (until its hold ends);
    deny only DENY_SHOW_SEC after the decision."""
    if tv.ai_status == "deny":
        return tv.decided_at is not None and 0.0 <= now - tv.decided_at <= DENY_SHOW_SEC
    if tv.expires_at is not None and now >= tv.expires_at:
        return False
    return tv.rule_active or tv.tracked


def type_rgb(tv: TypeView, now: float) -> tuple:
    """Status colour; a fresh deny blinks between full and dim red."""
    rgb = STATUS_RGB.get(tv.ai_status, STATUS_RGB["pending"])
    if tv.ai_status == "deny" and tv.decided_at is not None and int((now - tv.decided_at) * BLINK_HZ * 2) % 2:
        return tuple(0.45 * c for c in rgb)
    return rgb


def stage_text(tv: TypeView, now: float) -> str:
    """Short pending hint. These are not AI states: the state stays pending."""
    age = max(0.0, now - tv.stage_since)
    if tv.stage == "new":
        return "submitting"
    if tv.stage == "queued":
        return f"queued {age:.0f} s"
    if tv.stage == "requesting":
        return f"requesting AI review {age:.1f} s"
    if tv.stage == "retry_wait":
        left = max(0.0, (tv.retry_at or now) - now)
        return f"retry in {left:.0f} s ({tv.detail.split(';')[0]})"
    if tv.stage == "insufficient":
        return "insufficient evidence"
    if tv.stage in ("failed", "cancelled"):
        return tv.detail
    return tv.detail or tv.stage


def track_text(tv: TypeView, now: float) -> str:
    """Hint for a tracked type whose rule is no longer active: following, or held at the last position."""
    if not tv.tracked or tv.rule_active or tv.observed_at is None:
        return ""
    age = max(0.0, now - tv.observed_at)
    if age <= LOST_HINT_SEC:
        return "following the person outside the zone"
    left = max(0.0, (tv.expires_at or now) - now)
    return f"last seen {age:.0f} s ago, held at that position, clears in {left:.0f} s"


def ai_rows(anomalies, notices, now: float) -> tuple:
    """(rows, hidden): the side panel's AI status rows, newest decisions first, at most MAX_AI_ROWS.

    Row: (device_id, person_id, anomaly_type, status, hint, explanation or "", rgb). Explanations follow the
    display windows: confirm CONFIRM_REASON_SEC, deny DENY_SHOW_SEC; an insufficient-evidence note stays while
    pending. Notices are shown NOTICE_SEC.
    """
    rows = []
    for a in anomalies:
        for tv in a.type_views:
            if tv.ai_status == "deny" and tv.rule_active and not type_visible(tv, now):
                # Red marker and reason are gone after DENY_SHOW_SEC; a grey line shows the suppression lasts.
                rows.append((-(tv.decided_at or 0.0), (a.device_id, a.person_id, tv.anomaly_type, "suppressed",
                                                        "denied earlier; rule still true; not published, no new "
                                                        "request", "", (0.55, 0.57, 0.62))))
                continue
            if not type_visible(tv, now):
                continue
            since = now - (tv.decided_at if tv.decided_at is not None else tv.stage_since)
            if tv.ai_status == "confirm":
                hint, reason = "published (same id)" if tv.published else "", tv.explanation if since <= CONFIRM_REASON_SEC else ""
            elif tv.ai_status == "deny":
                hint, reason = "removed from published types", tv.explanation
            else:
                hint, reason = stage_text(tv, now), tv.explanation if tv.stage == "insufficient" else ""
            hint = "; ".join(h for h in (hint, track_text(tv, now)) if h)
            order = -(tv.decided_at if tv.decided_at is not None else tv.stage_since)
            rows.append((order, (a.device_id, a.person_id, tv.anomaly_type, tv.ai_status, hint, reason,
                                 STATUS_RGB.get(tv.ai_status, STATUS_RGB["pending"]))))  # text never blinks
    for at, device_id, person_id, anomaly_type, text in notices:
        if 0.0 <= now - at <= NOTICE_SEC:
            rows.append((-at, (device_id, person_id, anomaly_type, "notice", text, "", (0.75, 0.75, 0.80))))
    rows.sort(key=lambda r: r[0])
    shown = tuple(r for _, r in rows[:MAX_AI_ROWS])
    return shown, max(0, len(rows) - MAX_AI_ROWS)


@dataclass(frozen=True)
class FrameEntry:
    """The latest processed frame of one device and when (local monotonic clock) it was handed over."""

    frame: dict
    received: float
    seq: int


# --- Cameras and FOV ---

@dataclass(frozen=True)
class CameraView:
    device_id: str
    x: float
    y: float
    yaw: float        # radians, counter-clockwise from map +X (the FOV filter's convention)
    fov_deg: float
    fov_range_m: float


def camera_view(device_id: str, state, fov_deg: float, fov_range_m: float) -> tuple:
    """(CameraView, None) from a device-state dict, or (None, reason). Same validation as the FOV filter."""
    if state is None:
        return None, "no device state received"
    pose, reason = fov.camera_pose(device_id, state)
    if pose is None:
        return None, reason
    return CameraView(device_id, pose[0], pose[1], pose[2], fov_deg, fov_range_m), None


def full_circle(camera: CameraView) -> bool:
    return camera.fov_deg >= 360.0 - 1e-9


def sector_arc(camera: CameraView) -> np.ndarray:
    """(N, 2) map XY along the outer arc, from yaw - fov/2 counter-clockwise to yaw + fov/2."""
    half = math.radians(camera.fov_deg) / 2.0
    steps = max(2, math.ceil(camera.fov_deg / ARC_STEP_DEG))
    angles = camera.yaw + np.linspace(-half, half, steps + 1)
    return np.column_stack([camera.x + camera.fov_range_m * np.cos(angles),
                            camera.y + camera.fov_range_m * np.sin(angles)])


def sector_mesh(camera: CameraView, z: float) -> tuple:
    """(vertexes (N+1, 3), faces (N, 3)): a triangle fan from the camera XY over the arc."""
    arc = sector_arc(camera)
    vertexes = np.vstack([[camera.x, camera.y, z], np.column_stack([arc, np.full(len(arc), z)])])
    faces = np.array([[0, i, i + 1] for i in range(1, len(arc))], dtype=np.int32)
    return vertexes, faces


def sector_outline(camera: CameraView, z: float) -> np.ndarray:
    """Line strip: radial edge, outer arc, radial edge (just the arc for a 360 deg FOV)."""
    arc = sector_arc(camera)
    arc = np.column_stack([arc, np.full(len(arc), z)])
    if full_circle(camera):
        return arc
    apex = np.array([[camera.x, camera.y, z]])
    return np.vstack([apex, arc, apex])


def camera_icon(camera: CameraView, z: float = CAMERA_ICON_Z_M) -> tuple:
    """(square (5, 3), triangle (4, 3)) closed line strips: a body square plus a lens triangle that
    opens towards the yaw direction, in the horizontal plane at height z."""
    c, s = math.cos(camera.yaw), math.sin(camera.yaw)

    def place(local):
        return np.array([[camera.x + u * c - v * s, camera.y + u * s + v * c, z] for u, v in local])

    half = 0.25
    square = place([(-half, -half), (half, -half), (half, half), (-half, half), (-half, -half)])
    triangle = place([(half, 0.0), (half + 0.4, -0.25), (half + 0.4, 0.25), (half, 0.0)])
    return square, triangle


# --- Geofences ---

def _signed_area(polygon) -> float:
    return 0.5 * sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]))


def triangulate(polygon) -> list:
    """Ear clipping for a simple polygon (either winding). [] if it cannot be triangulated."""
    points = [tuple(p) for p in polygon]
    if len(points) < 3 or abs(_signed_area(points)) < 1e-12:
        return []
    order = list(range(len(points)))
    if _signed_area(points) < 0:
        order.reverse()

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def inside(p, a, b, c):
        return cross(a, b, p) >= 0 and cross(b, c, p) >= 0 and cross(c, a, p) >= 0

    triangles = []
    while len(order) > 3:
        for k in range(len(order)):
            i, j, l = order[k - 1], order[k], order[(k + 1) % len(order)]
            a, b, c = points[i], points[j], points[l]
            if cross(a, b, c) <= 1e-12:
                continue  # reflex or degenerate corner
            if any(inside(points[m], a, b, c) for m in order if m not in (i, j, l)):
                continue
            triangles.append((i, j, l))
            order.pop(k)
            break
        else:
            return []  # self-intersecting: outline only
    triangles.append(tuple(order))
    return triangles


# --- Scene extent ---

def scene_bounds(cameras, zones: dict) -> tuple:
    """(xmin, xmax, ymin, ymax) covering the map origin, every drawn FOV sector and every geofence.
    Skeletons are deliberately not included, so people never move the view."""
    xs, ys = [0.0], [0.0]
    for camera in cameras:
        arc = sector_arc(camera)
        xs += [camera.x, *arc[:, 0]]
        ys += [camera.y, *arc[:, 1]]
        if full_circle(camera) or camera.fov_deg > 180.0:
            # The arc misses the sector's extreme points on the far side; the full disk box is safe.
            xs += [camera.x - camera.fov_range_m, camera.x + camera.fov_range_m]
            ys += [camera.y - camera.fov_range_m, camera.y + camera.fov_range_m]
    for polygon in zones.values():
        xs += [p[0] for p in polygon]
        ys += [p[1] for p in polygon]
    if len(xs) == 1:
        h = DEFAULT_HALF_SPAN_M
        return -h, h, -h, h
    return min(xs), max(xs), min(ys), max(ys)


def contains(outer: tuple, inner: tuple, tol: float = 1e-6) -> bool:
    return (outer[0] <= inner[0] + tol and outer[1] >= inner[1] - tol
            and outer[2] <= inner[2] + tol and outer[3] >= inner[3] - tol)


# --- Skeletons ---

def device_persons(entry: FrameEntry | None, now: float, stale_sec: float = STALE_SEC) -> tuple:
    """(persons to draw, status, stale). An empty frame clears at once; a silent device clears after stale_sec."""
    if entry is None:
        return [], "waiting for processed frames", False
    age = now - entry.received
    if age > stale_sec:
        return [], f"stale: no processed frame for {age:.1f} s", True
    persons = entry.frame.get("persons") or []
    return persons, f"{len(persons)} person(s), frame {entry.frame.get('frame_index')}", False


def person_geometry(person: dict) -> tuple:
    """(joints (M, 3), bone segments (2E, 3), label anchor (3,) or None, ground XY or None).

    Only joints with finite X, Y, Z are drawn; a connection is drawn only when both ends are drawn.
    Connections are the payload's own topology (`persons[].connections`, the fixed COCO-19 edges).
    """
    joints = person.get("joints") or []
    valid = [isinstance(j, (list, tuple)) and len(j) >= 3 and joint_finite(j) for j in joints]
    points = np.array([joints[i][:3] for i, ok in enumerate(valid) if ok], dtype=float).reshape(-1, 3)
    segments = []
    for edge in person.get("connections") or []:
        if len(edge) != 2:
            continue
        a, b = edge
        if 0 <= a < len(joints) and 0 <= b < len(joints) and valid[a] and valid[b]:
            segments += [joints[a][:3], joints[b][:3]]
    segments = np.array(segments, dtype=float).reshape(-1, 3)
    anchor = None
    if len(points):
        top = points[np.argmax(points[:, 2])]
        anchor = np.array([top[0], top[1], top[2] + 0.25])
    ground = map_xy(joints) if all(isinstance(j, (list, tuple)) and len(j) >= 3 for j in joints) else None
    return points, segments, anchor, ground


def anomaly_index(anomalies) -> dict:
    """(device_id, person_id) -> AnomalyView: the registry's own identity, never person_id alone. Detached
    views belong to an ended device session, so they are never matched to a live skeleton."""
    return {(a.device_id, a.person_id): a for a in anomalies if not a.detached}


# --- Stable person colours ---

PERSON_PALETTE = (  # RGB 0..1; no red/orange (anomalies, geofences) and no FOV blue.
    (0.30, 0.85, 0.40), (0.95, 0.85, 0.25), (0.80, 0.45, 0.95), (0.25, 0.85, 0.85), (0.65, 0.95, 0.30),
    (0.95, 0.55, 0.80), (0.95, 0.95, 0.95), (0.80, 0.65, 0.45), (0.45, 0.95, 0.70), (0.70, 0.70, 1.00),
)


class ColourAllocator:
    """Gives each (device_id, person_id) a colour on first sight and keeps it for the session,
    preferring the colour least used by the people currently on screen."""

    def __init__(self, palette=PERSON_PALETTE, max_remembered: int = 4096) -> None:
        self._palette = palette
        self._assigned: dict = {}
        self._max = max_remembered

    def colour(self, key, visible_keys=()) -> tuple:
        index = self._assigned.get(key)
        if index is None:
            used = [self._assigned[k] for k in visible_keys if k in self._assigned and k != key]
            counts = [used.count(i) for i in range(len(self._palette))]
            index = counts.index(min(counts))
            if len(self._assigned) >= self._max:
                self._assigned.pop(next(iter(self._assigned)))
            self._assigned[key] = index
        return self._palette[index]
