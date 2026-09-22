#!/usr/bin/env python3
"""Real anomaly-detection entrypoint. Same shape as example.py: connect a
ZenohTransport, run a detector, publish findings -- but driven by skeleton
frames instead of example.py's random-IoT-radius demo, and read the same
way example.py's own AnomalyDetector.detect() is used: main() pulls one
frame at a time in an explicit loop, calls detect() on it, and publishes
whatever comes back. Nothing runs inside a background callback.

TODO(teammate): this file is a starting skeleton, not a working detector.
Everything marked TODO below is yours to fill in. In short:

  1. Implement AnomalyDetector.detect() in anomaly_detection/detector.py
     with your real lying-down (or other) detection logic.
  2. Uncomment the main loop below once that's done -- it already pulls
     from ZenohTransport.subscribe_skeletons() (transport/client.py), which
     is implemented: `for frame in skeletons: ...`, one JSON-decoded frame
     per device per call, fanned in from every publishing device.
"""

import argparse
import os
import time

from transport import ZenohTransport
from anomaly_detection import AnomalyDetector


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    args = parser.parse_args()

    transport = ZenohTransport(router=args.zenoh_router)
    detector  = AnomalyDetector()

    try:
        transport.connect()
        print(f"[main] connected to {args.zenoh_router}, waiting for skeleton frames")
        # TODO: uncomment once AnomalyDetector.detect() is implemented --
        # iterating `skeletons` blocks and keeps this process alive on its
        # own, so nothing else is needed.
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
