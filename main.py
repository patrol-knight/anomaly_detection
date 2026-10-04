#!/usr/bin/env python3

import os

import argparse
import yaml

from transport import ZenohTransport
from anomaly_detection import AnomalyDetector
from temporal import NormalizedFrameQueue, TemporalResampler

DEFAULT_RESAMPLER_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "temporal_resampler.yaml")


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def handle_frame(frame: dict, detectors: dict, transport: ZenohTransport) -> None:
    # Detector state is per device, so temporal state never mixes across devices.
    device_id = frame["device_id"]
    if device_id not in detectors:
        detectors[device_id] = AnomalyDetector()

    # TODO: uncomment once AnomalyDetector.detect() is implemented.
    #
    # finding = detectors[device_id].detect(frame)
    # if finding is None:
    #     return
    # payload = transport.publish_anomaly(
    #     finding["x"],
    #     finding["y"],
    #     "lying_down",
    #     finding["confidence"],
    #     source_device_id=finding["source_device_id"],
    # )
    # print(f"[main] published {payload['anomaly_id']} from {finding['source_device_id']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    args = parser.parse_args()

    config    = load_config(args.resampler_config)
    transport = ZenohTransport(router=args.zenoh_router)
    queue     = NormalizedFrameQueue(maxlen=config["queue_maxlen"])
    resamplers: dict[str, TemporalResampler] = {}
    detectors: dict[str, AnomalyDetector] = {}

    try:
        transport.connect()
        print(f"[main] connected to {args.zenoh_router}, waiting for skeleton frames")
        # Blocks on the subscriber and keeps this process alive on its own.
        for raw_frame in transport.subscribe_skeletons():
            try:
                device_id = raw_frame["device_id"]
                if device_id not in resamplers:
                    resamplers[device_id] = TemporalResampler(device_id, config["target_fps"], queue)
                resamplers[device_id].push(raw_frame)
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[main] dropping malformed skeleton frame: {exc!r}")
                continue

            for frame in queue.drain():
                handle_frame(frame, detectors, transport)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
