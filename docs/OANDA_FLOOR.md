# OANDA trading floor (Dec 2026 rebuild)

A pod-shop floor of AI desks around a plain-code risk office, trading OANDA v20. **Paper first** (OANDA practice
account), two virtual books side by side: A$250 and A$1,000. The old Kraken bot (`trading_floor/`) is untouched.

## Who does what

| Seat | Engine | Job |
|---|---|---|
| Trend system | Python | Daily-bar Donchian breakouts in the trend's direction, 2×ATR stop, 3×ATR chandelier trail, 20-day channel exit. Proposes every trade. |
| News desk | Haiku | FinancialJuice + Fed/ECB/RBA/BoJ feeds, ForexFactory calendar. Also watches open positions every 30 min. |
| Reddit desk | Haiku | r/Forex, r/Gold, r/wallstreetbets, r/Bitcoin, r/stocks: crowd extremes as contrarian signals. |
| X desk | Grok | Live X + web search on each market. |
| Geopolitics desk | Haiku | GDELT world news + Polymarket odds (read-only). |
| Chart desk | Sonnet | Indicators: trend quality, clean vs exhausted breakouts. |
| Positioning desk | Haiku | OANDA retail position book + event calendar. |
| Value desk (Buffett) | Sonnet | Margin of safety, fear/greed, valuation for indices. |
| Trader-watch desk | Haiku | Reads the strategy team's notes on verified winners. |
| Bull / Bear | Sonnet / Grok | Case for and against each proposed trade. |
| PM | Opus | Takes or passes, grades A/B/C, sizes 0.25–1×. |
| Risk office | Python | Sizes and can veto anything (see below). |
| Strategy team | Grok (web) | Saturday: case studies of verified profitable traders/funds, 3 ideas to test in paper. |
| Floor review | Sonnet | 7:30 AM + 6 PM brief, Saturday post-mortem, to Bot Boi straight away. |

**Consensus gate:** a trade needs the PM's yes; if the Bear kills it, it's skipped, unless the trend is strong
(55-day breakout, ADX ≥ 30, EMAs aligned), in which case it goes at half size. Strong trends the PM passes on also go
at half size: Jack would rather take a 20% loss than miss a 40% rally.

## YOLO squad (paper only)

Jack's high-risk, high-reward desk for the 30-day trial, with its own A$250 and A$1,000 books (`yolo250`, `yolo1000`).
10% risk per trade, up to 30% open, minimum sizes allowed up to 25% risk, no event de-risking. Plays: 1-hour 24h
breakouts on a volume surge (1×ATR stop, 3R target, 24h time stop), NAS100 opening-range breakout at the New York
open, a Grok captain who reads X and picks what to fire plus one wild idea of its own, and pyramiding (a winner up 1R
gets a second position, sized by the risk office like any other trade, and the first stop goes to break-even). Still has stops on OANDA, ASIC caps, the bug breaker
and the kill switch, and refuses to run in live mode. A book below 10% of its start is busted and stops. Turn it off
with `YOLO_ENABLED=0`.

## Academy

Before its first call each desk researches its role and writes a playbook (`data/academy/<desk>.md`; the value desk
studies Buffett's methodology). Every desk then gives a probability for each market every day; calls are scored
(Brier) after 5 trading days. A desk is a **trainee** for its first 14 days and 20 scored calls, and the PM is told to
weight trainees lightly. Each Saturday every desk gets its scored calls back and appends lessons to its playbook.
The scorekeeper only logs: no reweighting before 100 trades.

Every seat also gets short research lessons from `oanda_floor/lessons/` (shared plus its own file) at the top of its
prompt. They come from the trading playbooks in Jack's brain notes (`hq/trading/playbooks`, 22 Dec 2026). Edit the
files and redeploy to change them; each desk's own playbook in `data/academy/` is left alone.

## Risk office (plain code, `oanda_floor/risk.py`)

- 2% of book risked per trade (3% for A-grade only above ~A$1,000).
- Skip any trade whose OANDA minimum size would risk more than 5% of the book (at A$250: gold ≈17%, NAS100 ≈11%, so mostly FX at first).
- Total open risk ≤ 6%; USD-linked positions ≤ 4% combined.
- Leverage = risk budget ÷ stop distance, never above ASIC caps (30:1 FX majors, 20:1 gold/indices, 2:1 crypto).
- Total margin across a book's open trades never exceeds that book's own equity (`MAX_MARGIN_PCT=100`), add-ons
  included. All books share one large practice account, so OANDA's own margin check can't do this for us.
- Down 6% on the day → no new trades until tomorrow (Brisbane).
- −25% / −50% from peak → 48h pause, then automatic resume.
- Positions above 10:1 are halved before weekends and US CPI/FOMC/NFP and BoJ decisions; new trades are capped at 10:1 in those windows.
- Every order carries a stop on OANDA's side. Swap/financing is booked per trade.
- Bug breaker: more than 12 orders an hour (main floor + YOLO squad) or 3 rejects → halt until `data/HALT` is removed.
- Kill switch: `touch /opt/oanda-floor/data/KILL` closes everything the floor opened.
- Model-call budget: 400 calls a day max.

## Deploy on the Vultr server

1. Put the secrets in `~/.config/trading-floor/oanda.env` (chmod 600):
   ```
   OANDA_TOKEN=<practice token from OANDA hub → Trading Tools → OANDA API>
   OANDA_ACCOUNT_ID=101-011-41350402-001
   ```
2. `cd ~/trading-floor && git pull && sudo bash deploy/setup_oanda.sh`
3. Logs: `journalctl -u oanda-floor -f`. Reports: `/opt/oanda-floor/data/reports/`. Playbooks: `data/academy/`.

Smoke test without the service: `cd /opt/oanda-floor && .venv/bin/python -m oanda_floor.main --once`.

## Going live (later)

Gate 1 (≈30 days paper, no crashes/missing stops/duplicate orders) → A$200 live: `MODE=live`, `OANDA_ENV=live`,
`LIVE_CONFIRM=I_ACCEPT_THE_RISK`, `BOOKS=200`, live token and account id in the secrets file.
Gate 2 (60–100+ trades, profit factor > 1.25 net, drawdown < 20%) → add capital.

## Not built yet

Intraday challenger pods (opening-range / opening-bell, paper only), CFTC COT positioning, desk reweighting (waits
for 100 trades).
