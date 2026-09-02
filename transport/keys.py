"""Zenoh key-expression builders for the mission-manager wire contract.

Mirrors zenoh_bridge/include/zenoh_bridge/contract/keys.hpp -- this is the
one place in this repo the "mission-manager/..." namespace is spelled out.
"""


def device_state(device_id: str = "*") -> str:
    return f"mission-manager/devices/{device_id}/state"


def device_skeleton(device_id: str = "*") -> str:
    # Not published by anything yet -- see ZenohTransport.subscribe_skeletons.
    return f"mission-manager/devices/{device_id}/skeleton"


def anomaly_state(anomaly_id: str) -> str:
    return f"mission-manager/anomalies/{anomaly_id}/state"
