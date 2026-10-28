import math
from dataclasses import dataclass, replace

NS_PER_SEC = 1_000_000_000


def to_ns(seconds: float) -> int:
    # Float epoch seconds carry only ~0.25 us precision; snap to whole us so conversion round-trips.
    return round(seconds * 1_000_000) * 1_000


def to_seconds(ns: int) -> float:
    return ns / NS_PER_SEC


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
