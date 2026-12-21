# Trading floor

> **New (Dec 2026):** the OANDA rebuild lives in `oanda_floor/`. See [docs/OANDA_FLOOR.md](docs/OANDA_FLOOR.md). The Kraken bot below is the old version.

A small team of AI agents that trades crypto on Kraken (spot, AUD), around the clock.

**This is experimental. It can lose money. Start in paper mode.**

## How it works

Every 15 minutes the bot checks prices. When something interesting happens (a trend crossover, an RSI
extreme, a sharp move or a volume spike), or at least every 4 hours, it convenes the floor:

1. **Trend Analyst**, **Contrarian** and **Market Mood Analyst** each give an opening view.
2. Each one reads the others' views and rebuts or concedes.
3. The **Risk Manager** reviews the debate, caps the size, and can veto.
4. The **Head Trader** makes the final call: buy, sell or hold.

The AI never touches money directly. Its decision passes through hard limits written in plain code
(`trading_floor/risk.py`):

| Guardrail | Default |
|---|---|
| Max in one coin | 45% of equity |
| Max in coins overall | 90% of equity |
| Daily loss limit (no new buys) | 5% |
| Max drawdown (sell everything, stop) | 20% from peak |
| Max buys per day | 3 |
| Min confidence to buy | 0.65 |
| Stop-loss (order resting on Kraken, so it works even if the server is down) | -4% |
| Take-profit (limit sell, maker fee) | +6% |
| Kill switch | create the file `data/KILL` |

Entries use post-only limit orders (maker fee 0.40%). As soon as a buy fills, a stop-loss order is placed on Kraken
itself, so the position stays protected if the bot or server dies. A stop sells at market (taker fee 0.80%), so a
losing round trip costs about 1.2% in fees, and the agents are told that. When the price reaches take-profit the bot
swaps the stop for a limit sell (maker fee); if the price falls back before it fills, the stop is put back. The bot
also keeps watching the price itself every cycle as a backup.

**The bot only trades its own money.** In live mode it keeps its own ledger: it starts with `STARTING_CASH_AUD` and
only counts coins it bought itself. Other AUD or coins in the Kraken account are never counted or sold, not even by
the kill switch. A separate Kraken account (or subaccount) holding just the bot's money is still the safest setup.

## Phone alerts

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` to get a Telegram message for every buy and sell,
when trading halts (kill switch, drawdown, daily loss limit), when the bot fails 3 cycles in a row, when it starts
or stops, and a daily summary. Setup steps are at the top of `trading_floor/alerts.py` (about 5 minutes with
@BotFather). For a dead-server alarm, also set `HEARTBEAT_URL` to a free healthchecks.io check (period 15 min).

## Paper vs live

- `MODE=paper`: fake money (`STARTING_CASH_AUD`) on **live Kraken prices**. Limit orders fill when the real
  market trades through them. No Kraken account needed.
- `MODE=live`: real money. Needs Kraken API keys **and** `LIVE_CONFIRM=I_ACCEPT_THE_RISK`.
  Create the Kraken key with only *Query Funds* and *Query/Create/Cancel Orders*. **Never enable withdrawals.** In the key's settings, also restrict it to your Vultr
  server's IP address so it is useless anywhere else. On start-up the bot asks Kraken to check (without placing)
  a stop-loss order, and logs an error if Kraken would refuse it.

## Run it on a server

The bots think through the **Claude Code CLI already logged in on the server** (`claude -p`), so no API key
is needed: usage counts against that Claude plan. Each agent turn runs with no tools, no MCP servers and no
local settings, so the bots can only reason, never act on the machine.

```bash
git clone https://github.com/jackheaney95-design/trading-floor /opt/trading-floor
cd /opt/trading-floor
sudo bash deploy/setup.sh        # installs, checks Claude Code works, starts the service in paper mode
```

To use the Anthropic API instead, set `LLM_BACKEND=api` and `ANTHROPIC_API_KEY` in `.env`.

Useful commands:

```bash
journalctl -u trading-floor -f                 # live log
cat /opt/trading-floor/data/latest_report.md    # P&L, trades, decisions vs buy-and-hold
touch /opt/trading-floor/data/KILL             # emergency stop (sells everything)
sudo systemctl stop trading-floor
```

Run locally instead: `pip install -r requirements.txt && cp .env.example .env` (edit it), then
`python -m trading_floor.main --once` for one cycle or `python -m trading_floor.main` to keep running.

## Costs

- **Kraken fees**: about $1 per $250 limit order, $2 per market order.
- **AI**: each debate is 8 model calls, up to 24 debates a day. Through Claude Code this uses your plan's
  usage limits rather than a bill. Analysts default to Haiku to keep usage light; the Risk Manager and Head Trader use Opus.

## Tests

```bash
pip install pytest && python -m pytest -q
```

## Tax

The ATO treats crypto disposals as capital gains events. Every trade is logged in `data/floor_live.db`
(table `trades`) for your accountant.
