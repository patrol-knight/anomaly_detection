"""Raw devices/{id}/skeleton frames for the resampler tests, and a ResamplerRouter run over them (test-only)."""

from temporal import NormalizedFrameQueue, ResamplerRouter, parse_resampler_config
from temporal.frames import NS_PER_SEC, to_ns

BASE_S = 1_725_000_000
BASE_NS = BASE_S * NS_PER_SEC
RAW_CONFIG = {
    "target_fps": 20, "queue_maxlen": 128,
    "devices": {
        "iot-01": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500},
        "iot-02": {"raw_buffer_retention_ms": 1500, "search_radius_ms": 500},
    },
}
COCO = [[15, 13], [13, 11], [16, 14], [14, 12], [11, 12], [5, 11], [6, 12], [5, 6], [5, 7], [6, 8],
        [7, 9], [8, 10], [1, 2], [0, 1], [0, 2], [1, 3], [2, 4], [3, 5], [4, 6]]


def offsets(i):
    """A body ~0.4 m wide, 0.2 m deep and 1.6 m tall, so 3D boxes have volume."""
    return (0.1 * (i % 5) - 0.2, 0.1 * (i % 3) - 0.1, 0.1 * i)


def person(pid, x=0.0, y=0.0, score=0.9, conf=0.9, missing=(), overrides=None):
    joints = []
    for i in range(17):
        if i in missing:
            joints.append([None, None, None, 0.12])
        else:
            dx, dy, dz = offsets(i)
            joints.append([x + dx, y + dy, dz, conf])
    for i, joint in (overrides or {}).items():
        joints[i] = joint
    return {"person_id": pid, "score": score, "joints": joints, "connections": COCO}


def frame(t_ms, persons=(), device="iot-01", frame_index=0):
    return {"device_id": device, "timestamp": BASE_S + t_ms / 1000.0, "frame_index": frame_index,
            "persons": list(persons)}


def make():
    queue = NormalizedFrameQueue(maxlen=RAW_CONFIG["queue_maxlen"])
    return ResamplerRouter(parse_resampler_config(RAW_CONFIG), queue), queue


def run(frames):
    router, queue = make()
    for f in frames:
        router.push(f)
    return queue.drain()


def ms(out) -> float:
    return (to_ns(out["timestamp"]) - BASE_NS) / 1_000_000


def at(outputs, t_ms, device="iot-01"):
    (match,) = [o for o in outputs if o["device_id"] == device and ms(o) == t_ms]
    return match
