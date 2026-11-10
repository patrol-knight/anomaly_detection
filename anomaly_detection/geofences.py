"""Live restricted zones: one authoritative in-memory copy, refreshed from mission_manager in the background.

    GeofencePoller (own thread) ──fetch_geofences()──> parse_restricted_zones ──> GeofenceState
    GeofenceState ──snapshot()──> main loop (detectors, before each evaluation) and visualizer sender thread

A GeofenceSnapshot is immutable, so readers on any thread can keep one for as long as they like. The
version only goes up when the zone set really changes.
"""

import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Mapping

from .trespassing import parse_restricted_zones

POLL_INTERVAL_SEC = 1.0   # Target start-to-start interval between two queries.
STOP_TIMEOUT_SEC = 5.0    # A query blocks for at most the transport's timeout (1 s by default).


@dataclass(frozen=True)
class GeofenceSnapshot:
    version: int
    zones: Mapping  # zone_id -> ((x, y), ...), read-only


def _freeze(zones: Mapping) -> Mapping:
    return MappingProxyType({
        str(zone_id): tuple((float(x), float(y)) for x, y in polygon) for zone_id, polygon in zones.items()
    })


class GeofenceState(object):
    """Thread-safe holder of the latest zone set. Starts at version 1."""

    def __init__(self, zones: Mapping) -> None:
        self._lock = threading.Lock()
        self._snapshot = GeofenceSnapshot(1, _freeze(zones))

    def snapshot(self) -> GeofenceSnapshot:
        with self._lock:
            return self._snapshot

    def replace(self, zones: Mapping) -> GeofenceSnapshot | None:
        """Replace the whole set (`{}` is valid: no zones). Returns the new snapshot, or None if unchanged."""
        frozen = _freeze(zones)
        with self._lock:
            if dict(frozen) == dict(self._snapshot.zones):
                return None
            self._snapshot = GeofenceSnapshot(self._snapshot.version + 1, frozen)
            return self._snapshot


def _print(message: str) -> None:
    print(message, flush=True)


def describe(snapshot: GeofenceSnapshot) -> str:
    names = ", ".join(sorted(snapshot.zones)) or "none"
    return f"v{snapshot.version}, {len(snapshot.zones)} restricted zone(s): {names}"


class GeofencePoller(object):
    """Calls `fetch()` (ZenohTransport.fetch_geofences) on its own thread: once at start, then every
    `interval_sec` measured start to start. One query at a time; a slow query delays the next one and
    missed slots are never made up. A failed query or an invalid zone set keeps the current state."""

    def __init__(self, fetch: Callable[[], dict], state: GeofenceState, interval_sec: float = POLL_INTERVAL_SEC,
                 clock=time.monotonic, log=_print) -> None:
        self._fetch = fetch
        self._state = state
        self._interval_sec = interval_sec
        self._clock = clock
        self._log = log
        self._stop = threading.Event()
        self._thread = None
        self._failing = False

    def start(self) -> "GeofencePoller":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="geofence-poller", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout_sec: float = STOP_TIMEOUT_SEC) -> None:
        """Stop and wait for an in-flight query, so nothing queries the transport after it is closed."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_sec)
            if self._thread.is_alive():
                self._log(f"[geofence] poller did not stop within {timeout_sec:.0f}s")

    def poll_once(self) -> GeofenceSnapshot | None:
        """One query. Returns the new snapshot when the zones changed, else None."""
        try:
            zones = parse_restricted_zones(self._fetch())
        except Exception as exc:  # Query failure or a zone set the detector can't use: keep the last good one.
            if not self._failing:
                self._log(f"[geofence] update failed, keeping {describe(self._state.snapshot())}: {exc!r}")
            self._failing = True
            return None
        if self._failing:
            self._log("[geofence] updates working again")
            self._failing = False
        snapshot = self._state.replace(zones)
        if snapshot is not None:
            self._log(f"[geofence] updated to {describe(snapshot)}")
        return snapshot

    def _run(self) -> None:
        while not self._stop.is_set():
            started = self._clock()
            self.poll_once()
            self._stop.wait(max(0.0, self._interval_sec - (self._clock() - started)))
