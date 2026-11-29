# Temporal Resampler V1.1

The Temporal Resampler turns each device's irregular, timestamped skeleton stream into a fixed 20 Hz
source-time stream of **map-frame 3D joints** and puts it on the shared `NormalizedFrameQueue`.

V1.1 starts at ingestion of the new `devices/{device_id}/skeleton` payload and ends at the queue.
The previous version is archived in [temporal_resampler_v1.0.md](temporal_resampler_v1.0.md).

## 1. What changed from V1.0

| Topic | V1.0 | V1.1 |
|---|---|---|
| Joint payload | `[u, v, conf]` image pixels + person `bbox` + bridge `position: [x, y]` | 17 × `[X, Y, Z, conf]` in the **map** frame, meters; `[null, null, null, conf]` = missing |
| Coordinate transform | none (bridge did a planar transform) | none (bridge delivers map XYZ) |
| Configuration | global only, constants in code | global + **required per-device** `raw_buffer_retention_ms`, `search_radius_ms` |
| Unknown `device_id` | resampler created on the fly | rejected with `UnknownDeviceError`, no buffer allocated |
| ID window | ±200 ms (constant) | ±R per device (default 500 ms) |
| ID repair | one strong side was enough | **both** sides must support the same candidate |
| Representative position | bridge `position` | coordinate-wise median of valid joints' map XY |
| IoU | 2D bbox | 3D boxes over the joints valid in both observations |
| Position-only pair | counted (score 1.0 on the position term) | **not counted** |
| Interpolation window | ±50 ms | ±R per joint, centered on the output target |
| Joint confidence filter | joints below 0.30 blanked | none (done upstream); missing = null XYZ |
| Target with no data | skipped (timestamp gap) | emitted with `persons: []` |
| Lookahead | 250 ms constant | derived: 2R |
| Raw retention | 1.0 s constant | per device, validated `>= 3R` |

## 2. Input contract

One JSON object per raw frame on `devices/{device_id}/skeleton`:

```json
{
  "device_id": "iot-02",
  "timestamp": 1725000000.100,
  "frame_index": 1234,
  "persons": [
    {
      "person_id": 3,
      "score": 0.88,
      "joints": [[2.10, -1.05, 0.00, 0.93], [null, null, null, 0.18], "... 17 slots in COCO order"],
      "connections": [[15, 13], [13, 11], "... 19 pairs"]
    }
  ]
}
```

| Field | Rule (`temporal/frames.py: parse_map_frame`) |
|---|---|
| `timestamp` | finite epoch seconds = capture time; converted to integer ns, snapped to whole µs |
| `persons` | list; may be empty |
| `person_id` | int (not bool). `< 0` (no tracker identity) is dropped before buffering, as in V1.0 |
| `score` | finite number |
| `joints` | exactly 17 slots, original COCO order; each slot exactly 4 values |
| joint slot | `X, Y, Z` all finite numbers **or** all `null`; `conf` always a finite number |
| `connections` | optional list of `[i, j]` int pairs; passed through unchanged |
| `bbox`, `position`, other keys | ignored; never required, never emitted |

Any violation raises `ValueError` and rejects the whole frame. In particular, a legacy `[u, v, conf]`
triple fails with "expected [X, Y, Z, confidence]" instead of being misread. No confidence or depth
threshold is applied here: that filter already ran at the edge.

A slot is **valid** when its XYZ is not null. An all-null slot stays in place as a missing joint.

## 3. Configuration

`config/temporal_resampler.yaml`:

```yaml
# Temporal resampler runtime config.
target_fps: 20
queue_maxlen: 128

devices:
  iot-01:
    raw_buffer_retention_ms: 1500
    search_radius_ms: 500
  iot-02:
    raw_buffer_retention_ms: 1500
    search_radius_ms: 500
```

| Key | Meaning | Validation (`temporal/config.py`) |
|---|---|---|
| `target_fps` | output grid rate (20 → 50 ms spacing) | positive int |
| `queue_maxlen` | shared queue capacity; oldest dropped when full | positive int |
| `devices` | every device allowed to publish skeletons | non-empty mapping |
| `search_radius_ms` (R) | inclusive radius on **each** side of a search center; used by both stages | positive int |
| `raw_buffer_retention_ms` | raw history kept behind the newest frame | positive int, `>= 3 * R` |

There is no separate lookahead, ID-window or interpolation-gap setting. Lookahead is derived as 2R.
Algorithm constants (weights, speed limit, thresholds) stay in code (§5.8).

## 4. Data flow

```mermaid
flowchart LR
    Z["Zenoh<br/>devices/{id}/skeleton"] --> T["transport<br/>subscribe_skeletons()<br/>JSON decode"]
    T --> R{"ResamplerRouter<br/>device_id configured?"}
    R -- no --> E["UnknownDeviceError<br/>frame rejected"]
    R -- yes --> V["parse_map_frame<br/>structural validation"]
    V --> B["Per-device RawTemporalBuffer<br/>raw frames, raw IDs<br/>retention >= 3R"]
    B --> S1["Stage 1: ID stabilization<br/>centered on each raw frame<br/>evidence within ±R, raw IDs only"]
    S1 --> C["Stable-ID cache<br/>one decision per observation"]
    B --> S2["Stage 2: interpolation<br/>centered on each output target<br/>per-joint endpoints within ±R"]
    C --> S2
    S2 --> Q["NormalizedFrameQueue<br/>shared, maxlen 128<br/>drop oldest"]
    Q --> D["main: DeviceDetectors<br/>(legacy schema, see §8)"]
```

Each configured device has its own `TemporalResampler`, buffer, stable-ID cache, grid and
`frame_index` counter. Identical `person_id` values on two devices never interact.

### Order of work on every `push()`

```mermaid
flowchart TD
    A["parse + validate"] --> B{"timestamp already<br/>buffered?"}
    B -- yes --> X["ignore duplicate<br/>(duplicates += 1)"]
    B -- no --> C{"gap to newest frame<br/>> retention?"}
    C -- yes --> D["reset grid anchor to this frame"]
    C -- no --> F
    D --> F["append to raw buffer"]
    F --> G["Stage 1: finalize every unfinalized frame<br/>with ts + R <= latest (time order)"]
    G --> H["Stage 2: build every grid target<br/>with target + 2R <= latest (time order)"]
    H --> I["prune raw frames and cached IDs<br/>older than latest - retention (boundary kept)"]
```

Work is done before pruning, and always in time order, so the result does not depend on how many
targets one input releases.

## 5. Stage 1: stabilize raw person IDs

| | |
|---|---|
| **Input** | raw observations of one device: `(t, person)` with the raw `person_id` |
| **Output** | one cached stable ID per observation, or "dropped" (same-frame collision) |
| **Window center** | the observation's **own capture timestamp** $t$ |
| **Window** | past: $t - R \le t_e < t$; future: $t < t_e \le t + R$; same device only |
| **Finalized** | once, when the newest buffered timestamp reaches $t + R$ |
| **Evidence** | raw IDs only. Repairs never feed into other decisions |
| **No evidence** | keep the raw ID |

### 5.1 Representative map XY

For person $p$ with valid joint set $V_p$ (non-null XYZ):

$$
\mathbf{c}_p = \Big(\mathrm{median}_{i \in V_p} X_i,\ \mathrm{median}_{i \in V_p} Y_i\Big)\quad[\mathrm{m}]
$$

The two medians are independent (coordinate-wise). If $V_p = \emptyset$, $\mathbf{c}_p$ is
**unavailable**: the observation cannot be scored, and as the current observation it keeps its raw ID.
The same $\mathbf{c}_p$ is used for the speed gate and for velocity.

### 5.2 Implied speed: hard gate on the position term

For the current observation $(t, p)$ and one evidence observation $(t_e, e)$ with $t_e \ne t$:

$$
v = \frac{\lVert \mathbf{c}_p - \mathbf{c}_e \rVert_2}{|t - t_e|}\quad[\mathrm{m/s}],
\qquad
S_{\mathrm{pos}} = \begin{cases} 1 & v \le v_{\max} \\ \text{reject} & v > v_{\max} \end{cases},
\qquad v_{\max} = 5.0\ \mathrm{m/s}
$$

A rejected pair rejects that **candidate on that side** entirely, as in V1.0. A pair with
$t = t_e$ (duplicate) is skipped, never divided by zero.

### 5.3 Velocity prediction

Let $(t_1, e_1)$ be the evidence observation and $(t_0, e_0)$ the same candidate's next observation
further from $t$ on the same side ($t_0 \ne t_1$; at most one observation per candidate per timestamp).
Constant-velocity prediction at $t$:

$$
\hat{\mathbf{c}}(t) = \mathbf{c}_{e_1} + \big(\mathbf{c}_{e_1} - \mathbf{c}_{e_0}\big)\,\frac{t - t_1}{t_1 - t_0},
\qquad
S_{\mathrm{vel}} = \max\!\Big(0,\ 1 - \big(\lVert \mathbf{c}_p - \hat{\mathbf{c}}(t)\rVert_2 / \sigma\big)^2\Big),
\quad \sigma = 1.0\ \mathrm{m}
$$

$S_{\mathrm{vel}}$ is **unavailable** when there is no further observation of the candidate, any of
the three $\mathbf{c}$ is unavailable, or $t_0 = t_1$.

### 5.4 3D IoU on shared joints

First intersect the valid joint indices: $J = V_p \cap V_e$. If $|J| < 3$, IoU is **unavailable**.
Otherwise build each map-axis-aligned box from exactly the joints in $J$:

$$
\mathbf{lo}_p = \min_{i \in J} \mathbf{x}_{p,i},\quad \mathbf{hi}_p = \max_{i \in J} \mathbf{x}_{p,i}\qquad(\mathbf{x} = (X, Y, Z))
$$

$$
I = \prod_{k \in \lbrace X,Y,Z \rbrace} \max\!\big(0,\ \min(hi_{p,k}, hi_{e,k}) - \max(lo_{p,k}, lo_{e,k})\big),
\qquad
U = \mathrm{Vol}_p + \mathrm{Vol}_e - I
$$

$$
S_{\mathrm{iou}} = \begin{cases} \text{unavailable} & U = 0 \\ I / U & U > 0 \end{cases}\quad\in[0, 1]
$$

No padding and no minimum span. Disjoint boxes with $U > 0$ give a **valid** $S_{\mathrm{iou}} = 0$.

### 5.5 Pair score

Each term is either a number in $[0, 1]$ or **unavailable** (written ∅ below); 0 is a valid score.

| Term | Weight | Value |
|---|---|---|
| position | $w_{\mathrm{pos}} = 0.5$ | 1 after the gate (reject otherwise) |
| velocity | $w_{\mathrm{vel}} = 0.3$ | $S_{\mathrm{vel}}$ or ∅ |
| IoU | $w_{\mathrm{iou}} = 0.2$ | $S_{\mathrm{iou}}$ or ∅ |

A pair is **eligible** only if it passed the gate and at least one of $S_{\mathrm{vel}}$,
$S_{\mathrm{iou}}$ is available. A position-only pair is skipped: it adds nothing to the mean.
With $A$ the set of available terms (always including position):

$$
S_{\mathrm{pair}} = \frac{\sum_{k \in A} w_k\, S_k}{\sum_{k \in A} w_k}
$$

### 5.6 Per-side candidate score and decision

On each side, group eligible pairs by candidate raw ID $c$ and average:

$$
\bar{S}_{\mathrm{side}}(c) = \frac{1}{|P_c|} \sum_{\text{pair} \in P_c} S_{\mathrm{pair}}
$$

The side's best candidate is the maximum of $(\bar{S}, c)$: an exact score tie goes to the **higher raw
ID** (V1.0 behaviour). A candidate with no eligible pair, or with a rejected pair, has no score.

| Past best | Future best | Result |
|---|---|---|
| none | any | keep raw ID, score 0 |
| any | none | keep raw ID, score 0 (**no one-sided repair**) |
| $\bar{S} < 0.75$ on either side | | keep raw ID, score 0 |
| different candidates | | keep raw ID, score 0 |
| same candidate $c$, both $\ge 0.75$ | | stable ID $= c$, score $= (\bar{S}_{\mathrm{past}} + \bar{S}_{\mathrm{future}})/2$ |

### 5.7 Same-frame one-to-one resolution (unchanged from V1.0)

1. Each person proposes `(id, score)`; a kept raw ID has score 0.
2. Per ID, the highest score wins (on a tie, the first person in the frame). Other claimants fall back
   to their **raw** ID.
3. If a raw fallback still collides, the person with the higher **person score** keeps the ID (on a
   tie, the first); the others are dropped from the output.

### 5.8 Constants (`temporal/track_stabilization.py`)

| Constant | Value |
|---|---|
| `W_POSITION`, `W_VELOCITY`, `W_IOU` | 0.5, 0.3, 0.2 |
| `MAX_SPEED_MPS` | 5.0 |
| `VELOCITY_ERROR_SCALE_M` ($\sigma$) | 1.0 |
| `ACCEPT_SCORE` | 0.75 |
| `MIN_SHARED_JOINTS` | 3 |

V1.0's `REJECT_SCORE = 0.50` is gone: any side best below 0.75 already keeps the raw ID.

### 5.9 Worked example: transient switch

One person walks +x at 1 m/s and is published every 50 ms with raw ID 1, except raw ID 7 at
$t = 1000$ ms. R = 500 ms. The body spans about 0.4 × 0.2 × 1.6 m.

| Evidence (past side, candidate 1) | $\Delta t$ | $S_{\mathrm{vel}}$ | $S_{\mathrm{iou}}$ | $S_{\mathrm{pair}}$ |
|---|---|---|---|---|
| 950 ms (previous: 900 ms) | 50 ms | 1.00 | 0.778 | $0.5 + 0.3 + 0.2 \cdot 0.778 = 0.956$ |
| 900 … 550 ms | 100 … 450 ms | 1.00 | falls to 0 | 0.920 … 0.800 |
| 500 ms (no further observation) | 500 ms | ∅ | 0 (valid) | $0.5 / 0.7 = 0.714$ |
| **side average** | | | | **0.8435** |

The future side (1050 … 1500 ms) is symmetric: average 0.8435 for candidate 1. Both sides ≥ 0.75
and agree on candidate 1, so the raw 7 at 1000 ms gets stable ID 1. The buffered observation still
says raw ID 7, so its neighbours' decisions are unaffected.

If raw 7 appears at **two** consecutive frames (1000 and 1050), each one is the strongest nearby
candidate in the other's window: the sides disagree and both keep raw 7. Repairs do not bootstrap
each other.

## 6. Stage 2: interpolate map-frame joints

| | |
|---|---|
| **Input** | buffered observations with finalized stable IDs (dropped ones excluded) |
| **Output** | one normalized frame per grid target, `persons` possibly empty |
| **Window center** | the **output target** timestamp $\tau$ |
| **Grid** | $\tau_n = \tau_0 + n \cdot 50$ ms, anchored at the first frame (and after a reset) |
| **Ready** | when the newest buffered timestamp reaches $\tau + 2R$ |
| **No evidence** | joint → `[null, null, null, 0.0]`; person without a valid joint → omitted |

### 6.1 Exact measured timestamp

If a raw frame exists at exactly $\tau$, its persons are emitted as measured: XYZ values, missing
slots with their original confidence, and person score. Only the stable ID and the output rule (§6.4)
apply.

### 6.2 Between measurements

For each stable ID, take the nearest observation strictly before $\tau$ and strictly after $\tau$
within $[\tau - R, \tau + R]$. Without both, that ID is not emitted.

For each COCO index $i$ separately, find the nearest **valid** left endpoint $(t_L, \mathbf{x}_L, c_L)$
and right endpoint $(t_R, \mathbf{x}_R, c_R)$ of that stable ID within the same window. Different joints
may use different endpoint timestamps.

$$
\alpha_i = \frac{\tau - t_{L,i}}{t_{R,i} - t_{L,i}},\qquad
\mathbf{x}_i(\tau) = (1 - \alpha_i)\,\mathbf{x}_{L,i} + \alpha_i\,\mathbf{x}_{R,i},\qquad
c_i(\tau) = \min(c_{L,i}, c_{R,i})
$$

Person score uses the nearest bracketing **person** observations, independent of joint endpoints:

$$
s(\tau) = \tfrac{1}{2}\big(s_{\mathrm{left\ person}} + s_{\mathrm{right\ person}}\big)
$$

Nothing is extrapolated or carried forward, and interpolated points are never written back to raw
history.

### 6.3 Measured versus interpolated

| Quantity | Exact target | Interpolated target |
|---|---|---|
| valid joint XYZ | measured value | linear in source time between that joint's own endpoints |
| valid joint confidence | measured value | $\min(c_L, c_R)$ |
| missing joint | `[null, null, null, original_conf]` | `[null, null, null, 0.0]` |
| person score | measured value | mean of nearest left/right person scores |
| `connections` | measured person's | left bracketing person's |

Example (from the tests): joint 0 goes from `[0, 0, 0, 0.8]` (score 0.6) at 0 ms to `[1, 2, 3, 0.5]`
(score 0.9) at 100 ms. At 50 ms: `[0.5, 1.0, 1.5, 0.5]`, score 0.75.

### 6.4 Output rule

A person is included if at least one joint has valid XYZ; included people keep all 17 slots. If nobody
qualifies, the frame is still emitted with `persons: []`. `frame_index` counts the device's emitted
frames from 0.

## 7. Timing, lookahead and retention

The two stages center their windows on different timestamps, which is why lookahead is 2R and
retention is 3R. Example: target $\tau = 800$ ms, R = 500 ms, retention 1500 ms.

| Source time | Event |
|---|---|
| 300 ms | left endpoint for $\tau = 800$ ($\tau - R$, inclusive) |
| 800 ms | output target $\tau$: **Stage 2 window center** |
| 1300 ms | right endpoint ($\tau + R$, inclusive): **Stage 1 window center** for this observation |
| 1800 ms | end of the right endpoint's future ID evidence ($1300 + R$). $\tau$ becomes ready ($\tau + 2R$) |
| prune at 1800 ms | cutoff $1800 - 1500 = 300$ ms; a frame **at** the cutoff is kept, so the 300 ms endpoint is still usable |

```text
 source time (ms)   300 ............ 800 ............ 1300 ............ 1800
 Stage 2 window      [------------- τ ---------------]
 Stage 1 window                       [------------- 1300 -------------]
 retention at 1800   [=================================================]  1500 ms = 3R
```

$$
\text{lookahead} = \underbrace{R}_{\text{right endpoint}} + \underbrace{R}_{\text{its future ID evidence}} = 2R,
\qquad
\text{retention} \ge (\tau + 2R) - (\tau - R) = 3R
$$

The left endpoint's own ID was finalized earlier (at 800 ms) and is cached, so its past evidence
(−200 ms) is no longer needed.

The 2R wait is a **source-data** requirement: a target leaves the resampler only once data 2R in its
future has arrived, about 1 s at R = 500 ms. CPU time is separate and small.

## 8. Stream assumptions and known limits

- **Ordering.** Input per device is assumed continuous and time-ordered. There is no late-packet,
  disconnection or wall-clock timeout handling in the resampler.
- **Duplicates.** A frame whose capture timestamp is already buffered is ignored, counted in
  `TemporalResampler.duplicates`; the first copy is the observation. Within a frame, one observation
  per (raw ID, timestamp) votes.
- **Source gaps.** A gap longer than the device's retention resets the grid anchor (the V1.0 rule,
  whose threshold equalled its retention). Targets still waiting for lookahead before the gap are not
  emitted.
- **Negative IDs.** Persons with `person_id < 0` are dropped at ingestion (V1.0 rule); V2.1 skeleton
  detection already omits them upstream.

### Detector migration boundary

The queue now carries V1.1 frames:

```json
{"device_id": "iot-02", "timestamp": 1725000000.05, "frame_index": 1,
 "persons": [{"person_id": 3, "score": 0.88,
              "joints": [[1.85, -1.1, 0.0, 0.93], [null, null, null, 0.0], "... 17"],
              "connections": [[15, 13], "..."]}]}
```

The rule-based detectors (`anomaly_detection/*.py`, through `main.DeviceDetectors` and
`temporal.frames.parse_frame`) still read the V1.0 schema: `bbox` (lying down), `position`
(trespassing, loitering) and 2D joints. They are unchanged. `main.run` catches the resulting parse
error, logs it once per device and skips that frame, so frames with persons do not reach the
detectors. Frames with `persons: []` still parse. Migrating the detectors to map-frame XYZ joints is
the next step and is outside V1.1.

> Done in [Anomaly Detection V2.1](anomaly_detection_v2.1.md): the detectors now read these frames directly.

## 9. Code map

| File | Role |
|---|---|
| `temporal/config.py` | YAML validation, `DeviceConfig`, `UnknownDeviceError` |
| `temporal/frames.py` | `parse_map_frame`, `map_output` (V1.1); `parse_frame`, `Person` (legacy, detectors) |
| `temporal/buffers.py` | `RawTemporalBuffer` (inclusive prune), `NormalizedFrameQueue` |
| `temporal/timeline.py` | 20 Hz grid, segment reset |
| `temporal/track_stabilization.py` | Stage 1 formulas and decisions |
| `temporal/interpolation.py` | Stage 2 |
| `temporal/temporal_resampler.py` | `TemporalResampler` (per device), `ResamplerRouter` |
| `main.py` | builds the router from config; logs unknown devices and the detector schema gap |

Tests: `tests/temporal/test_resampler_v1_1.py` (local; `tests/` is gitignored in this repo).
