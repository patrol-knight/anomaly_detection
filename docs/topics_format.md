# ROS2/Zenoh Topcis Format

Two JSON formats to agree on:

1. **Skeleton frame**: what the bridge node hands to Anomaly Detection
   (same shape gets dumped to a JSON file for offline testing).
2. **Anomaly result**: what Anomaly Detection produces for the backend.

```mermaid
flowchart LR
    SD["Skeleton Detection<br/>ROS2 Node"]
    BR["Bridge Node"]
    AD["Anomaly Detection"]
    BE["Backend"]

    SD -->|"ROS2 Topic"| BR
    BR -->|"skeleton frame (§1)"| AD
    AD -->|"anomaly result (§2)"| BE
    SD -.->|"dump to JSON (§1)"| AD
```

## 1. Skeleton Detection

### 1.1 ROS2 topic (source)

The skeleton detection node publishes the topic `/skeleton_detection/frame` as `skeleton_detection/msg/SkeletonFrame` per input frame, and the zenoh bridge node subscribes to it and turns it into zenoh topics:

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
```

In the `/skeleton_detection/msg/PersonSkeleton.msg`, it will contain:
- `bbox` is the boundary box `[x, y, w, h]` of the person in image pixels, always present — detections with no visible keypoints (so no bbox can be derived) are dropped upstream rather than published with a sentinel.
- `joints` is 17 COCO keypoints flattened into one array as consecutive `[x, y, confidence]` triples (51 floats).
- `connections` is 19 joint-index pairs flattened the same way (38 ints), always the same fixed set per frame.
- `position` is world-frame `(x, y)`. Currently hardcoded to `(0, 0)` until real localization is wired in upstream.

### 1.2 JSON format

This is what the bridge node hands to Anomaly Detection (same shape read
back from a dumped file for offline testing) — the ROS2 arrays above
reshaped into nested per-joint/per-pair arrays, with `device_id` added.
Both `bbox` and `position` are passed through as-is — `bbox` is always a
real box (no-bbox detections are dropped before publishing),
and `position` is always present, currently `(0, 0)` until it's actually
meaningful upstream. Anomaly Detection is expected to use
`persons[].position` as the anomaly's `x`/`y` at that point.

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
| `persons[].position` | `[x, y]` world-frame location. This is where the anomaly's `x`/`y` is meant to come from, once it's actually computed upstream (still a `(0, 0)` placeholder right now) |

This is the same shape either way — live over the bridge, or read back from
a dumped JSON file for testing without a live pipeline running.

## 2. Anomaly Result

```json
{
  "anomaly_id": "3f9a1c02",
  "time": 1725000000.123,
  "x": 12.4,
  "y": -3.1,
  "type": "lying_down",
  "confidence": 0.87,
  "device_id": "iot-01",
}
```

| Field | Meaning |
|---|---|
| `anomaly_id` | unique ID for this anomaly |
| `time` | when detected |
| `x`, `y` | where the anomaly in world frame |
| `type` | anomaly category, e.g. `"lying_down"`, `trespassing`, or `loitering` |
| `confidence` | score from 0 to 1 (for classical approach, it might be 1) |
| `device_id` | which device's stream this came from |

## 3. Open question: does an anomaly need to carry skeleton data?

Two options — need to pick one:

- **Reference only**: anomaly carries `device_id` + `time`/`frame_index`
  that points back at a skeleton frame, if anyone needs to look it up later.
  Small payload, but the evidence isn't self-contained.
- **Embed the packet**: anomaly carries the actual `persons[]` entry (or
  full frame) that triggered it, e.g. as a `source_frame` field. Bigger
  payload, but the anomaly is self-explanatory without a second lookup —
  useful for the backend/operator UI showing *why* something was flagged.

To discuss with teammate: which of these do we need, and if reference-only,
is `device_id` + `timestamp` enough to find the matching frame later, or do
we need something we control (e.g. our own `frame_id`/`person_id` echoed
back)?
