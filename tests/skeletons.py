"""Synthetic map-frame skeletons shared by the detector, AI and visualization tests (test-only data)."""

from main import Periodic
from temporal import RawTemporalBuffer
from anomaly_detection import parse_normalized_frame
from temporal.frames import NS_PER_SEC

DEVICE_ID = "iot-01"
BASE_NS = 1_725_000_000 * NS_PER_SEC
FPS = 20
MISSING_JOINT = [None, None, None, 0.0]
COCO_CONNECTIONS = [
    [15, 13], [13, 11], [16, 14], [14, 12], [11, 12], [5, 11], [6, 12], [5, 6],
    [5, 7], [6, 8], [7, 9], [8, 10], [1, 2], [0, 1], [0, 2], [1, 3], [2, 4],
    [3, 5], [4, 6],
]


# Body-frame joint offsets (forward, left, up) in metres, COCO order. Upright: medians of the X and Y
# offsets are exactly 0 (nose on the centre line, every other joint mirrored left/right). Lying: the body
# axis is +X; 7 joints ahead of, 2 at, and 8 behind the centre, so median X offset is also exactly 0.
UPRIGHT = [
    (0.10, 0.00, 1.62), (0.0, 0.03, 1.65), (0.0, -0.03, 1.65), (0.0, 0.08, 1.60), (0.0, -0.08, 1.60),
    (0.0, 0.20, 1.45), (0.0, -0.20, 1.45), (0.0, 0.25, 1.15), (0.0, -0.25, 1.15), (0.0, 0.25, 0.85),
    (0.0, -0.25, 0.85), (0.0, 0.12, 0.95), (0.0, -0.12, 0.95), (0.0, 0.12, 0.50), (0.0, -0.12, 0.50),
    (0.0, 0.12, 0.05), (0.0, -0.12, 0.05),
]
LYING = [
    (0.80, 0.00, 0.20), (0.75, 0.03, 0.22), (0.75, -0.03, 0.22), (0.70, 0.08, 0.20), (0.70, -0.08, 0.20),
    (0.45, 0.20, 0.20), (0.45, -0.20, 0.20), (0.00, 0.25, 0.15), (0.00, -0.25, 0.15), (-0.05, 0.25, 0.10),
    (-0.05, -0.25, 0.10), (-0.05, 0.12, 0.20), (-0.05, -0.12, 0.20), (-0.50, 0.12, 0.15), (-0.50, -0.12, 0.15),
    (-0.90, 0.12, 0.10), (-0.90, -0.12, 0.10),
]
LEFT_SHOULDER = 5


class Scene:
    """Builds V1.1 map-frame persons and normalized frames, and runs detectors at a fixed source-time rate."""

    device_id = DEVICE_ID

    def ns(self, t_sec: float) -> int:
        return BASE_NS + round(t_sec * 1_000_000) * 1_000

    def person(self, person_id=1, x=2.0, y=0.0, pose="upright", invalid_torso=False, missing=(), joints=None) -> dict:
        """V1.1 wire person. `missing` blanks joint slots; `joints` overrides the pose entirely."""
        if joints is None:
            joints = [[x + dx, y + dy, dz, 0.9] for dx, dy, dz in (LYING if pose == "lying" else UPRIGHT)]
        joints = [list(j) for j in joints]
        for index in set(missing) | ({LEFT_SHOULDER} if invalid_torso else set()):
            joints[index] = list(MISSING_JOINT)
        return {"person_id": person_id, "score": 0.9, "joints": joints, "connections": COCO_CONNECTIONS}

    def frame(self, t_sec: float, persons=()):
        return parse_normalized_frame({
            "device_id": DEVICE_ID,
            "timestamp": self.ns(t_sec) / NS_PER_SEC,
            "frame_index": 0,
            "persons": list(persons),
        })

    def stream(self, t_start: float, t_end: float, persons_at, fps: int = FPS) -> list:
        """Frames on a uniform grid; persons_at(t) returns the person dicts at source time t."""
        count = round((t_end - t_start) * fps)
        return [self.frame(t_start + k / fps, persons_at(t_start + k / fps)) for k in range(count + 1)]

    def history(self, frames) -> RawTemporalBuffer:
        history = RawTemporalBuffer(retention_sec=600.0)
        for frame in frames:
            history.append(frame)
        return history

    def run(self, detector, frames, hz: float) -> list:
        """Feed frames into one shared history and evaluate with main's scheduler; returns all events."""
        history, periodic, events = RawTemporalBuffer(retention_sec=600.0), Periodic(detector, hz), []
        for frame in frames:
            history.append(frame)
            events += periodic.run(history, frame.ts_ns)
        return events
