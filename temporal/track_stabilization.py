"""Stage 1 of the V1.1 resampler: short-term person ID stabilization on map-frame joints.

Each raw observation's ID decision is centered on its own capture timestamp and uses raw IDs only
as evidence, so a repair never feeds into another observation's decision.
"""

import math
import statistics
from collections import defaultdict

from .frames import NS_PER_SEC, NUM_JOINTS, MapFrame, joint_valid

# Algorithm hyperparameters. Not user-facing config.
W_POSITION = 0.5
W_VELOCITY = 0.3
W_IOU = 0.2
MAX_SPEED_MPS = 5.0
VELOCITY_ERROR_SCALE_M = 1.0
ACCEPT_SCORE = 0.75
MIN_SHARED_JOINTS = 3

# A pair whose implied speed exceeds MAX_SPEED_MPS rejects its whole candidate on that side (as in V1.0).
REJECTED = "rejected"

# An observation is (ts_ns, MapPerson).


def representative_xy(person) -> tuple | None:
    """Coordinate-wise median map XY of the person's valid joints; None if every slot is missing."""
    valid = [j for j in person.joints if joint_valid(j)]
    if not valid:
        return None
    return (statistics.median(j[0] for j in valid), statistics.median(j[1] for j in valid))


def iou_3d(a, b) -> float | None:
    """Volume IoU of map-axis-aligned XYZ boxes over the joints valid in BOTH persons.

    None (unavailable) with fewer than MIN_SHARED_JOINTS shared joints or a zero union volume.
    """
    shared = [i for i in range(NUM_JOINTS) if joint_valid(a.joints[i]) and joint_valid(b.joints[i])]
    if len(shared) < MIN_SHARED_JOINTS:
        return None

    def box(person):
        points = [person.joints[i][:3] for i in shared]
        return [min(p[k] for p in points) for k in range(3)], [max(p[k] for p in points) for k in range(3)]

    (lo_a, hi_a), (lo_b, hi_b) = box(a), box(b)
    inter = math.prod(max(0.0, min(hi_a[k], hi_b[k]) - max(lo_a[k], lo_b[k])) for k in range(3))
    vol_a = math.prod(hi_a[k] - lo_a[k] for k in range(3))
    vol_b = math.prod(hi_b[k] - lo_b[k] for k in range(3))
    union = vol_a + vol_b - inter
    if union <= 0.0:
        return None
    return inter / union


def velocity_score(obs0, obs1, current) -> float | None:
    """Constant-velocity prediction from obs0 -> obs1 (same track, distinct times), at current's time."""
    (t0, p0), (t1, p1), (t, p) = obs0, obs1, current
    xy0, xy1, xy = representative_xy(p0), representative_xy(p1), representative_xy(p)
    if xy0 is None or xy1 is None or xy is None or t1 == t0:
        return None
    ratio = (t - t1) / (t1 - t0)
    predicted = [b + (b - a) * ratio for a, b in zip(xy0, xy1)]
    error = math.dist(xy, predicted)
    return max(0.0, 1.0 - (error / VELOCITY_ERROR_SCALE_M) ** 2)


def pair_score(current, evidence, previous=None):
    """Score that `current` continues the track holding `evidence`.

    Returns REJECTED when the implied speed fails the gate, None when the pair is not usable evidence
    (no representative XY, zero time difference, or neither velocity nor IoU available), else a float.
    `previous` is the same track's next observation further from `current`, at a distinct timestamp.
    """
    (t, p), (t_ev, ev) = current, evidence
    xy, xy_ev = representative_xy(p), representative_xy(ev)
    if xy is None or xy_ev is None or t == t_ev:
        return None
    speed = math.dist(xy, xy_ev) / (abs(t - t_ev) / NS_PER_SEC)
    if speed > MAX_SPEED_MPS:
        return REJECTED

    optional = []
    if previous is not None:
        s_vel = velocity_score(previous, evidence, current)
        if s_vel is not None:
            optional.append((W_VELOCITY, s_vel))
    s_iou = iou_3d(p, ev)
    if s_iou is not None:
        optional.append((W_IOU, s_iou))
    if not optional:
        return None  # Position-only pair: not counted.
    terms = [(W_POSITION, 1.0)] + optional
    return sum(w * s for w, s in terms) / sum(w for w, _ in terms)


def candidate_score(current, track: list):
    """Mean pair score over one side's observations of a candidate, nearest first.

    REJECTED if any pair fails the speed gate; None if no pair is usable.
    """
    scores = []
    for k, evidence in enumerate(track):
        previous = track[k + 1] if k + 1 < len(track) else None
        score = pair_score(current, evidence, previous)
        if score is REJECTED:
            return REJECTED
        if score is not None:
            scores.append(score)
    return sum(scores) / len(scores) if scores else None


def side_tracks(current_ns: int, side_frames) -> dict:
    """raw person_id -> [(ts_ns, MapPerson), ...] nearest first, one observation per (id, timestamp)."""
    tracks = defaultdict(list)
    for f in sorted(side_frames, key=lambda f: abs(f.ts_ns - current_ns)):
        for p in f.persons:
            track = tracks[p.person_id]
            if not track or track[-1][0] != f.ts_ns:  # A duplicate (id, ts) does not vote twice.
                track.append((f.ts_ns, p))
    return tracks


def best_candidate(current, side_frames) -> tuple | None:
    """(person_id, side average) of the best candidate on one side, or None. Exact ties: higher id (V1.0)."""
    scored = []
    for pid, track in side_tracks(current[0], side_frames).items():
        score = candidate_score(current, track)
        if score is not None and score is not REJECTED:
            scored.append((score, pid))
    best = max(scored, default=None)
    return None if best is None else (best[1], best[0])


def decide_id(raw_id: int, past, future) -> tuple:
    """(final_id, score). Renames only when BOTH sides strongly support the same candidate."""
    if past is None or future is None:
        return raw_id, 0.0  # One-sided or no evidence.
    if past[1] < ACCEPT_SCORE or future[1] < ACCEPT_SCORE:
        return raw_id, 0.0  # Ambiguous.
    if past[0] != future[0]:
        return raw_id, 0.0  # Past and future conflict.
    return past[0], (past[1] + future[1]) / 2.0


def resolve_one_to_one(persons, proposals: list) -> list:
    """Final ID per person (None = drop) so that no ID repeats within one frame."""
    # Highest-score claim per ID wins; other claimants fall back to their raw ID.
    winner = {}
    for i, (pid, score) in enumerate(proposals):
        if pid not in winner or score > proposals[winner[pid]][1]:
            winner[pid] = i
    final = [pid if winner[pid] == i else persons[i].person_id for i, (pid, _) in enumerate(proposals)]

    # A raw fallback can still collide: keep the more confident detection, drop the rest.
    keeper = {}
    for i, pid in enumerate(final):
        if pid not in keeper or persons[i].score > persons[keeper[pid]].score:
            keeper[pid] = i
    return [pid if keeper[pid] == i else None for i, pid in enumerate(final)]


def stable_ids(frame: MapFrame, frames, radius_ns: int) -> tuple:
    """Final stable ID (None = dropped) for each person of `frame`, from raw-ID evidence within +-radius."""
    past = [f for f in frames if 0 < frame.ts_ns - f.ts_ns <= radius_ns]
    future = [f for f in frames if 0 < f.ts_ns - frame.ts_ns <= radius_ns]
    proposals = []
    for p in frame.persons:
        current = (frame.ts_ns, p)
        if representative_xy(p) is None:
            proposals.append((p.person_id, 0.0))  # Nothing to associate: keep the raw ID.
            continue
        proposals.append(decide_id(p.person_id, best_candidate(current, past), best_candidate(current, future)))
    return tuple(resolve_one_to_one(frame.persons, proposals))
