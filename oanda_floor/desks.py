"""The research desks, the debate (Bull vs Bear) and the PM, plus the academy that trains and scores them.

Each desk gives, per market, the probability that price is higher in HORIZON_DAYS trading days. Those calls are
logged and scored (Brier) when the horizon passes, which is how desks "learn their role": every week their scored
calls are fed back into their playbook as lessons. A desk is a trainee until it has ACADEMY_DAYS of history and
20 scored calls; the PM is told to weight trainees lightly.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

HORIZON_DAYS = 5

CALLS_SCHEMA = {
    "type": "object",
    "properties": {
        "calls": {"type": "array", "items": {
            "type": "object",
            "properties": {"instrument": {"type": "string"}, "p_up": {"type": "number"}, "note": {"type": "string"}},
            "required": ["instrument", "p_up", "note"], "additionalProperties": False}},
        "summary": {"type": "string"},
    },
    "required": ["calls", "summary"], "additionalProperties": False,
}

CASE_SCHEMA = {
    "type": "object",
    "properties": {"cases": {"type": "array", "items": {
        "type": "object",
        "properties": {"instrument": {"type": "string"}, "argument": {"type": "string"},
                       "conviction": {"type": "number"}, "kill": {"type": "boolean"}},
        "required": ["instrument", "argument", "conviction", "kill"], "additionalProperties": False}}},
    "required": ["cases"], "additionalProperties": False,
}

PM_SCHEMA = {
    "type": "object",
    "properties": {"decisions": {"type": "array", "items": {
        "type": "object",
        "properties": {"instrument": {"type": "string"}, "take": {"type": "boolean"},
                       "grade": {"type": "string", "enum": ["A", "B", "C"]},
                       "size_mult": {"type": "number"}, "reason": {"type": "string"}},
        "required": ["instrument", "take", "grade", "size_mult", "reason"], "additionalProperties": False}},
        "book_note": {"type": "string"}},
    "required": ["decisions", "book_note"], "additionalProperties": False,
}

NEWS_ALERT_SCHEMA = {
    "type": "object",
    "properties": {"alerts": {"type": "array", "items": {
        "type": "object",
        "properties": {"instrument": {"type": "string"}, "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                       "direction": {"type": "string", "enum": ["up", "down", "unclear"]}, "why": {"type": "string"}},
        "required": ["instrument", "severity", "direction", "why"], "additionalProperties": False}}},
    "required": ["alerts"], "additionalProperties": False,
}

FLOOR_CONTEXT = (
    "You work on an automated trading floor for one Australian retail trader. It trades CFDs on OANDA (v20) with "
    "small books (A$250 and A$1,000 in paper). The backbone is daily-bar trend following with ATR stops; the plain-code "
    "risk office sizes every trade (2% risk) and can veto anything. Be concrete, calibrated and honest about "
    "uncertainty. Never invent data you were not given. 0.5 means no edge; only move away from 0.5 when the evidence "
    "you were given supports it."
)


@dataclass
class Desk:
    name: str
    engine: str  # 'haiku' | 'sonnet' | 'grok'
    role: str
    web: bool = False


DESKS = [
    Desk("news", "haiku", "News desk: read wire headlines and central-bank releases and judge what they mean for each "
         "market over the next week. Separate genuine surprises from noise and already-priced news."),
    Desk("reddit", "haiku", "Reddit desk: read retail crowd posts. Retail crowds are often late or wrong at extremes; "
         "treat euphoria and capitulation as contrarian signals and ordinary chatter as no signal."),
    Desk("x", "grok", "X desk: search X (Twitter) and the web right now for what traders, analysts and insiders are "
         "saying about each market in the last 24 hours. Weigh credible accounts over hype.", web=True),
    Desk("geopolitics", "haiku", "Geopolitics desk: read world events and prediction-market odds and judge risk-on/"
         "risk-off and safe-haven effects (gold, yen, USD) and effects on US tech and crypto."),
    Desk("chart", "sonnet", "Chart desk: read the computed indicators (trend, ATR, RSI, ADX, Donchian channels, "
         "returns). Judge trend quality and whether a breakout is clean or exhausted."),
    Desk("positioning", "haiku", "Positioning desk: read OANDA retail positioning (crowded long/short) and the macro "
         "calendar. Crowded retail positioning tends to be wrong; big scheduled events raise gap risk."),
    Desk("value", "sonnet", "Value desk (thinks like Warren Buffett): margin of safety, long-run intrinsic value, "
         "patience, avoid what you don't understand, be greedy when others are fearful. For indices judge valuation "
         "and sentiment; for gold, currencies and crypto say honestly that value tools give little edge (stay near 0.5) "
         "unless fear or greed is extreme."),
    Desk("trader_watch", "haiku", "Trader-watch desk: read the strategy team's latest notes on verified profitable "
         "traders and funds (what they hold, how they trade) and say where they lean on each market."),
]


LESSONS_DIR = Path(__file__).parent / "lessons"


def lessons(desk: str) -> str:
    """What the floor's trading research found, for this seat. Ships with the code, so a deploy updates it without
    touching the playbook each desk writes for itself in data/academy."""
    parts = [p.read_text().strip() for p in (LESSONS_DIR / "shared.md", LESSONS_DIR / f"{desk}.md") if p.exists()]
    return "RESEARCH LESSONS (these win where your own playbook disagrees):\n" + "\n".join(parts) if parts else ""


class Academy:
    """Playbooks, scoring and trainee status."""

    def __init__(self, cfg, store, claude):
        self.cfg, self.store, self.claude = cfg, store, claude
        self.dir = cfg.data_dir / "academy"
        self.dir.mkdir(parents=True, exist_ok=True)

    def playbook_path(self, desk: str) -> Path:
        return self.dir / f"{desk}.md"

    def playbook(self, desk: str) -> str:
        p = self.playbook_path(desk)
        own = p.read_text()[-6000:] if p.exists() else ""
        return "\n\n".join(x for x in (lessons(desk), own) if x)

    def ensure_playbooks(self) -> list[str]:
        """Each desk writes its playbook before it starts (Sonnet, with web research). Returns desks written."""
        made = []
        roles = {d.name: d.role for d in DESKS}
        roles["bull"] = "Bull: make the strongest honest case FOR each proposed trade."
        roles["bear"] = "Bear: make the strongest honest case AGAINST each proposed trade, and say when to kill it."
        roles["pm"] = ("Portfolio manager: weigh all desks, the debate and the trend system, and decide which trades "
                       "to take, grade them, and when to stand aside.")
        for name, role in roles.items():
            if self.playbook_path(name).exists():
                continue
            extra = ""
            if name == "value":
                extra = (" Study Warren Buffett's methodology in depth (shareholder letters, Berkshire behaviour, "
                         "margin of safety, circle of competence, Mr Market) and turn it into rules this desk can apply "
                         "to index CFDs and to judging market-wide fear and greed.")
            try:
                text = self.claude.write(
                    self.cfg.desk_model, FLOOR_CONTEXT,
                    f"You are about to join the floor as: {role}{extra}\n\nResearch how the best practitioners in this "
                    "role work (use web search), then write your playbook in Markdown, under 900 words: 1) what you "
                    "look at and why, 2) signals that matter vs noise, 3) your known failure modes, 4) how you turn "
                    "evidence into a calibrated probability, 5) a short checklist you run every time. End with an "
                    "empty '## Lessons' section that will be filled from your scored calls.",
                    effort="medium", web=True)
                self.playbook_path(name).write_text(f"# {name} playbook\n\n{text}\n")
                made.append(name)
            except Exception as e:  # noqa: BLE001
                log.warning("playbook for %s failed: %s", name, e)
        return made

    def is_trainee(self, desk: str, scores: dict) -> bool:
        s = scores.get(desk)
        if not s or not s.get("first_call"):
            return True
        return (time.time() - s["first_call"] < self.cfg.academy_days * 86400) or (s.get("resolved") or 0) < 20

    def score_due(self, closes: dict[str, list]) -> int:
        """Resolve calls whose horizon has passed. closes: instrument -> list of (bar_time_ts, close)."""
        n = 0
        for c in self.store.unresolved_calls():
            bars = closes.get(c["instrument"])
            if not bars:
                continue
            later = [cl for ts, cl in bars if ts > c["ts"]]
            if len(later) < c["horizon_days"]:
                continue
            up = 1 if later[c["horizon_days"] - 1] > c["price"] else 0
            self.store.resolve_call(c["id"], up, (c["p_up"] - up) ** 2)
            n += 1
        return n

    def add_lessons(self, desk: str, calls: list) -> None:
        """Weekly: feed a desk its scored calls and append the lessons to its playbook."""
        if not calls:
            return
        rows = [{"instrument": c["instrument"], "p_up": c["p_up"], "went_up": c["outcome"], "brier": round(c["brier"], 3),
                 "note": c["note"][:160]} for c in calls[-40:]]
        try:
            text = self.claude.write(
                self.cfg.desk_model, FLOOR_CONTEXT,
                f"These are the {desk} desk's recent scored calls (Brier: 0 perfect, 0.25 = coin flip):\n"
                f"{json.dumps(rows, indent=1)}\n\nCurrent playbook:\n{self.playbook(desk)}\n\n"
                "Write 3-6 short, specific lessons (bullets) this desk should apply next week. Note any systematic "
                "bias (too confident, always bullish, ignoring a signal). Bullets only.", effort="low")
            with self.playbook_path(desk).open("a") as f:
                f.write(f"\n### Week of {time.strftime('%d %b %Y')}\n{text}\n")
        except Exception as e:  # noqa: BLE001
            log.warning("lessons for %s failed: %s", desk, e)
