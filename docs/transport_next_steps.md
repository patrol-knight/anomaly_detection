# Transport next steps: key namespace, multi-device fan-in, resilient connect

`transport/client.py`'s `subscribe_device_states()` works and is tested against
a real `zenoh_bridge`; `subscribe_skeletons()` is still a stub
(`NotImplementedError`). This captures what's left to decide/build in
`transport/` before it's real, in the order that actually blocks progress.

## 0. Fix first: `keys.py` still has the old key namespace

`zenoh_bridge`'s `contract/keys.hpp` dropped the `mission-manager/` prefix --
keys are now `devices/{id}/state`, `devices/{id}/skeleton`,
`anomalies/{id}/state` (no prefix). `transport/keys.py` in this repo hasn't
been updated to match yet:

```python
def device_state(device_id: str = "*") -> str:
    return f"mission-manager/devices/{device_id}/state"   # stale prefix
```

This isn't a someday item -- as things stand right now, `subscribe_device_states()`
against a live `zenoh_bridge` build will subscribe to a key nothing ever
publishes to, and silently receive nothing (no error, just permanent
silence -- Zenoh has no "key doesn't exist" signal, a subscription with no
matching publisher just never fires). Verified live this session:
`zenoh_bridge` publishing `devices/gw-iot-01/state` and
`devices/iot-01/skeleton`, both reachable and JSON-shaped exactly per
`docs/topic_format.md` §1.2, once a Zenoh client actually subscribes to the
*current* key. `mission_manager/backend`'s own key config
(`ZENOH_DEVICE_STATE_KEYEXPR` et al.) has the identical stale-prefix problem
and needs the same fix, but that's a different repo/owner to coordinate
with separately.

## 1. Multiple devices publishing skeleton frames

`subscribe_skeletons(device_id="*")`'s docstring already plans to wildcard
the same way `subscribe_device_states()` does (`keys.device_skeleton("*")`
-> `devices/*/skeleton`), so a single subscription already fans in every
device's frames -- no per-device subscribe loop needed. What's still an
open design question is what `AnomalyDetector` does with frames from
multiple devices arriving on that one stream:

- **`person_id` is not globally unique.** `skeleton_detection/msg/PersonSkeleton.person_id`
  is a per-device tracker ID (see `docs/topic_format.md` §1.1's own
  wording: "tracker ID, stable while tracked") -- device A's `person_id: 0`
  and device B's `person_id: 0` are unrelated people. Any detector logic
  that needs continuity across frames (e.g. "has this person been lying
  down for N consecutive frames" rather than a single-frame heuristic) must
  key its tracking state by `(device_id, person_id)`, never `person_id`
  alone. Today's `AnomalyDetector.detect()` skeleton in `main.py` is
  single-frame/stateless (no memory between calls), so this doesn't bite
  yet -- it will the moment any temporal logic is added.
- **Per-device state cleanup.** If/when tracking state is added, it needs
  pruning for devices that stop publishing (powered off, network drop,
  etc.) -- otherwise `AnomalyDetector`'s internal map grows forever across
  the process's lifetime. `mission_manager/backend` already solved the
  equivalent problem for device liveness (`DEVICE_OFFLINE_TIMEOUT_SEC`,
  `monitor_devices()` in `backend/app.py`) -- same shape of problem, worth
  reusing that pattern (last-seen timestamp per device_id, a periodic sweep)
  rather than inventing a second one here.
- **Frame ordering across devices is not synchronized.** Frames from
  different devices arrive interleaved and asynchronously -- there is no
  shared frame clock. Nothing here requires cross-device ordering today
  (each device's anomalies are independent), just flagging it so nobody
  later assumes frame_index is comparable across devices.

## 2. Connecting without a router up yet

Compared during this round's testing -- all three Zenoh clients hit the
same underlying failure mode (a client-mode `zenoh.open()`/`Session::open()`
throws if it can't reach the configured router), but each wraps it
differently:

| Client | Behavior when router isn't reachable |
|---|---|
| `zenoh_bridge` (C++, `zenoh_transport.cpp`) | Non-fatal: catches the exception, logs a warning, retries every second via a background timer. Self-heals once the router appears. |
| `mission_manager/backend` (`backend/app.py`'s lifespan) | Non-fatal: catches the exception at the call site, logs an error, continues running without Zenoh -- but no retry loop found; stays disconnected for the rest of that process's life unless something restarts it. |
| **This repo** (`transport/client.py` + `main.py`) | **Fatal.** `main.py:87`'s `ZenohTransport(...).connect()` has no try/except anywhere above it, and `connect()` itself doesn't catch `zenoh.open()`'s exception either -- an unreachable router crashes the whole script with a traceback at startup. |

Given the plan (§1 of the earlier design discussion with the bridge repo) is
"always start a Zenoh router first" as an operational rule, this mostly
won't trigger in practice -- but it's the one client of the three with zero
tolerance for getting that order wrong, and this repo is meant to be run
standalone by whoever's iterating on detection logic, who may not always
remember to start `scripts/run_test_zenohd.sh` first. Proposed fix, mirroring
`zenoh_bridge`'s approach at a much smaller scale: wrap `connect()`'s
`zenoh.open()` in a retry loop (catch, log, sleep, retry -- a fixed interval
is fine, this doesn't need `zenoh_bridge`'s full self-healing-in-the-background
shape since `main.py` doesn't need to do anything else while waiting).

## Open questions

- Does `(device_id, person_id)`-keyed tracking belong inside `AnomalyDetector`
  itself, or in a small wrapper `transport`/`main.py` owns and hands
  per-device state into `detect()`? Affects whether `AnomalyDetector` needs
  to know about devices at all.
- Per-device staleness timeout: reuse `mission_manager`'s
  `DEVICE_OFFLINE_TIMEOUT_SEC` value/semantics, or does detection want its
  own (e.g. shorter, since a stale skeleton frame is a smaller risk than a
  stale device-online flag)?
- Is a fixed-interval retry enough for `connect()`, or does this repo want
  backoff too? `zenoh_bridge`'s 1-second fixed interval has been fine in
  practice; no evidence yet that backoff is needed here.
