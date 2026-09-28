import json
import time
import uuid
import zenoh
import logging

from . import keys
from .utils import iso8601_now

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

    def subscribe_skeletons(self, device_id: str = "*"):
        session = self._require_session()
        subscriber = session.declare_subscriber(
            keys.device_skeleton(device_id), zenoh.handlers.RingChannel(self.max_queue)
        )
        self._subscribers.append(subscriber)

        def _frames():
            for sample in subscriber:
                try:
                    yield json.loads(bytes(sample.payload).decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    logger.warning("Discarding malformed skeleton payload: %s", exc)

        return _frames()

    def publish_anomaly(
        self,
        x: float,
        y: float,
        anomaly_type: str,
        confidence: float | None = None,
        *,
        source_device_id: str | None = None,
        description: str | None = None,
        frame_id: str = "map",
        anomaly_id: str | None = None,
    ) -> dict:
        session = self._require_session()

        anomaly_id = anomaly_id or f"anomaly-{uuid.uuid4().hex[:8]}"
        now = iso8601_now()
        payload = {
            "anomaly_id": anomaly_id,
            "x": x,
            "y": y,
            "frame_id": frame_id,
            "status": "detected",
            "detected_at": now,
            "updated_at": now,
            "source_device_id": source_device_id,
            "description": description,
            "confidence": confidence,
            "type": anomaly_type,
        }
        session.put(keys.anomaly_state(anomaly_id), json.dumps(payload).encode("utf-8"))
        return payload
