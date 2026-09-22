class AnomalyDetector:
    """TODO(teammate): replace with real detection logic.

    detect(frame) is called once per incoming skeleton frame (see main.py's
    loop) and should return a finding dict -- {"x", "y", "confidence",
    "source_device_id"} -- or None if nothing anomalous is in this frame.
    Mirrors example.py's AnomalyDetector.detect(): the caller (main(), here)
    decides what to do with a finding, this class only decides whether one
    exists.
    """

    def detect(self, frame: dict) -> dict | None:
        # TODO: replace this with real detection. `frame` is JSON shaped
        # roughly like (see transport/client.py's subscribe_skeletons
        # docstring, and skeleton_detection/msg/SkeletonFrame +
        # PersonSkeleton for the ROS source this mirrors):
        #
        #   {"device_id": "...", "time": 172..., "frame_index": 42,
        #    "persons": [
        #        {"person_id": 0, "score": 0.9, "bbox": [x, y, w, h],
        #         "joints": [...], "position": {"x": 1.2, "y": 3.4}},
        #        ...
        #    ]}
        #
        # For reference, lying_down_detection/rendering.py's existing
        # ROS-side heuristic is "bbox width > height". A finding here only
        # needs to report ONE anomaly per frame -- extend as needed if you
        # want to report every person, not just the first match:
        #
        # device_id = frame.get("device_id")
        # for person in frame.get("persons", []):
        #     bbox = person.get("bbox")
        #     if not bbox or len(bbox) != 4:
        #         continue
        #     _, _, width, height = bbox
        #     if width <= height:
        #         continue  # not lying down by this heuristic
        #
        #     position = person.get("position") or {}
        #     x, y = position.get("x"), position.get("y")
        #     if x is None or y is None:
        #         continue
        #
        #     return {
        #         "x": x,
        #         "y": y,
        #         "confidence": person.get("score"),
        #         "source_device_id": device_id,
        #     }
        # return None
        raise NotImplementedError("TODO: implement real detection in AnomalyDetector.detect")
