import json
import time
import uuid
import zenoh
import logging
from typing import Callable, Iterator

from . import codec, keys

logger = logging.getLogger(__name__)


class ZenohTransport(object):
    def __init__(
        self, 
        router: str = "tcp/localhost:7447", 
        mode: str = "client", 
        max_queue: int = 128
    ) -> None:
        self._router = router
        self._mode = mode
        self._session = None
        self._subscribers: list = []
        self.max_queue = max_queue

    def connect(self, retry_interval_sec: float = 1.0) -> "ZenohTransport":
        if self._session is not None:
            return self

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
