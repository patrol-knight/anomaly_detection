# Anomaly Detection

Standalone anomaly detection service. It subscribes to skeleton frames and
publishes anomalies over Zenoh.

## Structure

```
anomaly_detection
├── anomaly_detection/      # detection algorithm (AnomalyDetector)
├── transport/              # Zenoh transport package (ZenohTransport)
├── docs/                   # transport guide and topic formats
├── experiment/             # publishes fake anomalies to test the transport
├── scripts/                # local zenohd, skeleton visualizer
├── docker/
│   └── Dockerfile
├── main.py                 # entrypoint
├── docker-compose.yml
├── requirements.txt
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

## Legacy: ROS 2 package

> Everything below describes the original ROS 2 `lying_down_detection`
> package. This repo no longer builds or runs on ROS 2 -- see "Structure"
> above for how things work now. The section is kept because
> [`lying_down_detection/rendering.py`](./anomaly_detection/lying_down_detection/rendering.py)'s
> man-down heuristic (bbox width > height) is a useful reference for
> whoever implements anomaly detection's real detection logic.

# lying_down_detection

ROS 2 package for detecting people who appear to be lying down from
`/skeleton_detection/frame` messages.

## Description

The `lying_down_node` subscribes to:

- `/skeleton_detection/frame` as `skeleton_detection/msg/SkeletonFrame`

The node publishes:

- `/man_down` as `sensor_msgs/msg/Image`

Each output image has:

- all detected joints and skeleton connections
- a red bounding box and `man down!` label when `bbox.width > bbox.height`
- a black background

Default render size is `800x600`, configurable through ROS parameters in
[config/lying_down_detection.yaml](./config/lying_down_detection.yaml).

## Build

From the workspace root:

```bash
cd /home/smores/anomaly_detection_ws
source /opt/ros/humble/setup.bash
colcon build --packages-select skeleton_detection lying_down_detection
source install/setup.bash
```

`lying_down_detection` depends on the `SkeletonFrame` message from
`skeleton_detection`, so building both packages together is the safest option.

## Run

The lying-down node needs `/skeleton_detection/frame`, so start the skeleton
detector first, then start `lying_down_node`.

Terminal 1, skeleton detection:

```bash
cd /home/smores/anomaly_detection_ws
source src/skeleton_detection_pifpaf/pifpaf_env/bin/activate
source /opt/ros/humble/setup.bash
source install/setup.bash
ros2 launch skeleton_detection skeleton_detection.launch.py
```

Terminal 2, lying-down detection:

```bash
cd /home/smores/anomaly_detection_ws
source /opt/ros/humble/setup.bash
source install/setup.bash
ros2 launch lying_down_detection lying_down_detection.launch.py
```

## Testing

### Unit Test

To validate the rendering logic without running ROS topics:

```bash
cd /home/smores/anomaly_detection_ws
PYTHONPATH=src/lying_down_detection python3 -m pytest \
  src/lying_down_detection/test/test_rendering.py
```

This checks:

- a red box is drawn when `width > height`
- no red box is drawn when `width <= height`
- joint coordinates scale correctly to the output image size

### Live Test

To test the full node end-to-end:

1. Launch `skeleton_detection`.
2. Launch `lying_down_detection`.
3. Open an image viewer on `/man_down`.
4. Confirm the output image shows all skeletons on a black background.
5. Confirm only people whose bounding box is wider than tall get a red box and
   `man down!`.

## Visualize In `rqt`

If you already use this command to open `rqt`:

```bash
source src/skeleton_detection_pifpaf/pifpaf_env/bin/activate
src/skeleton_detection_pifpaf/pifpaf_env/bin/python3 /opt/ros/humble/bin/rqt
```

you can visualize `/man_down` in either of these ways.

### Option 1: Add `/man_down` To The Existing `rqt` Window

Inside `rqt`:

1. Open `Plugins > Visualization > Image View` again.
2. Dock the new image pane where you want it.
3. Set that pane's topic to `/man_down`.

This is the easiest way if you want raw image, skeleton output, and man-down
output in one window.

### Option 2: Open A Separate `rqt_image_view` Window For `/man_down`

In another terminal:

```bash
cd /home/smores/anomaly_detection_ws
source /opt/ros/humble/setup.bash
source install/setup.bash
source src/skeleton_detection_pifpaf/pifpaf_env/bin/activate
src/skeleton_detection_pifpaf/pifpaf_env/bin/python3 /opt/ros/humble/bin/rqt \
  --standalone rqt_image_view
```

Then select `/man_down` from the topic dropdown in that new window.
