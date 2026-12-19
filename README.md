# Trading floor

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
| Automatic stop-loss / take-profit | -4% / +6% |
| Kill switch | create the file `data/KILL` |

Entries use post-only limit orders (maker fee 0.40%), exits on stop-loss/take-profit use market orders (0.80%).

## Paper vs live

- `MODE=paper`: fake money (`STARTING_CASH_AUD`) on **live Kraken prices**. Limit orders fill when the real
  market trades through them. No Kraken account needed.
- `MODE=live`: real money. Needs Kraken API keys **and** `LIVE_CONFIRM=I_ACCEPT_THE_RISK`.
  Create the Kraken key with only *Query Funds* and *Query/Create/Cancel Orders*. **Never enable withdrawals.**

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
