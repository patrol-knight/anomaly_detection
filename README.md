# Anomaly Detection

Standalone anomaly detection service. It subscribes to skeleton frames and
publishes anomalies over Zenoh.

## Structure

```
anomaly_detection
├── anomaly_detection/      # rule-based detectors, the active-anomaly registry, AI confirmation
├── transport/              # Zenoh transport package (ZenohTransport)
├── docs/                   # transport guide and topic formats
├── experiment/             # publishes fake anomalies to test the transport
├── scripts/                # local zenohd, standalone 2D visualizers
├── visualization/          # live 3D view for `main.py --visualize` (optional GUI deps)
├── docker/
│   └── Dockerfile
├── main.py                 # entrypoint
├── docker-compose.yml
├── requirements.txt
├── requirements-visualize.txt  # optional: only for --visualize
└── README.md
```

## Getting started

### 1. Zenoh router

- **Real deployment**: connect to `mission_manager`'s Zenoh router.
- **Local testing**: start a router with `scripts/test_zenohd.sh`. The
  default `tcp/localhost:7447` connects to it.

### 2. Running

**Python venv**: fine if all your dependencies are Python packages.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python3 main.py --args <your-args>
```

**Docker**: recommended if you need apt packages, C++, CUDA or TensorRT.
Add them to [`docker/Dockerfile`](./docker/Dockerfile).

```bash
docker compose up --build
```

Both options install the Python dependencies from
[`requirements.txt`](./requirements.txt).

## Temporal Resampler and Anomaly Detection

`main.py` turns each tower's map-frame skeleton stream into anomaly events for `mission_manager`, in three
components.

**Temporal Resampler.** For each configured device, it converts irregular skeleton frames into a fixed
20 FPS source-time stream. It stabilizes short person-ID switches, hides people outside the camera's field
of view, repairs isolated joint spikes, and linearly interpolates joints between nearby measurements. It
never extrapolates and never fills a missing joint.

[![Temporal Resampler A/B Test: resampled (left) and raw (right) skeleton windows for iot-01](docs/assets/resampler_ab_preview.jpg)](https://www.youtube.com/watch?v=zrestDFiTVI)

[Watch the Temporal Resampler A/B Test](https://www.youtube.com/watch?v=zrestDFiTVI)

**Rule-based Anomaly Detection.** It evaluates the resampled stream per person:

- `lying_down`: near-horizontal torso, 2 s window, 5 Hz.
- `trespassing`: inside a configured geofence, 2 s window, 5 Hz.
- `loitering`: stays within 2 m, 30 s window, 1 Hz.

Each rule needs at least 80 % of its window. Active types of one person are merged into one event,
published immediately and refreshed at 1 Hz. After trespassing, the event keeps following the person until
60 s after they were last seen, unless the AI denies it. Separately, a tower whose `status.camera_health`
reports a fault produces a `camera_unhealthy` event, and its human events are not published until the
camera recovers.

![Lying down, trespassing and loitering, each with its published anomaly marker](docs/assets/rule_based_detection.png)

*Synthetic skeleton replays show each rule triggering and publishing an anomaly.*

Videos: [Lying down](https://www.youtube.com/watch?v=oDmks-KGWgM) ·
[Trespassing](https://www.youtube.com/watch?v=TzqSZyctEbo) ·
[Loitering](https://www.youtube.com/watch?v=8UhMBUScHmc)

**AI Confirmation.** This component is optional. When a Claude API key is configured, each newly
triggered `lying_down`, `trespassing` or `loitering` type is reviewed once, asynchronously, by Claude. The
verdict is local: a confirm raises the published `confidence`, and a deny removes that type from
publication. Camera events are never sent to Claude. Without a key, no request is sent and detection and
publishing are unchanged.

![Lying down: pending, then a real Claude confirm under the same anomaly ID](docs/assets/ai_confirm.gif)

![Trespassing edge case: pending, then a real Claude deny that removes the type from publication](docs/assets/ai_deny.gif)

*The skeletons are synthetic, and both verdicts are real `claude-opus-5-5` responses, shown at recorded
speed. The recording predates the current viewer: it shows a deny for 2 s, while the current
implementation shows it for 10 s.*

[![AI confirmation demo: synthetic trespassing scenario with a real Claude confirm](docs/assets/ai_demo_preview.jpg)](https://www.youtube.com/watch?v=Q6gL8gDmg6o&t=78s)

[Watch the AI confirmation demo (starts at 1:18)](https://www.youtube.com/watch?v=Q6gL8gDmg6o&t=78s)

```mermaid
flowchart LR
    SK["devices/{id}/skeleton"] --> RS["Temporal Resampler<br/>per device"]
    RS --> DET["lying_down · trespassing · loitering"]
    DET --> REG["Anomaly registry"]
    REG <--> AI["AI confirmation<br/>local verdict"]
    ST["devices/{id}/state"] --> CH["Camera health"] --> REG
    REG --> OUT["anomalies/{id}/state"]
```

### Installation

Requires Python 3.10 or newer (the Docker image uses 3.10). Create the virtual environment and install
`requirements.txt` as in [Getting started → Running](#2-running). That covers detection and the
standalone OpenCV viewers. Only the integrated 3D view needs the optional packages:

```bash
pip install -r requirements-visualize.txt     # pyqtgraph, PySide6, PyOpenGL: only for --visualize
```

### Run with Python

Prerequisite: the [IoT stack](https://github.com/patrol-knight/iot) is publishing skeletons and device
states to a reachable Zenoh router. See [Prerequisites](docs/anomaly_detection.md#prerequisites) and
[Zenoh router](#1-zenoh-router). Start **one** of these, not both:

```bash
source .venv/bin/activate
python3 main.py               # detection
python3 main.py --visualize   # alternative: the same detection plus the integrated 3D view
```

The router is `--zenoh-router`, else `$ZENOH_ROUTER`, else `tcp/localhost:7447`. A Python launch is also
an alternative to the Docker deployment described in the main documentation. Two detection processes on
one router can produce duplicate or conflicting events.

### Optional standalone visualization

```bash
python -m scripts.pipeline_visualizer --device-id iot-01   # raw | resampled | anomalies for one device
```

This viewer is a separate, read-only process. It subscribes to the raw skeletons and to published
anomalies, runs its own copy of the Temporal Resampler for display, never runs detection, and publishes
nothing. It may run **together with** one detection process (Python or Docker); its anomaly panel stays
empty without one. It needs a display.

### Configuration

- **Devices:** `config/temporal_resampler.yaml` must list every device that publishes skeletons.
- **Geofences:** `config/geofences.yaml` holds the restricted zones, read at start-up.
- **AI confirmation (optional):** put a Claude API key on its own line in `config/claude_api_key`, or pass
  `--claude-api-key-file <path>`. Never commit the key. The Docker build copies the checkout, including
  this file, into the image.

### Documentation

- [docs/anomaly_detection.md](docs/anomaly_detection.md): current Temporal Resampler and Anomaly
  Detection documentation, including configuration, running, visualization and testing.
- [docs/anomaly_detection_definitions.pdf](docs/anomaly_detection_definitions.pdf): intended anomaly
  definitions with alert/no-alert examples. Some thresholds differ from the current implementation.
- [docs/zenoh_transport.md](docs/zenoh_transport.md): transport documentation.
- [docs/dev_log/](docs/dev_log/): historical development records.
