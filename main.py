#!/usr/bin/env python3

import os
import time
from queue import Queue

import argparse
import yaml

from transport import ZenohTransport, new_anomaly_id
from anomaly_detection import (
    AnomalyRegistry, LoiteringDetector, LyingDownDetector, TrespassingDetector, parse_normalized_frame,
    parse_restricted_zones,
)
from anomaly_detection import loitering, lying_down, trespassing
from temporal import NormalizedFrameQueue, RawTemporalBuffer, ResamplerRouter, UnknownDeviceError, parse_resampler_config
from temporal.frames import NS_PER_SEC, parse_map_frame

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
DEFAULT_RESAMPLER_CONFIG = os.path.join(CONFIG_DIR, "temporal_resampler.yaml")
DEFAULT_GEOFENCE_CONFIG = os.path.join(CONFIG_DIR, "geofences.yaml")

# Longest look-back any detector reads from the shared normalized history.
HISTORY_SEC = max(lying_down.WINDOW_SEC, trespassing.WINDOW_SEC, 1.0 / loitering.EVAL_HZ)
REFRESH_HZ = 1.0                # Wall clock: re-publish every unresolved active anomaly.
SILENT_DEVICE_SEC = 5.0         # Wall clock without raw frames before a device's state is dropped.


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


class Rate(object):
    """True at most once per period of whatever clock `now` comes from."""

    def __init__(self, period) -> None:
        self.period = period
        self.next = None

    def due(self, now) -> bool:
        if self.next is not None and now < self.next:
            return False
        self.next = now + self.period
        return True


class Periodic(object):
    """Runs a detector at a fixed rate of normalized source time (not wall clock)."""

    def __init__(self, detector, hz: float) -> None:
        self.detector = detector
        self.rate = Rate(round(NS_PER_SEC / hz))

    def run(self, history: RawTemporalBuffer, now_ns: int) -> list:
        return self.detector.detect(history, now_ns) if self.rate.due(now_ns) else []


class DeviceDetectors(object):
    """One device's read-only normalized-frame history and its detectors. person_id is per device."""

    def __init__(self, device_id: str, zones: dict, target_fps: int) -> None:
        # History holds DetectorFrames (map-frame joints + derived XY) in the resampler's ordered buffer.
        self.history = RawTemporalBuffer(retention_sec=HISTORY_SEC)
        self.lying_down = Periodic(LyingDownDetector(device_id), lying_down.EVAL_HZ)
        self.trespassing = Periodic(TrespassingDetector(device_id, zones, target_fps), trespassing.EVAL_HZ)
        self.loitering = Periodic(LoiteringDetector(device_id), loitering.EVAL_HZ)

    def update(self, normalized_frame: dict) -> list:
        """Returns rising-edge events (for logging); the registry syncs against active_observations()."""
        frame = parse_normalized_frame(normalized_frame)
        self.history.append(frame)
        self.history.prune()
        lying_events = self.lying_down.run(self.history, frame.ts_ns)
        trespassing_events = self.trespassing.run(self.history, frame.ts_ns)
        loitering_events = self.loitering.run(self.history, frame.ts_ns)
        return lying_events + trespassing_events + loitering_events

    def active_observations(self) -> list:
        """Latest observation of every currently active (person, type), across all three detectors."""
        return [
            event
            for periodic in (self.lying_down, self.trespassing, self.loitering)
            for event in periodic.detector.active.values()
        ]


def publish(transport: ZenohTransport, payload: dict) -> bool:
    try:
        transport.publish_anomaly(**payload)
        return True
    except ValueError as exc:  # Contract violation: skip this anomaly, keep the others running.
        print(f"[main] not publishing {payload['anomaly_id']}: {exc}")
        return False


def forget_silent_devices(last_seen: dict, devices: dict, registry: AnomalyRegistry, now: float) -> None:
    """A device silent for SILENT_DEVICE_SEC stops refreshing; if it returns, it starts from scratch."""
    for device_id in [d for d, seen in last_seen.items() if now - seen > SILENT_DEVICE_SEC]:
        del last_seen[device_id]
        devices.pop(device_id, None)
        registry.drop_device(device_id)
        print(f"[main] {device_id} silent for over {SILENT_DEVICE_SEC:.0f}s, dropped its detector state and anomalies")


def run(transport: ZenohTransport, config: dict, zones: dict, clock=time.monotonic) -> None:
    """Main loop on a connected transport. Everything here runs on the caller's thread; `clock` is wall time."""
    settings  = parse_resampler_config(config)  # Fails at startup on a missing or invalid device entry.
    queue     = NormalizedFrameQueue(maxlen=settings.queue_maxlen)
    router    = ResamplerRouter(settings, queue)  # One independent resampler per configured device.
    registry  = AnomalyRegistry(new_id=new_anomaly_id)
    refresh   = Rate(1.0 / REFRESH_HZ)
    resolved  = Queue()                    # anomaly_ids pushed from Zenoh's thread, applied here
    devices: dict[str, DeviceDetectors] = {}
    last_seen: dict[str, float] = {}       # device_id -> clock() at its last raw frame

    transport.on_anomaly_resolved(lambda feedback: resolved.put(feedback["anomaly_id"]))
    # Blocks on the subscriber and keeps this process alive on its own.
    for raw_frame in transport.subscribe_skeletons():
        now = clock()
        # Before this frame is processed, so a device returning from silence can't revive old events.
        forget_silent_devices(last_seen, devices, registry, now)
        try:
            parse_map_frame(raw_frame)  # Wire contract check only; the resampler parses it again.
        except ValueError as exc:
            print(f"[main] dropping malformed skeleton frame: {exc}")
            continue
        try:
            router.push(raw_frame)
        except UnknownDeviceError as exc:
            print(f"[main] rejecting skeleton frame: {exc}")
            continue
        except Exception as exc:  # Input already validated: this is a bug, not bad data.
            print(f"[main] internal error in the temporal resampler for {raw_frame.get('device_id')!r}: {exc!r}")
            raise
        last_seen[raw_frame["device_id"]] = now

        for frame in queue.drain():
            device_id = frame["device_id"]
            if device_id not in devices:
                devices[device_id] = DeviceDetectors(device_id, zones, settings.target_fps)
            try:
                devices[device_id].update(frame)
            except Exception as exc:  # Normalized frames come from our own resampler: a bug either side.
                print(f"[main] internal error in the detectors for {device_id!r} "
                      f"at t={frame.get('timestamp')!r}: {exc!r}")
                raise
            for key in registry.sync(device_id, devices[device_id].active_observations()):
                payload = registry.payload(key)  # New event: publish now, not at the next refresh.
                if publish(transport, payload):
                    print(f"[main] new anomaly {payload['anomaly_id']} {payload['types']} person {key[1]} from {key[0]}")

        while not resolved.empty():
            anomaly_id = resolved.get_nowait()
            if registry.resolve(anomaly_id):
                print(f"[main] {anomaly_id} resolved by the operator, no longer publishing it")

        if refresh.due(now):
            for payload in registry.payloads():
                publish(transport, payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    args = parser.parse_args()

    config    = load_config(args.resampler_config)
    zones     = parse_restricted_zones(load_config(args.geofence_config))
    transport = ZenohTransport(router=args.zenoh_router)

    try:
        transport.connect()
        print(f"[main] connected to {args.zenoh_router}, {len(zones)} restricted zone(s), waiting for skeleton frames")
        run(transport, config, zones)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    main()
