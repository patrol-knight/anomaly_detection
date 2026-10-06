#!/usr/bin/env python3

import os

import argparse
import yaml

from transport import ZenohTransport
from anomaly_detection import AnomalyEvent, LoiteringDetector, LyingDownDetector, TrespassingDetector, parse_restricted_zones
from anomaly_detection import loitering, lying_down, trespassing
from temporal import NormalizedFrameQueue, RawTemporalBuffer, TemporalResampler
from temporal.frames import NS_PER_SEC, parse_frame

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
DEFAULT_RESAMPLER_CONFIG = os.path.join(CONFIG_DIR, "temporal_resampler.yaml")
DEFAULT_GEOFENCE_CONFIG = os.path.join(CONFIG_DIR, "geofences.yaml")

# Longest look-back any detector reads from the shared normalized history.
HISTORY_SEC = max(lying_down.WINDOW_SEC, trespassing.WINDOW_SEC, 1.0 / loitering.EVAL_HZ)


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


class Periodic(object):
    """Runs a detector at a fixed rate of normalized source time (not wall clock)."""

    def __init__(self, detector, hz: float) -> None:
        self.detector = detector
        self.period_ns = round(NS_PER_SEC / hz)
        self.next_ns: int | None = None

    def run(self, history: RawTemporalBuffer, now_ns: int) -> list:
        if self.next_ns is not None and now_ns < self.next_ns:
            return []
        self.next_ns = now_ns + self.period_ns
        return self.detector.detect(history, now_ns)


class DeviceDetectors(object):
    """One device's read-only normalized-frame history and its detectors. person_id is per device."""

    def __init__(self, device_id: str, zones: dict) -> None:
        # Normalized frames share the raw schema, so the resampler's timestamp-ordered buffer is reused.
        self.history = RawTemporalBuffer(retention_sec=HISTORY_SEC)
        self.lying_down = Periodic(LyingDownDetector(device_id), lying_down.EVAL_HZ)
        self.trespassing = Periodic(TrespassingDetector(device_id, zones), trespassing.EVAL_HZ)
        self.loitering = Periodic(LoiteringDetector(device_id), loitering.EVAL_HZ)

    def update(self, normalized_frame: dict) -> list:
        frame = parse_frame(normalized_frame)
        self.history.append(frame)
        self.history.prune()
        lying_events = self.lying_down.run(self.history, frame.ts_ns)
        trespassing_events = self.trespassing.run(self.history, frame.ts_ns)
        loitering_events = self.loitering.run(self.history, frame.ts_ns)
        return lying_events + trespassing_events + loitering_events


def publish(transport: ZenohTransport, event: AnomalyEvent) -> None:
    # TODO(integration): the anomaly contract has no person_id or source-frame timestamp field;
    # event.person_id / event.timestamp stay local until the contract owners add them.
    payload = transport.publish_anomaly(
        event.x,
        event.y,
        event.anomaly_type,
        event.confidence,
        source_device_id=event.device_id,
    )
    print(
        f"[main] published {payload['anomaly_id']} {event.anomaly_type} person {event.person_id} "
        f"from {event.device_id} (confidence {event.confidence:.2f})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    args = parser.parse_args()

    config    = load_config(args.resampler_config)
    zones     = parse_restricted_zones(load_config(args.geofence_config))
    transport = ZenohTransport(router=args.zenoh_router)
    queue     = NormalizedFrameQueue(maxlen=config["queue_maxlen"])
    resamplers: dict[str, TemporalResampler] = {}
    devices: dict[str, DeviceDetectors] = {}

    try:
        transport.connect()
        print(f"[main] connected to {args.zenoh_router}, {len(zones)} restricted zone(s), waiting for skeleton frames")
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
                device_id = frame["device_id"]
                if device_id not in devices:
                    devices[device_id] = DeviceDetectors(device_id, zones)
                for event in devices[device_id].update(frame):
                    publish(transport, event)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
