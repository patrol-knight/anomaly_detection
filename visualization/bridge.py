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
"""

import importlib.util
import os
import socket
import subprocess
import sys
import threading
import time
from multiprocessing.connection import Connection

from .scene import AnomalyView, CameraFaultView, FrameEntry, STALE_SEC, TypeView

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


def _type_view(episode, published: set):
    from anomaly_detection.registry import combined_score

    e = episode
    return TypeView(
        anomaly_type=e.key.anomaly_type, rule_active=e.rule_active, published=e.key.anomaly_type in published,
        rule_score=e.rule_score, combined=combined_score(e.rule_score, e.ai.status), ai_status=e.ai.status,
        stage=e.ai.stage, detail=e.ai.detail, explanation=e.ai.explanation, stage_since=e.ai.stage_since,
        decided_at=e.ai.decided_at, retry_at=e.ai.retry_at, tracked=e.tracked, observed_at=e.observed_at,
        expires_at=e.expires_at,
    )


def anomaly_views(registry) -> tuple:
    """Immutable copy of every person with a published event, a present (rule-active or tracked) type or a
    denied type (resolved events included), plus every detached track. Call on the registry's thread."""
    from anomaly_detection.registry import DENY, combined_score

    persons: dict = {key: [] for key in registry.active}
    for (device_id, person_id, _), episode in registry.episodes.items():
        if episode.present or episode.ai.status == DENY:
            persons.setdefault((device_id, person_id), []).append(episode)
    views = []
    for key in sorted(persons, key=lambda k: (str(k[0]), k[1])):
        entry = registry.active.get(key)
        published = set(registry.published_types(key)) if entry is not None else set()
        type_views = tuple(_type_view(e, published) for e in sorted(persons[key], key=lambda e: e.key.anomaly_type))
        if entry is not None and published:
            payload = registry.payload(key)
            views.append(AnomalyView(
                device_id=key[0], person_id=key[1], anomaly_id=entry.anomaly_id, types=tuple(payload["types"]),
                confidences=tuple((t, combined_score(registry.episodes[(key[0], key[1], t)].rule_score,
                                                     registry.episodes[(key[0], key[1], t)].ai.status))
                                  for t in payload["types"]),
                detected_at=entry.detected_at, resolved=entry.resolved,
                x=payload["x"], y=payload["y"], degrade_sec=payload["degrade_sec"], type_views=type_views,
                suspended=registry.suspended(key[0]),
            ))
            continue
        latest = [e.observation for e in persons[key] if e.observation is not None]
        newest = max(latest, key=lambda o: o.timestamp) if latest else None
        views.append(AnomalyView(
            device_id=key[0], person_id=key[1], anomaly_id=entry.anomaly_id if entry is not None else "",
            types=(), confidences=(), detected_at=entry.detected_at if entry is not None else 0.0,
            resolved=entry.resolved if entry is not None else False,
            x=newest.x if newest else 0.0, y=newest.y if newest else 0.0, degrade_sec=0.0, type_views=type_views,
            suspended=registry.suspended(key[0]),
        ))
    for track in registry.detached.values():
        episode, entry = track.episode, track.entry
        published = {episode.key.anomaly_type} if episode.tracked else set()
        payload = registry.detached_payload(track) if published else None
        views.append(AnomalyView(
            device_id=episode.key.device_id, person_id=episode.key.person_id, anomaly_id=entry.anomaly_id,
            types=tuple(payload["types"]) if payload else (),
            confidences=((episode.key.anomaly_type, payload["confidence"]),) if payload else (),
            detected_at=entry.detected_at, resolved=entry.resolved, x=episode.observation.x,
            y=episode.observation.y, degrade_sec=payload["degrade_sec"] if payload else 0.0,
            type_views=(_type_view(episode, published),), detached=True,
            suspended=registry.suspended(episode.key.device_id),
        ))
    return tuple(views)


def camera_views(registry) -> tuple:
    """Immutable copy of every current camera fault (resolved ones included), from the registry itself, so
    what AD does not publish is still drawn. Call on the registry's thread."""
    return tuple(
        CameraFaultView(device_id=f.device_id, anomaly_id=f.anomaly_id, reasons=tuple(f.reasons),
                        x=f.xy[0] if f.xy else None, y=f.xy[1] if f.xy else None, resolved=f.resolved,
                        detected_at=f.detected_at)
        for f in sorted(registry.cameras.values(), key=lambda f: f.device_id)
    )


class LatestState(object):
    """Latest processed frame per device plus the latest registry copy, shared under one lock."""

    def __init__(self, clock=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._frames: dict = {}       # device_id -> FrameEntry
        self._anomalies: tuple = ()
        self._published: tuple = ()   # recent publishes: (anomaly_id, at, types, confidence)
        self._notices: tuple = ()     # registry notices: (at, device_id, person_id, type, text)
        self._cameras: tuple = ()     # CameraFaultView per device with a camera fault
        self._seq = 0

    def post_frame(self, frame: dict) -> None:
        """`frame` is read, never modified, and must not be modified by the caller afterwards."""
        now = self._clock()
        with self._lock:
            self._seq += 1
            self._frames[frame["device_id"]] = FrameEntry(frame, now, self._seq)

    def post_anomalies(self, views: tuple, published: tuple = (), notices: tuple = (), cameras: tuple = ()) -> None:
        with self._lock:
            self._anomalies, self._published, self._notices, self._cameras = views, published, notices, cameras

    def snapshot(self) -> tuple:
        with self._lock:
            return dict(self._frames), self._anomalies

    def snapshot_ai(self) -> tuple:
        with self._lock:
            return self._published, self._notices

    def snapshot_cameras(self) -> tuple:
        with self._lock:
            return self._cameras


class Visualizer(object):
    """Handle the main loop holds while --visualize is on. Every method is non-blocking except close()."""

    def __init__(self, process, conn, device_ids, state_lookup, state_max_age_sec: float) -> None:
        self.state = LatestState()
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

    def anomalies(self, registry, published: tuple = ()) -> None:
        """`published` is main's recent-publish list (anomaly_id, at, types, confidence)."""
        self.state.post_anomalies(anomaly_views(registry), tuple(published), tuple(registry.notices),
                                  camera_views(registry))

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
                published, notices = self.state.snapshot_ai()
                self._conn.send(("snapshot", {
                    "frames": frames, "anomalies": anomalies, "states": self._device_states(),
                    "published": published, "notices": notices, "camera_faults": self.state.snapshot_cameras(),
                }))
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


def viewer_init(settings, zones: dict, state_max_age_sec: float) -> dict:
    """Static scene config for the viewer: each device's effective FOV exactly as the filter parsed it."""
    return {
        "devices": {d: {"fov_deg": c.fov_deg, "fov_range_m": c.fov_range_m} for d, c in settings.devices.items()},
        "zones": {name: [tuple(p) for p in polygon] for name, polygon in zones.items()},
        "stale_sec": STALE_SEC,
        "state_max_age_sec": state_max_age_sec,
    }


def start_visualizer(transport, settings, zones: dict, state_max_age_sec: float) -> Visualizer | None:
    """Start the 3D window for `main.run`. Returns None (with a one-line reason) when it cannot start.

    `settings` is the parsed ResamplerConfig the FOV filter uses, `zones` the detector's geofences and
    `state_max_age_sec` the FOV filter's device-state age limit.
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

    init = viewer_init(settings, zones, state_max_age_sec)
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

    return Visualizer(process, conn, settings.devices, lookup, state_max_age_sec)
