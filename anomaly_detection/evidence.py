"""Immutable per-person evidence snapshots for AI confirmation, and their JSON form for the model.

Built on the main thread at the moment an event starts, from data the pipeline already holds:

- lying_down / trespassing: the person's full joints over the last EVIDENCE_SKELETON_SEC from the device's
  shared detector history (DetectorFrame / DetectorPerson are frozen dataclasses of tuples, so the snapshot
  shares those objects instead of copying them); trespassing adds the zones the detector judged against.
- loitering: the person's map XY over the last EVIDENCE_POSITION_SEC from the device's PositionHistory.

The worker only ever sees the snapshot, never a live buffer. Nothing is filled in or resampled again:
the frames are the resampler's own output. Three different "no data" cases stay distinct:
person present with unknown data (null joints / position unknown), person not observed in a frame the
device produced, and no frame from the device at all (a gap in the grid). When history is shorter than the
requested window, the snapshot holds what exists and its coverage says so.
"""

import hashlib
import json
from dataclasses import dataclass

from temporal.frames import NS_PER_SEC, to_ns

EVIDENCE_SKELETON_SEC = 5.0
EVIDENCE_POSITION_SEC = 35.0
SKELETON_TYPES = ("lying_down", "trespassing")
POSITION_TYPES = ("loitering",)

COCO17 = ("nose", "left_eye", "right_eye", "left_ear", "right_ear", "left_shoulder", "right_shoulder",
          "left_elbow", "right_elbow", "left_wrist", "right_wrist", "left_hip", "right_hip", "left_knee",
          "right_knee", "left_ankle", "right_ankle")

ABSENT = "absent"  # marker: the device produced this frame, the person is not in it


@dataclass(frozen=True)
class Evidence:
    """One person's evidence for one anomaly type. Every field is immutable."""

    anomaly_type: str
    device_id: str
    person_id: int
    end_ns: int                 # source time of the evaluated frame (t = 0 in the model input)
    window_sec: float           # requested look-back
    grid_fps: int               # the resampler's output rate
    frames: tuple               # ((ts_ns, DetectorPerson | (x, y) | None | ABSENT), ...), oldest first
    zones: tuple | None = None  # trespassing: ((zone_id, ((x, y), ...)), ...) exactly as the detector used
    geofence_hash: str | None = None


def geofence_hash(zones: dict) -> str:
    """Stable short hash of a {zone_id: [(x, y), ...]} set; binds trespassing evidence to its boundaries."""
    canonical = json.dumps({str(k): [[float(x), float(y)] for x, y in v] for k, v in sorted(zones.items())},
                           sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def frozen_zones(zones: dict) -> tuple:
    return tuple((str(k), tuple((float(x), float(y)) for x, y in v)) for k, v in sorted(zones.items()))


def skeleton_evidence(anomaly_type: str, device_id: str, person_id: int, history, end_ns: int, grid_fps: int,
                      zones: dict | None = None) -> Evidence:
    """`history` is the device's RawTemporalBuffer of DetectorFrames (shared detector history)."""
    frames = history.snapshot(end_ns - to_ns(EVIDENCE_SKELETON_SEC), end_ns)
    rows = tuple((f.ts_ns, next((p for p in f.persons if p.person_id == person_id), ABSENT)) for f in frames)
    return Evidence(
        anomaly_type, device_id, person_id, end_ns, EVIDENCE_SKELETON_SEC, grid_fps, rows,
        zones=frozen_zones(zones) if zones is not None else None,
        geofence_hash=geofence_hash(zones) if zones is not None else None,
    )


def position_evidence(anomaly_type: str, device_id: str, person_id: int, positions, end_ns: int,
                      grid_fps: int) -> Evidence:
    """`positions` is the device's PositionHistory."""
    rows = []
    for ts_ns, persons in positions.window(end_ns - to_ns(EVIDENCE_POSITION_SEC), end_ns):
        rows.append((ts_ns, next((pos for pid, pos in persons if pid == person_id), ABSENT)))
    return Evidence(anomaly_type, device_id, person_id, end_ns, EVIDENCE_POSITION_SEC, grid_fps, tuple(rows))


# --- JSON for the model (built on the worker thread) ---

def _r(value, digits=2):
    return None if value is None else round(float(value), digits)


def _t(ts_ns: int, end_ns: int) -> float:
    return round((ts_ns - end_ns) / NS_PER_SEC, 2)


def _coverage(e: Evidence, kind_present, kind_known) -> tuple:
    """(coverage dict, device-gap runs as (from_ns, to_ns, missing_frames))."""
    period_ns = NS_PER_SEC / e.grid_fps
    start_ns = e.end_ns - to_ns(e.window_sec)
    ts = [row[0] for row in e.frames]
    gaps, missing = [], 0
    for a, b in zip(ts, ts[1:]):
        n = round((b - a) / period_ns) - 1
        if n > 0:
            gaps.append((a, b, n))
            missing += n
    observed = sum(1 for _, v in e.frames if kind_present(v))
    known = sum(1 for _, v in e.frames if kind_known(v))
    first = ts[0] if ts else None
    covered = (e.end_ns - first) / NS_PER_SEC if first is not None else 0.0
    not_covered = first is None or first - start_ns > period_ns / 2
    note = (f"requested {e.window_sec:g} s; device history covers {covered:.2f} s"
            + (" (shorter than requested: earlier data does not exist in history)" if not_covered else "")
            + f"; {missing} device frame(s) missing inside it; person present in {observed} of {len(ts)} device frames")
    return {
        "requested_sec": e.window_sec,
        "covered_sec": round(covered, 2),
        "covered_from_t": _t(first, e.end_ns) if first is not None else None,
        "grid_fps": e.grid_fps,
        "device_frames": len(ts),
        "device_missing_frames": missing,
        "person_present_frames": observed,
        "person_data_known_frames": known,
        "note": note,
    }, gaps


def _rows(e: Evidence, gaps, row_of, status_of) -> list:
    """Known rows as given by row_of; consecutive frames of the same non-data status collapse into one run;
    device gaps become their own runs, in time order."""
    out, run = [], None
    gap_after = {a: (b, n) for a, b, n in gaps}

    def flush():
        nonlocal run
        if run is not None:
            status, t0, t1, n = run
            out.append({"t_from": _t(t0, e.end_ns), "t_to": _t(t1, e.end_ns), "status": status, "frames": n})
            run = None

    for ts_ns, value in e.frames:
        status = status_of(value)
        if status is None:
            flush()
            out.append(row_of(ts_ns, value))
        elif run is not None and run[0] == status:
            run = (status, run[1], ts_ns, run[3] + 1)
        else:
            flush()
            run = (status, ts_ns, ts_ns, 1)
        if ts_ns in gap_after:
            flush()
            b, n = gap_after[ts_ns]
            period = (b - ts_ns) / (n + 1)
            out.append({"t_from": _t(round(ts_ns + period), e.end_ns), "t_to": _t(round(b - period), e.end_ns),
                        "status": "device_no_frame", "frames": n})
    flush()
    return out


def evidence_payload(e: Evidence) -> dict:
    """The JSON object the model receives. Contains no scenario names, file names or ground truth."""
    base = {
        "anomaly_type": e.anomaly_type,
        "device_id": e.device_id,
        "person_id": e.person_id,
        "coordinate_frame": "map frame, metres; x and y horizontal, z up (z = 0 is the floor plane)",
        "time": "t = seconds relative to the evaluated frame (t = 0); negative values are earlier",
    }
    if e.anomaly_type in SKELETON_TYPES:
        def present(v):
            return v is not ABSENT

        def known(v):
            return v is not ABSENT and any(j[0] is not None for j in v.joints)

        coverage, gaps = _coverage(e, present, known)

        def row(ts_ns, person):
            item = {"t": _t(ts_ns, e.end_ns),
                    "joints": [[_r(j[0]), _r(j[1]), _r(j[2]), _r(j[3])] for j in person.joints]}
            if e.anomaly_type == "trespassing":
                item["position_xy"] = None if person.position is None else [_r(person.position[0]),
                                                                           _r(person.position[1])]
            return item

        def status(v):
            return "person_not_observed" if v is ABSENT else None

        payload = dict(base, joint_order=list(COCO17),
                       joint_format="[x, y, z, confidence]; x, y, z are null when that joint was not measured",
                       coverage=coverage, frames=_rows(e, gaps, row, status))
        if e.anomaly_type == "trespassing":
            payload["position_xy_definition"] = ("per-axis median x and y of the joints with measured "
                                                 "coordinates; null when fewer than 3 joints are measured")
            payload["restricted_zones"] = [{"zone_id": z, "polygon_xy": [[x, y] for x, y in poly]}
                                           for z, poly in e.zones or ()]
        return payload

    def present(v):
        return v is not ABSENT

    def known(v):
        return v is not ABSENT and v is not None

    coverage, gaps = _coverage(e, present, known)

    def row(ts_ns, pos):
        return [_t(ts_ns, e.end_ns), _r(pos[0]), _r(pos[1])]

    def status(v):
        if v is ABSENT:
            return "person_not_observed"
        return "position_unknown" if v is None else None

    return dict(base,
                position_definition=("person map XY = per-axis median of the joints with measured coordinates "
                                     "(position_unknown when fewer than 3 joints are measured)"),
                sample_format="[t, x, y] for a frame with a known position; runs of other frames are objects",
                coverage=coverage, samples=_rows(e, gaps, row, status))
