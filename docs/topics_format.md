# Zenoh Topics Format

The Zenoh topics around Anomaly Detection. Every payload is JSON.

```mermaid
flowchart LR
    BR["zenoh_bridge"]
    AD["Anomaly Detection"]
    MM["mission_manager"]

    BR -->|"devices/{device_id}/skeleton"| AD
    BR -->|"devices/{device_id}/state"| AD
    BR -->|"devices/{device_id}/state"| MM
    AD -->|"anomalies/{anomaly_id}/state"| MM
    MM -->|"anomalies/{anomaly_id}/feedback"| AD
    AD -.->|"query geofences/restricted_zones"| MM
    MM -.->|"reply: full zone set"| AD
```

## 1. Skeleton Frame

### 1.1 Key

```
devices/{device_id}/skeleton   # zenoh_bridge -> Anomaly Detection
```

Published once per processed camera frame. A frame with no persons is valid.
While a device has no valid pose, the bridge drops its frames, so nothing
arrives on this key.

### 1.2 JSON format

The same shape is used for a dumped JSON file when testing offline.

```json
{
  "device_id": "iot-01",
  "timestamp": 1793721600.125,
  "frame_index": 42,
  "persons": [
    {
      "person_id": 7,
      "score": 0.96,
      "joints": [[4.23, 1.88, 1.64, 0.97], [null, null, null, 0.91], "... 17 total"],
      "connections": [[15, 13], [13, 11], "... 19 total"]
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `device_id` | Which device this came from |
| `timestamp` | Frame capture time, epoch seconds |
| `frame_index` | Frame counter |
| `persons[].person_id` | Tracker ID, stable while tracked and unique per device only |
| `persons[].score` | Detection confidence |
| `persons[].joints` | 17 COCO joints as `[X, Y, Z, confidence]`. `X`, `Y`, `Z` are map-frame meters, and `Z` is the height above the ground. `X`, `Y`, `Z` are all `null` when the joint has no usable position, and `confidence` is kept |
| `persons[].connections` | 19 `[i, j]` joint-index pairs, always the same |

There is no per-person position: Anomaly Detection derives it from the joints.
The bridge uses the latest device pose for the map transform, so on a moving
robot the joints can lag behind the capture time.

## 2. Anomalies

```
anomalies/{anomaly_id}/state      # Anomaly Detection -> mission_manager
anomalies/{anomaly_id}/feedback   # mission_manager -> Anomaly Detection
```

### 2.1 Anomaly state

The first message for an `anomaly_id` creates the anomaly. Every later message
with the same id refreshes it, and carries every field again.

```json
{
  "anomaly_id": "6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b",
  "types": ["lying_down", "loitering"],
  "x": 12.4,
  "y": -3.1,
  "frame_id": "map",
  "confidence": 0.92,
  "source_device_id": "iot-01",
  "detected_at": 1759665600.123,
  "updated_at": 1759665620.456,
  "degrade_sec": 30.0
}
```

| Field | Meaning |
|---|---|
| `anomaly_id` | UUID4, the same for the whole event |
| `types` | Non-empty list of `"lying_down"`, `"loitering"`, `"trespassing"`, `"camera_unhealthy"`, no duplicates. One event with several types is **one** anomaly. Each refresh sends the full current list. `"camera_unhealthy"` is never combined with the others (see below) |
| `x`, `y` | Map-frame position in meters, finite (never `null` / `NaN`) |
| `frame_id` | Always `"map"` |
| `confidence` | 0 to 1 |
| `source_device_id` | Device whose stream showed the event. Doesn't change on refresh |
| `detected_at` | Epoch seconds when the event started. Doesn't change on refresh |
| `updated_at` | Epoch seconds when this message was published |
| `degrade_sec` | Grace period: how long mission_manager keeps the anomaly after this message if no refresh follows. Chosen by Anomaly Detection, > 0 |

**Lifetime.** mission_manager keeps an anomaly until

```
expires_at = max(previous_expires_at, receive_time + degrade_sec)
```

`receive_time` is when mission_manager receives the message, so device clock
differences don't matter. Refreshes only ever extend the lifetime. There is no
"end" message: when refreshes stop, the anomaly degrades on its own. An anomaly
under investigation by a robot is never removed by expiry.

**Camera unhealthy.** When a tower's `status.camera_health` (section 3) reports
a problem, Anomaly Detection publishes one anomaly for that tower:

| Field | Value |
|---|---|
| `types` | `["camera_unhealthy"]` only |
| `x`, `y` | The tower's own position |
| `confidence` | `1.0`: a convention, not a probability |
| `source_device_id` | The tower |
| `anomaly_id` | The same for the whole unhealthy episode |
| `degrade_sec` | `1.0`, refreshed with every device state of the tower (about 2 Hz), so it clears soon after the camera recovers |

- It starts when any of `occluded`, `overexposed`, `depth_degraded` is true.
- While it lasts, the tower's other anomalies are suspended: not created,
  refreshed or published, so they degrade on mission_manager.
- It ends when fresh health data has `has_sufficient_samples` true and all
  three flags false: it is no longer published and degrades. Suspended
  anomalies that haven't expired are published again, with their original
  `detected_at`.

mission_manager draws it on the tower's own marker (the reasons come from the
tower's `status.camera_health`), and sends the robot to look without a verdict,
so no feedback is published for it.

### 2.2 Anomaly feedback

Published by mission_manager when the operator verifies or dismisses an anomaly.

```json
{
  "anomaly_id": "6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b",
  "resolution": "true_positive",
  "resolved_at": 1759666000.0
}
```

| Field | Meaning |
|---|---|
| `anomaly_id` | The resolved anomaly. Must match the `{anomaly_id}` in the key |
| `resolution` | `"true_positive"` or `"false_positive"` |
| `resolved_at` | Epoch seconds |

After a resolution, Anomaly Detection stops publishing that id. Delivery is
best-effort, so mission_manager also ignores refreshes of resolved anomalies.

## 3. Device state

```
devices/{device_id}/state 
```

An IoT device has a fixed pose, and no battery or speed:

```json
{
  "device_id": "iot-01",
  "type": "iot",
  "pose": {"frame_id": "map", "x": -50.0, "y": 65.0, "yaw": 0.0},
  "timestamp": 1793721600.125,
  "battery": null,
  "speed": null,
  "status": {
    "fov_deg": 69.0,
    "fov_range_m": 15.0,
    "camera_health": {"has_sufficient_samples": true, "occluded": false, "overexposed": false, "depth_degraded": false}
  }
}
```

A robot that isn't localized has `pose: null`:

```json
{
  "device_id": "husky-01",
  "type": "robot",
  "pose": null,
  "timestamp": 1793721600.125,
  "battery": 87.0,
  "speed": 0.0,
  "status": {"state": "notready", "mode": null, "reason": "status_stale", "goal_id": null}
}
```

| Field | Meaning |
|---|---|
| `device_id` | Must match the `{device_id}` in the key |
| `type` | `"robot"` or `"iot"` |
| `pose` | `frame_id` is always `"map"`, `x`, `y` in meters, `yaw` in radians, counter-clockwise from the map +x axis, with `x` east and `y` north. `null` until a robot is localized, and when its localization goes stale |
| `timestamp` | Epoch seconds |
| `battery` | Percent from 0 to 100, `null` when unknown or on an IoT device |
| `speed` | m/s, negative when driving backwards, `null` when unknown or on an IoT device |
| `status.state`, `.mode`, `.reason`, `.goal_id` | Robot only. `state` is `notready`, `ready`, `navigating`, `arrived` or `failure`. The other three are `null` when empty |
| `status.fov_deg`, `.fov_range_m` | Camera field of view, only when the device configures it |
| `status.camera_health` | The camera health node's flags (`patrolknight_msgs/CameraHealthStatus`), copied unchanged by zenoh_bridge. Absent: not monitored. `null`: monitored, but no health message for 2 s. Object: the latest result. `has_sufficient_samples` is true when the 2 s window holds at least 8 RGB-D samples; when false, the other flags keep their last values. `occluded`: too few strong edges after smoothing. `overexposed`: near-white, low-detail pixels cover at least 25 % of the image. `depth_degraded`: at least 90 % of depth pixels invalid |

Anomaly Detection requires `device_id`, `pose` and `timestamp`, and keeps any
other fields as they are.

## 4. Geofences

```
geofences/restricted_zones  
```

Nothing is published on this key. mission_manager declares a queryable, and
replies with the **full** zone set whenever Anomaly Detection asks. Without
mission_manager there is no reply, and Anomaly Detection keeps using
`config/geofences.yaml`, which has the same shape.

```json
{
  "restricted_zones": {
    "zone_1": {
      "frame_id": "map",
      "polygon": [[1.0, -1.0], [3.0, -1.0], [3.0, 1.0], [1.0, 1.0]]
    }
  }
}
```

| Field | Meaning |
|---|---|
| `restricted_zones` | Zone ID to zone. An empty object means there are no restricted zones |
| `restricted_zones.*.frame_id` | Always `"map"` |
| `restricted_zones.*.polygon` | At least 3 finite `[x, y]` vertices, meters |

An invalid reply is rejected as a whole, and the last known zones stay in
effect.
