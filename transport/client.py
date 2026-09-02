import json
import uuid
import logging

from typing import Callable
from datetime import datetime, timezone

from . import keys

logger = logging.getLogger(__name__)


def _iso8601_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ZenohTransport:
    """Zenoh pub/sub, wrapped as class methods so detection code never has
    to import `zenoh` or know a single key expression.

    Real `zenoh` is imported lazily inside `connect()`, so this module stays
    importable without `eclipse-zenoh` installed.

    Usage:
        with ZenohTransport(router="tcp/localhost:7447") as transport:
            transport.subscribe_device_states(on_device_state)
            transport.publish_anomaly(x, y, "lying_down", confidence=0.9)
    """

    def __init__(self, router: str = "tcp/localhost:7447", mode: str = "client") -> None:
        self._router = router
        self._mode = mode
        self._session = None
        self._subscribers: list = []

    def connect(self) -> "ZenohTransport":
        if self._session is not None:
            return self  # already connected; idempotent

        import zenoh  # isolated import: only required once a transport actually connects

        config = zenoh.Config()
        config.insert_json5("mode", json.dumps(self._mode))
        config.insert_json5("connect/endpoints", json.dumps([self._router]))
        self._session = zenoh.open(config)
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

    def subscribe_device_states(
        self, callback: Callable[[dict], None], device_id: str = "*"
    ) -> None:
        """Subscribes to mission-manager/devices/{device_id}/state and calls
        `callback(payload)` with the decoded JSON body per sample -- the
        same DeviceState shape mission_manager/backend/models/device.py
        defines (device_id, type, pose: {x, y, ...}, ...). A malformed
        payload is logged and dropped rather than raised into Zenoh's own
        callback thread.
        """
        session = self._require_session()

        def _on_sample(sample) -> None:
            try:
                payload = json.loads(bytes(sample.payload).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                logger.warning("Discarding malformed device-state payload: %s", exc)
                return
            callback(payload)

        subscriber = session.declare_subscriber(keys.device_state(device_id), _on_sample)
        self._subscribers.append(subscriber)

    def subscribe_skeletons(self, device_id: str = "*"):
        """TODO: not implemented yet.

        skeleton_detection's Zenoh wire payload isn't finalized (no
        zenoh_bridge relay publishes it yet -- see
        skeleton_detection/msg/SkeletonFrame + PersonSkeleton for the ROS
        shape this will eventually mirror). Pull style, not callback style
        -- once implemented this returns a blocking handle you iterate
        yourself, so your detection loop stays explicit:

            transport = ZenohTransport(...).connect()
            skeletons = transport.subscribe_skeletons()
            for frame in skeletons:
                finding = detector.detect(frame)
                if finding is not None:
                    transport.publish_anomaly(...)

        `frame` will be JSON-decoded, shaped roughly as `{"device_id": ...,
        "time": ..., "frame_index": ..., "persons": [{"person_id": ...,
        "score": ..., "bbox": [...], "joints": [...],
        "position": {"x": ..., "y": ...}}, ...]}`.

        To implement: `return self._require_session().declare_subscriber(
        keys.device_skeleton(device_id))` -- passing no `handler` makes
        declare_subscriber return an iterable/`.recv()`-able handle instead
        of requiring a callback (see subscribe_device_states above for the
        callback-style alternative, used there for consistency with
        mission_manager/backend's own ZenohGateway).
        """
        raise NotImplementedError(
            "ZenohTransport.subscribe_skeletons is not implemented yet -- "
            "see the TODO in transport/client.py"
        )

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
        """Publishes an Anomaly-shaped payload to
        mission-manager/anomalies/{anomaly_id}/state -- picked up as-is by
        the backend's ZenohGateway.ingest_anomaly_payload() (see
        mission_manager/backend/models/anomaly.py for the exact shape;
        note the wire field is `type`, not `anomaly_type`). Returns the
        dict that was published.
        """
        session = self._require_session()

        anomaly_id = anomaly_id or f"anomaly-{uuid.uuid4().hex[:8]}"
        now = _iso8601_now()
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
