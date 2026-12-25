#!/usr/bin/env bash
# Run once on the Raspberry Pi (outside Docker), from the repository folder,
# and again after every update of the repository:
#
#     sudo ./onboard/install.sh
#
# Afterwards the robot needs no terminal at all. Switch it on, wait a minute,
# and open http://<robot>:8080 on the notebook or a phone:
#
#   robot-operator          the rosmaster container, and in it the supervisor
#                           (driver, lidar, rosbridge, plan_relay; restarts what
#                           fails, at most 5 times; mapping and navigation)
#   robot-operator-server   the gate and the trip watch, next to the robot, so
#                           a lost Wi-Fi link does not leave a trip unwatched
#   robot-operator-panel    the panel and the agent, behind PANEL_PIN
#   robot-operator-voice    the reSpeaker, if VOICE_ENABLED=1 is in .env
#
# The language model stays on the notebook (Ollama, OLLAMA_URL in .env) or
# comes from the Anthropic API; speech recognition runs here.
#
# SERVER_HERE=0 sudo -E ./onboard/install.sh   only the container and the
# supervisor, listening on the network, for a server run on the notebook.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
CONTAINER="${CONTAINER:-rosmaster}"
OWNER="${SUDO_USER:-pi}"
SERVER_HERE="${SERVER_HERE:-1}"
VENV="$REPO/.venv"
ENVFILE="$REPO/.env"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo ./onboard/install.sh" >&2
  exit 1
fi
setting() { grep -E "^$1=" "$ENVFILE" 2>/dev/null | tail -1 | cut -d= -f2- | sed 's/[[:space:]]\+#.*$//' | tr -d '"' || true; }

if [ "$SERVER_HERE" = "1" ] && [ -z "$(setting PANEL_PIN)" ]; then
  echo "Set PANEL_PIN=... in $ENVFILE first: the panel will be open to the whole network," >&2
  echo "and the panel can confirm trips." >&2
  exit 1
fi

echo "1/4  Copying onboard/ into the $CONTAINER container"
docker start "$CONTAINER" >/dev/null
docker exec "$CONTAINER" mkdir -p /root/robot-operator /root/maps
docker cp "$REPO/onboard" "$CONTAINER":/root/robot-operator/

# With the server on the robot, the supervisor and rosbridge only listen on
# the robot itself: nobody on the network can publish /cmd_vel past the gate.
# That needs the container on the host's network; otherwise they stay open.
NET="$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$CONTAINER")"
if [ "$SERVER_HERE" = "1" ] && [ "$NET" = "host" ]; then
  BIND=127.0.0.1
else
  BIND=0.0.0.0
  [ "$SERVER_HERE" = "1" ] && echo "     note: the container is on '$NET' networking, so rosbridge stays open to the network"
fi

echo "2/4  The robot service (container + supervisor, listening on $BIND)"
touch /etc/robot-operator.env            # SUPERVISOR_KEY=... here if you want one
cat > /etc/systemd/system/robot-operator.service <<EOF
[Unit]
Description=Robot Operator: ROS on the robot (rosmaster container + supervisor)
After=docker.service network-online.target
Requires=docker.service
Wants=network-online.target

[Service]
EnvironmentFile=-/etc/robot-operator.env
ExecStartPre=/usr/bin/docker start $CONTAINER
ExecStart=/usr/bin/docker exec -e SUPERVISOR_KEY -e SUPERVISOR_BIND=$BIND $CONTAINER bash -ic "python3 /root/robot-operator/onboard/supervisor.py"
ExecStop=/usr/bin/docker exec $CONTAINER pkill -TERM -f onboard/supervisor.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
SERVICES="robot-operator"

if [ "$SERVER_HERE" = "1" ] || [ "$(setting VOICE_ENABLED)" = "1" ]; then
  echo "3/4  Python packages in $VENV (the first time takes a while)"
  sudo -u "$OWNER" python3 -m venv "$VENV"
  sudo -u "$OWNER" "$VENV/bin/pip" install -q --upgrade pip
  sudo -u "$OWNER" "$VENV/bin/pip" install -q -r "$REPO/requirements.txt"
  sudo -u "$OWNER" "$VENV/bin/pip" install -q -r "$REPO/requirements-voice.txt" \
    || echo "     speech recognition did not install; the panel works without it"
  if [ "$(setting VOICE_ENABLED)" = "1" ]; then
    sudo -u "$OWNER" "$VENV/bin/pip" install -q -r "$REPO/onboard/voice/requirements.txt"
  fi
else
  echo "3/4  Python packages: not needed here"
fi

echo "4/4  Server, panel and voice services"
unit() {   # name, description, after, command
  cat > "/etc/systemd/system/$1.service" <<EOF
[Unit]
Description=$2
After=$3
Wants=$3

[Service]
User=$OWNER
WorkingDirectory=$REPO
EnvironmentFile=-$ENVFILE
ExecStart=$4
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}
if [ "$SERVER_HERE" = "1" ]; then
  unit robot-operator-server "Robot Operator: the gate and the trip watch" \
    robot-operator.service "/usr/bin/env ROBOT_HOST=localhost $VENV/bin/python server.py"
  unit robot-operator-panel "Robot Operator: the panel and the agent" \
    robot-operator-server.service "$VENV/bin/uvicorn host.server:app --host 0.0.0.0 --port 8080"
  SERVICES="$SERVICES robot-operator-server robot-operator-panel"
else
  systemctl disable --now robot-operator-server robot-operator-panel 2>/dev/null || true
fi
if [ "$(setting VOICE_ENABLED)" = "1" ]; then
  unit robot-operator-voice "Robot Operator: the robot's microphone and speaker" \
    "robot-operator-panel.service sound.target" \
    "/usr/bin/env $( [ "$SERVER_HERE" = "1" ] && echo VOICE_HOST=http://localhost:8080 ) $VENV/bin/python -m onboard.voice"
  SERVICES="$SERVICES robot-operator-voice"
fi

systemctl daemon-reload
systemctl enable $SERVICES >/dev/null
systemctl restart $SERVICES
IP="$(hostname -I | awk '{print $1}')"
echo
echo "Done: $SERVICES"
[ "$SERVER_HERE" = "1" ] && echo "Panel:   http://$IP:8080   (in a minute or so, once ROS is up)"
echo "Status:  systemctl status robot-operator*"
echo "Log:     journalctl -u robot-operator -u robot-operator-server -f"
