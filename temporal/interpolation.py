"""Stage 2 of the V1.1 resampler: map-frame joints on the output grid.

The search is centered on the OUTPUT target timestamp. Every joint picks its own nearest valid left
and right endpoints within +-R; nothing is extrapolated and nothing is written back to raw history.
"""

from dataclasses import replace

from .frames import NUM_JOINTS, MapPerson, joint_valid

MISSING_INTERPOLATED_JOINT = (None, None, None, 0.0)

# A finalized observation is (ts_ns, MapPerson) whose person_id is already the stable ID.


def has_valid_joint(person) -> bool:
    return any(joint_valid(j) for j in person.joints)


def exact_persons(persons) -> list:
    """Measured persons as-is (values, missing slots, confidences, score); output rule applied."""
    return [p for p in persons if has_valid_joint(p)]


def _alpha(t_left: int, t_right: int, target_ns: int) -> float:
    return (target_ns - t_left) / (t_right - t_left)


def _interpolate_joint(index: int, before: list, after: list, target_ns: int) -> tuple:
    """Nearest valid left/right endpoint of this joint (each list nearest first), linear in source time."""
    left = next(((t, p.joints[index]) for t, p in before if joint_valid(p.joints[index])), None)
    right = next(((t, p.joints[index]) for t, p in after if joint_valid(p.joints[index])), None)
    if left is None or right is None:
        return MISSING_INTERPOLATED_JOINT
    (t_left, joint_left), (t_right, joint_right) = left, right
    alpha = _alpha(t_left, t_right, target_ns)
    xyz = tuple((1.0 - alpha) * a + alpha * b for a, b in zip(joint_left[:3], joint_right[:3]))
    return xyz + (min(joint_left[3], joint_right[3]),)


def interpolate_persons(observations, target_ns: int, radius_ns: int) -> list:
    """One interpolated person per stable ID bracketed within +-radius of target_ns, sorted by ID.

    `observations` are finalized (ts_ns, MapPerson) pairs; target_ns must not be a measured timestamp.
    """
    tracks = {}
    for ts_ns, person in sorted(observations, key=lambda o: o[0]):
        if abs(ts_ns - target_ns) <= radius_ns and ts_ns != target_ns:
            tracks.setdefault(person.person_id, []).append((ts_ns, person))

    persons = []
    for person_id in sorted(tracks):
        track = tracks[person_id]
        before = [obs for obs in reversed(track) if obs[0] < target_ns]  # nearest first
        after = [obs for obs in track if obs[0] > target_ns]
        if not before or not after:
            continue  # No one-sided extrapolation.
        left, right = before[0][1], after[0][1]
        person = MapPerson(
            person_id=person_id,
            score=(left.score + right.score) / 2.0,
            joints=tuple(_interpolate_joint(i, before, after, target_ns) for i in range(NUM_JOINTS)),
            connections=left.connections,
        )
        if has_valid_joint(person):
            persons.append(person)
    return persons


def with_stable_ids(persons, ids) -> list:
    """Persons renamed to their finalized stable IDs; None (dropped by collision resolution) removed."""
    return [replace(p, person_id=pid) for p, pid in zip(persons, ids) if pid is not None]
