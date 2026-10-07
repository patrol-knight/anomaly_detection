

def device_skeleton(device_id: str = "*") -> str:
    return f"devices/{device_id}/skeleton"


def anomaly_state(anomaly_id: str) -> str:
    return f"anomalies/{anomaly_id}/state"


def anomaly_feedback(anomaly_id: str = "*") -> str:
    return f"anomalies/{anomaly_id}/feedback"
