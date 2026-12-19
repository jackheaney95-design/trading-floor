#!/usr/bin/env bash
# One-time setup on the server (Ubuntu/Debian). Run from the repo folder:  sudo bash deploy/setup.sh
# The bot runs as the account that is logged in to Claude Code (override with RUN_USER=name).
set -euo pipefail
APP=/opt/trading-floor
RUN_USER="${RUN_USER:-${SUDO_USER:-$(whoami)}}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
CLAUDE_PATH="$(sudo -u "$RUN_USER" -i bash -lc 'command -v claude' 2>/dev/null || true)"
if [ -z "$CLAUDE_PATH" ]; then
  echo "!! Can't find the 'claude' command for user $RUN_USER. Log in to Claude Code as that user first, or set RUN_USER."; exit 1
fi
RUN_PATH="$(dirname "$CLAUDE_PATH"):/usr/local/bin:/usr/bin:/bin"

if ! python3 -c "import ensurepip, venv" >/dev/null 2>&1; then
  apt-get update -qq && apt-get install -y -qq python3 python3-venv "python$(python3 -c 'import sys;print(f"{sys.version_info[0]}.{sys.version_info[1]}")' 2>/dev/null || echo 3)-venv" >/dev/null || true
fi
if [ "$(pwd)" != "$APP" ]; then mkdir -p "$APP" && cp -r . "$APP"; fi
cd "$APP"
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
[ -f .env ] || cp .env.example .env
grep -q '^CLAUDE_BIN=' .env && sed -i "s#^CLAUDE_BIN=.*#CLAUDE_BIN=$CLAUDE_PATH#" .env || echo "CLAUDE_BIN=$CLAUDE_PATH" >> .env
mkdir -p data
chown -R "$RUN_USER":"$RUN_USER" "$APP"
chmod 600 .env

echo ">> Checking Claude Code works for $RUN_USER ..."
sudo -u "$RUN_USER" HOME="$RUN_HOME" "$CLAUDE_PATH" -p "Reply with the word OK" --tools "" --strict-mcp-config --model claude-haiku-5-5 \
  || { echo "!! Claude Code isn't logged in for $RUN_USER. Run 'claude' as that user and log in, then re-run."; exit 1; }

sed -e "s#__RUN_USER__#$RUN_USER#" -e "s#__RUN_HOME__#$RUN_HOME#" -e "s#__RUN_PATH__#$RUN_PATH#" \
  deploy/trading-floor.service > /etc/systemd/system/trading-floor.service
systemctl daemon-reload
systemctl enable --now trading-floor
systemctl restart trading-floor
echo ">> Running in $(grep '^MODE=' .env | cut -d= -f2) mode as $RUN_USER."
echo ">> Logs:   journalctl -u trading-floor -f"
echo ">> Report: cat $APP/data/latest_report.md"
