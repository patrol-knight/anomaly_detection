import copy
import json
import time
import uuid
import zenoh
import logging
import threading
from typing import Callable, Iterator

from . import codec, geofence_store, keys

logger = logging.getLogger(__name__)

GEOFENCE_QUERY_TIMEOUT_SEC = 1.0


class ZenohTransport(object):
    def __init__(
        self, 
        router: str = "tcp/localhost:7447", 
        mode: str = "client", 
        max_queue: int = 128,
        geofence_path: str | None = None,
    ) -> None:
        self._router = router
        self._mode = mode
        self._session = None
        self._subscribers: list = []
        self.max_queue = max_queue
        self._device_states: dict[str, tuple[dict, float]] = {}  # device_id -> (state, monotonic receive time)
        self._device_states_lock = threading.Lock()
        self._geofence_path = geofence_path
        self._geofences: dict | None = None
        self._geofence_callbacks: list[Callable[[dict], None]] = []
        self._geofences_lock = threading.RLock()  # Reentrant: a callback may call geofences().

    def connect(self, retry_interval_sec: float = 1.0) -> "ZenohTransport":
        if self._session is not None:
            return self

        if self._geofence_path is not None:
            self._geofences = geofence_store.load(self._geofence_path)

        config = zenoh.Config()
        config.insert_json5("mode", json.dumps(self._mode))
        config.insert_json5("connect/endpoints", json.dumps([self._router]))

        while True:
            try:
                self._session = zenoh.open(config)
                break
            except Exception as exc:
                logger.warning(
                    "ZenohTransport couldn't reach router at %s (%s) -- retrying in %.0fs",
                    self._router, exc, retry_interval_sec,
                )
                time.sleep(retry_interval_sec)

        logger.info("ZenohTransport connected to %s", self._router)
        self._cache_device_states()
        if self._geofence_path is not None:
            self._sync_geofences()
        return self

    def close(self) -> None:
        for subscriber in self._subscribers:
            subscriber.undeclare()
        self._subscribers.clear()
        if self._session is not None:
            self._session.close()
            self._session = None
        logger.info("ZenohTransport closed")

    def __enter__(self) -> "ZenohTransport":
        return self.connect()

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _require_session(self):
        if self._session is None:
            raise RuntimeError("ZenohTransport is not connected -- call connect() first")
        return self._session

    def _require_geofence_path(self) -> None:
        if self._geofence_path is None:
            raise RuntimeError("ZenohTransport has no geofence_path -- pass it to the constructor")

    def _cache_device_states(self) -> None:
        def _on_sample(sample) -> None:
            state = _decode_device_state(sample)
            if state is not None:
                with self._device_states_lock:
                    self._device_states[state["device_id"]] = (state, time.monotonic())

        subscriber = self._session.declare_subscriber(keys.device_state("*"), _direct(_on_sample))
        self._subscribers.append(subscriber)

    def _sync_geofences(self) -> None:
        """Subscribes first, then asks mission_manager for its current zones,
        so an update can't fall between the two. Without mission_manager the
        query finds nothing and the local zones stay in effect."""
        subscriber = self._session.declare_subscriber(
            keys.geofences(), _direct(lambda sample: self._apply_geofences(sample.payload, sample.key_expr))
        )
        self._subscribers.append(subscriber)

        try:
            for reply in self._session.get(keys.geofences(), timeout=GEOFENCE_QUERY_TIMEOUT_SEC):
                if reply.ok is not None:
                    self._apply_geofences(reply.ok.payload, reply.ok.key_expr)
        except zenoh.ZError as exc:
            logger.warning("Geofence query failed, keeping the local zones: %s", exc)

    def _apply_geofences(self, payload, key_expr) -> None:
        try:
            geofences = codec.decode_geofences(bytes(payload))
        except ValueError as exc:
            logger.warning("Rejecting geofences on %s, keeping the previous zones: %s", key_expr, exc)
            return

        with self._geofences_lock:
            if geofences["updated_at"] <= self._geofences["updated_at"]:
                return  # A repeat or an out-of-order update.
            self._geofences = geofences
            try:
                geofence_store.save(self._geofence_path, geofences)
            except OSError as exc:
                logger.error("Couldn't save geofences to %s, using them until restart: %s", self._geofence_path, exc)
            logger.info("Geofences updated: %d zone(s)", len(geofences["restricted_zones"]))
            for callback in self._geofence_callbacks:
                try:
                    callback(copy.deepcopy(geofences))
                except Exception:
                    logger.exception("on_geofences callback raised")

    def subscribe_skeletons(self, device_id: str = "*") -> Iterator[dict]:
        """Returns a blocking generator of skeleton frame dicts. Frames are
        buffered in a ring of `max_queue`; when it's full the oldest are
        dropped, so a slow consumer processes recent frames instead of
        falling behind."""
        session = self._require_session()
        subscriber = session.declare_subscriber(
            keys.device_skeleton(device_id), zenoh.handlers.RingChannel(self.max_queue)
        )
        self._subscribers.append(subscriber)

        def _frames():
            for sample in subscriber:
                frame = _decode(codec.decode_skeleton, sample)
                if frame is not None:
                    yield frame

        return _frames()

    def on_skeleton(self, callback: Callable[[dict], None], device_id: str = "*") -> None:
        """Calls `callback` with every skeleton frame dict, for callers that
        run their own threads and queues. Nothing is buffered or dropped.

        `callback` runs on Zenoh's thread: keep it short (e.g. hand the
        frame to your own queue), since a slow callback delays every other
        message on this session.
        """
        session = self._require_session()

        def _on_sample(sample) -> None:
            frame = _decode(codec.decode_skeleton, sample)
            if frame is None:
                return
            try:
                callback(frame)
            except Exception:
                logger.exception("on_skeleton callback raised")

        subscriber = session.declare_subscriber(keys.device_skeleton(device_id), _direct(_on_sample))
        self._subscribers.append(subscriber)

    def on_device_state(self, callback: Callable[[dict], None], device_id: str = "*") -> None:
        """Calls `callback` with every state dict (`device_id`, `pose`,
        `timestamp`, plus any fields the bridge adds). `pose` is None while a
        robot isn't localized. `callback` runs on Zenoh's thread: keep it
        short."""
        session = self._require_session()

        def _on_sample(sample) -> None:
            state = _decode_device_state(sample)
            if state is None:
                return
            try:
                callback(state)
            except Exception:
                logger.exception("on_device_state callback raised for %s", state["device_id"])

        subscriber = session.declare_subscriber(keys.device_state(device_id), _direct(_on_sample))
        self._subscribers.append(subscriber)

    def device_state(self, device_id: str, max_age_sec: float | None = None) -> dict | None:
        """Latest state of `device_id`, or None if none has arrived, or the
        latest one arrived more than `max_age_sec` ago. Its `pose` is None
        while a robot isn't localized. Safe from any thread."""
        self._require_session()
        with self._device_states_lock:
            entry = self._device_states.get(device_id)
            if entry is None or _is_stale(entry[1], max_age_sec):
                return None
            return copy.deepcopy(entry[0])

    def device_states(self, max_age_sec: float | None = None) -> dict[str, dict]:
        """Latest state of every device, leaving out any older than
        `max_age_sec`. Safe from any thread."""
        self._require_session()
        with self._device_states_lock:
            return {
                device_id: copy.deepcopy(state)
                for device_id, (state, received_at) in self._device_states.items()
                if not _is_stale(received_at, max_age_sec)
            }

    def on_geofences(self, callback: Callable[[dict], None]) -> None:
        """Calls `callback` with the full zone set (`updated_at`,
        `restricted_zones`) after every accepted update from mission_manager.
        Register it before reading geofences(), so no update falls in between.

        `callback` runs on Zenoh's thread: keep it short (e.g. put it on a
        `queue.Queue` the main loop drains).
        """
        self._require_session()
        self._require_geofence_path()
        with self._geofences_lock:
            self._geofence_callbacks.append(callback)

    def geofences(self) -> dict:
        """The current zone set (`updated_at`, `restricted_zones`): the latest
        from mission_manager, otherwise what `geofence_path` holds. Safe from
        any thread."""
        self._require_session()
        self._require_geofence_path()
        with self._geofences_lock:
            return copy.deepcopy(self._geofences)

    def publish_anomaly(
        self,
        *,
        anomaly_id: str,
        detected_at: float,
        source_device_id: str,
        types: list[str],
        x: float,
        y: float,
        confidence: float,
        degrade_sec: float,
    ) -> dict:
        """Publishes on `anomalies/{anomaly_id}/state`. The first publish of
        an `anomaly_id` creates the anomaly on mission_manager, every later
        one refreshes it -- pass every field each time. `updated_at` is set
        to the current time. Raises ValueError naming any field that breaks
        the contract. Returns the payload that was sent."""
        session = self._require_session()

        data, payload = codec.encode_anomaly_state({
            "anomaly_id": anomaly_id,
            "detected_at": detected_at,
            "updated_at": time.time(),
            "source_device_id": source_device_id,
            "types": types,
            "x": x,
            "y": y,
            "confidence": confidence,
            "degrade_sec": degrade_sec,
        })
        session.put(keys.anomaly_state(anomaly_id), data)
        return payload

    def on_anomaly_resolved(self, callback: Callable[[dict], None]) -> None:
        """Calls `callback` with a feedback dict (`anomaly_id`,
        `resolution`, `resolved_at`, plus any fields the backend adds) for
        every anomaly the operator resolves on mission_manager -- including
        ones this process never published, which the caller just ignores.

        `callback` runs on Zenoh's thread: keep it short (e.g. put it on a
        `queue.Queue` the main loop drains), and lock any state it shares
        with other threads.
        """
        session = self._require_session()

        def _on_sample(sample) -> None:
            feedback = _decode(codec.decode_anomaly_feedback, sample)
            if feedback is None:
                return
            key_expr = str(sample.key_expr)
            if key_expr != keys.anomaly_feedback(feedback["anomaly_id"]):
                logger.warning("Discarding feedback for %s published on %s", feedback["anomaly_id"], key_expr)
                return
            try:
                callback(feedback)
            except Exception:
                logger.exception("on_anomaly_resolved callback raised for %s", feedback["anomaly_id"])

        subscriber = session.declare_subscriber(keys.anomaly_feedback("*"), _direct(_on_sample))
        self._subscribers.append(subscriber)


def new_anomaly_id() -> str:
    return str(uuid.uuid4())


def _is_stale(received_at: float, max_age_sec: float | None) -> bool:
    return max_age_sec is not None and time.monotonic() - received_at > max_age_sec


def _decode_device_state(sample) -> dict | None:
    state = _decode(codec.decode_device_state, sample)
    if state is None:
        return None
    key_expr = str(sample.key_expr)
    if key_expr != keys.device_state(state["device_id"]):
        logger.warning("Discarding state for %s published on %s", state["device_id"], key_expr)
        return None
    return state


def _decode(decoder: Callable[[bytes], dict], sample) -> dict | None:
    try:
        return decoder(bytes(sample.payload))
    except ValueError as exc:
        logger.warning("Discarding malformed payload on %s: %s", sample.key_expr, exc)
        return None


def _direct(on_sample: Callable) -> "zenoh.handlers.Callback":
    # zenoh-python's default for a plain callable runs it on a non-daemon
    # Python thread that only ends when the subscriber is undeclared, so a
    # process that exits without close() (e.g. on an uncaught exception)
    # hangs forever. Calling it directly on Zenoh's own thread avoids that.
    return zenoh.handlers.Callback(on_sample, indirect=False)
