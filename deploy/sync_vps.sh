#!/usr/bin/env bash
# Copy the working tree to the VPS and reinstall it. /opt/film-bot is a plain copy, not a git
# checkout; .env, data/ and the venv stay as they are on the server.
# Run from the repo root: deploy/sync_vps.sh [root@62.238.18.100]
set -euo pipefail
HOST="${1:-root@62.238.18.100}"

rsync -rlptz --delete \
  --exclude .git --exclude .env --exclude data/ --exclude .venv/ --exclude .cache/ \
  --exclude __pycache__/ --exclude .pytest_cache/ --exclude '*.egg-info/' --exclude .claude/ \
  ./ "$HOST:/opt/film-bot/"
ssh "$HOST" 'chown -R filmbot:filmbot /opt/film-bot &&
  cp /opt/film-bot/deploy/film-bot.service /opt/film-bot/deploy/film-bot.timer /etc/systemd/system/ &&
  systemctl daemon-reload &&
  sudo -u filmbot /opt/film-bot/.venv/bin/pip install -q -e "/opt/film-bot[dev]"'
echo "synced to $HOST"
