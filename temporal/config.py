from dataclasses import dataclass

MS_TO_NS = 1_000_000

# Retention must cover a target's left endpoint (target - R) at the moment the target is finalized,
# which is when source time reaches target + 2R (right endpoint + its future ID evidence).
MIN_RETENTION_RADII = 3


class UnknownDeviceError(ValueError):
    """A skeleton frame arrived from a device_id with no per-device resampler configuration."""

    def __init__(self, device_id) -> None:
        super().__init__(f"no temporal resampler configured for device_id {device_id!r}; frame rejected")
        self.device_id = device_id


@dataclass(frozen=True)
class DeviceConfig:
    raw_buffer_retention_ms: int
    search_radius_ms: int  # R: inclusive radius on each side of a search center, used by both stages

    @property
    def retention_ns(self) -> int:
        return self.raw_buffer_retention_ms * MS_TO_NS

    @property
    def radius_ns(self) -> int:
        return self.search_radius_ms * MS_TO_NS


@dataclass(frozen=True)
class ResamplerConfig:
    target_fps: int
    queue_maxlen: int
    devices: dict  # device_id -> DeviceConfig


def _positive_int(value, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def parse_device_config(device_id: str, raw) -> DeviceConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"devices.{device_id} must be a mapping, got {type(raw).__name__}")
    unknown = set(raw) - {"raw_buffer_retention_ms", "search_radius_ms"}
    if unknown:
        raise ValueError(f"devices.{device_id}: unknown keys {sorted(unknown)}")
    retention = _positive_int(raw.get("raw_buffer_retention_ms"), f"devices.{device_id}.raw_buffer_retention_ms")
    radius = _positive_int(raw.get("search_radius_ms"), f"devices.{device_id}.search_radius_ms")
    if retention < MIN_RETENTION_RADII * radius:
        raise ValueError(
            f"devices.{device_id}: raw_buffer_retention_ms ({retention}) must be >= "
            f"{MIN_RETENTION_RADII} * search_radius_ms ({MIN_RETENTION_RADII * radius})"
        )
    return DeviceConfig(raw_buffer_retention_ms=retention, search_radius_ms=radius)


def parse_resampler_config(raw) -> ResamplerConfig:
    """Validate config/temporal_resampler.yaml. Every device must be listed explicitly."""
    if not isinstance(raw, dict):
        raise ValueError("temporal resampler config must be a mapping")
    devices = raw.get("devices")
    if not isinstance(devices, dict) or not devices:
        raise ValueError("temporal resampler config needs a non-empty 'devices' mapping")
    return ResamplerConfig(
        target_fps=_positive_int(raw.get("target_fps"), "target_fps"),
        queue_maxlen=_positive_int(raw.get("queue_maxlen"), "queue_maxlen"),
        devices={str(d): parse_device_config(str(d), cfg) for d, cfg in devices.items()},
    )
