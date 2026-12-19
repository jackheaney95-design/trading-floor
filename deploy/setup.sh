#!/usr/bin/env bash
# One-time setup on the Vultr server (Ubuntu/Debian). Run as root:  bash deploy/setup.sh
set -euo pipefail
APP=/opt/trading-floor
id trader &>/dev/null || useradd --system --create-home --shell /usr/sbin/nologin trader
apt-get update -qq && apt-get install -y -qq python3 python3-venv git >/dev/null
if [ "$(pwd)" != "$APP" ]; then mkdir -p "$APP" && cp -r . "$APP"; fi
cd "$APP"
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
[ -f .env ] || { cp .env.example .env; echo ">> Edit $APP/.env and add ANTHROPIC_API_KEY, then re-run this script."; }
chown -R trader:trader "$APP"
chmod 600 .env
cp deploy/trading-floor.service /etc/systemd/system/
systemctl daemon-reload
if grep -q '^ANTHROPIC_API_KEY=sk-' .env; then
  systemctl enable --now trading-floor
  echo ">> Running. Logs: journalctl -u trading-floor -f   Report: cat $APP/data/latest_report.md"
fi
