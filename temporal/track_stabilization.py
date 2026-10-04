import math
from collections import defaultdict
from dataclasses import replace

from .frames import NS_PER_SEC, RawFrame, to_ns

# Algorithm hyperparameters. Not user-facing config.
TRACK_ID_WINDOW_SEC = 0.200
W_POSITION = 0.5
W_VELOCITY = 0.3
W_IOU = 0.2
MAX_SPEED_MPS = 5.0
VELOCITY_ERROR_SCALE_M = 1.0
ACCEPT_SCORE = 0.75
REJECT_SCORE = 0.50

TRACK_ID_WINDOW_NS = to_ns(TRACK_ID_WINDOW_SEC)

# An observation is (ts_ns, Person).


def iou(a, b) -> float:
    """IoU of two [x, y, w, h] boxes."""
    inter_w = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    inter_h = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = inter_w * inter_h
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def velocity_score(obs0, obs1, current) -> float:
    """Constant-velocity prediction from obs0 -> obs1, evaluated at current's time."""
    (t0, p0), (t1, p1), (t, p) = obs0, obs1, current
    ratio = (t - t1) / (t1 - t0)
    predicted = [b + (b - a) * ratio for a, b in zip(p0.position, p1.position)]
    error = math.dist(p.position, predicted)
    return max(0.0, 1.0 - (error / VELOCITY_ERROR_SCALE_M) ** 2)


def continuity_score(current, evidence, previous=None) -> float | None:
    """Score that `current` continues the track holding `evidence`. None means hard reject.

    `previous` is the track's next observation further from `current`; without it S_vel is unavailable.
    """
    (t, p), (t_ev, ev) = current, evidence
    speed = math.dist(p.position, ev.position) / (abs(t - t_ev) / NS_PER_SEC)
    if speed > MAX_SPEED_MPS:
        return None
    # Unavailable terms are left out, so the remaining weights renormalize.
    terms = [(W_POSITION, 1.0), (W_IOU, iou(p.bbox, ev.bbox))]
    if previous is not None:
        terms.append((W_VELOCITY, velocity_score(previous, evidence, current)))
    return sum(w * s for w, s in terms) / sum(w for w, _ in terms)


def candidate_score(current, track: list) -> float | None:
    """Mean continuity over one side's observations of a candidate, nearest first. None if any is rejected."""
    scores = []
    for k, evidence in enumerate(track):
        previous = track[k + 1] if k + 1 < len(track) else None
        score = continuity_score(current, evidence, previous)
        if score is None:
            return None
        scores.append(score)
    return sum(scores) / len(scores)


def best_candidate(current, side_frames) -> tuple | None:
    """(person_id, score) of the best non-rejected candidate on one side, or None."""
    tracks = defaultdict(list)
    for f in sorted(side_frames, key=lambda f: abs(f.ts_ns - current[0])):
        for p in f.persons:
            tracks[p.person_id].append((f.ts_ns, p))

    scored = [(candidate_score(current, track), pid) for pid, track in tracks.items()]
    best = max(((s, pid) for s, pid in scored if s is not None), default=None)
    if best is None or best[0] < REJECT_SCORE:
        return None
    return best[1], best[0]


def decide_id(raw_id: int, past, future) -> tuple:
    """(final_id, score). Repairs only on strong, agreeing evidence; otherwise keeps raw_id with score 0."""
    sides = [s for s in (past, future) if s is not None]
    if not sides:
        return raw_id, 0.0
    if any(score < ACCEPT_SCORE for _, score in sides):
        return raw_id, 0.0  # Ambiguous.
    if len({pid for pid, _ in sides}) > 1:
        return raw_id, 0.0  # Past and future conflict.
    return sides[0][0], sum(score for _, score in sides) / len(sides)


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


def _stabilize_frame(frame: RawFrame, frames) -> RawFrame:
    past = [f for f in frames if 0 < frame.ts_ns - f.ts_ns <= TRACK_ID_WINDOW_NS]
    future = [f for f in frames if 0 < f.ts_ns - frame.ts_ns <= TRACK_ID_WINDOW_NS]
    proposals = []
    for p in frame.persons:
        current = (frame.ts_ns, p)
        proposals.append(decide_id(p.person_id, best_candidate(current, past), best_candidate(current, future)))

    final_ids = resolve_one_to_one(frame.persons, proposals)
    persons = tuple(replace(p, person_id=pid) for p, pid in zip(frame.persons, final_ids) if pid is not None)
    return replace(frame, persons=persons)


def stabilize_ids(frames, targets) -> list:
    """Copies of `targets` with short-term ID glitches repaired, using `frames` as +-window evidence."""
    return [_stabilize_frame(target, frames) for target in targets]
