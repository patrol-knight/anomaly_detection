"""The local copy of the restricted zones: a YAML file with the same shape as
the Zenoh reply, so anomaly detection still has zones without mission_manager."""

import os

import yaml

from .messages import Geofences

HEADER = "# Restricted zones. Replaced by ZenohTransport when mission_manager has different ones.\n"


def load(path: str) -> dict:
    """Raises OSError if `path` can't be read, ValueError if its zones are invalid."""
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a mapping, got {type(raw).__name__}")
    raw["restricted_zones"] = raw.get("restricted_zones") or {}
    return Geofences(**raw).model_dump(mode="json")


def save(path: str, geofences: dict) -> None:
    """Replaces `path` in one step, so a crash can't leave a half-written file."""
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as f:
        f.write(HEADER)
        yaml.safe_dump(geofences, f, sort_keys=False, default_flow_style=None)
    os.replace(temporary, path)
