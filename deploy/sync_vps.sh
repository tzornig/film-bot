#!/usr/bin/env bash
# Copy the tracked files to the VPS and reinstall it. /opt/film-bot is a plain copy, not a git
# checkout; .env, data/ and the venv stay as they are on the server.
# Run from the repo root: deploy/sync_vps.sh [root@62.238.18.100]
set -euo pipefail
HOST="${1:-root@62.238.18.100}"

# Only files git tracks, so nothing local (.env, data/, caches) can ride along.
git ls-files -z | rsync -rlptz --from0 --files-from=- ./ "$HOST:/opt/film-bot/"
# cd first: ssh lands in /root, which filmbot can't read, and pip stats the editable install's
# relative path-hook entry against the working directory (PermissionError, seen 2026-10-25).
ssh "$HOST" 'cd /opt/film-bot && chown -R filmbot:filmbot /opt/film-bot &&
  cp /opt/film-bot/deploy/film-bot.service /opt/film-bot/deploy/film-bot.timer \
     /opt/film-bot/deploy/film-bot-newsletter.service /opt/film-bot/deploy/film-bot-newsletter.timer \
     /opt/film-bot/deploy/film-bot-webhook.service /etc/systemd/system/ &&
  systemctl daemon-reload &&
  systemctl enable -q --now film-bot-newsletter.timer &&
  sudo -u filmbot /opt/film-bot/.venv/bin/pip install -q -e "/opt/film-bot[dev]" &&
  systemctl try-restart film-bot-webhook.service &&
  if [ -d /etc/caddy ]; then cp /opt/film-bot/deploy/Caddyfile /etc/caddy/Caddyfile && systemctl reload caddy; fi'
echo "synced to $HOST"
