import math
from dataclasses import dataclass, replace

NS_PER_SEC = 1_000_000_000


def to_ns(seconds: float) -> int:
    # Float epoch seconds carry only ~0.25 us precision; snap to whole us so conversion round-trips.
    return round(seconds * 1_000_000) * 1_000


def to_seconds(ns: int) -> float:
    return ns / NS_PER_SEC


NUM_JOINTS = 17  # COCO-17, in the detector's original keypoint order


# --- V1.1 map-frame skeleton (resampler input and output) ---

@dataclass(frozen=True)
class MapPerson:
    person_id: int
    score: float
    joints: tuple             # 17 x (X, Y, Z, confidence); X/Y/Z are None for a missing measurement
    connections: tuple | None  # passed through when the payload carries it


@dataclass(frozen=True)
class MapFrame:
    ts_ns: int
    persons: tuple


def joint_valid(joint) -> bool:
    """A slot with measured XYZ. Missing slots are (None, None, None, confidence)."""
    return joint[0] is not None


def _finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _parse_joint(raw, where: str) -> tuple:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        size = len(raw) if isinstance(raw, (list, tuple)) else type(raw).__name__
        raise ValueError(f"{where}: expected [X, Y, Z, confidence], got {size} values")
    xyz, confidence = raw[:3], raw[3]
    if not _finite_number(confidence):
        raise ValueError(f"{where}: confidence must be a finite number, got {confidence!r}")
    if all(v is None for v in xyz):
        return (None, None, None, float(confidence))
    if not all(_finite_number(v) for v in xyz):
        raise ValueError(f"{where}: X, Y, Z must be all finite numbers or all null, got {list(xyz)!r}")
    return (float(xyz[0]), float(xyz[1]), float(xyz[2]), float(confidence))


def _parse_map_person(raw, where: str) -> MapPerson:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: expected an object, got {type(raw).__name__}")
    person_id, score, joints = raw.get("person_id"), raw.get("score"), raw.get("joints")
    if not isinstance(person_id, int) or isinstance(person_id, bool):
        raise ValueError(f"{where}: person_id must be an int, got {person_id!r}")
    if not _finite_number(score):
        raise ValueError(f"{where}: score must be a finite number, got {score!r}")
    if not isinstance(joints, list) or len(joints) != NUM_JOINTS:
        size = len(joints) if isinstance(joints, list) else type(joints).__name__
        raise ValueError(f"{where}: joints must hold exactly {NUM_JOINTS} slots, got {size}")
    connections = raw.get("connections")
    if connections is not None:
        if not isinstance(connections, list) or not all(
            isinstance(c, (list, tuple)) and len(c) == 2 and all(isinstance(i, int) for i in c) for c in connections
        ):
            raise ValueError(f"{where}: connections must be a list of [i, j] int pairs")
        connections = tuple(tuple(c) for c in connections)
    return MapPerson(
        person_id=person_id,
        score=float(score),
        joints=tuple(_parse_joint(j, f"{where}.joints[{i}]") for i, j in enumerate(joints)),
        connections=connections,
    )


def parse_map_frame(raw: dict) -> MapFrame:
    """Validate and parse one devices/{device_id}/skeleton payload with map-frame joints.

    Raises ValueError on any structural problem, so a legacy [x, y, confidence] triple is never
    misread as XYZC.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"skeleton frame must be a JSON object, got {type(raw).__name__}")
    timestamp, persons = raw.get("timestamp"), raw.get("persons")
    if not _finite_number(timestamp):
        raise ValueError(f"timestamp must be a finite number of epoch seconds, got {timestamp!r}")
    if not isinstance(persons, list):
        raise ValueError(f"persons must be a list, got {type(persons).__name__}")
    return MapFrame(
        ts_ns=to_ns(timestamp),
        persons=tuple(_parse_map_person(p, f"persons[{i}]") for i, p in enumerate(persons)),
    )


def map_output(device_id: str, ts_ns: int, frame_index: int, persons) -> dict:
    """Normalized V1.1 frame: map-frame joints, missing XYZ as None (JSON null)."""
    out_persons = []
    for p in persons:
        person = {"person_id": p.person_id, "score": p.score, "joints": [list(j) for j in p.joints]}
        if p.connections is not None:
            person["connections"] = [list(c) for c in p.connections]
        out_persons.append(person)
    return {"device_id": device_id, "timestamp": to_seconds(ts_ns), "frame_index": frame_index, "persons": out_persons}


# --- Legacy V1.0 schema: no longer read by the detectors (V2.1 uses anomaly_detection.common);
#     still used by scripts/anomaly_visualizer.py and the V1.0 temporal tests ---

@dataclass(frozen=True)
class Person:
    person_id: int
    score: float
    bbox: tuple       # (x, y, w, h), image pixels
    joints: tuple     # 17 x (x, y, confidence)
    connections: tuple
    position: tuple   # (world_x, world_y), metres


@dataclass(frozen=True)
class RawFrame:
    ts_ns: int
    persons: tuple


def parse_frame(raw: dict) -> RawFrame:
    persons = tuple(
        Person(
            person_id=int(p["person_id"]),
            score=float(p["score"]),
            bbox=tuple(p["bbox"]),
            joints=tuple(tuple(j) for j in p["joints"]),
            connections=tuple(tuple(c) for c in p["connections"]),
            position=tuple(p["position"]),
        )
        for p in raw["persons"]
    )
    return RawFrame(to_ns(raw["timestamp"]), persons)


def _is_finite(value) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def is_valid_person(person: Person) -> bool:
    return (
        person.person_id >= 0
        and len(person.position) == 2
        and all(_is_finite(v) for v in person.position)
    )


def filter_valid_persons(frames) -> list:
    return [replace(f, persons=tuple(p for p in f.persons if is_valid_person(p))) for f in frames]


def to_output(device_id: str, ts_ns: int, frame_index: int, persons) -> dict:
    return {
        "device_id": device_id,
        "timestamp": to_seconds(ts_ns),
        "frame_index": frame_index,
        "persons": [
            {
                "person_id": p.person_id,
                "score": p.score,
                "bbox": list(p.bbox),
                "joints": [list(j) for j in p.joints],
                "connections": [list(c) for c in p.connections],
                "position": list(p.position),
            }
            for p in persons
        ],
    }
