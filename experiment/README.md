# Experiment

Fake anomaly source for end-to-end testing. It watches IoT tower states on and simulates anomaly events near the towers, so you can
test `mission_manager`'s anomaly handling without a real detector.

```bash
python3 -m experiment.experiment [args]
```

## What it does

- **Refresh**: every live anomaly is refreshed every `degrade_sec / 3`, like
  a detector that keeps seeing the event.
- **Random actions**: every `--interval-sec`, one action from `--actions` is
  picked at random:

  | Action | Effect |
  |---|---|
  | `create` | New anomaly near a random tower (skipped at `--max-live`) |
  | `move` | Move a live anomaly by up to `--move-m` per axis |
  | `confidence` | New random confidence |
  | `types` | New random set of types |
  | `degrade` | New random `degrade_sec` |
  | `stop` | Stop refreshing it, so it degrades naturally on `mission_manager` |

  Actions that need a live anomaly create one instead when there is none.
- **Resolve**: when the operator verifies or dismisses an anomaly on
  `mission_manager`, its id is never published again (unless
  `--ignore-resolve`).

With `--once`, it creates a single anomaly and only refreshes it (no random
actions). It exits once that anomaly is resolved or has degraded, or when you
press Ctrl+C.

Each simulated anomaly goes through these states:

```mermaid
stateDiagram-v2
    [*] --> Refreshing: create
    Refreshing --> Refreshing: refresh every degrade_sec / 3, or a random action
    Refreshing --> Degrading: stop action, or stop-after-sec reached
    Degrading --> [*]: degrade_sec after the last publish
    Refreshing --> [*]: resolved on mission_manager
    Refreshing --> Refreshing: resolved, with ignore-resolve
```

| Arg | Default | Meaning |
|---|---|---|
| `--zenoh-router` | `tcp/localhost:7447` | Router endpoint |
| `--once` | off | One anomaly, kept alive until resolved or Ctrl+C |
| `--actions` | all | Comma-separated actions to enable, e.g. `create,move` |
| `--interval-sec` | `10` | Delay between random actions |
| `--max-live` | `3` | Max anomalies being refreshed at once |
| `--range-m` | `3.0` | Max distance from the tower |
| `--fov-deg` | `90` | Sector width around the tower's yaw (`360` = all around) |
| `--move-m` | `1.0` | Max step per axis for `move` |
| `--min-confidence` | `0.6` | Lower bound of random confidence |
| `--max-confidence` | `0.99` | Upper bound of random confidence |
| `--min-degrade-sec` | `15` | Lower bound of random `degrade_sec` |
| `--max-degrade-sec` | `60` | Upper bound of random `degrade_sec` |
| `--wait-timeout-sec` | `10` | How long to wait for the first tower state |
| `--seed` | none | Random seed, for a reproducible scene |
| `--stop-after-sec` | none | Stop refreshing each anomaly this long after it was created |
| `--ignore-resolve` | off | Keep refreshing resolved anomalies, as if their feedback was lost |