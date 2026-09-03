#!/usr/bin/env python3
"""Real anomaly-detection entrypoint. Same shape as example.py: connect a
ZenohTransport, run a detector, publish findings -- but driven by skeleton
frames instead of example.py's random-IoT-radius demo, and read the same
way example.py's own AnomalyDetector.detect() is used: main() pulls one
frame at a time in an explicit loop, calls detect() on it, and publishes
whatever comes back. Nothing runs inside a background callback.

TODO(teammate): this file is a starting skeleton, not a working detector.
Everything marked TODO below is yours to fill in. In short:

  1. Implement ZenohTransport.subscribe_skeletons() in transport/client.py
     -- it currently raises NotImplementedError because the Zenoh wire
     payload for skeleton frames isn't finalized yet (no zenoh_bridge relay
     publishes it). See that method's docstring for the intended shape and
     how it's meant to be pulled from (`for frame in skeletons: ...`).
  2. Implement AnomalyDetector.detect() below with your real lying-down
     (or other) detection logic.
  3. Uncomment the main loop below once both of the above are done.
"""

import argparse
import os
import time

from transport import ZenohTransport


class AnomalyDetector:
    """TODO(teammate): replace with real detection logic.

    detect(frame) is called once per incoming skeleton frame (see main()'s
    loop below) and should return a finding dict -- {"x", "y",
    "confidence", "source_device_id"} -- or None if nothing anomalous is in
    this frame. Mirrors example.py's AnomalyDetector.detect(): the caller
    (main(), here) decides what to do with a finding, this class only
    decides whether one exists.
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    args = parser.parse_args()

    transport = ZenohTransport(router=args.zenoh_router).connect()
    detector = AnomalyDetector()
    print(f"[main] connected to {args.zenoh_router}, waiting for skeleton frames")

    try:
        # TODO: uncomment once ZenohTransport.subscribe_skeletons() is
        # implemented -- iterating `skeletons` blocks and keeps this
        # process alive on its own, so nothing else is needed.
        #
        # skeletons = transport.subscribe_skeletons()
        # for frame in skeletons:
        #     finding = detector.detect(frame)
        #     if finding is None:
        #         continue
        #     payload = transport.publish_anomaly(
        #         finding["x"],
        #         finding["y"],
        #         "lying_down",
        #         finding["confidence"],
        #         source_device_id=finding["source_device_id"],
        #     )
        #     print(f"[main] published {payload['anomaly_id']} from {finding['source_device_id']}")

        # Placeholder so this file runs (and stays connected) before the
        # loop above is uncommented -- delete once it is.
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
