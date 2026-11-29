# Anomaly Detection V2.2

V2.2 adds three things to [V2.1](anomaly_detection_v2.1.md) and [AI Confirmation](ai_confirmation.md):

- longer AI explanations in the 3D sidebar;
- persistent tracking after trespassing;
- a device-level `camera_unhealthy` event.

The detectors, AI requests and the wire schema are otherwise unchanged.

## 1. Longer AI confirmation explanations

**Why:** demo audiences wanted more time to read the AI's explanation.

**What it changes:** only how long the explanation text stays visible in the 3D sidebar's *AI confirmation*
panel (`visualization/scene.py`, display policy). It does **not** change:

| Not changed | Where it lives |
|---|---|
| Model latency (time until the verdict arrives) | the Claude request, `ai_confirmation/` |
| Evidence window (what the model sees) | `EVIDENCE_SKELETON_SEC` and the per-type windows, `evidence.py` |
| Ring and event lifetime | the registry (rule, episode, tracking hold), plus the deny display timer below |

**Verified behaviour (current branch).** Measured on the real registry → `anomaly_views` → `ai_rows`
path with a fake clock. Time runs from the AI decision.

| Path | Timer | Before (`85ce479^`) | Now | Also controls | Removed earlier when |
|---|---|---|---|---|---|
| Confirm | `CONFIRM_REASON_SEC` | 5 s | **5 s** | text only (the green ring lasts as long as the event) | the type is no longer shown. For `lying_down` and `loitering` that happens as soon as their rule clears; a tracked trespassing type stays shown until its hold ends |
| Deny | `DENY_SHOW_SEC` | 2 s | **10 s** | text **and** the blinking red ring | the denied episode ends. After **3 s** of valid-normal outcomes (`NORMAL_CLEAR_SEC`, measured 2.95 s), the person is forgotten as stale, or the device session ends. A deny for a detached track removes it at once |

Also for both paths: the panel shows at most 8 rows (`MAX_AI_ROWS`), newest first, so older rows can be pushed
out.

```
deny text visible  = min(10 s, time until the denied episode ends)
confirm text visible = min(5 s, time the type stays shown)
```

> **Gap:** the "2 s → 10 s" change is only partly in place. Deny reaches 10 s only while its rule stays
> active, and confirm is still 5 s. See the handoff notes.

## 2. Persistent tracking after trespassing

**Why:** after someone triggers trespassing, operators still need their current or last-seen map position
once they leave the geofence. The Husky autonomous security robot then has a destination for its
investigation.

**Sequence** (`TRACKED_TYPES = ("trespassing",)`, `TRACK_HOLD_SEC = 60`):

1. **Trigger:** the 2 s rule fires inside the geofence. The event is published with a new ID and the AI
   review starts (grey ring = pending).
2. **Leaves the zone:** the episode no longer needs its rule. The grey ring follows the person's latest valid
   map XY under the same ID, with no new AI request.
3. **Confirm:** the same ring turns green and keeps following.
4. **Lost** (out of view, or the camera stops sending): the ring stays at the last valid position.
5. **Expiry:** the hold ends 60 s after the last valid observation. This runs on host monotonic time, so it needs
   no input; publishing stops.

| Outcome | Behaviour |
|---|---|
| Deny | Tracking ends at once. The normal deny flow takes over (suppression, red ring, section 1). |
| Expiry | Event and ring end. A later entry into the zone must trigger the rule again (new ID). |
| Device session ends | The track is *detached*: frozen in place and still published until its hold ends. |
| Operator resolves | Still tracked locally, never published again. |

```
t_expiry = t_last_valid_observation + 60 s
degrade_sec(t) = min(formula 5–10 s, max(t_expiry − t, 0.1 s))
```

**Example.** The person is last seen at `t = 42.3 s`, so `t_expiry = 102.3 s`. A refresh at `t = 100.0 s`
publishes `degrade_sec = min(7.5, 2.3) = 2.3 s`. Mission Manager therefore drops the event with the local hold
instead of 7.5 s later.

Demo: [trespassing_persistent_tracking.mp4](../experiment/trespassing_persistent_tracking.mp4)

## 3. Camera Unhealthy and the anomaly registry

### 3.1 Input and decision

The tower's edge monitor (`camera_health_monitor`) reports `status.camera_health` in
`devices/{id}/state`, which the bridge sends at 2 Hz. AD reads it through the existing transport callback
`on_device_state`. It does not depend on skeletons, so it works with no person, before any skeleton frame,
and after the skeleton stream stops.

Each incoming state is evaluated in order:

| # | Input | Result |
|---|---|---|
| 1 | `camera_health` absent or `null` | **skip** |
| 2 | `has_sufficient_samples = false` | **skip** (the three flags are not read) |
| 3 | valid sample | `unhealthy = occluded ∨ overexposed ∨ depth_degraded` |

- A **skip** keeps the last valid judgment. It cannot create an alarm, clear one, change its reasons, or
  resume human publishing.
- **Reasons** (`Occluded`, `Overexposed`, `Depth degraded`) stay local. Publicly there is a single type,
  `camera_unhealthy`.
- **Device offline:** a fault ends when the device sends **no state** for 5 s. Skeleton silence alone does not
  end it.

### 3.2 The camera event

| Field | Value |
|---|---|
| `anomaly_id` | own UUID, one per tower per continuous fault; no `person_id` |
| `types` | `["camera_unhealthy"]` |
| `source_device_id`, `x`, `y` | the tower and its map pose from the device state |
| `confidence` | `1.0` |
| `degrade_sec` | `0.5` (two missed refreshes) |
| Publish | immediately on detection, then **4 Hz** (fixed schedule; the loop wakes itself between 2 Hz states) |
| AI | **bypassed**: 0 evidence snapshots, queue entries, requests or retries |

Repeated unhealthy states and changes of reasons keep the same ID and `detected_at`.

```mermaid
stateDiagram-v2
    [*] --> Healthy
    Healthy --> Unhealthy: valid sample, any flag true — (new ID, publish now)
    Unhealthy --> Unhealthy: unhealthy again / reasons change / skip — (same ID, 4 Hz)
    Unhealthy --> Resolved: operator resolves this ID — (stop publishing)
    Resolved --> Resolved: unhealthy again / skip — (no new ID)
    Unhealthy --> Healthy: valid sample, all false — (end, lift suspension)
    Resolved --> Healthy: valid sample, all false
    Unhealthy --> Healthy: no device state for 5 s (offline)
    Resolved --> Healthy: no device state for 5 s (offline)
```

### 3.3 Device-scoped suspension

While a tower has a fault (resolved or not), **AD does not publish any human anomaly with that
`source_device_id`**. This covers both the immediate publish of new events and the 1 Hz refresh, including
trespassing held at a last-seen position. Other towers are unaffected.

- **Registry keeps working:** detection, position updates, AI decisions, resolution and expiry continue as
  usual. Only outbound publication is filtered (`main.human_payloads`).
- **Local 3D view** is built from the registry, not from outbound messages:
  - a green ring at the tower's base, labelled `Camera Unhealthy — Occluded · Depth degraded`;
  - the tower's human rings keep moving and updating, with *suspended* in the table.
- **Recovery** (a valid healthy sample) lifts only this suspension. Still-eligible events are published at once
  with their **original IDs and latest positions**. Events that expired, were denied or were resolved in the
  meantime stay gone.
- "AD stopped publishing" ≠ "removed": Mission Manager keeps an earlier message until its own `degrade_sec`
  runs out.

**Example registry** (tower A unhealthy from t = 10 s to t = 80 s; 60 s trespassing hold):

| Event | Source | Note | Before (t < 10 s) local / AD publishes | During local / AD publishes | After (t ≥ 80 s) local / AD publishes |
|---|---|---|---|---|---|
| `C-1` camera_unhealthy | A | the fault | — / — | ✓ green ring / ✓ 4 Hz | — / — (ended) |
| `A-7` trespassing P7 | A | keeps being seen | ✓ / ✓ | ✓ moving ring / ✗ | ✓ / ✓ **same ID `A-7`**, current XY |
| `A-9` trespassing P9 | A | last seen t = 12 s, hold ends t = 72 s | ✓ / ✓ | ✓ until 72 s / ✗ | ✗ / ✗ (expired) |
| `B-3` lying_down P3 | B | unaffected | ✓ / ✓ | ✓ / ✓ | ✓ / ✓ |

### 3.4 Operator resolution vs. camera recovery

| | Operator resolves `C-1` | Edge monitor reports healthy |
|---|---|---|
| Source | `anomalies/{id}/feedback` | `devices/{id}/state`, valid sample, all flags false |
| Camera event | stops publishing at once; ring kept with **Resolved** | ends; ring removed |
| Fault and reasons | kept locally, reasons still update | cleared |
| A's human events | **still suspended** | resume (same IDs) |
| Repeated unhealthy states | no replacement ID | a later fault gets a **new** ID |
| Late feedback for an old ID | — | ignored; a newer fault is not affected |

> **Transport gap:** the installed `transport/messages.py` allows only
> `AnomalyType = Literal["lying_down", "loitering", "trespassing"]`. Until the shared schema (and Mission
> Manager) add `camera_unhealthy`, `publish_anomaly()` rejects the camera event locally, before the wire. AD logs
> this once per event and keeps running; the suspension of human events works regardless.

Demo: [camera_unhealthy.mp4](../experiment/camera_unhealthy.mp4). It shows tower A failing while B keeps
publishing, A's moving trespassing ring updating locally while AD stops publishing it, a change of reasons,
and recovery with the same IDs. Its side panel is driven by the registry and by captured
`publish_anomaly()` calls.
