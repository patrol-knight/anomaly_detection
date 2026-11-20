# AI Confirmation

Every rule-based anomaly is still registered, merged, published and refreshed exactly as before. When a
type starts for a person, the main thread snapshots that person's evidence and queues one asynchronous
review by Claude (`claude-opus-5-5`). The verdict is **local state only**: the published JSON, its keys,
the key expressions and the feedback protocol are unchanged. No AI field is ever published.

## 1. States

Per anomaly type of one person (an *episode*):

| State | Publishing | View |
|---|---|---|
| `pending` | normal; `confidence` = rule score | grey ring + hint: queued / requesting / retry wait / API failed / insufficient evidence |
| `confirm` | same `anomaly_id`; combined score (§ 4) | green ring until the event ends; explanation 5 s |
| `deny` | that type leaves `types` at once | red, blinking ring + explanation for 2 s, then hidden (a grey "suppressed" line stays in the AI panel) |

The hints under `pending` are not extra AI states. A technical failure or *insufficient evidence* keeps the
type `pending` and published. It is never treated as a deny.

**Partial deny.** If the person still has other `pending`/`confirm` types, the same `anomaly_id` keeps being
refreshed with the remaining `types`. `x`, `y`, `confidence` and `degrade_sec` are recomputed from the
remaining types. **All types denied.** Publishing of that event stops, and Mission Manager lets it expire after
its last `degrade_sec`, as for any ended event. No empty `types`, no delete message and no fake operator
feedback are sent. A later publishable type of the same person gets a new `anomaly_id`.

> **Downstream dependency (not verified here).** Removing a type from `types` under the same id only takes
> effect if Mission Manager replaces the stored type set on refresh. Mission Manager is not part of this
> repository, and its behaviour was not checked.

## 2. Episodes, identity and suppression

`AnomalyRegistry` keeps two layers:

- `episodes[(device_id, person_id, type)]`: one per rule activation. Key: `EpisodeKey(session, device_id,
  person_id, type, generation)`, where `session` is a new device session after silence or a source-clock reset,
  and `generation` is a process-wide counter. An async result is applied only when its episode key **and**
  attempt id match the current ones. Results for ended episodes, old attempts, old sessions, or (trespassing)
  changed geofences are ignored.
- `active[(device_id, person_id)]`: the published event (UUID), as before. It is published while at least one
  rule-active type is not denied.

Lifecycle rules:

- An episode starts on the rule's rising edge. It ends only after **3 s of continuous valid-normal detector
  outcomes** of that type, or when the person / device is forgotten. Short rule flicker keeps the episode, so
  the AI is not asked twice. An inactive type is never published while the episode waits.
- *Valid normal* comes from the detectors' own evaluation (`last_outcome`, recorded without changing any
  window, threshold or rate). For lying down and trespassing, it requires the rule not to pass, the person to
  be in the evaluated frame, and at least 80 % valid observations in the window. For loitering, it requires
  the rule not to pass and a current-frame sample. Missing joints, occlusion or an unknown position give
  `unknown`, which breaks the 3 s run.
- **A deny is the suppression.** The denied type stays suppressed (not published, not re-reviewed) as long
  as the rule holds. It is lifted after 3 s of valid normal. Other types of the same person are unaffected.
  There is no periodic re-review.
- **Operator resolution wins.** A resolved event is never published again, whatever the AI says. A deny
  never resolves the person; it only filters its own type. The resolved event keeps the original lifetime:
  tracked until no type is rule-active.
- `detected_at` never changes on pending → confirm/deny. Detector updates refresh observations but never touch
  the AI state.
- **Limitation.** If the upstream tracker silently reuses a `person_id` for a different person within the
  stale window (5 s), the registry cannot tell. The session key only covers device restarts and clock resets.
- Geofences are static (`config/geofences.yaml`). Trespassing evidence still carries the hash of the zones it
  was judged against, and a result is discarded if the current hash differs.

## 3. Evidence

All evidence comes from the resampler's output, which is never resampled again:

| Type | Sent to the model |
|---|---|
| `lying_down` | that person's 17 joints `[x, y, z, confidence]`, last 5 s at the grid rate (20 Hz) |
| `trespassing` | the same plus each frame's detector `position_xy` and the zones (with hash) the detector used |
| `loitering` | that person's map XY, last 35 s at the grid rate; no joints |

- Histories per device: the shared `DetectorFrame` history is now **8 s** (it was 2 s). Detector windows are
  unchanged. A new **40 s** `PositionHistory` stores `(ts, ((person_id, xy or None), ...))` per resampled frame.
  The loitering detector keeps its own 30 s / 1 Hz samples, unchanged.
- The model input distinguishes `person_not_observed` (the device produced frames without this person),
  `position_unknown` / null joints (the person was there, but the data is missing), and `device_no_frame`
  (gaps in the device's grid). Nothing is forward-filled. When history is shorter than requested, the
  available span is sent and `coverage.note` says so. Publishing never waits for history.
- The snapshot is built on the main thread. It holds references to frozen `DetectorPerson` tuples, so nothing
  is deep-copied. The JSON is built on the worker. Scenario names and test ground truth never appear in it.

## 4. Confidence

```
pending:  combined = rule_score
confirm:  combined = rule_score + 0.5 * (1 - rule_score)
deny:     type removed from the published set
confidence  = max(combined) over the published types   (unchanged aggregation)
degrade_sec = original formula on the published types' RAW rule scores
```

The combined score is a heuristic, not a calibrated probability.

## 5. Requests

- `anthropic==2.8.0`, `AsyncAnthropic(max_retries=0)`. SDK retries are off; the dispatcher owns the single retry.
- Request: `model="claude-opus-5-5"`, adaptive thinking, `output_config.effort="low"`, structured output
  `{evidence_sufficient: bool, verdict: confirm|deny|none, explanation}`, and `max_tokens=2000`. There are no
  tools, no web search, no code execution and no server-side fallbacks, so the model is never switched. The
  explanation is 1–2 sentences, trimmed to 300 characters, and no confidence score is requested. The fixed
  prompt is in `anomaly_detection/ai_confirmation/prompt.py`.
- Definitions follow `docs/anomaly_detection_v2.1.md`. One difference is worded explicitly. The code
  excludes a stoop only when the shoulders **and** knees are ≥ 0.10 m below the hips. The doc lists
  "bending over" as negative. The AI definition states the intent: *bending over while supported upright on
  the legs is not lying down*. A deep waist bend with the shoulders level with the hips passes the code test,
  so the rule fires on it. Verification scenario 2 relies on exactly this difference.
- Limits: at most **2** requests in flight. At most **16** waiting tasks (queued + retry-wait); a full queue
  fails the new task locally and never blocks. A task queued **> 20 s** is cancelled. Each attempt has a
  **20 s** hard deadline (asyncio cancellation closes the HTTP request). A retryable error (timeout, network,
  408/409/429/5xx) is retried **once after 10 s**. An auth, permission or 404 error is not retried, and further
  tasks fail locally for 300 s without sending. A 400, a refusal or an invalid answer is final. Insufficient
  evidence is final and never retried.
- Threads: one asyncio worker thread for all requests. A slot is freed only when its task has really finished.
  The worker returns results; only the main thread changes the registry. The transport is unchanged: a
  `skeleton-receiver` thread in `main.py` (`SkeletonReceiver`) iterates `subscribe_skeletons()` into a bounded
  queue (64 frames, oldest dropped). The main loop waits at most 0.5 s on it, so results, retries, silent devices
  and the view are handled without any skeleton input. `main()` closes the transport, which ends the stream,
  and joins the receiver thread.

## 6. Running

```bash
pip install -r requirements.txt            # adds anthropic==2.8.0
python3 main.py [--visualize] [--claude-api-key-file PATH]
```

The key file is read once at start-up. It is never printed or logged. Lookup order:
`--claude-api-key-file`, then `$CLAUDE_API_KEY_FILE`, then `config/claude_api_key` in this repository. The
default is located from the source file's position, not the working directory, so any checkout or deployment
reads its own `config/claude_api_key` (in Docker `./config` is mounted at `/app/config`).

File format: blank lines and lines starting with `#` are ignored; exactly one remaining line is the key (no
spaces, no inline comment). A missing file, a comments-only file, several value lines or a malformed key line
is reported at start-up as a local configuration problem (without any file content). Detection and publishing
then run unchanged, no API request is sent, and every review shows `API failed: no API key`. AI review is
always on; there is no switch.

`config/claude_api_key` is tracked in Git as a comments-only template. Never `git add` it after putting the
real key in it.
`main.run()` itself never reads the key; tests use mock reviewers.

## 7. Memory bounds

Every container has a removal path. Histories are fixed source-time windows, reset on a source-clock jump
(> 5 s back: new resampler and device session). Episodes end with the person, device or 3 s normal. The queue,
running and retry sets are bounded and release evidence when consumed or cancelled. Notices are capped at 8.
The view's publish log keeps 10 s and at most 32 entries. No prompt, response or past explanation is kept
beyond the episode. `tests/ai/test_long_run.py` checks this over a simulated 20 min (simulated time).
