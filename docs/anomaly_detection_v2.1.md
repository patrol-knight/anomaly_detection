# Anomaly Detection V2.1

V2.1 connects the three rule-based detectors (`lying_down`, `trespassing`, `loitering`) to the
map-frame 3D skeletons produced by [Temporal Resampler V1.1](temporal_resampler_v1.1.md). The
previous version (V2.0: image-pixel joints, `bbox`, bridge `position`) is documented in
[rule_based_anomaly_detection.md](rule_based_anomaly_detection.md). Everything that section 1 does
not list as changed is inherited from V2.0: registry merging, UUIDs, refresh, operator resolution,
degrade time, stale-person and silent-device handling, and the publish contract.

## 1. What changed from V2.0

| Topic | V2.0 | V2.1 |
|---|---|---|
| Detector input | V1.0 frame: 2D joints, `bbox`, bridge `position` | V1.1 normalized frame: 17 × `[X, Y, Z, c]` map metres, no `bbox`/`position` |
| Person XY (all three detectors) | bridge `position` | **per-axis median** of the finite-XYZ joints, needs **≥ 3** joints, else *unknown* |
| Lying-down vote | `w/h > 1.2` **and** image torso angle `> 60°` from vertical | 3D torso elevation **`α ≤ 30°`** above the XY plane, **not a stoop**; needs both shoulders, both hips, ≥ 1 knee |
| Lying-down frames missing required joints | excluded from the ratio | **counted in the denominator** as non-positive |
| Trespassing ratio | inside observations / observations | inside **grid cells** / **all grid cells** of `(now − 2 s, now]` (40 at 20 FPS) |
| Published `x`, `y` | position of the newest observation | XY of the **current** frame; none → new alarm **postponed** |
| `main.run` on V1.1 frames | every frame with a person skipped (schema gap) | all valid frames reach the detectors |
| Error logging | malformed input and bugs logged alike, frame skipped | malformed input dropped; **internal errors logged and re-raised** |
| Geofences | static `config/geofences.yaml` | live: polled from `mission_manager` every 1 s, applied without restart (§10) |

Unchanged on purpose: windows (2 s / 30 s), the 80 % threshold, evaluation rates (5 / 5 / 1 Hz of
source time), the 2 s full-history requirement, point-in-polygon and its boundary rule, the
loitering radius and anchor, 5 s stale-person forgetting, and every registry rule.

## 2. Pipeline

```mermaid
flowchart LR
    Z["Zenoh<br/>devices/{device_id}/skeleton<br/>JSON wire frame"]
    D["transport._decode<br/>JSON object?"]
    V["main.run: parse_map_frame<br/>wire contract check"]
    R["ResamplerRouter<br/>configured device_id?"]
    TR["TemporalResampler V1.1<br/>ID stabilization + interpolation<br/>20 Hz source-time grid"]
    Q["NormalizedFrameQueue<br/>V1.1 normalized frames"]
    DD["DeviceDetectors.update<br/>parse_normalized_frame<br/>+ map XY per person"]
    HB["shared history<br/>RawTemporalBuffer 2 s"]
    L["LyingDown @ 5 Hz"]
    T["Trespassing @ 5 Hz<br/>latest GeofenceState zones"]
    M["Loitering @ 1 Hz<br/>own 30 s TXY samples"]
    G["AnomalyRegistry.sync<br/>(device_id, person_id) -> UUID"]
    P["ZenohTransport.publish_anomaly<br/>anomalies/{id}/state<br/>new: immediately, then 1 Hz"]
    X1["drop + log<br/>malformed"]
    X2["drop + log<br/>unknown device"]

    Z --> D --> V --> R --> TR --> Q --> DD --> HB
    HB --> L & T & M
    L & T & M --> G --> P
    V -. ValueError .-> X1
    R -. UnknownDeviceError .-> X2
```

| Step | Input | Processing | Output |
|---|---|---|---|
| Decode (`transport/client.py`) | Zenoh sample bytes | JSON object check | `dict`, or a warning and drop |
| Wire check (`main.run`) | raw `dict` | `parse_map_frame`: finite `timestamp`, `persons` list, int `person_id`, finite `score`, exactly 17 `[X, Y, Z, c]` slots, XYZ all finite or all `null` | pass, or `[main] dropping malformed skeleton frame` |
| Route (`ResamplerRouter`) | raw `dict` | per-device resampler lookup | resampler, or `[main] rejecting skeleton frame` |
| Resample (V1.1) | raw frames, irregular timestamps | ID stabilization (±R), per-joint interpolation, lookahead 2R | normalized frames on the 20 Hz grid → queue |
| Detector input (`DeviceDetectors.update`) | normalized frame `dict` | `parse_normalized_frame` → `DetectorFrame`, map XY per person, append to the 2 s history | rising-edge events (for logging) |
| Detectors | shared history, `now` = this frame's timestamp | `Periodic` gate, window vote, decision table (§ 7) | `detector.active[person_id]` |
| Registry | all three `active` dicts of a device | merge per `(device_id, person_id)` | new keys → publish now; all → refresh at 1 Hz wall clock |

**Errors.** Input is validated once before routing, so anything raised later is a bug:

| Where | Exception | Log line | Action |
|---|---|---|---|
| wire check | `ValueError` | `[main] dropping malformed skeleton frame: …` | drop frame, continue |
| router | `UnknownDeviceError` | `[main] rejecting skeleton frame: …` | drop frame, continue |
| `router.push` (after the check) | any other | `[main] internal error in the temporal resampler for '<device>': …` | re-raise: the process exits |
| `DeviceDetectors.update` | any | `[main] internal error in the detectors for '<device>' at t=…: …` | re-raise: the process exits |

## 3. Detector input and the shared map XY (new)

`anomaly_detection/common.py` turns each normalized frame into a `DetectorFrame(ts_ns, persons)`.
Each `DetectorPerson` keeps `person_id` (the stabilized ID), `score`, the 17 joints unchanged, and
one derived `position`.

**Input:** the joints of one person in one normalized frame.
**Processing:** keep the joints whose X, Y and Z are all finite. Confidence is **not** checked again
(upstream already gates it; a missing joint is `[null, null, null, c]`).

$$
J = \lbrace\, j : X_j, Y_j, Z_j \text{ finite} \,\rbrace
$$

$$
\mathbf{p} =
\begin{cases}
\left(\mathrm{median}_{j \in J} X_j,\ \mathrm{median}_{j \in J} Y_j\right) & |J| \ge 3 \\
\text{unknown (None)} & |J| < 3
\end{cases}
$$

**Output:** `position = (x, y)` in map metres, or `None`.

- The medians are taken **per axis**. The result need not be any joint's position. An even $|J|$
  averages the two middle values (`statistics.median`).
- The 3-joint threshold belongs to the detectors only. The resampler still emits a person with
  ≥ 1 valid joint, and ID stabilization keeps its own `representative_xy` (≥ 1 joint).
- Unknown is never replaced by `(0, 0)` or by an older position.

## 4. Normalized grid versus evaluation rate

| Rate | Value | Meaning |
|---|---|---|
| Normalized grid | `target_fps` (config, 20) | one normalized frame per 50 ms of **source** time = the detectors' sampling |
| Lying-down / trespassing evaluation | 5 Hz source time | how often the 2 s window is judged (`Periodic`) |
| Loitering evaluation | 1 Hz source time | how often a TXY sample is stored and the 30 s window judged |
| Registry refresh | 1 Hz host wall clock | republish every unresolved active event |

`Periodic` runs a detector on the first normalized frame whose timestamp is at least one period
after its last run, with `now` = that frame's timestamp. Window sizes therefore come from the grid
(`target_fps`), never from the evaluation rate. All detector timing is source time. The resampler
adds a lookahead of $2R$ (1 s by default) before a grid frame exists, so detection lags the wall
clock by that much.

## 5. Lying down (vote changed, window inherited)

### 5.1 Per-frame vote (new)

**Input:** joints 5, 6 (shoulders), 11, 12 (hips), 13, 14 (knees) of one normalized person. Map Z
points up.

1. **Required joints:** both shoulders, both hips and at least one knee must be finite. Otherwise
   the frame is *invalid*: never positive, but still in the denominator (§ 5.2).
2. **Torso vector and elevation:**

$$
\mathbf{S} = \tfrac{1}{2}(\mathbf{P}_5 + \mathbf{P}_6), \qquad
\mathbf{H} = \tfrac{1}{2}(\mathbf{P}_{11} + \mathbf{P}_{12}), \qquad
\mathbf{v} = \mathbf{S} - \mathbf{H}
$$

$$
\alpha = \mathrm{atan2}\left(|v_z|,\ \sqrt{v_x^2 + v_y^2}\right)
\qquad (0^\circ = \text{horizontal},\ 90^\circ = \text{upright})
$$

   If $\lVert \mathbf{v} \rVert \le 10^{-9}$ m the torso has no direction and the frame is invalid.
3. **Knee height:** $K_z$ is the mean Z of the valid knees. With one valid knee, that knee alone.
4. **Stoop exclusion:**

$$
\text{stoop} \iff (H_z - S_z \ge 0.10\ \text{m}) \ \wedge\ (H_z - K_z \ge 0.10\ \text{m})
$$

5. **Vote:** positive iff valid, $\alpha \le 30^\circ$, and not a stoop.

**Output:** `is_lying(person)` → `True` / `False` / `None` (invalid).

| Case | Required joints | $\alpha$ | Stoop | Vote |
|---|---|---|---|---|
| Lying on the floor or a bed | yes | ≤ 30° | no | **positive** |
| Standing, sitting | yes | > 30° | – | negative |
| Bending over: shoulders and knees ≥ 0.10 m below hips | yes | ≤ 30° | yes | negative |
| Only one knee visible | yes (one knee) | – | judged on that knee | as computed |
| Shoulder, hip or both knees missing | no | – | – | invalid (non-positive) |
| Zero-length torso | – | undefined | – | invalid (non-positive) |

No bbox is rebuilt, and the person need not be near the ground (lying on a bed counts).

### 5.2 Window decision (inherited, denominator changed)

**Input:** the person's observations in the inclusive snapshot `[now − 2 s, now]`.

$$
r = \frac{\lvert \lbrace \text{positive frames} \rbrace \rvert}{\lvert \lbrace \text{frames in which the person appears} \rbrace \rvert}
$$

- Inherited: skip until `now − first_seen ≥ 2 s`, activate at $r \ge 0.80$, clear below it.
- Changed: invalid frames count in the denominator. Only when **every** frame of the window is
  invalid is the person skipped, keeping its state (as V2.0 did for "no valid votes").
- Cells in which the person is absent are not counted for lying down (V2.0 semantics).

## 6. Trespassing (vote inherited, ratio changed)

### 6.1 Per-cell vote

**Input:** the person's map XY in one grid cell, and the static zones.
**Processing:** `point_in_polygon` against every zone, unchanged from V2.0: even-odd ray casting,
and a point within $10^{-9}$ m of an edge or vertex counts as inside.
**Output:** positive iff the person is present in the cell, its XY is known, and it lies inside any zone.

### 6.2 Window decision (new denominator)

**Input:** grid cells with timestamps in the half-open window `(now − 2 s, now]`.

$$
N = \mathrm{round}(T_w \cdot f_{\text{target}}) \qquad (T_w = 2\ \text{s},\ f_{\text{target}} = 20 \Rightarrow N = 40)
$$

$$
r = \frac{\min(P, N)}{N}, \qquad P = \lvert \lbrace \text{cells: present} \wedge \text{XY known} \wedge \text{inside} \rbrace \rvert
$$

| Window content | Result |
|---|---|
| $P \ge 0.8N$ (32 of 40) | pass: activate or refresh (§ 7) |
| $P < 0.8N$ with at least one known-XY cell | clear |
| Person present but XY unknown in **every** cell | skip, keep state: no new alarm, no evidence of leaving |
| Person absent from the whole snapshot | not evaluated, keep state (V2.0) |

- Absent cells and unknown-XY cells are never positive. A person who is half-visible cannot reach 80 %.
- `N` comes from the configured `target_fps`. It is not hard-coded and does not depend on the 5 Hz
  evaluation rate. `TrespassingDetector(device_id, zones, target_fps)` receives it from
  `DeviceDetectors`.
- Inherited: skip until `now − first_seen ≥ 2 s` (first_seen from the inclusive snapshot), 5 Hz.

## 7. Publish position and postponement (new, all three detectors)

The published `x`, `y` is the person's map XY **in the frame being evaluated** (timestamp = `now`).
`apply_decision` in `common.py` combines it with the window result:

| Window passes? | Current XY | Was active | Result |
|---|---|---|---|
| no | any | any | clear (`active.pop`) |
| yes | known | no | activate: rising edge → registry creates a UUID → published immediately |
| yes | known | yes | refresh the observation (timestamp, XY, confidence) |
| yes | unknown or absent | no | **no change**: postponed; the next evaluation decides again |
| yes | unknown or absent | yes | **no change**: last observation kept; registry refresh republishes the last published XY |

Postponement never loses an event, because a new event is only stored when it is published. The
first later evaluation with a passing window and a known XY produces the rising edge, and
`registry.sync` publishes it at once. The registry is unchanged. Its payload `x`, `y` comes from
the newest active observation, which is always a current-frame XY.

## 8. Loitering (spatial rule inherited, XY source changed)

**Input:** at each 1 Hz evaluation, the person's newest observation in `[now − 1 s, now]`.

1. If that observation's XY is known, append the sample `(ts, x, y)`. If it is unknown, store no
   sample, because no distance can be computed from it. `first_seen` / `last_seen` follow the stored
   samples (V2.0).
2. Drop samples older than 30 s. Skip until `now − first_seen ≥ 30 s`.
3. Inherited spatial rule, with anchor $\mathbf{a}$ = the oldest sample in the window:

$$
r = \frac{1}{N} \sum_{i=1}^{N} \mathbf{1}\left[\lVert \mathbf{p}_i - \mathbf{a} \rVert_2 \le 2.0\ \text{m}\right]
$$

4. Activate at $r \ge 0.80$. A new or refreshed event needs the sample of the current frame (§ 7).

The denominator is the stored samples, **not** grid cells: the trespassing denominator does not
apply here. A person with no known XY for more than 5 s is forgotten like an unseen person. V2.1
adds no speed threshold, segmentation or pacing logic.

## 9. Detector summary

| | Lying down | Trespassing | Loitering |
|---|---|---|---|
| Valid input | shoulders ×2, hips ×2, knee ≥ 1 (finite XYZ) | map XY (≥ 3 finite joints) | map XY (≥ 3 finite joints) |
| Per-step test | $\alpha \le 30^\circ$ and not a stoop | inside any zone | within 2.0 m of the anchor |
| Window | 2 s, inclusive, person's frames | 2 s, `(now − 2, now]`, all $N$ grid cells | 30 s of 1 Hz samples |
| Threshold | $r \ge 0.80$ | $P \ge 0.80 N$ (32/40) | $r \ge 0.80$ |
| Unknown data | non-positive, in denominator; all invalid → keep state | non-positive cell; all unknown → keep state | no sample |
| Evaluation | 5 Hz source time | 5 Hz source time | 1 Hz source time |
| Published XY | current-frame map XY | current-frame map XY | current-frame map XY |
| Missing current XY | postpone new / keep active | postpone new / keep active | postpone new / keep active |

Constants (code, not user config):

| Constant | Value | File |
|---|---|---|
| `MIN_POSITION_JOINTS` | 3 | `anomaly_detection/common.py` |
| `MAX_TORSO_ELEVATION_DEG` | 30.0 (inclusive) | `anomaly_detection/lying_down.py` |
| `MIN_STOOP_DROP_M` | 0.10 m (inclusive) | `anomaly_detection/lying_down.py` |
| `DEGENERATE_TORSO_M` | 1e-9 m | `anomaly_detection/lying_down.py` |
| `WINDOW_SEC`, `RATIO_THRESHOLD`, `EVAL_HZ` | 2.0 s, 0.80, 5.0 (lying, trespassing) | inherited |
| `HISTORY_SEC`, `RADIUS_M`, `RATIO_THRESHOLD`, `EVAL_HZ` | 30.0 s, 2.0 m, 0.80, 1.0 (loitering) | inherited |
| `STALE_SEC` | 5.0 s | inherited |

## 10. Geofence source

Start-up zones come from `config/geofences.yaml` (CLI `--geofence-config`), parsed by
`parse_restricted_zones` (`frame_id` must be `map`, ≥ 3 finite vertices) into a `GeofenceState`
(`anomaly_detection/geofences.py`, version 1). The same path is passed to `ZenohTransport` as
`geofence_path`.

A `GeofencePoller` thread calls `ZenohTransport.fetch_geofences()` once right after connecting and then
every `GEOFENCE_POLL_SEC` (1 s, start to start; one query at a time, a slow query is never made up). Each
reply is a full zone set and replaces the previous one whole (added, changed, removed zones; `{}` = no
zones). The version goes up only when the set really changes, logged as
`[geofence] updated to vN, K restricted zone(s): ...`. A failed query or invalid set keeps the last good
one. The transport writes changed zones back to the same YAML, so they survive a restart.

The main loop takes the latest snapshot before processing each skeleton frame and hands it to every
device's `TrespassingDetector` (and to devices created later); each evaluation reads one snapshot only.
The `--visualize` sender thread reads the state directly and puts zones + version into every snapshot,
so the 3D view updates even while no skeleton frame arrives.

The detector re-votes the stored XY history against the current zones on every evaluation, so a zone
change applies retroactively to the whole 2 s window: a person already inside a new zone for 2 s alarms
at the next evaluation, one no longer inside clears there. History, timers and active state are not
reset, so a person who stays inside keeps the same anomaly ID.

## 11. Synthetic experiment

`experiment/anomaly_detection_v2.1/{lying_down,trespassing,loitering}/` each hold:

| File | Content |
|---|---|
| `skeleton.jsonl` | one V1.1 wire message per line, irregular source timestamps (≈ 6 / 10 / 15 Hz), one person |
| `raw_3d.avi` | 3D map-frame view of the JSONL only, sample-and-hold at its source timestamps, raw IDs |
| `resampled_anomaly_3d.avi` | the real `NormalizedFrameQueue` frames, stabilized IDs, and the published anomaly type + XY drawn on the ground (z = 0) once published |

The JSONL files are replayed through `main.run` with the real `ZenohTransport` decode and publish
path on a fake session, real configs and the static geofence.

**What it verifies:** the end-to-end wiring; irregular input → exact 20 Hz grid; repair of a
single-frame raw ID switch; per-joint interpolation of a really missing joint; one expected
anomaly type per scenario with no false positives from the other two; the published XY equal to
the current frame's per-axis median; UUID reuse on refresh.

**What it does not verify:** real camera or skeleton-detection noise and occlusion, multiple
people or ID collisions, real Zenoh timing, `mission_manager` behaviour, and threshold tuning on
real falls, stooping or loitering.

## 12. Code map

| File | Role |
|---|---|
| `main.py` | `run`: wire check, routing, error logging; `DeviceDetectors(device_id, zones, target_fps)` |
| `anomaly_detection/common.py` | `DetectorFrame`/`DetectorPerson`, `map_xy`, `parse_normalized_frame`, `current_position`, `apply_decision` |
| `anomaly_detection/lying_down.py` | torso elevation, stoop exclusion, window ratio |
| `anomaly_detection/trespassing.py` | zones, point-in-polygon, grid-cell ratio |
| `anomaly_detection/loitering.py` | 1 Hz XY samples, anchor/radius ratio |
| `anomaly_detection/registry.py` | unchanged |
| `temporal/` | Temporal Resampler V1.1 (unchanged by V2.1) |
