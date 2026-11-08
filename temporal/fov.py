"""V1.2 person FOV filter: a per-frame keep-mask between ID stabilization and interpolation.

The device pose is used as the camera pose (static IoT towers, zero camera extrinsic). Every
problem with the device state makes the caller skip filtering for that frame (fail-open).
"""

import logging
import math
import time

from .track_stabilization import representative_xy

logger = logging.getLogger(__name__)

# Algorithm hyperparameters. Not user-facing config.
# Absorbs float rounding at the inclusive boundaries (exactly fov_range_m, exactly +-fov_deg/2)
# without widening the FOV in any meaningful way.
RANGE_TOLERANCE_M = 1e-9
ANGLE_TOLERANCE_RAD = 1e-9
# While the same skip reason persists, repeat the warning at most this often (wall clock).
WARNING_REPEAT_SEC = 10.0


def _finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def camera_pose(device_id: str, state) -> tuple[tuple | None, str | None]:
    """((x, y, yaw), None) from a transport device-state dict, or (None, reason) to skip filtering."""
    if state is None:
        return None, "device state unavailable"
    if not isinstance(state, dict):
        return None, f"malformed device state ({type(state).__name__})"
    if state.get("device_id") != device_id:
        return None, f"device id mismatch (state is for {state.get('device_id')!r})"
    pose = state.get("pose")
    if pose is None:
        return None, "device pose missing"
    if not isinstance(pose, dict):
        return None, f"malformed device pose ({type(pose).__name__})"
    if pose.get("frame_id") != "map":
        return None, f"invalid frame_id {pose.get('frame_id')!r}"
    for name in ("x", "y", "yaw"):
        if not _finite_number(pose.get(name)):
            return None, f"invalid {name}"
    return (float(pose["x"]), float(pose["y"]), float(pose["yaw"])), None


def in_fov(xy: tuple, pose: tuple, fov_deg: float, fov_range_m: float) -> bool:
    """2D sector test in the map XY plane; both boundaries are inclusive."""
    (px, py), (cx, cy, yaw) = xy, pose
    dx, dy = px - cx, py - cy
    distance = math.hypot(dx, dy)
    if distance > fov_range_m + RANGE_TOLERANCE_M:
        return False
    if distance <= RANGE_TOLERANCE_M:
        return True  # The sector's apex: no bearing (atan2(0, 0) would compare 0 rad against the yaw).
    bearing = math.atan2(dy, dx)
    angle_diff = math.atan2(math.sin(bearing - yaw), math.cos(bearing - yaw))  # wrapped to [-pi, pi]
    return abs(angle_diff) <= math.radians(fov_deg / 2.0) + ANGLE_TOLERANCE_RAD


def keep_mask(persons, pose: tuple, fov_deg: float, fov_range_m: float) -> tuple:
    """One bool per person, in `persons` order. A person without a valid joint is kept (V1.1 decides)."""
    mask = []
    for person in persons:
        xy = representative_xy(person)
        mask.append(True if xy is None else in_fov(xy, pose, fov_deg, fov_range_m))
    return tuple(mask)


class SkipWarnings:
    """One device's 'FOV filter skipped' warnings: logged when the reason changes, then at most once
    per WARNING_REPEAT_SEC with the number of frames skipped in between."""

    def __init__(self, device_id: str, clock=time.monotonic) -> None:
        self.device_id = device_id
        self._clock = clock
        self._reason: str | None = None
        self._last_logged = 0.0
        self._suppressed = 0

    def skipped(self, reason: str) -> None:
        now = self._clock()
        changed = reason != self._reason
        if changed or now - self._last_logged >= WARNING_REPEAT_SEC:
            extra = "" if changed or not self._suppressed else (
                f" ({self._suppressed} more frame(s) skipped for this reason since the last warning)")
            logger.warning("FOV filter skipped for %s: %s%s", self.device_id, reason, extra)
            self._reason, self._last_logged, self._suppressed = reason, now, 0
        else:
            self._suppressed += 1

    def applied(self) -> None:
        if self._reason is not None:
            logger.info("FOV filter resumed for %s", self.device_id)
        self._reason, self._suppressed = None, 0
