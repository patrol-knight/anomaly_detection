from collections import defaultdict
from dataclasses import replace

from .frames import Person, RawFrame, to_ns

# Algorithm hyperparameters. Not user-facing config.
INTERPOLATION_WINDOW_SEC = 0.050
JOINT_CONFIDENCE_THRESHOLD = 0.30

INTERPOLATION_WINDOW_NS = to_ns(INTERPOLATION_WINDOW_SEC)
MISSING_JOINT = (None, None, 0.0)


def exact_frame(frames, target_ns: int) -> RawFrame | None:
    return next((f for f in frames if f.ts_ns == target_ns), None)


def window_frames(frames, target_ns: int) -> list:
    return [f for f in frames if abs(f.ts_ns - target_ns) <= INTERPOLATION_WINDOW_NS]


def has_bracketing_frames(frames, target_ns: int) -> bool:
    """True if raw frames exist on both sides of target_ns within the interpolation window."""
    near = window_frames(frames, target_ns)
    return any(f.ts_ns < target_ns for f in near) and any(f.ts_ns > target_ns for f in near)


def _usable(joint) -> bool:
    return joint[2] >= JOINT_CONFIDENCE_THRESHOLD


def exact_persons(frame: RawFrame) -> list:
    """Raw persons as-is, with unusable joints blanked."""
    return [
        replace(p, joints=tuple(j if _usable(j) else MISSING_JOINT for j in p.joints))
        for p in frame.persons
    ]


def _alpha(t_left: int, t_right: int, target_ns: int) -> float:
    return (target_ns - t_left) / (t_right - t_left)


def _lerp(left, right, alpha: float) -> tuple:
    return tuple((1.0 - alpha) * a + alpha * b for a, b in zip(left, right))


def _interpolate_joint(index: int, before: list, after: list, target_ns: int) -> tuple:
    left = next(((t, p.joints[index]) for t, p in before if _usable(p.joints[index])), None)
    right = next(((t, p.joints[index]) for t, p in after if _usable(p.joints[index])), None)
    if left is None or right is None:
        return MISSING_JOINT
    (t_left, joint_left), (t_right, joint_right) = left, right
    x, y = _lerp(joint_left[:2], joint_right[:2], _alpha(t_left, t_right, target_ns))
    return (x, y, min(joint_left[2], joint_right[2]))


def interpolate_persons(frames, target_ns: int) -> list:
    """Per person ID, interpolate between the nearest observations on each side of target_ns."""
    tracks = defaultdict(list)
    for f in sorted(window_frames(frames, target_ns), key=lambda f: f.ts_ns):
        for p in f.persons:
            tracks[p.person_id].append((f.ts_ns, p))

    persons = []
    for person_id, track in tracks.items():
        before = [obs for obs in reversed(track) if obs[0] < target_ns]  # nearest first
        after = [obs for obs in track if obs[0] > target_ns]
        if not before or not after:
            continue  # No one-sided extrapolation.

        (t_left, left), (t_right, right) = before[0], after[0]
        alpha = _alpha(t_left, t_right, target_ns)
        persons.append(Person(
            person_id=person_id,
            score=(left.score + right.score) / 2.0,
            bbox=_lerp(left.bbox, right.bbox, alpha),
            joints=tuple(_interpolate_joint(i, before, after, target_ns) for i in range(len(left.joints))),
            connections=left.connections,
            position=_lerp(left.position, right.position, alpha),
        ))
    return persons
