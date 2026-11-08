# Rule-Based Anomaly Detection

> This page documents V2.0 (V1.0 input schema). For the current map-frame version, see
> [Anomaly Detection V2.1](anomaly_detection_v2.1.md).

```mermaid
flowchart LR
    A["Normalized Frame<br/>from TemporalResampler<br/>20 FPS source-time grid"]
    B["Shared History<br/>RawTemporalBuffer<br/>Retention = 2.0 s<br/>per device"]
    L["LyingDownDetector @ 5 Hz<br/>Window = 2.0 s<br/>Vote: w/h > 1.2 AND torso > 60°"]
    T["TrespassingDetector @ 5 Hz<br/>Window = 2.0 s<br/>Vote: position inside any polygon"]
    M["LoiteringDetector @ 1 Hz<br/>1 Hz XY samples, 30 s<br/>Vote: within 2.0 m of anchor"]
    R{"Vote ratio<br/>>= 0.80?"}
    S["detector.active<br/>person_id -> AnomalyEvent<br/>set / refresh if yes<br/>clear if no"]
    G["AnomalyRegistry.sync<br/>merge per (device_id, person_id)<br/>one UUID, sorted types"]
    P["Publish<br/>anomalies/{anomaly_id}/state<br/>immediately when new,<br/>then every 1 s"]

    A --> B
    B --> L
    B --> T
    B --> M
    L --> R
    T --> R
    M --> R
    R --> S
    S --> G
    G --> P
```

## 1. Overview

Anomaly detection currently runs three rule-based detectors per IoT device:

| Anomaly type | Class | File |
|---|---|---|
| `lying_down` | `LyingDownDetector` | `anomaly_detection/lying_down.py` |
| `loitering` | `LoiteringDetector` | `anomaly_detection/loitering.py` |
| `trespassing` | `TrespassingDetector` | `anomaly_detection/trespassing.py` |

> **Note on "motion":** the repository has no detector named `motion`. The only motion/position-history detector is `LoiteringDetector`. It detects a *lack* of displacement: a person who stays within a radius for a long time. Section 5 documents it.

The anomaly types accepted by the output contract are exactly these three (`AnomalyType = Literal["lying_down", "loitering", "trespassing"]` in `transport/messages.py`).

Pipeline (orchestrated in `main.py`):

```text
Zenoh skeleton frame (devices/{device_id}/skeleton)
  -> TemporalResampler (per device, 20 FPS source-time grid)
  -> NormalizedFrameQueue
  -> DeviceDetectors.update(frame)          # per device
       -> shared 2 s history (RawTemporalBuffer)
       -> LyingDownDetector   @ 5 Hz source time
       -> TrespassingDetector @ 5 Hz source time
       -> LoiteringDetector   @ 1 Hz source time
  -> AnomalyRegistry.sync(device_id, active observations)
  -> publish anomalies/{anomaly_id}/state (immediately when new, then every 1 s wall clock)
```

Detectors never see raw Zenoh frames. They only see frames already normalized by the Temporal Resampler (see [`docs/temporal_resampler_v1.1.md`](temporal_resampler_v1.1.md); V1.0: [`docs/temporal_resampler_v1.0.md`](temporal_resampler_v1.0.md)).

---

## 2. Detector Input

### 2.1 What a detector receives

Each detector exposes the same method:

```python
detect(history, now_ns: int) -> list[AnomalyEvent]
```

| Argument | Type | Meaning |
|---|---|---|
| `history` | `RawTemporalBuffer` | Per-device buffer of parsed normalized frames, read-only via `history.snapshot(start_ns, end_ns)` |
| `now_ns` | `int` | Source timestamp (integer ns) of the normalized frame that triggered this evaluation |

`DeviceDetectors.update()` in `main.py` builds this history. For every normalized frame it calls `parse_frame()`, appends the result to `history` and prunes the buffer. The buffer keeps the last `HISTORY_SEC = max(2.0, 2.0, 1.0) = 2.0` s of source time, measured from the newest frame. `snapshot()` returns frames with `start_ns <= ts_ns <= end_ns`.

### 2.2 Normalized frame schema (JSON, as received from the resampler)

```json
{
  "device_id": "iot-01",
  "timestamp": 1725000000.15,
  "frame_index": 42,
  "persons": [
    {
      "person_id": 3,
      "score": 0.91,
      "bbox": [120.0, 300.0, 180.0, 90.0],
      "joints": [[130.2, 95.1, 0.93], [null, null, 0.0], "... 17 total"],
      "connections": [[15, 13], [13, 11], "... 19 total"],
      "position": [2.0, 0.5]
    }
  ]
}
```

`parse_frame()` (`temporal/frames.py`) converts it to:

```python
RawFrame(ts_ns: int, persons: tuple[Person, ...])
Person(person_id: int, score: float, bbox: tuple, joints: tuple, connections: tuple, position: tuple)
```

`device_id` and `frame_index` are not carried into `RawFrame`. The device is implied by which `DeviceDetectors` instance receives the frame.

### 2.3 Field usage

| Field | Level | Type | Used by | Purpose |
|---|---|---|---|---|
| `timestamp` -> `ts_ns` | frame | float s -> int ns | all | History window, evaluation time, event timestamp |
| `device_id` | frame | str | all (indirectly) | Selects the per-device detectors; copied into events |
| `frame_index` | frame | int | none | Not used by detectors |
| `person_id` | person | int | all | Groups observations into per-person tracks |
| `position` | person | `[x, y]` metres, map frame | all | Event `x`/`y`; trespassing zone test; loitering displacement |
| `bbox` | person | `[x, y, w, h]` image px | `lying_down` | Aspect ratio `w / h` |
| `joints` | person | 17 × `[x, y, confidence]` image px | `lying_down` | Shoulders (5, 6) and hips (11, 12) for torso angle |
| `score` | person | float | none | Not used by detectors |
| `connections` | person | 19 × `[i, j]` | none | Not used by detectors |

Preconditions guaranteed upstream by the Temporal Resampler, which the detectors rely on and do not re-check:

- `person_id >= 0`.
- `position` is two finite numbers. Persons with `[null, null]`, NaN or Inf positions are removed upstream.
- Joints with confidence below 0.30 are emitted as `[null, null, 0.0]`. The lying-down detector treats a joint as invalid only when `x` or `y` is `null`. It does not read joint confidence itself.

---

## 3. Detector Output

### 3.1 Per-detector output: `AnomalyEvent`

Defined in `anomaly_detection/common.py`:

```python
@dataclass(frozen=True)
class AnomalyEvent:
    anomaly_type: str   # "lying_down" | "loitering" | "trespassing"
    device_id: str
    person_id: int
    timestamp: float    # source epoch seconds of the person's latest observation used
    x: float            # map-frame position of that observation
    y: float
    confidence: float   # the detector's vote ratio in [0, 1]
```

Example:

```python
AnomalyEvent(anomaly_type="lying_down", device_id="iot-01", person_id=3,
             timestamp=1725000002.15, x=2.0, y=0.5, confidence=0.95)
```

Each detector exposes output in two ways:

1. **`detector.active: dict[person_id, AnomalyEvent]`** is the authoritative state. While a person's anomaly is active, every evaluation overwrites the entry with a fresh event. When the anomaly clears, the entry is removed.
2. **Return value of `detect()`** contains only *rising-edge* events, produced on an inactive -> active transition (`update_active()`). `DeviceDetectors.update()` returns these. `main.run()` currently ignores the return value.

So detectors never emit "end" events. The downstream registry is level-triggered and simply mirrors `detector.active`.

### 3.2 Published output: anomaly state

`AnomalyRegistry` (`anomaly_detection/registry.py`) merges every active observation for the same `(device_id, person_id)` into **one** event with one UUID. It publishes that event on `anomalies/{anomaly_id}/state`. The payload is validated by `AnomalyState` (`transport/messages.py`):

```json
{
  "anomaly_id": "6f1c2a8e-3b4d-4e5f-9a0b-1c2d3e4f5a6b",
  "detected_at": 1759665600.123,
  "updated_at": 1759665620.456,
  "source_device_id": "iot-01",
  "frame_id": "map",
  "types": ["lying_down", "trespassing"],
  "x": 2.0,
  "y": 0.5,
  "confidence": 1.0,
  "degrade_sec": 26.25
}
```

| Field | Derived from |
|---|---|
| `anomaly_id` | UUID4 created when the `(device_id, person_id)` event first appears |
| `detected_at` | Host wall clock (`time.time()`) at creation, never changed |
| `updated_at` | Host wall clock at each publish (set in `ZenohTransport.publish_anomaly`) |
| `source_device_id` | `device_id` of the event key |
| `frame_id` | Always `"map"` |
| `types` | Sorted list of currently active anomaly types for that person |
| `x`, `y` | Position of the active observation with the newest `timestamp` |
| `confidence` | Maximum `confidence` over the active types |
| `degrade_sec` | Grace period, see below |

`person_id` and the source-time `timestamp` are **not** published.

Grace period: for each active type with confidence $c$:

$$
n = \frac{\min(\max(c, 0.80), 1.0) - 0.80}{1.0 - 0.80}
$$

$$
d_{\mathrm{type}} = d_{\min} + n \, (d_{\max} - d_{\min})
$$

and `degrade_sec` is the maximum $d_{\mathrm{type}}$ over the active types.

| Type | $d_{\min}$ (s) | $d_{\max}$ (s) |
|---|---|---|
| `lying_down` | 15.0 | 30.0 |
| `trespassing` | 5.0 | 10.0 |
| `loitering` | 3.0 | 4.0 |

### 3.3 Event lifecycle in the registry

- **Sync:** `registry.sync()` is called after every normalized frame of a device, with all three detectors' `active` values.
- **Start:** a new `(device_id, person_id)` key creates an event and publishes it immediately.
- **Update:** for an existing key, the set of observations is replaced. Types can be added or removed under the same UUID, so duplicates are merged rather than re-created.
- **Refresh:** all unresolved events are re-published every 1 s of wall clock (`REFRESH_HZ = 1.0`).
- **End:** when no type remains active for the person, the entry is deleted and publishing stops. No end message exists; the backend lets the event expire after `degrade_sec`. A later activation gets a new UUID.
- **Operator resolution:** feedback on `anomalies/{id}/feedback` marks the entry `resolved`. It stays tracked but is never published again until it ends.
- **Silent device:** if a device sends no raw frames for 5 s of wall clock (`SILENT_DEVICE_SEC`), its detectors and registry entries are dropped.

---

## 4. Lying-Down Detector

`LyingDownDetector(device_id)`, anomaly type `lying_down`.

### Inputs used

- `person_id`, `ts_ns`
- `bbox` width and height
- `joints[5]`, `joints[6]` (left/right shoulder), `joints[11]`, `joints[12]` (left/right hip), `x`/`y` only
- `position` (copied into the event only)

### Decision logic

**Per-frame vote** (`is_lying(person)`) returns `True`, `False`, or `None` (invalid observation).

1. Shoulder midpoint $s$ = mean of joints 5 and 6. Hip midpoint $h$ = mean of joints 11 and 12. If any of these four joints has `x` or `y` equal to `null`, the vote is `None`.
2. If $s = h$, the vote is `None`.
3. Torso angle from image vertical, in degrees (0 = upright, 90 = horizontal):

$$
\theta = \frac{180}{\pi} \, \mathrm{atan2}\left(\lvert s_x - h_x \rvert, \lvert s_y - h_y \rvert\right)
$$

4. If bbox height $h_{\mathrm{bbox}} \le 0$, the vote is `None`.
5. Otherwise the vote is `True` only if **both** hold (strict inequalities):

$$
\frac{w_{\mathrm{bbox}}}{h_{\mathrm{bbox}}} > 1.2 \quad \text{and} \quad \theta > 60^\circ
$$

**Window decision** (`detect()`, at most once per 200 ms of source time):

1. Take the snapshot `[now - 2.0 s, now]` and group it by `person_id`. At 20 FPS this is up to 41 frames per person.
2. Record `last_seen = ts` of the person's newest observation in the window.
3. On the first evaluation in which a person appears, set `first_seen` to the person's earliest timestamp in that window. Skip the person while `now - first_seen < 2.0 s`.
4. `ratio` = number of `True` votes divided by number of non-`None` votes. If there are no valid votes, skip the person and leave its state unchanged.
5. If `ratio >= 0.80`, the anomaly is active (or remains active) and `active[person_id]` is replaced with a new event. Otherwise the anomaly is cleared.

There is no explicit sitting, crouching or T-pose classifier. Requiring both a wide bbox and a near-horizontal torso is the only per-frame guard. The 80 % vote over a 2 s window is the guard against transient noisy frames.

### Temporal/state logic

| State (per person) | Meaning |
|---|---|
| `active[pid]` | Latest `AnomalyEvent` while active |
| `_first_seen_ns[pid]` | Start of history for the confirmation requirement |
| `_last_seen_ns[pid]` | Newest observation seen in any evaluation |

- **Start:** a full 2 s of history exists and `ratio >= 0.80`.
- **Remain active:** each evaluation with `ratio >= 0.80` refreshes the event (new timestamp, position and confidence).
- **Clear:** the first evaluation with `ratio < 0.80` clears it. There is no hysteresis and no minimum active time.
- **No valid votes / person absent from the window:** state is kept as is, and the event is not refreshed.
- **Stale:** after evaluation, persons with `now - last_seen > 5.0 s` are forgotten (`active`, `first_seen` and `last_seen`). `first_seen` is not reset by clearing or by absences shorter than 5 s.

### Output

`AnomalyEvent("lying_down", device_id, person_id, ts_of_newest_observation, position_x, position_y, ratio)`. Because the event comes from the newest observation in the window, that observation's own vote may be `None`.

### Key thresholds

| Constant | Value |
|---|---|
| `EVAL_HZ` | 5.0 Hz (source time) |
| `WINDOW_SEC` | 2.0 s |
| `RATIO_THRESHOLD` | 0.80 |
| `MIN_BBOX_ASPECT` | 1.2 (`w / h`, strict) |
| `MIN_TORSO_ANGLE_DEG` | 60° (strict) |
| `STALE_SEC` (shared) | 5.0 s |

---

## 5. Motion Detector (`LoiteringDetector`)

`LoiteringDetector(device_id)`, anomaly type `loitering`.

### Inputs used

- `person_id`, `ts_ns`
- `position` `[x, y]` (map frame, metres)

No bbox or joint data is used.

### What "motion" means here

The detector measures **displacement from an anchor position over a 30 s window**. It flags a person who has *not* moved away: at least 80 % of the stored position samples lie within 2.0 m of the oldest sample in the window. It computes no speed, velocity or trajectory direction.

### Decision logic

At most once per 1 s of source time:

1. **Sample:** take the snapshot `[now - 1.0 s, now]`. For each person in it, append one sample `(ts_ns, x, y)` from the person's *newest* observation, but only if it is newer than the last stored sample. Set `first_seen` on the first sample and update `last_seen`. Only these samples are kept, not full frames.
2. **Forget stale persons** (`now - last_seen > 5.0 s`): drop their samples, `first_seen` and `active` entry.
3. For **every** person that still has samples (including persons absent from this snapshot), drop samples with `ts < now - 30.0 s`.
4. Skip the person if no samples remain, or if `now - first_seen < 30.0 s`. Skipping leaves state unchanged.
5. Anchor $a$ = the oldest remaining sample. With $N$ samples $p_i$ (the anchor included):

$$
\mathrm{ratio} = \frac{1}{N} \sum_{i=1}^{N} \mathbf{1}\left[\lVert p_i - a \rVert_2 \le 2.0\ \mathrm{m}\right]
$$

6. If `ratio >= 0.80`, the anomaly is active and `active[person_id]` is replaced with a new event. Otherwise it is cleared.

The anchor slides as old samples expire, so the radius is always measured from the start of the current 30 s window, not from where the person was first seen.

### Temporal/state logic

| State (per person) | Meaning |
|---|---|
| `_samples[pid]` | `deque` of `(ts_ns, x, y)` at about 1 Hz, last 30 s |
| `_first_seen_ns[pid]` | Timestamp of the first stored sample |
| `_last_seen_ns[pid]` | Timestamp of the newest stored sample |
| `active[pid]` | Latest `AnomalyEvent` while active |

- **Start:** the person has been tracked for at least 30 s and `ratio >= 0.80`.
- **Remain active:** each 1 Hz evaluation with `ratio >= 0.80` refreshes the event.
- **Clear:** the first evaluation with `ratio < 0.80`.
- **Absent person (< 5 s):** still evaluated on the remaining samples, so the event can stay active or clear as samples age.
- **Stale (> 5 s unseen):** all state for the person is dropped, and a returning person needs a new 30 s window.

### Output

`AnomalyEvent("loitering", device_id, person_id, ts_of_newest_sample, x, y, ratio)`.

### Key thresholds

| Constant | Value |
|---|---|
| `EVAL_HZ` | 1.0 Hz (source time) |
| `HISTORY_SEC` | 30.0 s |
| `RADIUS_M` | 2.0 m (inclusive) |
| `RATIO_THRESHOLD` | 0.80 |
| `STALE_SEC` (shared) | 5.0 s |

---

## 6. Trespassing Detector

`TrespassingDetector(device_id, zones)`, anomaly type `trespassing`.

### Inputs used

- `person_id`, `ts_ns`
- `position` `[x, y]` (map frame, metres)
- Restricted zones from `config/geofences.yaml`

### Restricted-area representation

`parse_restricted_zones()` loads the `restricted_zones` mapping into `{zone_id: [(x, y), ...]}`:

```yaml
restricted_zones:
  zone_1:
    frame_id: map          # optional, defaults to "map"; any other value raises ValueError
    polygon:
      - [1.0, -1.0]
      - [3.0, -1.0]
      - [3.0, 1.0]
      - [1.0, 1.0]
```

- Each zone is an arbitrary polygon, convex or concave, given as an ordered vertex list. It must have at least 3 finite vertices, or loading raises `ValueError`.
- Multiple zones are allowed. A missing or empty `restricted_zones` gives no zones, and the detector then never triggers.
- The zone id is not included in the output.

### Decision logic

**Per-frame vote** (`in_restricted_zone(person)`) is `True` if the position is inside **any** zone. `point_in_polygon()` decides this:

1. If the point lies on any edge or vertex (perpendicular distance $\le 10^{-9}$ m and within the edge's bounding box), it counts as **inside**.
2. Otherwise, even-odd ray casting decides.

This vote is never `None`.

**Window decision** (at most once per 200 ms of source time) is identical in structure to lying-down:

1. Take the snapshot `[now - 2.0 s, now]`, grouped by `person_id`. Record `last_seen`.
2. Skip the person until `now - first_seen >= 2.0 s`.
3. `ratio` = fraction of observations in the window that are inside a zone.
4. If `ratio >= 0.80`, the anomaly is active. Otherwise it is cleared.

### Temporal/state logic

- **Entry is delayed:** at least 2 s of history must exist, and at least 80 % of the window's observations must be inside. This can take less than 2 s after entering a zone if the person was already tracked for 2 s outside it, since only the ratio over the last 2 s matters.
- **Remain active:** each evaluation with `ratio >= 0.80` refreshes the event.
- **Exit:** the first evaluation in which fewer than 80 % of the last 2 s are inside clears it. No hysteresis.
- **Person absent from the window:** not evaluated, so the state is kept unchanged until the person goes stale.
- **Stale:** persons unseen for more than 5 s are forgotten after the evaluation.

### Output

`AnomalyEvent("trespassing", device_id, person_id, ts_of_newest_observation, position_x, position_y, ratio)`.

### Key thresholds/configuration

| Constant | Value |
|---|---|
| `EVAL_HZ` | 5.0 Hz (source time) |
| `WINDOW_SEC` | 2.0 s |
| `RATIO_THRESHOLD` | 0.80 |
| `WORLD_FRAME_ID` | `"map"` |
| `BOUNDARY_TOLERANCE_M` | 1e-9 m |
| Zones | `config/geofences.yaml` (CLI: `--geofence-config`) |
| `STALE_SEC` (shared) | 5.0 s |

---

## 7. Shared Detector Behavior

Helpers in `anomaly_detection/common.py`, used by all three detectors:

| Helper | Behavior |
|---|---|
| `tracks_by_person(frames)` | `person_id -> [(ts_ns, Person), ...]`, oldest first |
| `vote_ratio(track, vote)` | Positive votes / non-`None` votes, or `None` if there are no valid votes (lying-down, trespassing) |
| `make_event(...)` | Builds an `AnomalyEvent`. `confidence` is the vote ratio, `timestamp` is source seconds |
| `update_active(active, pid, event)` | `event=None` removes the entry. Otherwise it stores the event and returns `True` only on an inactive -> active transition |
| `forget_stale(last_seen, now_ns)` | Drops person ids unseen for more than `STALE_SEC = 5.0` s of source time |

Common properties:

- There is no base class. All three detectors share the `detect(history, now_ns)` signature and the `active` dict by convention.
- State is per device and per `person_id`. A person whose ID changes upstream is a new person to every detector and to the registry.
- All detector timing uses source time. Only the registry's `detected_at`, the 1 s refresh and the 5 s silent-device check use the host clock.
- All three detectors activate at a ratio of `>= 0.80` and clear below it, with no hysteresis.
- `Periodic` / `Rate` in `main.py` gate evaluations: an evaluation runs on the first frame whose source time is at least one period after the previous evaluation.

---

## 8. Input-to-Output Examples

All examples assume default settings (20 FPS normalized input) and a person with `person_id = 3` on `iot-01` who has been tracked long enough.

### Example 1: Lying Down

Input (one of the frames in the 2 s window; only relevant joints shown):

```json
{
  "device_id": "iot-01",
  "timestamp": 1725000002.15,
  "frame_index": 230,
  "persons": [
    {
      "person_id": 3,
      "score": 0.88,
      "bbox": [100.0, 300.0, 180.0, 90.0],
      "joints": ["... index 5: [250.0, 340.0, 0.9], 6: [250.0, 360.0, 0.9], 11: [160.0, 345.0, 0.8], 12: [160.0, 355.0, 0.8] ..."],
      "connections": ["... 19 pairs ..."],
      "position": [2.0, 0.5]
    }
  ]
}
```

Rule evaluation:

- Aspect ratio $180 / 90 = 2.0 > 1.2$.
- Shoulder midpoint $(250, 350)$, hip midpoint $(160, 350)$, so $\theta = \mathrm{atan2}(90, 0) = 90^\circ > 60^\circ$. The vote is `True`.
- Suppose 38 of the 40 valid frames in the last 2 s vote `True`: ratio $= 0.95 \ge 0.80$, so the anomaly becomes active.

Output (detector, then published):

```python
AnomalyEvent("lying_down", "iot-01", 3, 1725000002.15, 2.0, 0.5, 0.95)
```

```json
{"anomaly_id": "<uuid4>", "detected_at": 1759665600.1, "updated_at": 1759665600.1,
 "source_device_id": "iot-01", "frame_id": "map", "types": ["lying_down"],
 "x": 2.0, "y": 0.5, "confidence": 0.95, "degrade_sec": 26.25}
```

Here $n = (0.95 - 0.80) / 0.20 = 0.75$, so $d = 15 + 0.75 \times 15 = 26.25$ s.

### Example 2: Motion (Loitering)

Input: frames like the one above, where `persons[0].position` stays near `[5.0, 1.0]` for more than 30 s.

Decision:

- One `(ts, x, y)` sample per second, giving about 31 samples in the 30 s window.
- Anchor = the oldest sample, e.g. `(5.0, 1.0)`. Suppose 28 of the 31 samples are within 2.0 m of it: ratio $\approx 0.90 \ge 0.80$, so the anomaly becomes active.

Output:

```python
AnomalyEvent("loitering", "iot-01", 3, 1725000031.0, 5.3, 1.2, 0.903)
```

```json
{"anomaly_id": "<uuid4>", "detected_at": 1759665631.0, "updated_at": 1759665631.0,
 "source_device_id": "iot-01", "frame_id": "map", "types": ["loitering"],
 "x": 5.3, "y": 1.2, "confidence": 0.903, "degrade_sec": 3.515}
```

### Example 3: Trespassing

Input: frames whose `persons[0].position` is `[2.0, 0.5]`, with `zone_1` from Section 6.

Decision:

- $1.0 \le 2.0 \le 3.0$ and $-1.0 \le 0.5 \le 1.0$: inside `zone_1`, so the vote is `True`.
- The person has at least 2 s of history, and all frames in the last 2 s are inside: ratio $= 1.0 \ge 0.80$, so the anomaly becomes active.

Output:

```python
AnomalyEvent("trespassing", "iot-01", 3, 1725000004.0, 2.0, 0.5, 1.0)
```

```json
{"anomaly_id": "<uuid4>", "detected_at": 1759665604.0, "updated_at": 1759665604.0,
 "source_device_id": "iot-01", "frame_id": "map", "types": ["trespassing"],
 "x": 2.0, "y": 0.5, "confidence": 1.0, "degrade_sec": 10.0}
```

If the same person were also lying down at that time, the registry would publish **one** event with `"types": ["lying_down", "trespassing"]`, the higher confidence, and `degrade_sec` equal to the larger per-type value.

---

## 9. Summary Table

| Detector | Main inputs | Core rule | Temporal state | Output |
|---|---|---|---|---|
| `lying_down` | bbox `w/h`, shoulder/hip joints, position | Per frame: `w/h > 1.2` and torso angle `> 60°`; window ratio `>= 0.80` | 2 s window, 5 Hz eval, 2 s confirmation, 5 s stale | `AnomalyEvent` type `lying_down`, confidence = ratio |
| `loitering` (motion) | position | Fraction of 1 Hz samples within 2.0 m of the window's oldest sample `>= 0.80` | 30 s sample deque, 1 Hz eval, 30 s confirmation, 5 s stale | `AnomalyEvent` type `loitering`, confidence = ratio |
| `trespassing` | position, geofence polygons | Fraction of frames inside any polygon (boundary inclusive) `>= 0.80` | 2 s window, 5 Hz eval, 2 s confirmation, 5 s stale | `AnomalyEvent` type `trespassing`, confidence = ratio |

All three feed `AnomalyRegistry`, which publishes one merged `anomalies/{anomaly_id}/state` message per `(device_id, person_id)`: immediately when the event starts, then every 1 s while any type stays active.
