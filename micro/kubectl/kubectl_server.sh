#!/bin/sh
# entrypoint.sh
#
# Starts kubectl_server.py in the background (HTTP sidecar), then runs
# monitor.py in the foreground so Docker sees the monitor as PID 1's child
# and container exit propagates correctly.
#
# If the sidecar dies unexpectedly, the monitor will log errors but keep
# retrying — it won't silently go dark.  A liveness probe on /health is
# enough for Kubernetes to restart the pod if the sidecar truly dies.

set -e

echo "[entrypoint] Starting kubectl sidecar on port ${KUBECTL_SERVER_PORT:-5125}..."
python kubectl_server.py &
SIDECAR_PID=$!

# Brief pause to let Flask bind before the monitor starts firing requests
sleep 2

echo "[entrypoint] Sidecar PID: $SIDECAR_PID"
echo "[entrypoint] Starting monitor (namespaces: ${WATCH_NAMESPACES:-default})..."

# Run monitor in foreground; if it exits, the container exits too
exec python monitor.py
