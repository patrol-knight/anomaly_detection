"""V1.3 joint spike repair: a per-joint sphere/trend check between ID stabilization and interpolation,
plus a sphere limit on the resampler output.

Stage A (raw observations, before interpolation; only the observations interpolation actually uses):
  A1. sphere: a valid joint farther than SPHERE_RADIUS_M from its person's per-frame median centre is
      replaced by a time-linear interpolation of the nearest in-sphere raw observation of the same
      stable ID and joint on each side, or projected onto the sphere when either side is missing;
  A2. trend: an in-sphere joint that both neighbours' 2-frame linear trends agree on, but that sits
      far from both predictions on the same side, is replaced by the time-linear interpolation of
      its two nearest references.
Stage B (resampler output): every valid joint outside the sphere around the output person's fixed
  median centre is projected onto that sphere.

Everything reads immutable raw snapshots. Nothing here mutates input messages, raw frames or the raw
buffer, fills a missing joint, changes a confidence or drops a person. A repaired value is never used
as a reference. See docs/temporal_resampler_v1.3.md.
"""

import logging
import math
import statistics
import time
from dataclasses import dataclass, replace

from .frames import NS_PER_SEC, NUM_JOINTS, joint_valid

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------------------------------
# Parameters (V1.3). Edit here; there is no YAML for them. None of the values has been tuned or
# validated on live data yet.
# ----------------------------------------------------------------------------------------------
JOINT_REPAIR_ENABLED = True       # master switch: False = exact V1.2 path (no repair, no output limit)
SPHERE_RADIUS_M = 1.5             # m; ||p - c|| > radius is outside, exactly on the surface is inside
SPHERE_MIN_VALID_JOINTS = 3       # a person-frame needs this many valid joints to have a sphere
SPHERE_REF_MAX_DT_SEC = 0.25      # s; max |t_ref - t| for each side's sphere-repair reference
TREND_REPAIR_ENABLED = True       # Stage A2 on/off (A1 and B still run while the master switch is on)
TREND_REFS_PER_SIDE = 2           # fixed in V1.3 (L1, L2 | R1, R2); other values are rejected
TREND_MAX_STEP_SEC = 0.25         # s; max gap between consecutive samples of L1, L2, t, R1, R2
TREND_MAX_SPAN_SEC = 0.40         # s; max t - t_L1 and t_R2 - t
TREND_VELOCITY_AGREE_MPS = 1.5    # m/s; max ||v_L - v_R||
TREND_PREDICTION_AGREE_M = 0.15   # m; max ||q_L - q_R||
TREND_SPIKE_M = 0.30              # m; min ||p - q_L|| and min ||p - q_R|| to call it a spike
DIAGNOSTICS_ENABLED = True        # periodic per-device summary of the counters below
DIAGNOSTICS_INTERVAL_SEC = 30.0   # s, wall clock; at most one summary line per device per interval
DIAGNOSTICS_LOG_LEVEL = logging.WARNING  # main.py configures WARNING, so the summary is visible by default

# Absorbs float rounding at the inclusive sphere boundary (a projected point sits on the surface).
SPHERE_TOLERANCE_M = 1e-9

if TREND_REFS_PER_SIDE != 2:
    raise ValueError("TREND_REFS_PER_SIDE is fixed to 2 in V1.3")

_SPHERE_REF_MAX_DT_NS = round(SPHERE_REF_MAX_DT_SEC * NS_PER_SEC)
_TREND_MAX_STEP_NS = round(TREND_MAX_STEP_SEC * NS_PER_SEC)
_TREND_MAX_SPAN_NS = round(TREND_MAX_SPAN_SEC * NS_PER_SEC)

# Outcomes of one raw observation (one stable ID, one joint, one raw frame).
SPHERE_INTERPOLATED = "sphere_interpolated"
SPHERE_INTERPOLATED_THEN_PROJECTED = "sphere_interpolated_then_projected"
SPHERE_PROJECTED_NO_REF = "sphere_projected_no_reference"
TREND_REPAIRED = "trend_repaired"
TREND_KEPT = "trend_kept"  # checked, references fine, not a spike (or not consistently off-trend)
TREND_SKIP_NO_REF = "trend_skip_missing_reference"
TREND_SKIP_DT = "trend_skip_time_limit"
TREND_SKIP_INCONSISTENT = "trend_skip_inconsistent_trend"
NO_SPHERE = "no_sphere_insufficient_joints"
UNCHANGED_OTHER = "unchanged_other"  # e.g. trend repair disabled, non-finite input, ambiguous ID


# --- small vector helpers (XYZ tuples) ---

def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale(a, k):
    return (a[0] * k, a[1] * k, a[2] * k)


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a):
    return math.sqrt(_dot(a, a))


def _finite3(a) -> bool:
    return all(isinstance(v, (int, float)) and math.isfinite(v) for v in a)


def _lerp(t0: int, p0, t1: int, p1, t: int):
    alpha = (t - t0) / (t1 - t0)
    return tuple((1.0 - alpha) * a + alpha * b for a, b in zip(p0, p1))


# --- sphere ---

@dataclass(frozen=True)
class Sphere:
    """Median centre of one person-frame's valid joints (None = fewer than SPHERE_MIN_VALID_JOINTS)
    and, per joint slot, whether that valid joint is inside (None for a missing slot or no sphere)."""
    center: tuple | None
    inside: tuple


def median_center(joints) -> tuple | None:
    """Per-axis median of the valid, finite joints; None below SPHERE_MIN_VALID_JOINTS."""
    pts = [j[:3] for j in joints if joint_valid(j) and _finite3(j[:3])]
    if len(pts) < SPHERE_MIN_VALID_JOINTS:
        return None
    return tuple(statistics.median(p[k] for p in pts) for k in range(3))


def is_inside(point, center) -> bool:
    return _norm(_sub(point, center)) <= SPHERE_RADIUS_M + SPHERE_TOLERANCE_M


def project_to_sphere(point, center):
    """c + R (p - c) / ||p - c||; unchanged when p is already inside, at the centre, or non-finite."""
    if not (_finite3(point) and _finite3(center)):
        return point
    d = _sub(point, center)
    n = _norm(d)
    if n <= SPHERE_RADIUS_M or n == 0.0:
        return point
    return _add(center, _scale(d, SPHERE_RADIUS_M / n))


def frame_sphere(person) -> Sphere:
    """Sphere of one raw person-frame, from that frame's raw joints only (immutable snapshot)."""
    center = median_center(person.joints)
    if center is None:
        return Sphere(None, (None,) * NUM_JOINTS)
    return Sphere(center, tuple(
        (is_inside(j[:3], center) if joint_valid(j) and _finite3(j[:3]) else None) for j in person.joints))


# --- Stage A: one raw observation ---

class RepairContext:
    """Raw stable-ID tracks of one device inside one target's reference horizon [lo_ns, hi_ns].

    `frames_with_persons` is [(ts_ns, [MapPerson with stable person_id, ...]), ...] for every raw frame
    in the horizon, as the resampler's interpolation sees them (stable IDs, V1.2 keep-mask applied).
    `sphere_of(ts_ns, person)` returns the cached Sphere for that raw person-frame.
    The horizon, not whatever else happens to be buffered, bounds every reference, so the result for a
    given target does not depend on when or in which order targets are built.
    """

    def __init__(self, frames_with_persons, lo_ns: int, hi_ns: int, sphere_of) -> None:
        self.lo_ns, self.hi_ns = lo_ns, hi_ns
        self._sphere_of = sphere_of
        tracks: dict = {}
        ambiguous: set = set()
        for ts_ns, persons in frames_with_persons:
            if not lo_ns <= ts_ns <= hi_ns:
                continue
            seen = set()
            for p in persons:
                if p.person_id in seen:
                    ambiguous.add((ts_ns, p.person_id))  # Duplicate stable ID in one frame: never a reference.
                seen.add(p.person_id)
                tracks.setdefault(p.person_id, []).append((ts_ns, p))
        self._tracks = {}
        for pid, obs in tracks.items():
            obs = [o for o in obs if (o[0], pid) not in ambiguous]
            obs.sort(key=lambda o: o[0])
            self._tracks[pid] = obs
        self._ambiguous = ambiguous

    def _references(self, pid: int, ts_ns: int, joint: int, direction: int):
        """Raw observations of (pid, joint) on one side of ts_ns, nearest first, that are valid and
        inside their own frame's sphere. direction = -1 (left) or +1 (right)."""
        obs = self._tracks.get(pid, [])
        seq = reversed(obs) if direction < 0 else obs
        for t, p in seq:
            if (direction < 0 and t >= ts_ns) or (direction > 0 and t <= ts_ns):
                continue
            sphere = self._sphere_of(t, p)
            if sphere.center is not None and sphere.inside[joint]:
                yield t, p.joints[joint][:3]

    def repair(self, ts_ns: int, person, joint: int):
        """(xyz, outcome) for one valid joint of one raw observation; xyz is the original when kept."""
        xyz = person.joints[joint][:3]
        if (ts_ns, person.person_id) in self._ambiguous or not _finite3(xyz):
            return xyz, UNCHANGED_OTHER
        sphere = self._sphere_of(ts_ns, person)
        if sphere.center is None:
            return xyz, NO_SPHERE
        if not sphere.inside[joint]:
            return self._repair_outside(ts_ns, person.person_id, joint, xyz, sphere.center)
        if not TREND_REPAIR_ENABLED:
            return xyz, UNCHANGED_OTHER
        return self._repair_trend(ts_ns, person.person_id, joint, xyz)

    def _repair_outside(self, ts_ns, pid, joint, xyz, center):
        left = next(self._references(pid, ts_ns, joint, -1), None)
        right = next(self._references(pid, ts_ns, joint, +1), None)
        if left is not None and ts_ns - left[0] > _SPHERE_REF_MAX_DT_NS:
            left = None
        if right is not None and right[0] - ts_ns > _SPHERE_REF_MAX_DT_NS:
            right = None
        if left is None or right is None:  # One side only is never carried forward.
            return project_to_sphere(xyz, center), SPHERE_PROJECTED_NO_REF
        fixed = _lerp(left[0], left[1], right[0], right[1], ts_ns)
        if not is_inside(fixed, center):
            return project_to_sphere(fixed, center), SPHERE_INTERPOLATED_THEN_PROJECTED
        return fixed, SPHERE_INTERPOLATED

    def _repair_trend(self, ts_ns, pid, joint, xyz):
        lefts, rights = [], []
        for out, direction in ((lefts, -1), (rights, +1)):
            for ref in self._references(pid, ts_ns, joint, direction):
                out.append(ref)
                if len(out) == TREND_REFS_PER_SIDE:
                    break
        if len(lefts) < 2 or len(rights) < 2:
            return xyz, TREND_SKIP_NO_REF
        (t_l2, p_l2), (t_l1, p_l1) = lefts      # nearest first: L2 is adjacent to t
        (t_r1, p_r1), (t_r2, p_r2) = rights
        times = (t_l1, t_l2, ts_ns, t_r1, t_r2)
        if any(b - a <= 0 for a, b in zip(times, times[1:])):
            return xyz, UNCHANGED_OTHER  # Defensive: equal timestamps cannot occur within one track.
        if any(b - a > _TREND_MAX_STEP_NS for a, b in zip(times, times[1:])) \
                or ts_ns - t_l1 > _TREND_MAX_SPAN_NS or t_r2 - ts_ns > _TREND_MAX_SPAN_NS:
            return xyz, TREND_SKIP_DT
        v_l = _scale(_sub(p_l2, p_l1), NS_PER_SEC / (t_l2 - t_l1))   # m/s
        v_r = _scale(_sub(p_r2, p_r1), NS_PER_SEC / (t_r2 - t_r1))
        q_l = _add(p_l2, _scale(v_l, (ts_ns - t_l2) / NS_PER_SEC))
        q_r = _sub(p_r1, _scale(v_r, (t_r1 - ts_ns) / NS_PER_SEC))
        if _norm(_sub(v_l, v_r)) > TREND_VELOCITY_AGREE_MPS or _norm(_sub(q_l, q_r)) > TREND_PREDICTION_AGREE_M:
            return xyz, TREND_SKIP_INCONSISTENT
        e_l, e_r = _sub(xyz, q_l), _sub(xyz, q_r)
        if _norm(e_l) > TREND_SPIKE_M and _norm(e_r) > TREND_SPIKE_M and _dot(e_l, e_r) > 0.0:
            return _lerp(t_l2, p_l2, t_r1, p_r1, ts_ns), TREND_REPAIRED
        return xyz, TREND_KEPT


def repaired_person(ctx: RepairContext, ts_ns: int, person, joints, record=None):
    """Copy of `person` with the listed valid joint slots repaired (confidence kept); input untouched."""
    new = list(person.joints)
    for j in joints:
        if not joint_valid(person.joints[j]):
            continue  # Never fill a missing joint.
        xyz, outcome = ctx.repair(ts_ns, person, j)
        if record is not None:
            record(ts_ns, person.person_id, j, outcome)
        new[j] = tuple(xyz) + (person.joints[j][3],)
    return replace(person, joints=tuple(new))


def repair_interpolation_endpoints(observations, target_ns: int, radius_ns: int, ctx: RepairContext, record=None):
    """Observations with every joint repaired that interpolate_persons() will use as an endpoint.

    Same selection rule as interpolation.py: per stable ID and joint, the nearest valid observation
    strictly before and strictly after target_ns within +-radius. Repair never changes validity, so
    interpolation still picks exactly these endpoints and now sees their repaired values.
    """
    in_window = [(t, p) for t, p in observations if abs(t - target_ns) <= radius_ns and t != target_ns]
    tracks: dict = {}
    for i, (t, p) in enumerate(in_window):
        tracks.setdefault(p.person_id, []).append(i)
    wanted: dict = {}  # index in in_window -> joint slots to repair
    for idxs in tracks.values():
        idxs.sort(key=lambda i: in_window[i][0])
        before = [i for i in reversed(idxs) if in_window[i][0] < target_ns]
        after = [i for i in idxs if in_window[i][0] > target_ns]
        if not before or not after:
            continue  # interpolate_persons() skips this ID anyway.
        for j in range(NUM_JOINTS):
            for side in (before, after):
                hit = next((i for i in side if joint_valid(in_window[i][1].joints[j])), None)
                if hit is not None:
                    wanted.setdefault(hit, set()).add(j)
    out = list(in_window)
    for i, joints in wanted.items():
        t, p = in_window[i]
        out[i] = (t, repaired_person(ctx, t, p, sorted(joints), record))
    return out


# --- Stage B: output limit ---

def limit_output_person(person, record=None):
    """Project valid joints outside the sphere around a FIXED centre computed once from the person's
    pre-limit joints. The centre is not recomputed after projection; missing joints stay missing and
    confidences are unchanged. Persons with < SPHERE_MIN_VALID_JOINTS valid joints are returned as-is."""
    center = median_center(person.joints)
    if center is None:
        if record is not None:
            record("output_persons_insufficient_joints")
        return person
    new, changed = list(person.joints), False
    for j, joint in enumerate(person.joints):
        if joint_valid(joint) and _finite3(joint[:3]) and not is_inside(joint[:3], center):
            new[j] = tuple(project_to_sphere(joint[:3], center)) + (joint[3],)
            changed = True
            if record is not None:
                record("output_joints_limited")
    return replace(person, joints=tuple(new)) if changed else person


# --- diagnostics ---

class RepairStats:
    """Per-device counters, logged at most once per DIAGNOSTICS_INTERVAL_SEC (wall clock), then reset.

    Raw-observation counters count each (raw frame timestamp, stable ID, joint) ONCE, with the outcome
    of its first evaluation: the same raw observation is an interpolation endpoint for several grid
    targets but is not counted again (a later target with a narrower horizon may decide differently;
    that is not recounted). `raw_person_frames_no_sphere` counts (raw frame, stable ID) once.
    Output counters count emitted output joints/persons; every grid target is built exactly once.
    Memory: the dedupe keys are pruned with the raw retention window.
    """

    RAW_KEYS = (
        "raw_sphere_outside", SPHERE_INTERPOLATED, SPHERE_INTERPOLATED_THEN_PROJECTED, SPHERE_PROJECTED_NO_REF,
        TREND_REPAIRED, TREND_KEPT, TREND_SKIP_NO_REF, TREND_SKIP_DT, TREND_SKIP_INCONSISTENT, UNCHANGED_OTHER,
    )
    OTHER_KEYS = ("raw_person_frames_no_sphere", "output_joints_limited", "output_persons_insufficient_joints")

    def __init__(self, device_id: str, clock=time.monotonic) -> None:
        self.device_id = device_id
        self._clock = clock
        self._last_log = clock()
        self.counts = dict.fromkeys(self.RAW_KEYS + self.OTHER_KEYS, 0)
        self._seen: dict = {}  # raw ts_ns -> {(pid, joint) or (pid, None)} already counted

    def record_raw(self, ts_ns: int, pid: int, joint: int, outcome: str) -> None:
        seen = self._seen.setdefault(ts_ns, set())
        if outcome == NO_SPHERE:
            if (pid, None) not in seen:
                seen.add((pid, None))
                self.counts["raw_person_frames_no_sphere"] += 1
            return
        if (pid, joint) in seen:
            return
        seen.add((pid, joint))
        self.counts[outcome] += 1
        if outcome in (SPHERE_INTERPOLATED, SPHERE_INTERPOLATED_THEN_PROJECTED, SPHERE_PROJECTED_NO_REF):
            self.counts["raw_sphere_outside"] += 1

    def record_output(self, key: str) -> None:
        self.counts[key] += 1

    def prune(self, oldest_kept_ns: int) -> None:
        for ts_ns in [t for t in self._seen if t < oldest_kept_ns]:
            del self._seen[ts_ns]

    def maybe_log(self) -> None:
        if not DIAGNOSTICS_ENABLED:
            return
        now = self._clock()
        if now - self._last_log < DIAGNOSTICS_INTERVAL_SEC:
            return
        if any(self.counts.values()):
            body = " ".join(f"{k}={v}" for k, v in self.counts.items())
            logger.log(DIAGNOSTICS_LOG_LEVEL, "joint repair %s (last %.0f s): %s",
                       self.device_id, now - self._last_log, body)
        self._last_log = now
        self.counts = dict.fromkeys(self.counts, 0)
