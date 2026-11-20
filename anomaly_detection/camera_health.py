"""Device-level camera health from `devices/{id}/state` (`status.camera_health`, CameraHealthStatus).

The edge monitor on the tower makes the diagnosis; this module only reads it. Each incoming state is
evaluated on its own, in order:

- `camera_health` absent or null                -> skip
- `has_sufficient_samples` false                -> skip (the other three flags are not read)
- otherwise: unhealthy  <=>  occluded OR overexposed OR depth_degraded

A skip changes nothing: it cannot create, clear or alter a fault. Pure functions, no I/O.
"""

import math

CAMERA_UNHEALTHY = "camera_unhealthy"   # the single public anomaly type; the reasons stay local
FLAGS = ("occluded", "overexposed", "depth_degraded")
REASON_LABELS = {"occluded": "Occluded", "overexposed": "Overexposed", "depth_degraded": "Depth degraded"}

# Publication policy of the device-level event. Not user-facing config.
REFRESH_HZ = 4.0      # wall clock, while the fault is unresolved (device states arrive at 2 Hz)
DEGRADE_SEC = 0.5     # two missed refreshes and Mission Manager lets it degrade
CONFIDENCE = 1.0      # the edge monitor's diagnosis; no AI confirmation


def evaluate(state: dict) -> tuple | None:
    """None: skip this state. (): a valid healthy measurement. Otherwise the true fault flags, in FLAGS order.
    Raises ValueError on a malformed `camera_health` (the caller skips it too, but logs it)."""
    status = state.get("status")
    if not isinstance(status, dict):
        return None
    health = status.get("camera_health")
    if health is None:
        return None
    if not isinstance(health, dict):
        raise ValueError(f"camera_health is {type(health).__name__}, expected an object")
    sufficient = health.get("has_sufficient_samples")
    if not isinstance(sufficient, bool):
        raise ValueError(f"camera_health.has_sufficient_samples is {sufficient!r}, expected a bool")
    if not sufficient:
        return None
    flags = {name: health.get(name) for name in FLAGS}
    bad = [name for name, value in flags.items() if not isinstance(value, bool)]
    if bad:
        raise ValueError(f"camera_health.{bad[0]} is {flags[bad[0]]!r}, expected a bool")
    return tuple(name for name in FLAGS if flags[name])


def tower_xy(state: dict) -> tuple | None:
    """The device's own map-frame (x, y) from the state's pose, or None while it has no valid pose."""
    pose = state.get("pose")
    if not isinstance(pose, dict) or pose.get("frame_id", "map") != "map":
        return None
    x, y = pose.get("x"), pose.get("y")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (x, y)):
        return None
    return float(x), float(y)


def reason_text(reasons) -> str:
    """'Occluded · Depth degraded' (display only)."""
    return " · ".join(REASON_LABELS.get(r, r) for r in reasons)
