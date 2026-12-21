#!/usr/bin/env bash
# One-time setup of the OANDA floor on the Vultr server. From the repo folder:  sudo bash deploy/setup_oanda.sh
# Needs: ~/.config/trading-floor/oanda.env (OANDA_TOKEN, OANDA_ACCOUNT_ID) for the run user, Claude Code logged in,
# and (optional) the Grok Build CLI signed in. The old Kraken service is left alone.
set -euo pipefail
APP=/opt/oanda-floor
RUN_USER="${RUN_USER:-${SUDO_USER:-$(whoami)}}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
SECRETS="$RUN_HOME/.config/trading-floor/oanda.env"
CLAUDE_PATH="$(sudo -u "$RUN_USER" -i bash -lc 'command -v claude' 2>/dev/null || true)"
[ -n "$CLAUDE_PATH" ] || { echo "!! 'claude' not found for $RUN_USER. Log in to Claude Code as that user first."; exit 1; }
[ -f "$SECRETS" ] || { echo "!! $SECRETS missing. Create it with OANDA_TOKEN=... and OANDA_ACCOUNT_ID=..."; exit 1; }
chmod 600 "$SECRETS"; chown "$RUN_USER":"$RUN_USER" "$SECRETS"
RUN_PATH="$(dirname "$CLAUDE_PATH"):$RUN_HOME/.grok/bin:$RUN_HOME/bin:/usr/local/bin:/usr/bin:/bin"

mkdir -p "$APP"
rsync -a --delete --exclude data --exclude .env --exclude .venv ./ "$APP"/
cd "$APP"
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
[ -f .env ] || cp deploy/oanda.env.example .env
grep -q '^CLAUDE_BIN=' .env || echo "CLAUDE_BIN=$CLAUDE_PATH" >> .env
mkdir -p data
chown -R "$RUN_USER":"$RUN_USER" "$APP"; chmod 600 .env

echo ">> Checking OANDA practice API ..."
sudo -u "$RUN_USER" HOME="$RUN_HOME" bash -c "cd $APP && set -a && . ./.env && set +a && .venv/bin/python - <<'PY'
from oanda_floor.config import Config
from oanda_floor.oanda import Oanda
c = Config(); c.validate()
o = Oanda(c.oanda_token, c.oanda_account_id, c.api_url)
a = o.summary(); print('   account', a['id'], a['currency'], 'NAV', a['NAV'])
for i in c.instruments:
    x = o.instrument(i); print('   ', i, 'min units', x.min_units, 'margin', x.margin_rate)
PY"
echo ">> Checking Claude Code ..."
sudo -u "$RUN_USER" HOME="$RUN_HOME" "$CLAUDE_PATH" -p "Reply OK" --tools "" --strict-mcp-config --model claude-haiku-5-5 >/dev/null \
  || { echo "!! Claude Code isn't logged in for $RUN_USER."; exit 1; }
echo ">> Checking Grok CLI (optional; Bear and X desks fall back to Claude without it) ..."
sudo -u "$RUN_USER" HOME="$RUN_HOME" bash -lc "timeout 120 ~/.grok/bin/grok -p 'Reply OK' -m grok-4.7-build-fast --output-format json" >/dev/null \
  && echo "   grok OK" || echo "   grok not working: desks will use Claude instead"

sed -e "s#__RUN_USER__#$RUN_USER#" -e "s#__RUN_HOME__#$RUN_HOME#" -e "s#__RUN_PATH__#$RUN_PATH#" \
  deploy/oanda-floor.service > /etc/systemd/system/oanda-floor.service
systemctl daemon-reload
systemctl enable --now oanda-floor
systemctl restart oanda-floor
echo ">> OANDA floor running ($(grep '^MODE=' .env | cut -d= -f2)). Logs: journalctl -u oanda-floor -f"
echo ">> Stop everything the floor opened: touch $APP/data/KILL"
