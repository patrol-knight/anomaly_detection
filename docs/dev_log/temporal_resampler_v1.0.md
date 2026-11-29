# Temporal Resampler

> **Archived:** this document describes Temporal Resampler V1.0 (legacy bbox / world-XY payload). The current implementation is described in [temporal_resampler_v1.1.md](temporal_resampler_v1.1.md).

## Overview

The Temporal Resampler converts an irregular, timestamped skeleton stream into a fixed-rate source-time stream for downstream anomaly detection.

Raw skeleton frames are produced by `skeleton_detection`, transformed and published through the IoT Zenoh bridge, and received by `anomaly_detection`.

```mermaid
flowchart LR
    A["Zenoh Skeleton JSON<br/>timestamp, frame_index,<br/>persons, bbox, joints,<br/>world XY"]
    B["RawTemporalBuffer<br/>Retention = 1.0 s<br/>Timestamp ordered<br/>Mutex protected"]
    C["Person Validity Filter<br/>Drop if person_id < 0<br/>Drop if world XY invalid"]
    D["Track ID Stabilization<br/>Window = ±200 ms<br/>S = w_pos*S_pos + w_vel*S_vel + w_iou*S_iou<br/>Accept if S >= 0.75"]
    E{"Exact target<br/>timestamp?"}
    F["Exact-Hit Path<br/>Use raw geometry<br/>Normalize invalid joints"]
    G["Linear Interpolation<br/>Window = ±50 ms<br/>alpha = (t-tL)/(tR-tL)<br/>x(t) = (1-alpha)xL + alpha*xR"]
    H["Normalized Frame<br/>Fixed source-time grid<br/>frame_index = 0,1,2,..."]
    I["NormalizedFrameQueue<br/>maxlen = 128<br/>Drop oldest if full<br/>Mutex protected"]
    J["Downstream<br/>Anomaly Detection"]

    A --> B
    B --> C
    C --> D
    D --> E
    E -- Yes --> F
    E -- No --> G
    F --> H
    G --> H
    H --> I
    I --> J
```

At a high level, the Temporal Resampler performs:

1. buffering
2. person validity filtering
3. short-term Track ID stabilization
4. exact-timestamp handling or temporal interpolation
5. normalized output buffering

Its main responsibilities are:

- normalize irregular source timestamps to a fixed-rate timeline
- reject invalid person observations
- smooth short transient Track ID glitches
- interpolate person position, bounding box, and joints
- preserve the existing skeleton JSON structure
- distinguish real empty frames from missing source data
- provide a bounded thread-safe output queue for downstream consumers

The Temporal Resampler does **not** perform long-term person re-identification and does not replace the upstream BoT-SORT tracker.

---

# 1. Input

## 1.1 Source

The input comes from:

    ZenohTransport.subscribe_skeletons(device_id)

The IoT Zenoh bridge publishes skeleton data on:

    devices/{device_id}/skeleton

The timestamp originates from the camera / ROS `header.stamp`, not from the time at which anomaly detection receives the frame.

All Temporal Resampler timing therefore uses **source time**, not wall-clock receive time.

---

## 1.2 Input JSON Schema

A raw skeleton frame has the following structure:

    {
        "device_id": "iot-01",
        "timestamp": 1725000000.123,
        "frame_index": 42,
        "persons": [
            {
                "person_id": 3,
                "score": 0.91,
                "bbox": [x, y, w, h],
                "joints": [
                    [x, y, confidence],
                    ...
                ],
                "connections": [
                    [i, j],
                    ...
                ],
                "position": [world_x, world_y]
            }
        ]
    }

### Frame fields

| Field | Description |
|---|---|
| `device_id` | Source IoT device identifier |
| `timestamp` | Camera source timestamp in epoch seconds |
| `frame_index` | Upstream skeleton frame index |
| `persons` | List of detected people |

### Person fields

| Field | Description |
|---|---|
| `person_id` | BoT-SORT Track ID |
| `score` | Person detection confidence |
| `bbox` | `[x, y, width, height]` in image pixels |
| `joints` | 17 COCO joints, each `[x, y, confidence]` |
| `connections` | Fixed COCO skeleton connectivity |
| `position` | Person position `[world_x, world_y]` in map/world coordinates |

A missing world position is received as:

    [null, null]

After JSON deserialization:

    [None, None]

A person without a confirmed tracker ID may use:

    person_id = -1

---

# 2. Output

The normalized output preserves the same external JSON structure:

    {
        "device_id": "iot-01",
        "timestamp": ...,
        "frame_index": ...,
        "persons": [
            {
                "person_id": ...,
                "score": ...,
                "bbox": [x, y, w, h],
                "joints": [
                    [x, y, confidence],
                    ...
                ],
                "connections": [...],
                "position": [world_x, world_y]
            }
        ]
    }

Important semantic changes:

1. `timestamp` belongs to the normalized source-time grid.
2. `frame_index` identifies the normalized output stream rather than the original camera frame.
3. `person_id` may be locally repaired by short-term Track ID stabilization.
4. Person geometry may be temporally interpolated.

---

## 2.1 Normalized Frame Index

Each `TemporalResampler` maintains its own output sequence.

The first emitted frame uses:

    frame_index = 0

Then:

    1
    2
    3
    ...

Only **emitted** normalized frames consume an index.

If a target timestamp cannot be supported and is skipped, no `frame_index` is consumed.

A source discontinuity resets the target timestamp anchor but does **not** reset `frame_index`.

---

# 3. Per-Device Architecture

Each `TemporalResampler` instance handles exactly one IoT device.

Multi-device routing happens outside the resampler, primarily in `main.py`.

```mermaid
flowchart TD
    Z["Zenoh Skeleton Stream"] --> M["main.py"]
    M --> A["TemporalResampler(device A)"]
    M --> B["TemporalResampler(device B)"]
    M --> C["TemporalResampler(device C)"]

    A --> Q["Shared NormalizedFrameQueue"]
    B --> Q
    C --> Q

    Q --> R["main.py device routing"]
    R --> D1["Anomaly Detector State A"]
    R --> D2["Anomaly Detector State B"]
    R --> D3["Anomaly Detector State C"]
```

Each resampler maintains its own:

- `RawTemporalBuffer`
- timeline anchor
- target timeline
- Track ID stabilization context
- normalized `frame_index`

A defensive check ensures that frames pushed into a resampler belong to its configured `device_id`.

---

# 4. Processing Pipeline

For each device:

    Raw Zenoh Frame
        ↓
    Timestamp Conversion
        ↓
    RawTemporalBuffer
        ↓
    Target Timeline
        ↓
    Raw Snapshot
        ↓
    Person Validity Filter
        ↓
    Local Track ID Stabilization
        ↓
    Exact Hit OR Temporal Interpolation
        ↓
    Normalized Frame Construction
        ↓
    NormalizedFrameQueue

---

# 5. Timestamp Representation

Incoming timestamps are JSON floating-point epoch seconds.

A floating-point epoch timestamp cannot reliably preserve arbitrary nanosecond precision.

The implementation therefore canonicalizes it before temporal processing.

Conceptually:

$$
t_{\mu s} = \mathrm{round} \left( t_{\text{seconds}} \times 10^6 \right)
$$

Then:

$$
t_{ns} = t_{\mu s} \times 10^3
$$

All internal timeline comparisons use integer timestamps.

This makes exact target matching deterministic and avoids direct floating-point equality checks.

---

# 6. Fixed-Rate Target Timeline

The first valid raw source timestamp becomes the timeline anchor:

$$
t_0
$$

For target index $n$ and target frequency $f$:

$$
t_n = t_0 + \frac{n}{f}
$$

Default:

$$
f = 20\ \text{Hz}
$$

Therefore:

$$
\Delta t = \frac{1}{20} = 0.05\ \text{s} = 50\ \text{ms}
$$

Conceptually:

    t0
    t0 + 50 ms
    t0 + 100 ms
    t0 + 150 ms
    ...

Targets are derived directly from the anchor and target index rather than repeatedly adding the previous period.

This prevents cumulative timing drift.

---

# 7. Source-Time Grid vs Wall-Clock Delivery

The Temporal Resampler normalizes **source timestamps**.

It does not guarantee evenly spaced wall-clock output.

For example:

    source timestamps:
    10.000
    10.050
    10.100
    10.150

may be delivered in a burst after enough future data becomes available.

Downstream anomaly detection should always use:

    frame["timestamp"]

for temporal reasoning.

---

# 8. RawTemporalBuffer

The `RawTemporalBuffer` stores recent raw source frames.

Current retention:

$$
T_{\text{retention}} = 1.0\ \text{s}
$$

Frames are stored in source timestamp order.

The buffer supports:

- append
- slightly out-of-order insertion
- pruning
- snapshot
- latest timestamp access

A frame older than the active retention cutoff is discarded.

---

## 8.1 Out-of-Order Frames

Zenoh ordering is not assumed to be a strict guarantee.

A slightly late frame may therefore be inserted into timestamp order if it is still inside the active retention range.

Frames that are already too old to affect processing are discarded.

---

## 8.2 Buffer Mutex

`RawTemporalBuffer` owns its own mutex.

The lock protects only short buffer operations:

- append
- prune
- snapshot
- buffer state access

The following operations run outside the lock:

- validity filtering
- Track ID stabilization
- continuity scoring
- interpolation
- output JSON construction

---

# 9. Person Validity Filter

Before ID stabilization or interpolation, person observations are filtered.

A person is dropped when:

`person_id < 0`

or when world-frame XY is invalid.

Valid coordinates must be finite.

Invalid values include:

- `None`
- `NaN`
- `Inf`
- `-Inf`

A person with invalid world XY is removed entirely.

Its bbox and joints are not separately salvaged.

The frame itself is preserved.

Therefore:

    "persons": []

is a valid normalized output when source data exists but no valid people remain.

---

# 10. Track ID Stabilization

Track ID stabilization handles short transient ID glitches.

Example:

    1 → 10 → 1

may be repaired to:

    1 → 1 → 1

It is not intended to perform long-term re-identification.

For example:

    7 → missing → 12 → 12 → 12

is not automatically mapped back to ID 7.

Long-term identity recovery remains the responsibility of the upstream tracker.

---

# 11. Track Stabilization Window

For an observation at time $t$, local evidence is searched within:

$$
t \pm 200\ \text{ms}
$$

Therefore:

$$
T_{\text{track}} = 0.200\ \text{s}
$$

Past and future evidence are evaluated separately.

---

# 12. Continuity Score

Candidate identity consistency uses three components:

$$
S_{\text{pos}}
$$

$$
S_{\text{vel}}
$$

$$
S_{\text{IoU}}
$$

The nominal continuity score is:

$$
S = w_{\text{pos}}S_{\text{pos}} + w_{\text{vel}}S_{\text{vel}} + w_{\text{IoU}}S_{\text{IoU}}
$$

with:

$$
w_{\text{pos}} = 0.5
$$

$$
w_{\text{vel}} = 0.3
$$

$$
w_{\text{IoU}} = 0.2
$$

---

# 13. Position Feasibility

Position consistency uses world-frame XY.

For observations:

$$
p_a=(x_a,y_a)
$$

and:

$$
p_b=(x_b,y_b)
$$

the displacement is:

$$
d = \sqrt{ (x_b-x_a)^2 + (y_b-y_a)^2 }
$$

For:

$$
\Delta t=t_b-t_a
$$

the implied speed is:

$$
v_{\text{implied}} = \frac{d}{\Delta t}
$$

Current hard speed limit:

$$
v_{\max} = 5.0\ \text{m/s}
$$

If:

$$
v_{\text{implied}}>5.0
$$

the candidate association is rejected.

Otherwise:

$$
S_{\text{pos}}=1
$$

There is no gradual position-score decay below the limit.

---

# 14. Velocity Consistency

If sufficient history exists, previous velocity is estimated from:

$$
p_0,t_0
$$

and:

$$
p_1,t_1
$$

Velocity:

$$
v_{\text{prev}} = \frac{p_1-p_0}{t_1-t_0}
$$

Predicted candidate position:

$$
p_{\text{pred}} = p_1 + v_{\text{prev}} (t_c-t_1)
$$

Prediction error:

$$
e = \left\| p_c-p_{\text{pred}} \right\|
$$

Current error scale:

$$
E_{\max} = 1.0\ \text{m}
$$

Velocity score:

$$
S_{\text{vel}} = \max \left( 0,\, 1- \left( \frac{e}{E_{\max}} \right)^2 \right)
$$

If there is insufficient history, `S_vel` is unavailable rather than zero.

---

# 15. Bounding Box IoU

Bounding boxes use:

$$
[x,y,w,h]
$$

They may internally be converted to corner form for IoU calculation.

Intersection area:

$$
A_I = \max(0,x_I^{right}-x_I^{left}) \cdot \max(0,y_I^{bottom}-y_I^{top})
$$

Union area:

$$
A_U = A_A+A_B-A_I
$$

Then:

$$
S_{\text{IoU}} = IoU = \frac{A_I}{A_U}
$$

There is no hard IoU rejection threshold.

The upstream bbox is assumed valid.

---

# 16. Missing Score Components

Unavailable continuity components are removed rather than assigned zero.

If the available component set is $A$:

$$
S = \frac{ \sum_{i\in A}w_iS_i }{ \sum_{i\in A}w_i }
$$

For example, if velocity is unavailable:

$$
S = \frac{ 0.5S_{\text{pos}} + 0.2S_{\text{IoU}} }{ 0.7 }
$$

---

# 17. Candidate Aggregation

Past and future evidence are evaluated independently.

For candidate ID $k$, if observation scores are:

$$
s_1,s_2,\ldots,s_m
$$

the candidate score is:

$$
S_k = \frac{1}{m} \sum_{i=1}^{m}s_i
$$

Observation count does not multiply the score.

No top-K candidate scheme is used.

---

# 18. Stabilization Thresholds

Accepted:

$$
S \ge 0.75
$$

Ambiguous:

$$
0.50 \le S < 0.75
$$

Rejected:

$$
S < 0.50
$$

The default policy is:

> Preserve the upstream raw ID unless there is sufficiently strong evidence of a short local glitch.

---

# 19. ID Repair Rules

### Both sides agree

If past and future both strongly support the same candidate:

    repair to that candidate

### Only one side is available

If the available side strongly supports a candidate:

    one-sided repair is allowed

### Past and future conflict

If strong past and future candidates disagree:

    keep raw ID

### Ambiguous evidence

If evidence is ambiguous:

    keep raw ID

---

# 20. One-to-One ID Constraint

Within one working frame:

> One final stabilized ID may belong to at most one person.

If several observations attempt to claim the same ID:

1. the strongest repair wins
2. weaker repairs are cancelled
3. those observations retain their raw IDs when possible

Remaining duplicate-ID conflicts are resolved so that duplicate final IDs are not emitted.

---

# 21. Snapshot-Local Stabilization

Stabilization is intentionally local to each target snapshot.

For every target:

1. take a raw snapshot
2. make a local working copy
3. filter invalid people
4. stabilize IDs
5. construct the target frame
6. discard the working copy

The raw buffer is never modified by stabilization.

The same raw observation may therefore be stabilized again for neighboring target timestamps.

There is no persistent stabilized-ID cache in V1.

---

# 22. Interpolation Window

Person and joint interpolation use:

$$
T_{\text{interp}} = 50\ \text{ms}
$$

The search range around a target is:

$$
t-50\ \text{ms}
$$

to:

$$
t+50\ \text{ms}
$$

The largest natural left-to-right interpolation span is therefore:

$$
100\ \text{ms}
$$

No separate maximum interpolation gap is used.

---

# 23. Required Lookahead

Interpolation may require a future endpoint up to:

$$
50\ \text{ms}
$$

after the target.

That endpoint may itself require:

$$
200\ \text{ms}
$$

of future ID-stabilization evidence.

Therefore:

$$
T_{\text{lookahead}} = T_{\text{interp}} + T_{\text{track}}
$$

$$
T_{\text{lookahead}} = 50\ \text{ms} + 200\ \text{ms} = 250\ \text{ms}
$$

This value is derived rather than independently tuned.

The normalized visualization therefore normally lags the raw visualization by at least approximately 250 ms.

---

# 24. Exact Timestamp Fast Path

If:

$$
t_{\text{raw}} = t_{\text{target}}
$$

the raw frame still passes through:

1. person validity filtering
2. Track ID stabilization

but interpolation is skipped.

The output uses raw:

- position
- bbox
- person score
- connections

Joint normalization still applies.

---

# 25. Linear Interpolation

For left endpoint:

$$
(t_L,x_L)
$$

right endpoint:

$$
(t_R,x_R)
$$

and target time $t$:

$$
\alpha = \frac{t-t_L}{t_R-t_L}
$$

Then:

$$
x(t) = (1-\alpha)x_L + \alpha x_R
$$

This is standard linear interpolation.

It is used for:

- world X
- world Y
- bbox x
- bbox y
- bbox width
- bbox height
- joint x
- joint y

---

# 26. Person-Level Interpolation

For a non-exact target, a person is produced only if the same stabilized `person_id` has:

- a valid observation before the target
- a valid observation after the target

and both observations are inside the ±50 ms interpolation window.

No whole-person one-sided extrapolation is used.

---

# 27. Position Interpolation

For:

$$
p_L=(x_L,y_L)
$$

and:

$$
p_R=(x_R,y_R)
$$

the target position is:

$$
p(t) = (1-\alpha)p_L + \alpha p_R
$$

Therefore:

$$
x(t) = (1-\alpha)x_L+\alpha x_R
$$

$$
y(t) = (1-\alpha)y_L+\alpha y_R
$$

---

# 28. Bounding Box Interpolation

BBox stays in:

$$
[x,y,w,h]
$$

format.

Each component is linearly interpolated:

$$
bbox(t) = (1-\alpha)bbox_L + \alpha bbox_R
$$

No additional bbox validity filter is applied.

---

# 29. Person Detection Score

For an exact timestamp hit:

$$
score_{out} = score_{raw}
$$

For interpolation, use the actual selected left and right person observations:

$$
score_{out} = \frac{ score_L+score_R }{2}
$$

This is a simple arithmetic mean.

It is not weighted by temporal distance.

---

# 30. Joint Processing

Each person has exactly 17 COCO joints.

A joint is:

$$
[x,y,confidence]
$$

Current usability threshold:

$$
c_{\min} = 0.30
$$

A raw joint is usable when:

$$
confidence \ge 0.30
$$

---

# 31. Joint Interpolation

Each joint is processed independently.

For each joint index:

1. find the nearest usable joint before the target within 50 ms
2. find the nearest usable joint after the target within 50 ms
3. require both sides
4. linearly interpolate x/y

Coordinates:

$$
x(t) = (1-\alpha)x_L+\alpha x_R
$$

$$
y(t) = (1-\alpha)y_L+\alpha y_R
$$

Output confidence:

$$
c_{out} = \min(c_L,c_R)
$$

If either side is unavailable:

    [null, null, 0.0]

is emitted.

---

# 32. Exact-Hit Joint Behavior

For an exact target:

If:

$$
confidence \ge 0.30
$$

the raw joint is preserved.

Otherwise:

    [null, null, 0.0]

is emitted.

The exact-hit path does not search neighboring frames to repair that joint.

---

# 33. Connections

`connections` contains the fixed COCO skeleton topology.

It is not interpolated.

Exact hit:

    copy raw connections

Interpolated person:

    copy connections from the selected left observation

---

# 34. Frame Support and Source Gaps

A normalized target is emitted only if source data supports it.

This allows the system to distinguish between:

    persons = []

and:

    no normalized frame

These have different meanings.

---

## 34.1 Valid Empty Frame

If a real source frame exists but contains no usable persons:

    {
        "timestamp": ...,
        "frame_index": ...,
        "persons": []
    }

may still be emitted.

This means:

> The source produced valid data, but no valid person observation existed.

---

## 34.2 Missing Source Data

If raw source data does not support a target timestamp, no normalized frame is emitted.

Example raw input:

    10.000
    10.050
    10.400
    10.450

The output may contain:

    10.000
    10.050
    10.400
    10.450

but does not fabricate:

    10.100
    10.150
    10.200
    10.250
    10.300
    10.350

with empty person arrays.

Therefore downstream can distinguish:

- observed empty scene
- source/data gap

---

# 35. Non-Exact Frame Support

For a non-exact target, raw frames must exist on both sides within the interpolation window.

Those raw frames count as frame-level support even if their `persons` arrays are empty.

If bracketing source frames do not exist, the target is skipped.

---

# 36. Source Discontinuity

A source gap greater than:

$$
1.0\ \text{s}
$$

is treated as a discontinuity.

If:

$$
t_{\text{new}} - t_{\text{previous}} > 1.0\ \text{s}
$$

then:

1. the missing interval is not backfilled
2. the target timeline anchor is reset
3. the resumed source timestamp becomes the new anchor
4. normalized `frame_index` continues increasing

Example:

    frame_index 97
    frame_index 98
    frame_index 99

    > 1 second gap

    frame_index 100
    frame_index 101

---

# 37. No Idle Flush

The Temporal Resampler does not use wall-clock time to force pending frames to output.

If future context is unavailable, pending targets remain un-emitted.

No:

- wall-clock timeout
- synthetic tail frame
- idle flush

is used.

---

# 38. NormalizedFrameQueue

All per-device resamplers write to one shared `NormalizedFrameQueue`.

Default capacity:

$$
128
$$

When the queue is full:

1. drop the oldest frame
2. append the newest frame

This prioritizes fresh real-time data.

---

## 38.1 Queue Mutex

`NormalizedFrameQueue` owns a mutex separate from the raw-buffer mutex.

It protects:

- put
- get
- drain
- queue state
- dropped-frame state

The raw and normalized containers do not share one global mutex.

---

# 39. Threading Model

The core Temporal Resampler remains synchronously testable.

It does not contain a complicated background-thread framework.

The main synchronized structures are:

    RawTemporalBuffer
        └── raw buffer mutex

    NormalizedFrameQueue
        └── normalized queue mutex

Runtime ingestion or visualization may use separate threads around the resampler.

---

# 40. User-Configurable Parameters

User-facing parameters are stored in:

    config/temporal_resampler.yaml

Current values:

    target_fps: 20
    queue_maxlen: 128

These are intended to be changed without editing algorithm code.

---

## 40.1 `target_fps`

Default:

$$
20\ \text{FPS}
$$

At 20 FPS:

$$
\Delta t=50\ \text{ms}
$$

Increasing it creates denser normalized targets and increases downstream processing load.

Decreasing it produces a lower-frequency normalized stream.

---

## 40.2 `queue_maxlen`

Default:

$$
128
$$

This controls the maximum number of normalized frames held for downstream processing.

When full, the oldest frame is discarded.

---

# 41. Algorithm Hyperparameters

Algorithm hyperparameters are not stored in user-facing YAML.

They are defined near the top of the implementation file that owns the logic.

---

## 41.1 Track Stabilization Hyperparameters

Located in:

    temporal/track_stabilization.py

Track evidence window:

$$
T_{\text{track}} = 200\ \text{ms}
$$

Maximum implied speed:

$$
v_{\max} = 5.0\ \text{m/s}
$$

Velocity error scale:

$$
E_{\max} = 1.0\ \text{m}
$$

Score weights:

$$
w_{\text{pos}}=0.5
$$

$$
w_{\text{vel}}=0.3
$$

$$
w_{\text{IoU}}=0.2
$$

Acceptance threshold:

$$
S_{\text{accept}}=0.75
$$

Rejection threshold:

$$
S_{\text{reject}}=0.50
$$

---

## 41.2 Interpolation Hyperparameters

Located in:

    temporal/interpolation.py

Interpolation window:

$$
T_{\text{interp}} = 50\ \text{ms}
$$

Joint confidence threshold:

$$
c_{\min} = 0.30
$$

---

## 41.3 Buffer Hyperparameters

Raw retention:

$$
T_{\text{retention}} = 1.0\ \text{s}
$$

The same one-second scale is used for source-discontinuity detection.

---

# 42. Tuning Guidance

Most users should only modify:

    target_fps
    queue_maxlen

Algorithm constants should be changed only when evaluating Temporal Resampler behavior.

### Track window

Increasing the track window:

- provides more temporal evidence
- may repair longer local glitches
- increases required future context

Decreasing it:

- makes the stabilizer more local
- reduces future dependency

### Maximum speed

Increasing `MAX_SPEED_MPS`:

- tolerates larger world-position changes
- may better tolerate noisy position estimates
- may allow more incorrect candidate associations

Decreasing it:

- makes identity matching stricter
- may reject valid fast motion or noisy observations

### Velocity error scale

Increasing `VELOCITY_ERROR_SCALE_M`:

- makes motion prediction more tolerant

Decreasing it:

- penalizes prediction error more strongly

### Score weights

Increasing `W_VELOCITY` emphasizes trajectory consistency.

Increasing `W_IOU` emphasizes image-space overlap.

Increasing `W_POSITION` gives more influence to the position-feasibility term.

### Interpolation window

Increasing the interpolation window:

- makes more targets supportable
- allows interpolation over longer time spans
- increases required lookahead

Decreasing it:

- makes interpolation more conservative
- causes more target timestamps to be skipped

### Joint confidence threshold

Increasing the threshold:

- keeps fewer but stronger joints

Decreasing it:

- accepts more low-confidence joints

---

# 43. Derived Parameters

Required lookahead should not be tuned independently.

It is derived as:

$$
T_{\text{lookahead}} = T_{\text{interp}} + T_{\text{track}}
$$

Currently:

$$
T_{\text{lookahead}} = 50\ \text{ms} + 200\ \text{ms} = 250\ \text{ms}
$$

---

# 44. Resulting Effect

Raw Skeleton Detection input may contain:

- irregular timestamps
- frame jitter
- dropped source frames
- temporary tracker ID glitches
- invalid world positions
- low-confidence joints

The Temporal Resampler provides:

### Fixed target timeline

Valid normalized frames lie on a regular source-time grid.

### Cleaner people

Invalid `person_id` and invalid world XY observations are removed.

### Short-term Track ID smoothing

Transient identity glitches may be repaired using local temporal evidence.

### Time-aligned geometry

Person position, bbox, and joints can be interpolated to the normalized target timestamp.

### Explicit missing-data semantics

`persons=[]` means the frame exists but contains no valid person.

A missing normalized timestamp means the source data was insufficient.

### Bounded real-time output

The output queue favors the freshest frames when downstream processing falls behind.

---

# 45. Current Limitations

The current implementation intentionally does not perform:

- long-term person re-identification
- appearance-based matching
- Kalman filtering
- long-term trajectory smoothing
- whole-person extrapolation
- persistent TrackState
- cached stabilized observations
- idle flushing
- wall-clock output scheduling
- bbox validity filtering
- duplicate Zenoh-frame resolution
- automatic recovery from large backward source-clock jumps

---

## 45.1 Two-Frame ID Glitches

A pattern such as:

    1 → 10 → 10 → 1

is not guaranteed to be repaired.

The V1 stabilizer primarily targets shorter glitches such as:

    1 → 10 → 1

Longer identity failures remain primarily an upstream tracker problem.

---

## 45.2 One-Sided Repair

One-sided repair remains allowed when one temporal side provides sufficiently strong evidence.

If velocity history is unavailable, the remaining score components are renormalized.

This is the current V1 behavior.

---

## 45.3 Backward Source Clock Jump

Large backward timestamp resets are not automatically handled.

The deployment assumption is that if the camera/source timestamp resets, the Temporal Resampler process is also restarted.

---

# 46. Module Structure

Current implementation:

    temporal/
    ├── __init__.py
    ├── frames.py
    ├── buffers.py
    ├── timeline.py
    ├── interpolation.py
    ├── track_stabilization.py
    └── temporal_resampler.py

### `frames.py`

Responsible for:

- timestamp conversion
- frame/person representation
- parsing
- validity filtering
- output conversion

### `buffers.py`

Contains:

- `RawTemporalBuffer`
- `NormalizedFrameQueue`

Each owns its own mutex.

### `timeline.py`

Responsible for:

- timeline anchor
- fixed-rate target generation
- readiness
- discontinuity reset

### `interpolation.py`

Responsible for:

- target-support checks
- exact-hit processing
- person interpolation
- bbox interpolation
- joint interpolation

### `track_stabilization.py`

Responsible for:

- IoU
- implied speed
- velocity prediction
- continuity scoring
- candidate aggregation
- repair decisions
- one-to-one identity resolution

### `temporal_resampler.py`

Contains orchestration only.

It coordinates the other modules and intentionally keeps mathematical logic outside the main class.

---

# 47. Visualization

Two visualizers can be run in separate terminals.

## Raw skeleton visualization

    source .venv/bin/activate
    python -m scripts.skeleton_visualizer --device-id iot-01

This displays raw skeleton frames received directly from Zenoh.

## Resampled skeleton visualization

    source .venv/bin/activate
    python -m scripts.resampled_skeleton_visualizer --device-id iot-01

This displays the real Temporal Resampler output.

The resampled visualizer:

- uses the actual Temporal Resampler
- reads the configured target FPS
- handles `[null, null, 0.0]` joints safely
- displays normalized frame index
- displays person count
- clears stale output visually without modifying resampler behavior

Because the resampler requires 250 ms of future context, the normalized view is expected to lag the raw view.

---

# 48. Current Parameter Summary

| Parameter | Current Value | Type |
|---|---:|---|
| Target FPS | 20 FPS | User configurable |
| Output queue size | 128 | User configurable |
| Raw retention | 1.0 s | Algorithm constant |
| Track stabilization window | ±200 ms | Algorithm hyperparameter |
| Interpolation window | ±50 ms | Algorithm hyperparameter |
| Required lookahead | 250 ms | Derived |
| Max implied speed | 5.0 m/s | Algorithm hyperparameter |
| Velocity error scale | 1.0 m | Algorithm hyperparameter |
| Position weight | 0.5 | Algorithm hyperparameter |
| Velocity weight | 0.3 | Algorithm hyperparameter |
| IoU weight | 0.2 | Algorithm hyperparameter |
| Accept threshold | 0.75 | Algorithm hyperparameter |
| Reject threshold | 0.50 | Algorithm hyperparameter |
| Joint confidence threshold | 0.30 | Algorithm hyperparameter |
| Source discontinuity threshold | 1.0 s | Algorithm constant |

---

# 49. Downstream Data Semantics

## Timestamp

Always use:

    frame["timestamp"]

for temporal reasoning.

Do not use wall-clock receive time.

## Empty person list

    "persons": []

means:

> Valid source-supported frame, but no valid person observation.

## Missing timestamp

No normalized frame at a conceptual target timestamp means:

> Source data did not sufficiently support that target.

## Person ID

`person_id` may be locally stabilized but is not guaranteed to maintain identity through long occlusion.

## Frame index

`frame_index` identifies emitted normalized frames, not original camera frames.

---

# 50. Design Goal

The Temporal Resampler is intentionally a small preprocessing layer rather than a full tracking system.

Its goal is:

> Convert noisy and irregular Skeleton Detection output into a temporally consistent input stream for downstream anomaly detection while avoiding unnecessary synthetic data, persistent re-identification state, and excessive algorithmic complexity.