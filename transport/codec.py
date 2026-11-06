"""The only place that knows the wire encoding (JSON today). Switching to
another encoding, e.g. protobuf, means changing this file only: callers of
ZenohTransport keep getting and passing the same plain dicts."""

import json

from .messages import AnomalyFeedback, AnomalyState, DeviceState, Geofences


def encode_anomaly_state(fields: dict) -> tuple[bytes, dict]:
    """Validates `fields` against the contract and encodes them. Raises
    ValueError (pydantic's ValidationError) naming the bad field. Returns
    the encoded bytes and the validated payload as a dict."""
    payload = AnomalyState(**fields).model_dump(mode="json")
    return json.dumps(payload).encode("utf-8"), payload


def decode_skeleton(data: bytes) -> dict:
    """Raises ValueError if `data` isn't a JSON object."""
    frame = json.loads(data.decode("utf-8"))
    if not isinstance(frame, dict):
        raise ValueError(f"expected a JSON object, got {type(frame).__name__}")
    return frame


def decode_device_state(data: bytes) -> dict:
    """Raises ValueError if a required field is missing or malformed."""
    return DeviceState.model_validate_json(data).model_dump()


def decode_geofences(data: bytes) -> dict:
    """Raises ValueError if any part of the zone set is invalid."""
    return Geofences.model_validate_json(data).model_dump(mode="json")


def decode_anomaly_feedback(data: bytes) -> dict:
    """Raises ValueError if a required field is missing or malformed."""
    return AnomalyFeedback.model_validate_json(data).model_dump()
