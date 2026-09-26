# Experiment

```bash
python3 -m experiment.experiment [args]
```

| Arg | Default | Meaning |
|---|---|---|
| `--zenoh-router` | `$ZENOH_ROUTER` or `tcp/localhost:7447` | Router endpoint |
| `--loop` | off | Keep publishing until Ctrl+C instead of once |
| `--anomaly-type` | `lying_down` | `type` of the published anomaly |
| `--range-m` | `3.0` | Max distance from the tower |
| `--fov-deg` | `90` | Sector width around the tower's yaw (`360` = all around) |
| `--min-confidence` | `0.6` | Lower bound of random confidence |
| `--max-confidence` | `0.99` | Upper bound of random confidence |
| `--min-interval-sec` | `15` | Loop only: min delay between anomalies |
| `--max-interval-sec` | `45` | Loop only: max delay between anomalies |
| `--wait-timeout-sec` | `10` | Single shot only: wait for the first tower |
