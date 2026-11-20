
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# camera_unhealthy: a tower's camera can't be trusted (status.camera_health);
# published at the tower's own position. The others are about people.
AnomalyType = Literal["lying_down", "loitering", "trespassing", "camera_unhealthy"]


# Payload on anomalies/{anomaly_id}/state -- validated before it is sent.
class AnomalyState(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    anomaly_id: str                = Field(min_length=1)
    detected_at: float             = Field(gt=0.0)
    updated_at: float              = Field(gt=0.0)
    source_device_id: str          = Field(min_length=1)
    frame_id: Literal["map"]       = "map"
    types: tuple[AnomalyType, ...] = Field(min_length=1)
    x: float
    y: float
    confidence: float              = Field(ge=0.0, le=1.0)
    degrade_sec: float             = Field(gt=0.0)

    @field_validator("anomaly_id")
    @classmethod
    def _check_uuid(cls, value: str) -> str:
        uuid.UUID(value)
        return value

    @field_validator("types")
    @classmethod
    def _check_unique_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("types must not contain duplicates")
        return value


# Payload on anomalies/{anomaly_id}/feedback -- lenient, so fields the
# backend adds later are kept and new resolution values still get through.
class AnomalyFeedback(BaseModel):
    model_config = ConfigDict(extra="allow")

    anomaly_id: str
    resolution: str  # known values: "true_positive", "false_positive"
    resolved_at: float


class DevicePose(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="allow")

    frame_id: Literal["map"] = "map"
    x: float
    y: float
    yaw: float


# Payload on devices/{device_id}/state -- lenient, so fields the bridge adds
# later are kept. Only what a detector relies on is required.
class DeviceState(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="allow")

    device_id: str          = Field(min_length=1)
    pose: DevicePose | None  # None while a robot isn't localized.
    timestamp: float


class GeofenceZone(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    frame_id: Literal["map"]        = "map"
    polygon: list[tuple[float, float]] = Field(min_length=3)


# Reply to a query on geofences/restricted_zones, and config/geofences.yaml:
# the full set of zones. An empty set is valid and means no restricted zones.
class Geofences(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    restricted_zones: dict[str, GeofenceZone]
