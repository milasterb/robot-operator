#!/usr/bin/env bash
# Run once on the Raspberry Pi (outside Docker), from the repository folder,
# and again after every update of the repository:
#
#     sudo ./onboard/install.sh
#
# Afterwards the robot needs no terminal at all: switch it on, and
#   1. Docker starts the rosmaster container,
#   2. onboard/supervisor.py starts inside it and brings up ROS (driver,
#      lidar, rosbridge, plan_relay), restarting what fails, at most 5 times,
#   3. if the voice client is set up (~/voice and VOICE_HOST in .env), it
#      starts too.
# Mapping, navigation and the start pose are then all done from the panel.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
CONTAINER="${CONTAINER:-rosmaster}"
OWNER="${SUDO_USER:-pi}"
HOME_DIR="$(getent passwd "$OWNER" | cut -d: -f6)"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo ./onboard/install.sh" >&2
  exit 1
fi

echo "1/3  Copying onboard/ into the $CONTAINER container"
docker start "$CONTAINER" >/dev/null
docker exec "$CONTAINER" mkdir -p /root/robot-operator /root/maps
docker cp "$REPO/onboard" "$CONTAINER":/root/robot-operator/

echo "2/3  The robot service (container + supervisor)"
touch /etc/robot-operator.env            # SUPERVISOR_KEY=... goes here, if you want one
cat > /etc/systemd/system/robot-operator.service <<EOF
[Unit]
Description=Robot Operator: ROS on the robot (rosmaster container + supervisor)
After=docker.service network-online.target
Requires=docker.service
Wants=network-online.target

[Service]
EnvironmentFile=-/etc/robot-operator.env
ExecStartPre=/usr/bin/docker start $CONTAINER
ExecStart=/usr/bin/docker exec -e SUPERVISOR_KEY $CONTAINER bash -ic "python3 /root/robot-operator/onboard/supervisor.py"
ExecStop=/usr/bin/docker exec $CONTAINER pkill -TERM -f onboard/supervisor.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

echo "3/3  The voice service (reSpeaker), if it is set up"
if [ -x "$HOME_DIR/voice/bin/python" ] && grep -q '^VOICE_HOST=' "$REPO/.env" 2>/dev/null; then
  cat > /etc/systemd/system/robot-operator-voice.service <<EOF
[Unit]
Description=Robot Operator: the robot's microphone and speaker
After=network-online.target sound.target robot-operator.service
Wants=network-online.target

[Service]
User=$OWNER
WorkingDirectory=$REPO
EnvironmentFile=-$REPO/.env
ExecStart=$HOME_DIR/voice/bin/python -m onboard.voice
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  VOICE=robot-operator-voice
else
  echo "     skipped: needs ~/voice (see README) and VOICE_HOST in .env"
  VOICE=""
fi

systemctl daemon-reload
systemctl enable robot-operator $VOICE >/dev/null
systemctl restart robot-operator $VOICE
echo
echo "Done. Status:   systemctl status robot-operator"
echo "      Log:      journalctl -u robot-operator -f"
