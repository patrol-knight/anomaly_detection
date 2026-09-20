#!/usr/bin/env bash

set -euo pipefail

echo "Starting a standalone Zenoh router on tcp/<this-machine>:7447 -- Ctrl+C to stop."
docker run --rm -p 7447:7447 --name zenohd-test eclipse/zenoh:latest
