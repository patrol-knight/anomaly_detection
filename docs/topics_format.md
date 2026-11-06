# ROS2/Zenoh Topics Format

The JSON formats exchanged around Anomaly Detection:

1. **Skeleton frame**: what the bridge node hands to Anomaly Detection
   (same shape gets dumped to a JSON file for offline testing).
2. **Anomaly state**: what Anomaly Detection publishes for the backend, and
   **anomaly feedback**: what the backend sends back when the operator
   resolves an anomaly.
3. **Device state**: each device's latest pose, from the bridge node.
4. **Geofences**: the restricted zones, from the backend.

```mermaid
flowchart LR
    SD["Skeleton Detection<br/>ROS2 Node"]
    BR["Bridge Node"]
    AD["Anomaly Detection"]
    BE["Backend"]

    SD -->|"ROS2 Topic"| BR
    BR -->|"skeleton frame"| AD
    AD -->|"anomaly state"| BE
    BE -->|"anomaly feedback"| AD
    BR -->|"device state"| AD
    BE -->|"geofences"| AD
    SD -.->|"dump to JSON"| AD
```

## 1. Skeleton Detection

### 1.1 ROS2 topic (source)

The skeleton detection node publishes the topic `/skeleton_detection/frame` as `patrolknight_msgs/msg/SkeletonFrame3D` once per processed input frame, and the zenoh bridge node subscribes to it and turns it into zenoh topics:

```sh
# SkeletonFrame3D.msg
std_msgs/Header header
int32 frame_index
PersonSkeleton3D[] persons

# PersonSkeleton3D.msg
int32 person_id
float32 score
float32[68] joints_xyzc
int32[] connections
```

In `PersonSkeleton3D.msg`:
- `joints_xyzc` is 17 COCO joints flattened into one array as consecutive `[X, Y, Z, confidence]` values (68 floats). `X`, `Y`, `Z` are meters in the **camera colour optical frame** (`x` right, `y` down, `z` forward), not the map frame. All three are `NaN` when the joint has no usable position: its confidence is below the threshold, or it has no valid depth reading. `confidence` always keeps the original joint score.
- `connections` is 19 joint-index pairs flattened into one array (38 ints), always the same fixed set per frame.

Only tracked persons are published. A frame with no persons is valid.

### 1.2 JSON format

This is what the bridge node hands to Anomaly Detection on
`devices/{device_id}/skeleton` (same shape read back from a dumped file for
offline testing): the ROS2 arrays above reshaped into nested per-joint/per-pair
arrays, with `device_id` added. The bridge transforms every joint from the
camera optical frame into the map frame using the camera mounting offset and
the device pose. Anomaly Detection derives a person's map position from the
joints. While a device has no valid pose, the bridge drops its frames, so
nothing arrives on this key.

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
| `device_id` | which device this came from |
| `timestamp` | epoch seconds |
| `frame_index` | frame counter |
| `persons[].person_id` | tracker ID, stable while tracked |
| `persons[].score` | detection confidence |
| `persons[].joints` | 17 COCO joints as `[X, Y, Z, confidence]`, map frame, meters. `Z` is the height above the ground. `X`, `Y`, `Z` are all `null` when the joint has no usable position, and `confidence` is kept |
| `persons[].connections` | 19 `[i, j]` joint-index pairs (fixed, always the same) |

This is the same shape either way — live over the bridge, or read back from
a dumped JSON file for testing without a live pipeline running.

## 2. Anomalies

```
anomalies/{anomaly_id}/state      Anomaly Detection -> backend
anomalies/{anomaly_id}/feedback   backend -> Anomaly Detection
```

Each key has exactly one writer.

### 2.1 Anomaly state

Published by Anomaly Detection. The first message for an `anomaly_id`
creates the anomaly. Every later message with the same id refreshes it, and
carries every field again.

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
| `types` | Non-empty list of `"lying_down"`, `"loitering"`, `"trespassing"`, no duplicates. One event with several types is **one** anomaly. Each refresh sends the full current list. |
| `x`, `y` | Map-frame position in meters, finite (never `null` / `NaN`) |
| `frame_id` | Always `"map"` |
| `confidence` | 0 to 1 |
| `source_device_id` | Device whose stream showed the event. Doesn't change on refresh. |
| `detected_at` | Unix epoch seconds when the event started. Doesn't change on refresh. |
| `updated_at` | Unix epoch seconds when this message was published |
| `degrade_sec` | Grace period: how long the backend keeps the anomaly after this message if no refresh follows. Chosen by Anomaly Detection, > 0. |

**Lifetime.** The backend keeps an anomaly until

```
expires_at = max(previous_expires_at, receive_time + degrade_sec)
```

`receive_time` is when the backend receives the message, so device clock
differences don't matter. Refreshes only ever extend the lifetime. There is
no "end" message: when refreshes stop, the anomaly degrades on its own. An
anomaly under investigation by a robot is never removed by expiry.

### 2.2 Anomaly feedback

Published by the backend when the operator verifies or dismisses an anomaly.

```json
{
  "anomaly_id": "6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b",
  "resolution": "true_positive",
  "resolved_at": 1759666000.0
}
```

| Field | Meaning |
|---|---|
| `anomaly_id` | The resolved anomaly |
| `resolution` | `"true_positive"` or `"false_positive"`.|
| `resolved_at` | Unix epoch seconds |

After a resolution, Anomaly Detection stops publishing that id. Delivery is
best-effort, so the backend also ignores refreshes of resolved anomalies.

## 3. Device state

```
devices/{device_id}/state   Bridge node -> Anomaly Detection, backend
```

Published by the bridge node. Anomaly Detection reads each device's latest
pose from it.

An IoT device has a fixed pose, and no battery or speed:

```json
{
  "device_id": "iot-01",
  "type": "iot",
  "pose": {"frame_id": "map", "x": -50.0, "y": 65.0, "yaw": 0.0},
  "timestamp": 1793721600.125,
  "battery": null,
  "speed": null,
  "status": {"fov_deg": 69.0, "fov_range_m": 15.0}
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
| `pose` | `frame_id` is always `"map"`, `x`, `y` in meters, `yaw` in radians. `null` until a robot is localized, and when its localization goes stale |
| `timestamp` | Epoch seconds |
| `battery` | Percent from 0 to 100, `null` when unknown or on an IoT device |
| `speed` | m/s, negative when driving backwards, `null` when unknown or on an IoT device |
| `status.state`, `.mode`, `.reason`, `.goal_id` | Robot only. `state` is `notready`, `ready`, `navigating`, `arrived` or `failure`. The other three are `null` when empty |
| `status.fov_deg`, `.fov_range_m` | Camera field of view, only when the device configures it |

Anomaly Detection requires `device_id`, `pose` and `timestamp`, and keeps any
other fields as they are.

## 4. Geofences

```
geofences/restricted_zones   backend -> Anomaly Detection
```

Published by the backend with the **full** zone set, on every change and once
at startup. The backend also answers queries on the same key with the current
set, so an Anomaly Detection process that starts later gets it. Without the
backend, Anomaly Detection uses `config/geofences.yaml`, which has the same
shape and is replaced by every accepted update.

```json
{
  "updated_at": 1759665600.0,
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
| `updated_at` | Epoch seconds, must grow with every change. A message that isn't newer than the current zones is ignored |
| `restricted_zones` | Zone ID to zone. An empty object means the operator removed every zone |
| `restricted_zones.*.frame_id` | Always `"map"` |
| `restricted_zones.*.polygon` | At least 3 finite `[x, y]` vertices, meters |

An invalid message is rejected as a whole, and the previous zones stay in
effect.
