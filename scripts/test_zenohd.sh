#!/usr/bin/env bash

set -euo pipefail

echo "Starting a standalone Zenoh router on port 7447 -- Ctrl+C to stop."
docker run --rm --init -p 7447:7447 --name zenohd-test eclipse/zenoh:latest
