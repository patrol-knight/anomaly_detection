# Temporal Resampler V1.2

V1.2 adds a per-device **person FOV filter** to [Temporal Resampler V1.1](temporal_resampler_v1.1.md):
a person whose representative map XY lies outside the camera's 2D field of view is hidden from Joint
Interpolation. Everything this document does not list as changed is inherited from V1.1: input
contract, raw buffer, ID stabilization, interpolation, grid, lookahead, retention and output schema.

## 1. What changed from V1.1

| Topic | V1.1 | V1.2 |
|---|---|---|
| Person FOV filter | none | 2D sector per device; whole persons, never joints |
| Device pose | not used | `transport.device_state(device_id, max_age_sec=2.0)`, **one lookup per accepted raw frame** |
| Per-device config | `raw_buffer_retention_ms`, `search_radius_ms` | + optional `fov_deg` (default 120), `fov_range_m` (default 8.0) |
| Interpolation input | every stable-ID observation in the window | observations whose frame keep-mask is `True` (no mask = all) |
| Device-state problems | – | fail-open: that frame is resampled exactly as in V1.1, with a throttled `WARNING` |
| `ResamplerRouter` / `TemporalResampler` | `(config, queue)` / `(…, device_config)` | + optional `state_provider`; `None` = pure V1.1 |

Unchanged on purpose: the raw buffer and its pruning, `_stable_ids` and every Stage 1 rule, every
Stage 2 rule (endpoints, ±R, confidences, scores), the 20 Hz grid, `frame_index`, and the JSON shape.

## 2. Configuration

`config/temporal_resampler.yaml`, per device:

```yaml
devices:
  iot-01:
    raw_buffer_retention_ms: 1500
    search_radius_ms: 500
    fov_deg: 120
    fov_range_m: 8.0
```

| Key | Meaning | Validation (`temporal/config.py`) |
|---|---|---|
| `fov_deg` | full horizontal angle, centred on the camera yaw | optional, finite number, `0 < fov_deg <= 360`, default 120 |
| `fov_range_m` | maximum map-XY distance from the camera | optional, finite number, `> 0`, default 8.0 |

There is no enable switch: filtering runs whenever a valid device state is available. The bridge's
optional `status.fov_deg` / `status.fov_range_m` are **ignored**; only this file defines the FOV.

## 3. Device state lookup and fail-open

`main.run` injects the provider; `temporal/` never imports `transport/`:

```python
router = ResamplerRouter(settings, queue,
    state_provider=lambda device_id: transport.device_state(device_id, max_age_sec=2.0))
```

`device_state()` is the PR #11 in-memory cache (thread-safe, non-blocking, no network request). The
lookup runs inside `TemporalResampler.push()` **after** the duplicate check and after
`RawTemporalBuffer.append()` has accepted the frame. Duplicates, frames older than the retention
cutoff, malformed frames and unknown devices cause no lookup. Stage 1 finalization, lookahead and
Stage 2 never look up again: the decision is stored with the frame (§ 5).

The pose is used as the **camera** pose: V1.2 targets static IoT towers, whose camera extrinsic is
assumed zero.

| Condition (`temporal/fov.py: camera_pose`) | Reason in the log |
|---|---|
| no state cached, or older than 2.0 s (`device_state` returns `None`) | `device state unavailable` |
| provider raises | `device state lookup failed (<exception>)` |
| state not a dict | `malformed device state (…)` |
| `state["device_id"]` differs from the frame's | `device id mismatch (…)` |
| `pose` missing or `None` | `device pose missing` |
| `pose` not a dict | `malformed device pose (…)` |
| `pose.frame_id != "map"` | `invalid frame_id …` |
| `x`, `y` or `yaw` missing, not a number (bool included), NaN or ±inf | `invalid x` / `invalid y` / `invalid yaw` |

Any of these stores **no mask** for that frame, so all its V1.1 observations stay visible. The frame is
never dropped. Warnings are per device, not per person:

```text
WARNING: FOV filter skipped for iot-01: device state unavailable
WARNING: FOV filter skipped for iot-01: device state unavailable (199 more frame(s) skipped for this reason since the last warning)
```

A warning is logged when the reason changes, and then at most every 10 s (wall clock) while it
persists. Recovery logs `FOV filter resumed for <device>` at INFO.

## 4. FOV geometry

Representative position: V1.1's `representative_xy()`, the coordinate-wise median map XY of the
joints with valid XYZ (V1.1 § 5.1). Z is never used.

With camera pose $(c_x, c_y, \psi)$ and person XY $(p_x, p_y)$:

$$
d = \lVert (p_x - c_x,\ p_y - c_y) \rVert_2,\qquad
\beta = \operatorname{atan2}(p_y - c_y,\ p_x - c_x),\qquad
\Delta = \operatorname{atan2}\big(\sin(\beta - \psi),\ \cos(\beta - \psi)\big)
$$

$$
\text{keep} \iff d \le \text{fov\_range\_m} \ \wedge\ |\Delta| \le \tfrac{1}{2}\,\text{fov\_deg}
$$

| Case | Result |
|---|---|
| exactly `fov_range_m`, exactly ±`fov_deg`/2 | **keep** (inclusive; 1e-9 m / 1e-9 rad absorb float rounding only) |
| $d = 0$ (person at the camera) | keep: the sector's apex has no bearing |
| yaw outside $(-\pi, \pi]$ | handled: $\Delta$ is wrapped |
| `representative_xy()` is `None` (no valid XYZ) | **keep**; V1.1's output rule omits such persons anyway |

No new person-validity rule is added. A kept person keeps all 17 slots unchanged.

## 5. Keep-mask between ID stabilization and interpolation

```mermaid
flowchart LR
    P["push(): parse, drop id < 0,<br/>duplicate / retention checks"] --> B["RawTemporalBuffer.append<br/>(unchanged)"]
    B --> L["device_state lookup<br/>once per accepted frame"]
    L --> M["_fov_keep[ts_ns]<br/>one bool per person,<br/>or no entry (fail-open)"]
    B --> S1["Stage 1 → _stable_ids[ts_ns]<br/>(unchanged, raw evidence)"]
    S1 --> V["_visible_persons(frame)<br/>persons × stable IDs × mask"]
    M --> V
    V --> S2["Stage 2: exact_persons /<br/>interpolate_persons (unchanged)"]
```

```python
_stable_ids[ts_ns] = (12, 15, 18)
_fov_keep[ts_ns]   = (True, False, True)   # person 15 is hidden from interpolation only
```

| Property | Rule |
|---|---|
| Alignment | mask index *i* = `frame.persons[i]` as **buffered**, i.e. after the `person_id < 0` drop |
| Raw buffer | not modified; out-of-FOV observations remain ID-stabilization evidence |
| `_stable_ids` | not modified; computed exactly as in V1.1 |
| Where applied | `TemporalResampler._build`, for both the exact-timestamp and the interpolated path, before `with_stable_ids` |
| Hidden observation | never an exact output, never an interpolation endpoint |
| Pruning | `_fov_keep` keys older than `latest − retention` are deleted with `_stable_ids` (same cutoff) |

Because Stage 1 still sees every raw observation, a person walking out of and back into the FOV keeps
the same stable ID, and repairs near the FOV edge are the same as in V1.1.

## 6. Compatibility with V1.1

| Situation | Output |
|---|---|
| no `state_provider` (scripts, tests) | identical to V1.1, no lookups |
| device state unavailable or invalid for every frame | identical to V1.1 (timestamps, IDs, joints, confidences, scores, frame count) |
| every person inside the FOV | identical to V1.1 |
| some persons outside | those persons are missing from the affected targets; grid, `frame_index` and schema unchanged |

## 7. Known limitations and future work

- **No post-interpolation check** (accepted). Two kept observations can interpolate to a point outside
  the FOV, e.g. across the blind wedge of a `fov_deg > 180` sector; the interpolated person is emitted.
- **Device pose = camera pose.** A non-zero camera extrinsic (`camera.offset_*` in the bridge config) is
  not applied.
- **Latest pose, not capture-time pose.** The pose is the latest cached one when the frame is
  processed. That is exact for static towers only.
- **Future work: dynamic robots (Husky).** They need the pose time-synchronized with the SkeletonFrame
  capture timestamp, plus the camera extrinsic. Not in V1.2.

## 8. Code map (additions)

| File | Role |
|---|---|
| `temporal/fov.py` | `camera_pose` (state validation), `in_fov`, `keep_mask`, `SkipWarnings` |
| `temporal/config.py` | `fov_deg`, `fov_range_m` in `DeviceConfig` and `parse_device_config` |
| `temporal/temporal_resampler.py` | `state_provider`, `_store_fov_keep`, `_visible_persons`, `_fov_keep` pruning |
| `main.py` | injects `transport.device_state(…, max_age_sec=2.0)`; `WARNING:` log format |

Tests: `tests/temporal/test_resampler_v1_2.py` (local; `tests/` is gitignored in this repo).
