# ROS2/Zenoh Topics Format

The JSON formats exchanged around Anomaly Detection:

1. **Skeleton frame**: what the bridge node hands to Anomaly Detection
   (same shape gets dumped to a JSON file for offline testing).
2. **Anomaly state**: what Anomaly Detection publishes for the backend, and
   **anomaly feedback**: what the backend sends back when the operator
   resolves an anomaly.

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
    SD -.->|"dump to JSON"| AD
```

## 1. Skeleton Detection

### 1.1 ROS2 topic (source)

The skeleton detection node publishes the topic `/skeleton_detection/frame` as `patrolknight_msgs/msg/SkeletonFrame` once per processed input frame, and the zenoh bridge node subscribes to it and turns it into zenoh topics:

```sh
# SkeletonFrame.msg
std_msgs/Header header
int32 frame_index
float64 timestamp
PersonSkeleton[] persons

# PersonSkeleton.msg
int32 person_id
float32 score
float32[4] bbox
float32[] joints
int32[] connections
geometry_msgs/Point position
float32 depth
```

In `PersonSkeleton.msg`:
- `bbox` is the boundary box `[x, y, w, h]` of the person in image pixels. It is not clipped, so it can extend past the image edge.
- `joints` is 17 COCO keypoints flattened into one array as consecutive `[x, y, confidence]` triples (51 floats).
- `connections` is 19 joint-index pairs flattened the same way (38 ints), always the same fixed set per frame.
- `position` is the person's 3D point in meters in the **camera colour optical frame** (`x` right, `y` down, `z` forward), not the map frame. All three are `NaN` when depth is unavailable for that person (no depth stream, no valid depth reading at the person's confident keypoints, or bbox fully outside the image). The person is still published in that case.
- `depth` is the Euclidean camera-to-person distance in meters, `NaN` when unavailable.

### 1.2 JSON format

This is what the bridge node hands to Anomaly Detection (same shape read
back from a dumped file for offline testing) — the ROS2 arrays above
reshaped into nested per-joint/per-pair arrays, with `device_id` added.
The bridge converts `position` from the camera optical frame into the
map frame `[x, y]` using the camera mounting offset and the device pose.
Anomaly Detection uses `persons[].position` as the anomaly's `x`/`y`.

```json
{
  "device_id": "iot-01",
  "timestamp": 1725000000.123,
  "frame_index": 42,
  "persons": [
    {
      "person_id": 0,
      "score": 0.91,
      "bbox": [120.0, 80.0, 60.0, 140.0],
      "joints": [[130.2, 95.1, 0.93], [0.0, 0.0, 0.0], "... 17 total"],
      "connections": [[15, 13], [13, 11], "... 19 total"],
      "position": [0.0, 0.0]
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
| `persons[].bbox` | `[x, y, w, h]` in image pixels, always present |
| `persons[].joints` | 17 `[x, y, confidence]` COCO keypoints |
| `persons[].connections` | 19 `[i, j]` joint-index pairs (fixed, always the same) |
| `persons[].position` | `[x, y]` map-frame location in meters, source of the anomaly's `x`/`y`. `[null, null]` when depth was unavailable for this person |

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
