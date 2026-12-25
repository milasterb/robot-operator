#!/usr/bin/env bash
# Everything on the notebook in one terminal: the robot server and the panel.
#
#     ./start.sh                  the simulated robot
#     ./start.sh 192.168.1.42     the real one (or put ROBOT_HOST in .env)
#
# The panel opens in the browser. Ctrl+C stops both.
# PANEL_BIND=0.0.0.0 ./start.sh  lets the robot's microphone reach the host
# (and everyone on the network reach the panel: only on a network you trust).
set -euo pipefail
cd "$(dirname "$0")"
[ -f .venv/bin/activate ] && source .venv/bin/activate
[ -n "${1:-}" ] && export ROBOT_HOST="$1"

python server.py &
SERVER=$!
trap 'kill $SERVER 2>/dev/null; wait $SERVER 2>/dev/null' EXIT INT TERM

echo "Waiting for the robot server..."
for _ in $(seq 1 240); do
  if curl -s -o /dev/null http://127.0.0.1:8000/operator/language; then break; fi
  if ! kill -0 $SERVER 2>/dev/null; then echo "The robot server stopped." >&2; exit 1; fi
  sleep 1
done

( sleep 2; xdg-open http://localhost:8080 >/dev/null 2>&1 || true ) &
uvicorn host.server:app --host "${PANEL_BIND:-127.0.0.1}" --port 8080
