"""Detection-side half of `main.py --visualize`. Imports no GUI toolkit.

The window runs in its own process (`python -m visualization`, its own GUI main thread, its own
session so terminal Ctrl+C goes to the detector only), so a slow, closed or crashed window can never
block or stop detection:

    main loop ──post (lock, O(1))──> LatestState ──sender thread──> Pipe ──> viewer process
                                    (latest frame per device,       (one snapshot in flight;
                                     latest registry copy)           the viewer acks each one)

Nothing is queued: the main loop only overwrites the latest state, and the sender ships one
snapshot at a time at most SEND_HZ, after the viewer acknowledged the previous one. A slow viewer
just skips states. Each device keeps its own latest frame, so a fast device cannot evict a slow one.

Every snapshot also carries the current geofences and their version, read by the sender thread straight
from the shared GeofenceState, so the viewer converges on the latest zones even with no skeleton input.
"""

import importlib.util
import os
import socket
import subprocess
import sys
import threading
import time
from multiprocessing.connection import Connection

from .scene import AnomalyView, FrameEntry, STALE_SEC

SEND_HZ = 20.0
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POLL_SEC = 0.2            # How often the sender re-checks its stop flag while waiting on the viewer.
CLOSE_TIMEOUT_SEC = 2.0
GUI_MODULES = (("pyqtgraph", "pyqtgraph"), ("OpenGL", "PyOpenGL"))
QT_BINDINGS = ("PySide6", "PyQt6", "PyQt5")  # Any binding pyqtgraph supports; PySide6 is the one we install.
INSTALL_HINT = "pip install -r requirements-visualize.txt"


def missing_dependencies() -> list:
    """pip names of missing GUI packages, found without importing anything."""
    missing = [pip for module, pip in GUI_MODULES if importlib.util.find_spec(module) is None]
    if not any(importlib.util.find_spec(binding) is not None for binding in QT_BINDINGS):
        missing.append("PySide6-Essentials")
    return missing


def display_problem() -> str | None:
    if os.environ.get("QT_QPA_PLATFORM"):
        return None  # Explicit Qt platform (e.g. offscreen, vnc): trust it.
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no display (neither DISPLAY nor WAYLAND_DISPLAY is set)"
    return None


def anomaly_views(registry) -> tuple:
    """Immutable copy of every registry entry, resolved ones included. Call on the registry's thread."""
    views = []
    for key, entry in registry.active.items():
        payload = registry.payload(key)
        views.append(AnomalyView(
            device_id=key[0], person_id=key[1], anomaly_id=entry.anomaly_id,
            types=tuple(payload["types"]),
            confidences=tuple((t, entry.observations[t].confidence) for t in payload["types"]),
            detected_at=entry.detected_at, resolved=entry.resolved,
            x=payload["x"], y=payload["y"], degrade_sec=payload["degrade_sec"],
        ))
    return tuple(views)


class LatestState(object):
    """Latest processed frame per device plus the latest registry copy, shared under one lock."""

    def __init__(self, clock=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._frames: dict = {}       # device_id -> FrameEntry
        self._anomalies: tuple = ()
        self._seq = 0

    def post_frame(self, frame: dict) -> None:
        """`frame` is read, never modified, and must not be modified by the caller afterwards."""
        now = self._clock()
        with self._lock:
            self._seq += 1
            self._frames[frame["device_id"]] = FrameEntry(frame, now, self._seq)

    def post_anomalies(self, views: tuple) -> None:
        with self._lock:
            self._anomalies = views

    def snapshot(self) -> tuple:
        with self._lock:
            return dict(self._frames), self._anomalies


class Visualizer(object):
    """Handle the main loop holds while --visualize is on. Every method is non-blocking except close()."""

    def __init__(self, process, conn, device_ids, state_lookup, state_max_age_sec: float, geofences=None) -> None:
        self.state = LatestState()
        self._geofences = geofences  # GeofenceState (anything with .snapshot()), or None to send no zones
        self._zones_message = None   # (version, picklable zones) cache: rebuilt only when the version changes
        self._process = process
        self._conn = conn
        self._device_ids = tuple(device_ids)
        self._state_lookup = state_lookup
        self._state_max_age_sec = state_max_age_sec
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._send_loop, name="visualizer-sender", daemon=True)
        self._thread.start()

    # --- main loop side ---

    def frame(self, normalized_frame: dict) -> None:
        self.state.post_frame(normalized_frame)

    def anomalies(self, registry) -> None:
        self.state.post_anomalies(anomaly_views(registry))

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=CLOSE_TIMEOUT_SEC)
        try:
            self._conn.close()  # The viewer sees EOF and quits.
        except OSError:
            pass
        for stop in (lambda: None, self._process.terminate, self._process.kill):
            stop()
            try:
                self._process.wait(timeout=CLOSE_TIMEOUT_SEC)
                return
            except subprocess.TimeoutExpired:
                pass

    # --- sender thread ---

    def _device_states(self) -> dict:
        """device_id -> {"state": latest dict or None, "fresh": whether the FOV filter would use it now}."""
        states = {}
        for device_id in self._device_ids:
            try:
                state = self._state_lookup(device_id, None)
                fresh = state is not None and self._state_lookup(device_id, self._state_max_age_sec) is not None
            except Exception:  # Transport closing or broken: show the device as unavailable.
                state, fresh = None, False
            states[device_id] = {"state": state, "fresh": fresh}
        return states

    def _zones(self) -> dict | None:
        """{"version", "zones"} of the latest geofences, as plain picklable data."""
        if self._geofences is None:
            return None
        snapshot = self._geofences.snapshot()
        if self._zones_message is None or self._zones_message["version"] != snapshot.version:
            self._zones_message = {"version": snapshot.version, "zones": plain_zones(snapshot.zones)}
        return self._zones_message

    def _receive(self):
        """Next message from the viewer, or None once asked to stop. Raises EOFError if it exited."""
        while not self._stop.is_set():
            if self._conn.poll(POLL_SEC):
                return self._conn.recv()
        return None

    def _send_loop(self) -> None:
        opened = False
        try:
            message = self._receive()
            if message is None:
                return
            kind, detail = message
            if kind != "ready":
                print(f"[visualize] could not open the 3D window: {detail}. Detection continues.", flush=True)
                return
            opened = True
            print("[visualize] 3D window open. Closing it does not stop detection.", flush=True)
            while not self._stop.is_set():
                started = time.monotonic()
                frames, anomalies = self.state.snapshot()
                message = {"frames": frames, "anomalies": anomalies, "states": self._device_states()}
                zones = self._zones()
                if zones is not None:
                    message["geofences"] = zones
                self._conn.send(("snapshot", message))
                reply = self._receive()  # Wait for the ack: at most one snapshot in flight.
                if reply is None:
                    return
                if reply[0] == "error":
                    print(f"[visualize] the 3D window failed: {reply[1]}. Detection continues.", flush=True)
                    opened = False
                self._stop.wait(max(0.0, 1.0 / SEND_HZ - (time.monotonic() - started)))
        except (EOFError, OSError):
            self._process.poll()  # Reap the exited viewer now rather than at shutdown.
            if self._stop.is_set():
                return
            if opened:
                print("[visualize] 3D window closed. Detection continues.", flush=True)
            else:
                code = self._process.poll()
                print("[visualize] the 3D window process exited before opening a window"
                      f"{f' (exit code {code})' if code is not None else ''}: check the display and OpenGL. "
                      "Detection continues.", flush=True)


def plain_zones(zones) -> dict:
    """zone_id -> [(x, y), ...] as plain picklable data."""
    return {name: [tuple(p) for p in polygon] for name, polygon in zones.items()}


def viewer_init(settings, zones, state_max_age_sec: float, zones_version: int = 1) -> dict:
    """Scene config for the viewer: each device's effective FOV exactly as the filter parsed it, and the
    geofences at start (later versions arrive with the snapshots)."""
    return {
        "devices": {d: {"fov_deg": c.fov_deg, "fov_range_m": c.fov_range_m} for d, c in settings.devices.items()},
        "zones": plain_zones(zones),
        "zones_version": zones_version,
        "stale_sec": STALE_SEC,
        "state_max_age_sec": state_max_age_sec,
    }


def start_visualizer(transport, settings, geofences, state_max_age_sec: float) -> Visualizer | None:
    """Start the 3D window for `main.run`. Returns None (with a one-line reason) when it cannot start.

    `settings` is the parsed ResamplerConfig the FOV filter uses, `geofences` the detector's live
    GeofenceState (or a fixed zone dict) and `state_max_age_sec` the FOV filter's device-state age limit.
    """
    missing = missing_dependencies()
    if missing:
        print(f"[visualize] 3D view disabled: missing {', '.join(missing)}. Install with: {INSTALL_HINT}. "
              "Detection continues.", flush=True)
        return None
    problem = display_problem()
    if problem:
        print(f"[visualize] 3D view disabled: {problem}. Detection continues.", flush=True)
        return None

    if not hasattr(geofences, "snapshot"):
        from anomaly_detection.geofences import GeofenceState  # Fixed zones: a state that never changes.
        geofences = GeofenceState(geofences)
    current = geofences.snapshot()
    init = viewer_init(settings, current.zones, state_max_age_sec, current.version)
    parent_sock, child_sock = socket.socketpair()
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in (REPO_ROOT, os.environ.get("PYTHONPATH")) if p))
    try:
        # A fresh interpreter (never a fork of this Zenoh process, and no re-run of the caller's script).
        process = subprocess.Popen(
            [sys.executable, "-m", "visualization", str(child_sock.fileno())],
            pass_fds=(child_sock.fileno(),), env=env, cwd=REPO_ROOT, start_new_session=True,
        )
    except OSError as exc:
        parent_sock.close()
        print(f"[visualize] 3D view disabled: cannot start the viewer process ({exc}). Detection continues.", flush=True)
        return None
    finally:
        child_sock.close()
    conn = Connection(parent_sock.detach())
    conn.send(("init", init))

    def lookup(device_id, max_age_sec):
        return transport.device_state(device_id, max_age_sec=max_age_sec)

    return Visualizer(process, conn, settings.devices, lookup, state_max_age_sec, geofences)
