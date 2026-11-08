# Temporal Resampler V1.3: joint spike repair

> **Status: implemented, NOT yet tested.** No unit test, benchmark, replay or live run has been executed
> for V1.3. Every parameter below is an initial, untuned value.

V1.3 adds a per-joint **spike repair** to [Temporal Resampler V1.2](temporal_resampler_v1.2.md). It does three things:

1. It limits each person's valid joints to a sphere of radius 1.5 m around the person's centre.
2. Inside that sphere, it replaces joints that clearly break the local motion trend.
3. It leaves normal, coherent motion as it was.

Everything not listed here is inherited unchanged from V1.1/V1.2: the input contract, raw buffer, ID stabilization,
FOV keep-mask, interpolation rules, 20 Hz grid, lookahead (2R), retention (≥ 3R), segment reset,
output schema, confidence semantics and the rule for publishing a person.

All positions are **map-frame XYZ**. Camera height, camera pose and camera rays are not used.

## 1. Where it runs

```
raw frame ─► RawTemporalBuffer ─► Stage 1 ID stabilization ─► V1.2 FOV keep-mask
                                                                     │
               ┌─────────────────────────────────────────────────────┘
               ▼   (per grid target, inside TemporalResampler._build)
     V1.3 Stage A: repair the raw observations this target uses
         A1 sphere check / sphere repair      A2 local-trend spike repair
               ▼
     V1.1 Stage 2: exact frame or joint interpolation (unchanged code)
               ▼
     V1.3 Stage B: output sphere limit (fixed centre)
               ▼
     map_output ─► NormalizedFrameQueue ─► detectors / visualizers
```

| Topic | Rule |
|---|---|
| Isolation | per device (one `TemporalResampler` each), per **stable** person ID, per joint index |
| Which observations are repaired | an exact-timestamp target: every valid joint of the exact frame's persons. Otherwise: for each stable ID and joint, the nearest valid observation strictly before and strictly after the target within ±R. These are exactly the endpoints `interpolate_persons()` picks; repair never changes whether a joint is valid, so interpolation still picks the same endpoints and simply sees their repaired values |
| References | raw observations only: the stable-ID, FOV-visible persons interpolation would see. Never a value produced by interpolation, and never a value repaired by V1.3 |
| Mutability | input messages, `RawFrame`/`MapPerson` objects and the raw buffer are never modified. Repairs live in fresh `MapPerson` copies used for one target only |
| Missing joints | a joint with null XYZ stays null. V1.3 fills nothing; the resampler's existing behaviour for missing raw values is unchanged |
| Persons | no person is added or dropped. Confidences, scores and connections are unchanged |
| Code | `temporal/joint_repair.py` (logic and parameters), `temporal/temporal_resampler.py` (`_build`, `_repair_context`, `_sphere`, `_prune`) |

`scripts/resampled_skeleton_visualizer.py` and `main.py --visualize` use the same resampler, so they
show the repaired stream whenever the master switch is on.

## 2. Reference horizon, lookahead and order independence

A grid target τ is built when the newest buffered timestamp reaches τ + 2R. This is the existing lookahead; V1.3 adds no extra wait. At that moment:

- every raw frame with ts ≤ τ + R has its **final** stable ID (Stage 1 finalizes a frame at ts + R);
- no raw frame with ts ≥ τ + 2R − retention has been pruned (the previous prune used a newest timestamp < τ + 2R).

V1.3 therefore uses only references inside the **horizon**

$$H(\tau) = [\,\tau + 2R - \text{retention},\ \tau + R\,]$$

That is [τ − 500 ms, τ + 500 ms] for the shipped config (R = 500 ms, retention = 1500 ms).

What this guarantees:

- **The buffer does not decide.** Frames outside H(τ) are never used, even when they happen to be buffered, for example after a burst or an offline replay. The result for τ therefore depends only on τ and the raw data, not on when or in which order targets are built.
- **Missing future means skip, not wait.** If a check needs a reference beyond τ + R, it is skipped; the output is never delayed to wait for more frames.
- **Within a target, there is no order dependence.** A frame's sphere is a pure function of its raw joints and final stable IDs, and is cached per (raw timestamp, stable ID). References are always raw, so repairing one joint or frame cannot influence another.
- **Segments are respected.** The horizon spans retention − R (1000 ms), which is shorter than the segment-reset gap (> retention), so it never crosses a segment boundary. The per-reference time limits below are much tighter still.

**What this means in practice:**
- **Spark at 30 FPS:** the endpoints are within about ±33 ms of τ, so their references (≤ 0.40 s) fall inside H(τ). One raw observation then gets the same result for every target that uses it.
- **Nano at 5–10 FPS:** the endpoints can be up to ±100–200 ms from τ. Right-hand references beyond τ + R are cut off, so more trend checks are skipped.

## 3. Stage A1: sphere check and sphere repair

For one person (stable ID) in one raw frame, let V be its valid joints (non-null, finite XYZ).

- If |V| < `SPHERE_MIN_VALID_JOINTS` (3), there is no sphere. Joints are left as they are, nothing is dropped and nothing is filled. This is counted as `raw_person_frames_no_sphere`.
- Otherwise the centre is the per-axis median:

$$c = (\operatorname{median}_V X,\ \operatorname{median}_V Y,\ \operatorname{median}_V Z)$$

- A joint is **outside** when $\lVert p_j - c\rVert > R_s$, with $R_s$ = `SPHERE_RADIUS_M` = 1.5 m. A point exactly on the surface is inside; 1e-9 m is allowed for float rounding.

**A valid reference** for (stable ID, joint j) is another raw observation of the same stable ID that meets all of these:

- it is inside H(τ);
- its frame has a sphere (≥ 3 valid joints);
- joint j is valid **and inside that frame's own raw sphere**;
- its stable ID is not duplicated within its frame.

Gaps in the person's track are allowed, but they are bounded by the time limits below.

**Repairing an outside joint** p at time t:

1. Take the nearest valid reference on each side, $(t_a, p_a)$ with $t_a < t$ and $(t_b, p_b)$ with $t_b > t$. Each must satisfy $|t_\text{ref} - t| \le$ `SPHERE_REF_MAX_DT_SEC` (0.25 s).
2. If both exist, interpolate linearly in real time:
   $$p' = p_a + \frac{t - t_a}{t_b - t_a}(p_b - p_a)$$
   If $p'$ is still outside the current frame's sphere, it is projected (see step 3).
3. If either side is missing, the current point is projected onto the current sphere:
   $$p' = c + R_s \frac{p - c}{\lVert p - c\rVert}$$
   A single side is never carried forward.

Edge cases: a zero distance (p = c) or a non-finite value is left unchanged, and timestamps within one stable-ID track are strictly increasing.

## 4. Stage A2: local-trend spike repair

This stage only checks joints that A1 found **inside** a computable sphere. Joints repaired by A1 are not checked again. It uses the two nearest valid references on each side (as defined in § 3), with timestamps $t_{L1} < t_{L2} < t < t_{R1} < t_{R2}$. The joint is skipped and left as it is when:

- fewer than 2 references exist on either side (`trend_skip_missing_reference`);
- any consecutive gap among $t_{L1}, t_{L2}, t, t_{R1}, t_{R2}$ is larger than `TREND_MAX_STEP_SEC` (0.25 s), or $t - t_{L1}$ or $t_{R2} - t$ is larger than `TREND_MAX_SPAN_SEC` (0.40 s) (`trend_skip_time_limit`).

Using real timestamps (seconds), the two sides' velocities and predictions are:

$$v_L = \frac{p_{L2} - p_{L1}}{t_{L2} - t_{L1}},\quad v_R = \frac{p_{R2} - p_{R1}}{t_{R2} - t_{R1}}$$

$$q_L = p_{L2} + v_L (t - t_{L2}),\quad q_R = p_{R1} - v_R (t_{R1} - t)$$

The joint is **repaired only if all four conditions hold**. All of them are distances between XYZ vectors; no axis is judged on its own.

1. $\lVert v_L - v_R\rVert \le$ `TREND_VELOCITY_AGREE_MPS` (1.5 m/s);
2. $\lVert q_L - q_R\rVert \le$ `TREND_PREDICTION_AGREE_M` (0.15 m);
3. $\lVert p - q_L\rVert >$ `TREND_SPIKE_M` (0.30 m) **and** $\lVert p - q_R\rVert >$ `TREND_SPIKE_M`;
4. $(p - q_L)\cdot(p - q_R) > 0$, i.e. the point is off both predictions in the same direction.

If conditions 1 or 2 fail, the result is `trend_skip_inconsistent_trend`. If 1 and 2 hold but 3 or 4 fails, the joint is kept (`trend_kept`). On a repair, the joint is replaced by the interpolation of its two nearest references:

$$p' = p_{L2} + \frac{t - t_{L2}}{t_{R1} - t_{L2}}(p_{R1} - p_{L2})$$

A high speed alone never triggers a repair; that would damage coherent fast motion.

**Illustration.** One coordinate, 30 FPS, all other coordinates constant. These examples have not been run.

| Sequence | v_L, v_R | q_L, q_R | Result |
|---|---|---|---|
| 1.2, 1.4, **1.6**, 1.8, 2.0 | 6, 6 m/s | 1.6, 1.6 | distance 0, kept |
| 1.2, 1.4, **2.5**, 1.8, 2.0 | 6, 6 m/s | 1.6, 1.6 | 0.9 m > 0.30 m on both sides, same direction → **1.6** |
| 2.0, 2.0, **2.6**, 2.0, 2.0 | 0, 0 | 2.0, 2.0 | → **2.0** |
| trends disagree or references missing | | | skipped |

## 5. Stage B: output sphere limit

This stage runs after the existing exact or interpolation step, on every output person:

1. If the person has fewer than 3 valid joints, the limit is skipped (`output_persons_insufficient_joints`).
2. Otherwise, the centre $c_o$ (per-axis median of the valid output joints) is computed **once** and kept as a fixed snapshot.
3. Every valid joint with $\lVert p - c_o\rVert > R_s$ is projected onto the sphere of radius $R_s$ around that **fixed** $c_o$. The centre is not recomputed between projections, and there is no iteration.
4. Null joints stay null. Confidence and score are not changed (`output_joints_limited` counts the projected joints).

The guarantee "all valid output joints lie within 1.5 m" holds **relative to that fixed pre-limit centre** (up to float rounding). It does not hold relative to a median recomputed after projection, which can move.

## 6. Parameters (top of `temporal/joint_repair.py`)

These are code constants, as with other resampler hyperparameters; there is no YAML and no new config system. None has been tuned or validated.

| Constant | Default | Unit | Why this starting value |
|---|---|---|---|
| `JOINT_REPAIR_ENABLED` | `True` | – | master switch; `False` runs the exact V1.2 code path (no repair, no output limit, no counters) |
| `SPHERE_RADIUS_M` | 1.5 | m | requested; covers a standing adult's joints around the median (half body height plus arm reach) |
| `SPHERE_MIN_VALID_JOINTS` | 3 | joints | requested; a median of fewer than 3 points is not a meaningful centre |
| `SPHERE_REF_MAX_DT_SEC` | 0.25 | s | nearest in-sphere reference per side for A1. At 30 FPS that is 7 frames (it tolerates short dropouts); at Nano 5 FPS it is 1 frame. It stays well inside the 0.5 s horizon |
| `TREND_REPAIR_ENABLED` | `True` | – | turns A2 on or off independently |
| `TREND_REFS_PER_SIDE` | 2 | frames | fixed in V1.3; any other value raises at import |
| `TREND_MAX_STEP_SEC` | 0.25 | s | largest gap between consecutive samples. Allows Nano 5 FPS (0.2 s) and rejects longer dropouts |
| `TREND_MAX_SPAN_SEC` | 0.40 | s | total reach per side: 2 frames at 5 FPS (0.4 s), shorter at higher rates. ≤ R, so it fits the right horizon for endpoints near τ |
| `TREND_VELOCITY_AGREE_MPS` | 1.5 | m/s | requires the two sides to agree on the motion. Larger accelerations are skipped (not repaired), which is the safe side for real fast moves |
| `TREND_PREDICTION_AGREE_M` | 0.15 | m | both linear predictions must point to nearly the same place before either is trusted |
| `TREND_SPIKE_M` | 0.30 | m | depth spikes seen in the ZED experiments are mostly 0.3–2 m. Static joint noise was about 15–25 mm (std), far below this. The 0.30 m threshold matches the spike definition used in those offline analyses |
| `DIAGNOSTICS_ENABLED` | `True` | – | periodic summary on or off |
| `DIAGNOSTICS_INTERVAL_SEC` | 30.0 | s (wall clock) | at most one summary line per device per interval |
| `DIAGNOSTICS_LOG_LEVEL` | `logging.WARNING` | – | `main.py` configures logging at WARNING, so the summary is visible without other changes |

## 7. Diagnostics

The summary is logged through the `temporal.joint_repair` logger, at most once per `DIAGNOSTICS_INTERVAL_SEC` per device. It is only logged when a counter is non-zero, and the counters are then reset. Each counter covers the interval since the last line. The summary is checked inside `push()`, so it appears only while frames are arriving.

```
WARNING: joint repair iot-01 (last 30 s): raw_sphere_outside=… sphere_interpolated=… …
```

**Raw-observation counters** count each `(raw frame timestamp, stable ID, joint)` **once**, using the outcome of its **first** evaluation. One raw observation is an endpoint for several grid targets but is not counted again. A later target with a narrower horizon may decide differently (Nano rates); that is not recounted. These counters therefore count unique raw observations, not processing calls. Only observations used as an endpoint or exact frame are evaluated, so they are not a census of every raw joint.

| Counter | Meaning |
|---|---|
| `raw_sphere_outside` | A1 found the joint outside its frame's sphere (= sum of the next three) |
| `sphere_interpolated` | outside, repaired by two-sided interpolation, result inside |
| `sphere_interpolated_then_projected` | outside, interpolated, the result was still outside, then projected |
| `sphere_projected_no_reference` | outside, a reference was missing (or beyond 0.25 s) on at least one side, projected |
| `trend_repaired` | A2 repair |
| `trend_kept` | A2 checked it (references and trend consistent) and kept it |
| `trend_skip_missing_reference` | fewer than 2 valid references on a side within H(τ) |
| `trend_skip_time_limit` | references exist but a gap or span limit failed |
| `trend_skip_inconsistent_trend` | velocity or prediction disagreement |
| `unchanged_other` | A2 disabled, duplicate stable ID in the frame, or non-finite value |
| `raw_person_frames_no_sphere` | (raw frame, stable ID) with fewer than 3 valid joints, counted once |
| `output_joints_limited` | output joints projected by Stage B (each grid target is built once) |
| `output_persons_insufficient_joints` | output persons skipped by Stage B (fewer than 3 valid joints) |

Memory is bounded: the dedupe keys and sphere cache are pruned with the raw retention window, exactly like `_stable_ids`.

## 8. Enable, disable, observe

Edit the constants at the top of `temporal/joint_repair.py` and restart the process the usual way (for example `python main.py …` or the resampled visualizer). There is no runtime toggle.

| Goal | Setting |
|---|---|
| everything off (exact V1.2 behaviour) | `JOINT_REPAIR_ENABLED = False` |
| sphere repair and output limit only | `TREND_REPAIR_ENABLED = False` |
| no summary lines | `DIAGNOSTICS_ENABLED = False` |
| summary hidden unless the log level is lowered | `DIAGNOSTICS_LOG_LEVEL = logging.INFO` |

## 9. Latency and missing data

- **Publication latency is unchanged.** Targets are still emitted at τ + 2R; V1.3 only reads frames that are already guaranteed to be present.
- **Retention, output FPS, the gap/segment rule, ID stabilization, FOV filtering and the interpolation rules are unchanged.**
- **No joint, person or frame is added by V1.3.** Joints that are null in the raw data remain null.
- **Cost:** the extra work per target is a sphere per cached raw person-frame plus a short reference search per endpoint joint. It has not been benchmarked.

## 10. Known limitations and risks (not verified)

- **Real fast out-and-back motion** (a punch or a quick reach) can look like a spike when both neighbours agree on a slower trend. Its peak may then be pulled toward the interpolation. A large acceleration usually fails the velocity-agreement check and is skipped, but a one-frame extreme is vulnerable.
- **Consecutive or stable errors are missed.** A2 needs clean references on both sides. An error lasting several frames contaminates the references (then the trend is inconsistent and the joint is skipped, or the trend is wrong). A constant offset is not a spike at all.
- **Contaminated references.** A reference only has to pass its own frame's sphere check. A small in-sphere spike can still be used as a reference.
- **Wrong centre.** If most of a person's joints are wrong at once (whole-body depth jump, coordinate or transform error, ID swap), the median centre itself is wrong. The sphere then constrains to the wrong place. This is out of scope.
- **Limiting constrains the output; it does not recover the true position.** A joint projected onto the sphere is still wrong, only bounded. This applies to A1 projection and Stage B.
- **Two different centres.** The raw sphere (A1) and the output sphere (B) use different centres: the raw frame's median versus the output person's median. Near the surface, a joint can be inside one and outside the other.
- **Nano frame rates.** References beyond τ + R are cut off, so endpoints far from τ get fewer trend checks. One raw observation can also be repaired differently for different targets.
- **Late frames.** A frame that arrives out of order (inside retention) changes neighbours' references after some targets were already built. This is the same caveat as V1.1 interpolation.
- **Parameters** are first guesses (§ 6). The diagnostic counters are meant to guide tuning during live tests.

## 11. Verification status

None of this has been executed: no unit tests, no benchmark, no SVO or recording replay, no live run. Before relying on it, run the existing test suite and a live check with the diagnostics summary enabled.
