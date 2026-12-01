#!/bin/bash
# Arb Bot: always-on server setup (Ubuntu 22.04/24.04).
#
# Easiest: in the Arb Bot app -> Controls -> Always-on server, fill in your keys and tap
# "Copy setup script", then paste it as the server's "User data" / "Initialization script"
# when you create the server. Or run it as root on a fresh server after filling in the values.
#
# The server checks prices every few seconds, posts and manages offers, and publishes results for
# the app. While it runs, the GitHub copy of the bot steps aside automatically; if the server stops,
# GitHub takes over again within ~30 minutes.
set -euo pipefail

REPO="__REPO__"                         # owner/name
GITHUB_TOKEN="__GITHUB_TOKEN__"         # fine-grained token: this repo only, Contents read & write
KALSHI_API_KEY_ID="__KALSHI_API_KEY_ID__"
POLYMARKET_KEY_ID="__POLYMARKET_KEY_ID__"
POLYMARKET_SECRET_KEY="__POLYMARKET_SECRET_KEY__"
NTFY_TOPIC="__NTFY_TOPIC__"             # optional, for phone alerts
ODDS_API_KEY="__ODDS_API_KEY__"         # optional, sportsbook odds for the sports strategy

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3-venv python3-pip git

id arbbot >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin arbbot
install -d -m 700 -o arbbot -g arbbot /etc/arbbot

cat > /etc/arbbot/kalshi.pem <<'PEM'
__KALSHI_PRIVATE_KEY__
PEM
chmod 600 /etc/arbbot/kalshi.pem; chown arbbot:arbbot /etc/arbbot/kalshi.pem

cat > /etc/arbbot/env <<ENV
ARBBOT_SERVER=1
KALSHI_API_KEY_ID=${KALSHI_API_KEY_ID}
KALSHI_PRIVATE_KEY_FILE=/etc/arbbot/kalshi.pem
POLYMARKET_KEY_ID=${POLYMARKET_KEY_ID}
POLYMARKET_SECRET_KEY=${POLYMARKET_SECRET_KEY}
NTFY_TOPIC=${NTFY_TOPIC}
ODDS_API_KEY=${ODDS_API_KEY}
ENV
chmod 600 /etc/arbbot/env; chown arbbot:arbbot /etc/arbbot/env

if [ ! -d /opt/arbbot/.git ]; then
  git clone "https://x-access-token:${GITHUB_TOKEN}@github.com/${REPO}.git" /opt/arbbot
fi
cd /opt/arbbot
git config user.name "arbbot-server"; git config user.email "arbbot@users.noreply.github.com"
python3 -m venv .venv
.venv/bin/pip install -q -r requirements-bot.txt
chown -R arbbot:arbbot /opt/arbbot

cat > /etc/systemd/system/arbbot.service <<'UNIT'
[Unit]
Description=Arb Bot (always-on)
After=network-online.target
Wants=network-online.target

[Service]
User=arbbot
WorkingDirectory=/opt/arbbot
EnvironmentFile=/etc/arbbot/env
# pick up new code on every (re)start
ExecStartPre=/usr/bin/git -C /opt/arbbot pull -q --ff-only origin main
ExecStartPre=/opt/arbbot/.venv/bin/pip install -q -r /opt/arbbot/requirements-bot.txt
ExecStart=/opt/arbbot/.venv/bin/python -m arbbot serve
Restart=always
RestartSec=10
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
UNIT

# restart nightly (04:17) to load code updates
cat > /etc/systemd/system/arbbot-update.service <<'UNIT'
[Unit]
Description=Restart Arb Bot to load updates
[Service]
Type=oneshot
ExecStart=/bin/systemctl restart arbbot.service
UNIT
cat > /etc/systemd/system/arbbot-update.timer <<'UNIT'
[Unit]
Description=Nightly Arb Bot update
[Timer]
OnCalendar=*-*-* 04:17:00
Persistent=true
[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now arbbot.service arbbot-update.timer
echo "Arb Bot is running. Check: systemctl status arbbot ; logs: journalctl -u arbbot -f"
