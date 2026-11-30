# Temporal Resampler and Anomaly Detection

`main.py` turns each IoT tower's skeleton stream into anomaly events for `mission_manager`:

- The **Temporal Resampler** converts irregular, per-device map-frame skeletons into a fixed-rate stream
  with stabilized person IDs.
- Three **rule-based detectors** (`lying_down`, `trespassing`, `loitering`) evaluate that stream.
- The **anomaly registry** merges detector results per person and decides what is published, refreshed,
  suppressed or ended.
- When a Claude API key is configured, each new `lying_down`, `trespassing` or `loitering` episode also
  gets one asynchronous **AI confirmation** review. Its verdict stays local.
- A device-level **camera health** check publishes `camera_unhealthy` and suspends that tower's human
  anomalies.

Zenoh transport, key expressions and payload schemas belong to the transport component. This document
covers only the boundary needed to use them: see [zenoh_transport.md](zenoh_transport.md) and
[topics_format.md](topics_format.md). Historical design and version records are in [dev_log/](dev_log/).

## Contents

- [System boundary](#system-boundary)
- [Pipeline](#pipeline)
- [Temporal Resampler](#temporal-resampler)
- [Rule-based detectors](#rule-based-detectors)
- [Event lifecycle](#event-lifecycle)
- [AI confirmation](#ai-confirmation)
- [Camera health](#camera-health)
- [Configuration](#configuration)
- [Running](#running)
- [Visualization tools](#visualization-tools)
- [Tests and validation](#tests-and-validation)
- [Known limitations](#known-limitations)

## System boundary

All Zenoh I/O goes through [`ZenohTransport`](../transport/client.py).

| Direction | Topic (see [topics_format.md](topics_format.md)) | Used for |
|---|---|---|
| In | [`devices/{id}/skeleton`](topics_format.md#1-skeleton-frame) | Map-frame COCO-17 joints `[X, Y, Z, confidence]`, one message per camera frame |
| In | [`devices/{id}/state`](topics_format.md#3-device-state) | Tower pose (FOV filter, camera event position) and `status.camera_health` |
| Out | [`anomalies/{id}/state`](topics_format.md#21-anomaly-state) | New events and refreshes, via `publish_anomaly()` |
| In | [`anomalies/{id}/feedback`](topics_format.md#22-anomaly-feedback) | Operator resolution, via `on_anomaly_resolved()` |
| Local file | `config/geofences.yaml` | Restricted zones, read once at start-up |

`main.py` does not call `fetch_geofences()`. Zone changes take effect only after a restart.

## Pipeline

```mermaid
flowchart LR
    SK["devices/{id}/skeleton"] --> RX["SkeletonReceiver thread<br/>bounded queue, 64 frames"]
    RX --> RS["Temporal Resampler<br/>one per configured device"]
    ST["devices/{id}/state"] -->|pose| RS
    RS -->|"normalized frames<br/>20 FPS source time"| DET["Detectors per device<br/>lying_down 5 Hz<br/>trespassing 5 Hz<br/>loitering 1 Hz"]
    DET --> REG["AnomalyRegistry<br/>episodes + merged events"]
    REG -->|new episode + evidence| AI["AI review worker<br/>Claude"]
    AI -->|confirm / deny / pending| REG
    ST -->|camera_health| CH["Camera health"] --> REG
    FB["anomalies/{id}/feedback"] -->|resolve| REG
    REG -->|"new event: immediately<br/>refresh: 1 Hz (camera: 4 Hz)"| OUT["anomalies/{id}/state"]
```

Threads:

- **Main thread:** owns the resampler, detectors and registry. It waits at most 0.5 s for a frame, so AI
  results, retries, expiry and camera refreshes advance without skeleton input.
- **`skeleton-receiver`:** moves decoded frames into a 64-frame queue. When the main loop falls behind,
  the oldest frames are dropped and a warning is logged at most every 30 s.
- **AI worker:** one asyncio loop for all Claude requests. It returns results only; the main thread applies them.
- **Zenoh callbacks:** only enqueue device states and resolved IDs.

Two clocks are used. Resampling and detector windows use **source time** (frame `timestamp`). Refreshes,
silence timeouts, tracking holds and AI timers use the **host clock** (monotonic, except `detected_at`).

## Temporal Resampler

Code: [`temporal/`](../temporal/). Each configured device has an independent `TemporalResampler`; all
resamplers write to one shared output queue. The output keeps the input skeleton schema, with
`timestamp` set to the grid time, a resampler-local `frame_index`, and `person_id` replaced by the
stabilized ID.

### Processing order

On every accepted raw frame:

1. **Validate and buffer.** Parse the frame strictly (17 joints, XYZ all finite or all `null`), drop
   persons with `person_id < 0`, and insert the frame into a timestamp-ordered buffer.
2. **FOV mask.** Look up the device state once and store a per-person keep mask for this frame.
3. **Stabilize IDs** of every buffered frame whose future evidence has arrived (`t + R ≤ latest`).
4. **Emit due targets.** For every grid time with `t + 2R ≤ latest`, build one output frame from the
   visible stabilized persons: joint repair, then the exact-timestamp frame or interpolation, then the
   output sphere limit.
5. **Prune** frames older than `latest − retention`.

`R` is `search_radius_ms` (default config: 500 ms); retention is `raw_buffer_retention_ms` (1500 ms,
validated `≥ 3R`).

### Output grid and latency

$$t_n = t_\text{anchor} + \left\lfloor \frac{n \cdot 10^9}{\text{fps}} \right\rfloor \text{ ns}$$

- `t_anchor` is the first raw timestamp of a continuous segment. The grid is computed from the index,
  so it does not drift.
- A target is emitted only after source time reaches `t_n + 2R`: `+R` for its right interpolation
  endpoint and another `+R` for that endpoint's ID evidence. With the default config, output trails the
  newest raw frame by at least 1.0 s of source time.
- Every target is emitted exactly once, with `persons: []` when nobody qualifies.

### Continuity and missing data

| Situation | Behaviour |
|---|---|
| Duplicate raw timestamp | First copy kept; later copies ignored |
| Late frame, at most `retention` behind the device's newest raw timestamp | Accepted: inserted in order; targets already emitted are not rebuilt |
| Late frame, more than `retention` but at most 5 s behind | Dropped by the raw buffer; the device session continues |
| Source gap `> retention` | Grid re-anchored at the new frame; nothing is backfilled |
| Source gap `≤ retention` | Grid continues; a person appears only where bracketed within ±R |
| Person observed on one side of a target only | Omitted: no extrapolation |
| Missing joint at either endpoint | Output joint stays `null` with confidence 0.0; never filled |
| Raw timestamp more than 5 s behind the device's newest (`main.py`, `SOURCE_RESET_SEC`) | Clock reset: new resampler, detector history and device session (see [Device sessions](#device-sessions)) |
| Unconfigured `device_id` | Frame rejected and logged |
| Malformed frame | Dropped and logged |

### ID stabilization

Code: [`track_stabilization.py`](../temporal/track_stabilization.py). Each raw observation is checked
against raw IDs in the past `[t − R, t)` and future `(t, t + R]` frames. Repaired IDs are never used as
evidence.

Representative position: per-axis median map XY of the person's valid joints.

For a candidate track on one side, every pair (current observation, candidate observation) is scored:

- **Speed gate:** an implied speed `> 5 m/s` rejects the whole candidate on that side.
- **Velocity term** `s_v = max(0, 1 − (e / 1 m)²)`, where `e` is the distance from a constant-velocity
  prediction through the candidate observation and the next one further from `t`.
- **3D IoU term** `s_iou`: volume IoU of axis-aligned boxes over joints valid in both persons (at least 3).
- **Pair score:** weighted mean over the available terms, with a fixed position term of 1.0:

$$S = \frac{0.5 \cdot 1 + 0.3\, s_v + 0.2\, s_\text{iou}}{0.5 + 0.3\,[s_v] + 0.2\,[s_\text{iou}]}$$

  `[·]` is 1 when that term is available. A pair with neither `s_v` nor `s_iou` is not counted.

The candidate score is the mean pair score on that side. The raw ID is replaced only when the best
past and future candidates are the **same ID and both score ≥ 0.75**. Otherwise the raw ID is kept.
Within one frame, the highest-scoring claim wins an ID. If a fallback still collides, the person with the
higher detection score is kept and the other is dropped from that frame.

### FOV filter

Code: [`fov.py`](../temporal/fov.py). The tower pose is used as the camera pose (zero extrinsic). A person
is visible to interpolation when their representative XY lies in the sector:

$$d \le \text{fov\_range\_m}, \qquad \left|\operatorname{wrap}(\operatorname{atan2}(\Delta y, \Delta x) - \text{yaw})\right| \le \text{fov\_deg}/2$$

- Both boundaries are inclusive. A person without a valid joint is kept.
- The filter fails open: if the state is missing, older than 2 s, for another device, not in `map`, or has
  a non-finite pose, that frame is not filtered. A warning is logged when the reason changes and at
  most every 10 s while it persists.

### Joint spike repair

Code: [`joint_repair.py`](../temporal/joint_repair.py). Enabled by default (`JOINT_REPAIR_ENABLED`); its
parameters are module constants, not YAML. It changes only XYZ values of valid joints. It never fills a
missing joint, changes a confidence, drops a person, or uses a repaired value as a reference.

Only the raw observations an output target actually uses are repaired: the exact frame, or each joint's
interpolation endpoints. References come from the target's horizon `[t + 2R − retention, t + R]`, so the
result does not depend on emission timing.

| Stage | Rule | Repair |
|---|---|---|
| A1: sphere | A joint farther than 1.5 m from its person-frame's median centre (needs 3 valid joints) | Linear interpolation between the nearest in-sphere references of the same ID and joint within 0.25 s on each side; projected onto the sphere if either side is missing or the result is still outside |
| A2: trend | Two-sample trends from each side agree (velocity difference ≤ 1.5 m/s, predictions ≤ 0.15 m apart), and the joint is > 0.30 m from both predictions on the same side | Linear interpolation between the two nearest references. Steps ≤ 0.25 s, span ≤ 0.40 s per side |
| B: output limit | Output joint outside 1.5 m of the output person's median centre | Projected onto the sphere |

Projection: `p' = c + 1.5 m · (p − c) / ‖p − c‖`. A per-device counter summary is logged at WARNING at
most every 30 s (`joint repair iot-01 (last 30 s): …`). The parameters are untuned initial values.

### Interpolation

Code: [`interpolation.py`](../temporal/interpolation.py).

- **Exact match:** if a raw frame has exactly the target timestamp, no temporal interpolation is done:
  that frame's visible persons are used with their measured scores, confidences and missing slots.
  Joint repair (A1/A2) and the output sphere limit (B) still apply, so a spiking joint can differ from
  its measured value.
- **Otherwise:** a stabilized ID needs observations within ±R on both sides of the target. Each joint
  uses its own nearest valid left and right endpoint:

$$\mathbf{p}(t) = (1 - \alpha)\,\mathbf{p}_L + \alpha\,\mathbf{p}_R, \qquad \alpha = \frac{t - t_L}{t_R - t_L}$$

  Joint confidence is `min(c_L, c_R)`. Person `score` is the mean of the nearest left and right
  observations. `connections` come from the left observation.
- Persons with no valid joint after this step are omitted.

## Rule-based detectors

Code: [`anomaly_detection/`](../anomaly_detection/). One set of detectors runs per device on the
normalized stream. Each detector runs on a fixed **source-time** cadence and reads a shared, read-only
8 s history of the device's normalized frames.

Intended behavior and alert/no-alert example cases for each anomaly type, including `camera_unhealthy`, are
in [Anomaly Detection Definitions (PDF)](anomaly_detection_definitions.pdf). Some of its thresholds
differ from the implemented rules below, which describe the current behavior.

**Person position** (`map_xy`): per-axis median map XY over joints with finite XYZ. It is unknown with
fewer than 3 such joints.

| Type | Rate | Window | Per-sample vote | Ratio denominator | Active when |
|---|---|---|---|---|---|
| `lying_down` | 5 Hz | 2 s | Torso near horizontal and not stooping | Frames in which the person is present, including frames with missing joints | ratio ≥ 0.80 |
| `trespassing` | 5 Hz | 2 s | Position inside any restricted zone | Fixed `round(2 s × fps)` grid cells (40 at 20 FPS); absent or unknown cells count as outside | ratio ≥ 0.80 |
| `loitering` | 1 Hz | 30 s | Sample within 2.0 m of the window's first sample | Position samples in the window (one per evaluation, known positions only) | ratio ≥ 0.80 |

Shared rules:

- **Warm-up:** a person is judged only after a full window since they were first seen.
- **Rule confidence** is the vote ratio, in `[0.80, 1.0]` while active.
- **Current position required:** a new event is postponed until an evaluation where the person's current
  position is known. An already active type keeps its last observation.
- **Stale persons:** detector state for a person not seen for 5 s of source time is dropped.
- **Outcome for the registry:** each evaluation is also classified as `active`, `normal` or `unknown`.
  `normal` requires that the rule did not pass, the person is present in the evaluated frame, and, for
  the 2 s detectors, at least 80 % of the window is valid. Anything else is `unknown`.

### Lying down

Code: [`lying_down.py`](../anomaly_detection/lying_down.py). The torso vector is
`v` = shoulder midpoint − hip midpoint in the map frame, with Z up. Its **elevation** `α` is the angle
between `v` and the horizontal map XY plane:

$$\alpha = \operatorname{atan2}\left(|v_z|, \sqrt{v_x^2 + v_y^2}\right) \in [0^\circ, 90^\circ]$$

- `α = 0°` means a horizontal torso and `α = 90°` an upright one. `|v_z|` makes head-up and head-down
  orientations equivalent.
- The complementary tilt `θ = 90° − α` is the acute angle between the torso line and the vertical
  axis, ignoring whether the torso points up or down. `α ≤ 30°` is the same condition as `θ ≥ 60°`.

A frame votes **lying** when `α ≤ 30°` and the person is not stooping.

**Stoop check:** with `z_h` the hip-midpoint height, `z_s` the shoulder-midpoint height and `z_k` the mean
height of the valid knees (one valid knee is enough), a frame is stooping when:

$$z_h - z_s \ge 0.10\,\text{m} \quad\text{and}\quad z_h - z_k \ge 0.10\,\text{m}$$

That is, a near-horizontal torso whose shoulders hang below the hips while the hips are also raised
above the knees, as in bending forward from the waist. A waist bend whose shoulders stay less than
0.10 m below the hips is not excluded and can vote lying.

The vote is unknown without both shoulders, both hips and at least one knee. Unknown frames stay in the
denominator. A window with only unknown frames keeps the current state. The rule uses only 3D joints;
there is no bounding-box test.

### Trespassing

Code: [`trespassing.py`](../anomaly_detection/trespassing.py). Even-odd ray casting against each
`restricted_zones` polygon; points on an edge or vertex count as inside. Zones must be in the `map` frame
and have at least 3 finite vertices. A window with no known position keeps the current state.

### Loitering

Code: [`loitering.py`](../anomaly_detection/loitering.py). At each 1 Hz evaluation, the detector stores the
person's position from their latest frame in the last second, if that position is known. Samples older than 30 s are discarded. The oldest
remaining sample is the anchor. The ratio is the fraction of samples within 2.0 m of the anchor. No speed
or activity condition applies.

## Event lifecycle

Code: [`registry.py`](../anomaly_detection/registry.py). The registry is used only from the main thread
and has two layers.

### Episodes

An **episode** is one activation of one type for one person: key `(device session, device_id, person_id,
type, generation)`.

| Event | Effect |
|---|---|
| Rule rising edge, no episode exists | New episode, `pending`; evidence snapshot queued for AI review |
| Rule flickers off and on | Same episode; no second AI review |
| 3 s of continuous `normal` outcomes with the rule inactive | Episode ends (also lifts a deny) |
| Person stale (5 s source time) | Episode ends, except a tracked trespassing episode |
| Device session ends | Episode ends; a tracked trespassing episode is detached (see below) |

Any `unknown` or `active` outcome breaks the 3 s `normal` run.

### Published events

A **published event** is the merged event for one `(device_id, person_id)`, identified by a UUID
`anomaly_id`.

- **Types:** every present type whose episode is not denied. A type is present while its rule is active,
  or while it is tracked (trespassing).
- **Creation:** the first publishable type creates the event. `detected_at` is the host wall clock at
  creation and never changes. The event is published immediately.
- **Refresh:** every unresolved event is republished at 1 Hz host time with all fields recomputed.
- **End:** when no publishable type remains, refreshes stop and `mission_manager` lets the event expire
  after its last `degrade_sec`. No end message is sent. A later activation creates a new UUID.

| Field | Value |
|---|---|
| `types` | Sorted publishable types |
| `x`, `y` | Position of the newest observation among those types |
| `confidence` | Maximum combined score over the types (see [AI confirmation](#ai-confirmation)) |
| `degrade_sec` | Maximum per-type grace period, computed from the raw rule score |

$$d = d_\text{min} + \frac{\operatorname{clamp}(c, 0.8, 1) - 0.8}{0.2}\,(d_\text{max} - d_\text{min})$$

| Type | `d_min`–`d_max` |
|---|---|
| `lying_down` | 15–30 s |
| `trespassing` | 5–10 s |
| `loitering` | 3–4 s |

### Persistent trespassing tracking

Once a trespassing episode has started and is not denied (`pending` or `confirm`), it stays present
without its rule:

- It follows the person's latest known map XY (same device session and stable ID). Only a newer source
  frame moves it.
- It ends 60 s of host monotonic time after the last such observation, even if no input arrives.
- A deny ends tracking at once; normal deny handling then applies.
- While tracked, `degrade_sec` is capped by the remaining hold, so `mission_manager` expires the event
  with the local hold:

$$d_\text{tracked} = \min\left(d,\ \max(t_\text{last obs} + 60\,\text{s} - t_\text{now},\ 0.1\,\text{s})\right)$$

![Persistent trespassing: trigger, followed outside the zone, held at the last-seen position, expired](assets/persistent_trespassing.png)

*Frames from a demo of `main.py --visualize` with synthetic skeleton input and a mock AI reviewer (no API
call). "demo t" is the demo's own clock: the recording skips most of the 60 s wait, so panel 4 appears
about 13 s of video after panel 3.*

### Operator resolution

A resolved `anomaly_id` (from feedback) is never published again. It stays tracked locally, including
types added later, until no type is present, so the same person is not raised again under a new UUID.
Resolution takes precedence over the AI verdict.

### Device sessions

A device session ends when the device sends no skeleton frame for 5 s (host time), or on a source clock
reset: a raw timestamp more than 5 s behind the device's newest one. A late frame that is less far behind
is accepted or dropped by the resampler (see
[Continuity and missing data](#continuity-and-missing-data)) and does not end the session. The device's detector state, episodes and events are dropped,
except tracked trespassing episodes. These are **detached**: they are kept at the last observed XY under
their own `anomaly_id`, still published and open to their AI result until their hold ends. If the device
returns, detection starts from scratch.

## AI confirmation

Code: [`ai_confirmation/`](../anomaly_detection/ai_confirmation/) and
[`evidence.py`](../anomaly_detection/evidence.py). Only the three human types (`lying_down`,
`trespassing`, `loitering`) are reviewed; `camera_unhealthy` never is.

Each new episode of those types is reviewed once, asynchronously, by `claude-opus-5-5`. A request is
sent only if a usable API key was loaded at start-up (see **API key** below) and the host can reach the
Claude API. The verdict is **local only**: no AI field is published, and publishing never waits for a
verdict.

| Status | Publishing effect |
|---|---|
| `pending` (queued, requesting, retrying, failed, insufficient evidence) | Type published; combined score = rule score |
| `confirm` | Type published; combined score = `c + 0.5 · (1 − c)` (a heuristic, not a calibrated probability) |
| `deny` | Type removed from `types` while its episode lasts; if no type remains, the event ends |

A failure or insufficient evidence never counts as a deny. A verdict is final for the episode; there is
no periodic re-review.

**Evidence** is snapshotted on the main thread when the episode starts. It contains no fill-in data: it
marks frames where the person is absent, where their position is unknown, and gaps in the device grid
separately. It also reports how much of the requested window exists.

| Type | Evidence sent |
|---|---|
| `lying_down` | The person's 17 joints for the last 5 s at the grid rate |
| `trespassing` | The same, plus per-frame `position_xy` and the zones used |
| `loitering` | The person's map XY for the last 35 s; no joints |

**Requests** ([`prompt.py`](../anomaly_detection/ai_confirmation/prompt.py)):

- Adaptive thinking, effort `low`, `max_tokens` 2000, and a structured JSON verdict
  (`evidence_sufficient`, `verdict`, `explanation`). No tools are used. Explanations are trimmed to 300
  characters.
- SDK retries are disabled. At most 2 requests run at once and at most 16 tasks wait; a full queue fails
  the new task locally. A task queued for more than 20 s is cancelled. Each attempt has a 20 s deadline.
- Timeouts, network errors and HTTP 408/409/429/5xx are retried once after 10 s. Auth, permission and
  404 errors are not retried, and later tasks fail locally for 300 s without sending.
- A result is applied only to its exact episode key and latest attempt. Results for ended episodes are
  ignored.

**API key:** read once at start-up from `--claude-api-key-file`, else `$CLAUDE_API_KEY_FILE`, else
`config/claude_api_key` (resolved from the source location, not the working directory). The file must
contain exactly one key line; blank lines and `#` comments are ignored. Without a usable key, detection
and publishing continue, no request is sent, and every episode stays `pending` with `API failed`. AI
review cannot be switched off otherwise.

## Camera health

Code: [`camera_health.py`](../anomaly_detection/camera_health.py). This check is independent of
skeletons and of AI review. Each `devices/{id}/state` is evaluated in arrival order:

| `status.camera_health` | Result |
|---|---|
| Absent or `null` | Skip: the last valid judgment stands |
| `has_sufficient_samples: false` | Skip |
| Malformed | Skip; logged once per device |
| Valid | Unhealthy ⇔ `occluded ∨ overexposed ∨ depth_degraded` |

```mermaid
stateDiagram-v2
    [*] --> Healthy
    Healthy --> Unhealthy: valid sample with a fault flag (new id, publish now)
    Unhealthy --> Unhealthy: fault again, reasons change, or skip (same id)
    Unhealthy --> Resolved: operator resolves the id (stop publishing)
    Resolved --> Resolved: fault again or skip (no new id)
    Unhealthy --> Healthy: valid sample, all flags false
    Resolved --> Healthy: valid sample, all flags false
    Unhealthy --> Healthy: no device state for 5 s
    Resolved --> Healthy: no device state for 5 s
```

- **Camera event:** `types: ["camera_unhealthy"]`, the tower's map XY, `confidence` 1.0, `degrade_sec`
  0.5. It is published on creation and then refreshed at 4 Hz on a fixed schedule. It is not published
  until the tower reports a valid pose. The reasons are local only (logs and 3D view).
- **Suspension:** while a tower has a fault, resolved or not, none of its human events are published. They
  are still detected, updated, reviewed and expired locally.
- **Recovery:** a valid healthy sample, or 5 s without any device state, ends the fault. The tower's
  still-eligible human events are republished at once, with their original IDs and latest positions.

![Camera health: both towers healthy; tower A unhealthy with its human events suspended; tower A recovered](assets/camera_health.png)

*Frames from a demo of `main.py --visualize` with synthetic camera states and skeletons, and a mock AI
reviewer. The "AD sending" column on the right reflects captured `publish_anomaly()` calls. It is not a
live Mission Manager validation. When this was recorded, the installed transport schema did not yet
include `camera_unhealthy` and rejected the camera event before it reached the wire.*

## Configuration

| File | Key | Default config | Meaning |
|---|---|---|---|
| `config/temporal_resampler.yaml` | `target_fps` | 20 | Output grid rate (positive int) |
| | `queue_maxlen` | 128 | Shared output queue; the oldest frame is dropped when full |
| | `devices.<id>.raw_buffer_retention_ms` | 1500 | Raw buffer retention and segment gap; must be `≥ 3 × search_radius_ms` |
| | `devices.<id>.search_radius_ms` | 500 | `R` for ID evidence and interpolation |
| | `devices.<id>.fov_deg` | 120 (optional) | Full horizontal FOV centred on the tower yaw, `(0, 360]` |
| | `devices.<id>.fov_range_m` | 8.0 (optional) | Maximum map-XY range, `> 0` |
| `config/geofences.yaml` | `restricted_zones.<id>.polygon` | — | `[x, y]` map-frame vertices (at least 3); `frame_id` must be `map` if given |
| `config/claude_api_key` | — | comments-only template | Claude API key, one line |

Every device that publishes skeletons must be listed under `devices`. Unknown device keys and invalid
values fail at start-up. Detector thresholds, lifecycle timers, joint-repair parameters and AI limits are
module constants, not configuration.

`main.py` options:

| Option | Default |
|---|---|
| `--zenoh-router` | `$ZENOH_ROUTER`, else `tcp/localhost:7447` |
| `--resampler-config` | `config/temporal_resampler.yaml` |
| `--geofence-config` | `config/geofences.yaml` |
| `--claude-api-key-file` | `$CLAUDE_API_KEY_FILE`, else `config/claude_api_key` |
| `--visualize` | off |

Never commit a real key: `config/claude_api_key` is tracked in Git as a template.

## Running

### Prerequisites

- **Python** 3.10 or newer; the Docker image uses `python:3.10-slim`. `pip install -r requirements.txt`
  covers detection and the standalone OpenCV viewers. `requirements-visualize.txt` (pyqtgraph, PySide6,
  PyOpenGL) is optional and only needed for `--visualize`.
- **Zenoh router** reachable from the detection host: `mission_manager`'s router in deployment, or a
  [local test router](#local-testing).
- **IoT stack** ([patrol-knight/iot](https://github.com/patrol-knight/iot)) running on each tower and
  publishing `devices/{id}/skeleton` and `devices/{id}/state` to that router. Use **one** of the two IoT
  paths below:

| Path | IoT repository | Skeleton detection repository |
|---|---|---|
| Integrated (intended) | `./launch.sh up`: camera, `zenoh_bridge`, skeleton detection from the `modules/skeleton_detection` submodule, and Camera Health Monitor | Not started separately |
| Standalone skeleton detection | `./launch.sh up skeleton:=false`: camera, `zenoh_bridge` and Camera Health Monitor | `docker compose up --build` |

- Run `git submodule update --init --recursive` in the IoT repository first, and set `zenoh.connect` in
  its `config/zenoh_bridge.yaml` to the router. The integrated path runs the skeleton detection commit
  that the submodule pins.
- `./launch.sh up` already runs `docker compose up --build`, so the images are rebuilt from the current
  checkout. `./launch.sh build` only builds them.
- In the standalone path, always use `--build`. A plain `docker compose up` can reuse an image built
  from an older checkout.
- Never run both paths at once: that starts two skeleton detectors on the same camera.

### Run detection

Run detection with **exactly one** of the launch modes below. Each detection process keeps its own
registry and anomaly IDs and publishes independently, so two of them on the same router can produce
duplicate or conflicting events.

| Mode | Command | Router |
|---|---|---|
| Python | `python3 main.py` | `--zenoh-router`, else `$ZENOH_ROUTER`, else `tcp/localhost:7447` |
| Docker | `ZENOH_ROUTER=tcp/<router-host>:7447 docker compose up --build` | `$ZENOH_ROUTER`, passed into the container |

**Python.** `python3 main.py --visualize` is an alternative to `python3 main.py`, not a second process:
it runs the same detection and also opens the integrated 3D view (see
[Visualization tools](#visualization-tools)). For the other options, see [Configuration](#configuration).
Python execution is a normal operating mode, not only a test setup.

**Docker** (`docker-compose.yml`, `docker/Dockerfile`):

- Host networking. The service restarts unless it is stopped.
- `./config` is mounted at `/app/config`, so the resampler config, the geofences and
  `config/claude_api_key` are read from the host checkout at start-up. `CLAUDE_API_KEY_FILE` is not
  passed into the container, so the key is always read from the mounted `config/claude_api_key`.
- The build copies the whole checkout into the image (`COPY . .`, with no `.dockerignore`). A key
  present in `config/claude_api_key` at build time is therefore also stored in the image layers.
- `--visualize` is not set up in the image.

### Local testing

Start a throwaway router with `./scripts/test_zenohd.sh`. It runs the `eclipse/zenoh` image on port 7447
and stops with `Ctrl+C`. The Python default `tcp/localhost:7447` connects to it. Point the IoT
`zenoh.connect` at this host.

There is no runtime tool for synthetic skeleton input or replay. The automated tests use synthetic
input only internally (see [Tests and validation](#tests-and-validation)). An end-to-end local test
therefore needs a live IoT stack.

## Visualization tools

These commands run from the repository root. They assume that the virtual environment exists and
`requirements.txt` is installed (see [Prerequisites](#prerequisites)), and that the IoT stack is
publishing to a reachable Zenoh router. Activate the environment in every terminal you use:

```bash
source .venv/bin/activate
```

Only the integrated 3D view needs the optional GUI packages. Install them the first time only:

```bash
pip install -r requirements-visualize.txt
```

In the commands below, replace `iot-01` with the device to view. Every viewer accepts the same
`--zenoh-router` option as `main.py`.

### Integrated 3D visualization

This starts detection together with the 3D viewer, and shows the running detector's own data: cameras
with their configured FOV sectors, geofences, the normalized skeletons the detectors consume, and
registry entries. It **replaces** a plain `python3 main.py` launch; do not run both.

```bash
python3 main.py --visualize
```

- The viewer shows all configured devices in the map frame.
- There is one ring per anomaly type: grey for pending, green for confirm, red for deny. A tracked
  trespassing ring follows the person or holds their last position. A camera fault appears as a ring at
  the tower base.
- A side panel lists AI status. A confirm explanation stays for 5 s; a deny stays for up to 10 s, or
  until its episode ends.
- The window runs in a separate process. Detection never waits for it, and closing it does not stop
  detection.
- It needs `requirements-visualize.txt` and a display (`DISPLAY` or `WAYLAND_DISPLAY`). If either is
  missing, `main.py` prints one line and detects without the view.
- Controls: left-drag rotates; middle-drag, right-drag or Ctrl+left-drag pans; the wheel zooms; `R`
  resets the view; `F` fits all cameras and zones.

### Standalone viewers

The standalone viewers are separate OpenCV processes with their own Zenoh session. They only subscribe:
they never publish and never run detection, so any number of them can run alongside one detection
process, Python or Docker. Open each in a new terminal, run `source .venv/bin/activate` there first, and
make sure a display is available. They need only `requirements.txt`.

**Combined viewer:** the raw, resampled and anomaly views below, side by side, for one device.
`--panel-height` resizes the panels.

```bash
python -m scripts.pipeline_visualizer --device-id iot-01
```

**Raw skeleton viewer:** the device's `devices/<id>/skeleton` frames as received, with no processing.

```bash
python -m scripts.skeleton_visualizer --device-id iot-01
```

**Resampled skeleton viewer:** normalized frames from the viewer's **own** Temporal Resampler, built
from `config/temporal_resampler.yaml` the same way as in `main.py`. Its state is independent of the
running detector's, so its frames can differ slightly, for example in start time and dropped frames. Use
`--visualize` to see exactly what the detectors consume. The device must be listed in the resampler
config, which also applies to the combined viewer.

```bash
python -m scripts.resampled_skeleton_visualizer --device-id iot-01
```

**Anomaly viewer:** a top-down view of person positions from the raw stream against
`config/geofences.yaml`, plus the `anomalies/*/state` messages it receives. The anomaly markers, here and
in the combined viewer, appear only while a detection process publishes to the same router.

```bash
python -m scripts.anomaly_visualizer
```

To plot skeleton positions from one device only (anomalies from every device are still shown):

```bash
python -m scripts.anomaly_visualizer --device-id iot-01
```

## Tests and validation

### Automated tests

The Python sources under `tests/` are versioned. Other files there, such as caches or outputs, stay
ignored.

**Prerequisites:**

- The base packages from `requirements.txt`, plus `pytest`, which is not listed in any versioned
  requirements file: `pip install pytest`.
- The viewer tests marked `gui` run the real Qt viewer offscreen and need `requirements-visualize.txt`.
  Without it, they are skipped.

**Command**, from the repository root:

```bash
python -m pytest tests
```

`python -m` puts the repository root on the import path, so no pytest configuration file is needed.
The full run takes about 90 s; the 20-minute simulated run in `tests/ai/test_long_run.py` takes about
50 s of that.

**Isolation:**

- No test uses a Zenoh router, the IoT stack or the Claude API.
- An autouse fixture in `tests/conftest.py` makes the real Claude reviewer fail if called and points
  `CLAUDE_API_KEY_FILE` at a non-existent file. Reviewers are scripted mocks, and the key-file tests
  use a fake key.
- Transports are the real `ZenohTransport` on a fake session, except one receiver test, which opens a
  local Zenoh peer session on `127.0.0.1` without a router. That test needs a working local network
  stack, and Zenoh peers multicast-scout the LAN by default.

| Directory | Covers |
|---|---|
| `tests/temporal/` | Config validation, raw buffer and output queue, grid, ID-stabilization formulas, interpolation, segments and gaps, the FOV filter and its fail-open cases, and joint spike repair at its enabled default. Tests that check interpolation arithmetic switch repair off explicitly. |
| `tests/detectors/` | Map XY, the three detector rules (thresholds, warm-up, absent or unknown data), registry merging, `degrade_sec` and resolution, persistent trespassing tracking, camera health and suspension, and main-loop publishing through the real contract validation |
| `tests/ai/` | Dispatcher limits, retries, timeouts and the auth block, verdict application, the evidence payload, response parsing, the key file, the skeleton receiver thread, AI display windows, and bounded state over a 20-minute simulated run |
| `tests/visualization/` | The 3D view model and process bridge, and the real viewer, offscreen |

All inputs are synthetic: deterministic, seeded skeletons built from fixed body poses
(`tests/skeletons.py`, `tests/ai/longrun.py`). They exercise the implemented rules and state handling.
They are not recordings and do not establish detection, tracking or end-to-end accuracy on real camera
data.

### Not covered by automated tests

These need live input from a running IoT stack:

- Detection and tracking accuracy on real skeletons, and the tuning of the joint-repair parameters.
  The code documents these parameters as untuned and not validated on live data.
- Claude verdict accuracy. It has not been measured.
- Latency and throughput. The repository contains no recorded measurements.
- Interoperation with the real `zenoh_bridge` and `mission_manager`, and the Docker image.

Use the [visualization tools](#visualization-tools) to inspect behaviour on live input.

## Known limitations

- Output trails input by at least `2R` of source time (1.0 s with the default config), plus each
  detector's warm-up (2 s or 30 s) before its first decision.
- A person observed on only one side of a gap is dropped for that interval; nothing is extrapolated.
- ID stabilization covers only short switches within ±R. If the upstream tracker reuses a `person_id` for
  a different person within the 5 s stale window, the registry treats both as one person.
- The FOV filter uses the tower pose as the camera pose and a 2D sector only; it fails open.
- Joint-repair parameters are untuned.
- Geofences are read once at start-up.
- Removing a denied type under the same `anomaly_id` relies on `mission_manager` replacing the stored
  type set on refresh. That behaviour is outside this repository.
- With a key configured, AI review sends the person's skeleton or position evidence to the Claude API
  for every new human-anomaly episode.
