#!/usr/bin/env python3

import os
import time

import argparse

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
