#!/usr/bin/env python3

import os
import time
import logging
from queue import Queue

import argparse
import yaml

from transport import ZenohTransport, new_anomaly_id
from anomaly_detection import (
    AnomalyRegistry, GeofencePoller, GeofenceState, LoiteringDetector, LyingDownDetector, TrespassingDetector,
    parse_normalized_frame, parse_restricted_zones,
)
from anomaly_detection.geofences import describe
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
DEVICE_STATE_MAX_AGE_SEC = 2.0  # Older device state skips the V1.2 FOV filter for that frame.
GEOFENCE_POLL_SEC = 1.0         # Wall clock: target interval between background geofence queries.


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

    def set_zones(self, zones) -> None:
        self.trespassing.detector.set_zones(zones)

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


def run(transport: ZenohTransport, config: dict, zones: "GeofenceState | dict", clock=time.monotonic,
        visualize: bool = False) -> None:
    """Main loop on a connected transport. Everything here runs on the caller's thread; `clock` is wall time.

    `zones` is the live GeofenceState (updated by a GeofencePoller), or a plain zone dict for fixed zones.
    visualize=True opens the live 3D view in its own process; it only ever reads copies of the latest
    state, so detection never waits for it and keeps running when its window is closed.
    """
    settings  = parse_resampler_config(config)  # Fails at startup on a missing or invalid device entry.
    geofences = zones if isinstance(zones, GeofenceState) else GeofenceState(zones)
    view = None
    if visualize:
        from visualization import start_visualizer  # GUI-free import; Qt is loaded in the viewer process only.
        # The viewer reads `geofences` itself, so zone changes reach it even while no skeleton frame arrives.
        view = start_visualizer(transport, settings, geofences, state_max_age_sec=DEVICE_STATE_MAX_AGE_SEC)
    try:
        _loop(transport, settings, geofences, clock, view)
    finally:
        if view is not None:
            view.close()


def _loop(transport: ZenohTransport, settings, geofences: GeofenceState, clock, view) -> None:
    queue     = NormalizedFrameQueue(maxlen=settings.queue_maxlen)
    # One independent resampler per configured device. V1.2: each accepted raw frame looks up its
    # device state once (in-memory cache, non-blocking) for the person FOV filter.
    router    = ResamplerRouter(
        settings, queue,
        state_provider=lambda device_id: transport.device_state(device_id, max_age_sec=DEVICE_STATE_MAX_AGE_SEC),
    )
    registry  = AnomalyRegistry(new_id=new_anomaly_id)
    refresh   = Rate(1.0 / REFRESH_HZ)
    resolved  = Queue()                    # anomaly_ids pushed from Zenoh's thread, applied here
    devices: dict[str, DeviceDetectors] = {}
    last_seen: dict[str, float] = {}       # device_id -> clock() at its last raw frame
    applied   = geofences.snapshot()       # The zone set every detector currently holds.

    transport.on_anomaly_resolved(lambda feedback: resolved.put(feedback["anomaly_id"]))
    # Blocks on the subscriber and keeps this process alive on its own.
    for raw_frame in transport.subscribe_skeletons():
        now = clock()
        # Detectors only evaluate below, on this thread, so taking the latest zones here means every
        # evaluation sees one whole zone set and no evaluation lags behind the poller by more than a frame.
        latest = geofences.snapshot()
        if latest.version != applied.version:
            for detectors in devices.values():
                detectors.set_zones(latest.zones)
            applied = latest
        # Before this frame is processed, so a device returning from silence can't revive old events.
        forget_silent_devices(last_seen, devices, registry, now)
        if view is not None:
            view.anomalies(registry)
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
                devices[device_id] = DeviceDetectors(device_id, applied.zones, settings.target_fps)
            try:
                devices[device_id].update(frame)
            except Exception as exc:  # Normalized frames come from our own resampler: a bug either side.
                print(f"[main] internal error in the detectors for {device_id!r} "
                      f"at t={frame.get('timestamp')!r}: {exc!r}")
                raise
            if view is not None:
                view.frame(frame)  # Exactly what the detectors just consumed (read-only).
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
        if view is not None:
            view.anomalies(registry)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zenoh-router", default=os.environ.get("ZENOH_ROUTER", "tcp/localhost:7447"))
    parser.add_argument("--resampler-config", default=DEFAULT_RESAMPLER_CONFIG)
    parser.add_argument("--geofence-config", default=DEFAULT_GEOFENCE_CONFIG)
    parser.add_argument("--visualize", action="store_true",
                        help="open the live 3D view (needs requirements-visualize.txt and a display)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    config    = load_config(args.resampler_config)
    # The local YAML is the starting point; the transport replaces it whenever mission_manager has other zones.
    geofences = GeofenceState(parse_restricted_zones(load_config(args.geofence_config)))
    transport = ZenohTransport(router=args.zenoh_router, geofence_path=args.geofence_config)
    poller    = GeofencePoller(transport.fetch_geofences, geofences, interval_sec=GEOFENCE_POLL_SEC)

    try:
        transport.connect()
        print(f"[main] connected to {args.zenoh_router}, geofences {describe(geofences.snapshot())} "
              f"from {args.geofence_config}, waiting for skeleton frames")
        poller.start()  # First query right away, then every GEOFENCE_POLL_SEC, on its own thread.
        run(transport, config, geofences, visualize=args.visualize)
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop()   # Before close(): no query may start on a closed session.
        transport.close()


if __name__ == "__main__":
    main()
