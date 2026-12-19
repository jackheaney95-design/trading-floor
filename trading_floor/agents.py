"""The trading floor: specialist AI analysts debate, a risk manager objects, a head trader decides.

The AI never touches money directly. It returns a structured decision; risk.py and broker.py decide
whether and how it is executed.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass

from .config import Config

log = logging.getLogger(__name__)

STANCE_SCHEMA = {
    "type": "object",
    "properties": {
        "view": {"type": "string", "enum": ["bullish", "bearish", "neutral"]},
        "confidence": {"type": "number"},
        "argument": {"type": "string"},
    },
    "required": ["view", "confidence", "argument"],
    "additionalProperties": False,
}

RISK_SCHEMA = {
    "type": "object",
    "properties": {
        "objections": {"type": "string"},
        "max_size_pct": {"type": "number"},
        "veto": {"type": "boolean"},
    },
    "required": ["objections", "max_size_pct", "veto"],
    "additionalProperties": False,
}

DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["buy", "sell", "hold"]},
        "size_pct": {"type": "number"},
        "limit_offset_pct": {"type": "number"},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["action", "size_pct", "limit_offset_pct", "confidence", "reason"],
    "additionalProperties": False,
}

FLOOR_RULES = (
    "You work on a small automated crypto trading desk in Australia trading spot on Kraken in AUD. "
    "The account is small (a few hundred dollars). Fees are {maker}% per limit order and {taker}% per market order. "
    "Entries are limit orders but a stop-loss exits at market, so plan on a round trip costing about {rt}% "
    "({best}% only if the exit is also a limit order). Most of the time the right answer is to do nothing: only argue for a trade "
    "when the expected move clearly exceeds fees. Be concise, concrete and honest about uncertainty. "
    "Never invent data you were not given."
)

ANALYSTS = {
    "Trend Analyst": (
        "You read trend and momentum: EMAs, crossovers, multi-timeframe price change, volatility. "
        "You argue for trading with the prevailing trend."
    ),
    "Contrarian": (
        "You are the desk's devil's advocate. You look for overextension, mean reversion, exhaustion and "
        "reasons the obvious trade is wrong. You argue against the crowd when the data supports it."
    ),
    "Market Mood Analyst": (
        "You read market sentiment: the crypto Fear & Greed index, 24h range, volume surges, and how this coin "
        "is moving relative to the other coin on the desk."
    ),
}

RISK_MANAGER = (
    "You are the desk's Risk Manager. You protect capital first. You review the analysts' debate and the "
    "portfolio, raise objections, cap position size as a percentage of equity, and veto trades that are "
    "poorly justified, too correlated with existing holdings, or unlikely to beat fees."
)

HEAD_TRADER = (
    "You are the Head Trader and make the final call after hearing the analysts and the Risk Manager. "
    "Choose buy, sell or hold. size_pct is the percent of total equity to commit (buy) or of the holding to sell "
    "(sell). limit_offset_pct sets the limit price relative to the current price (e.g. -0.2 means buy 0.2% below). "
    "confidence is 0 to 1. Respect the Risk Manager's size cap; if they vetoed, you need an exceptional reason to "
    "override and should usually hold."
)


@dataclass
class Decision:
    action: str
    size_pct: float
    limit_offset_pct: float
    confidence: float
    reason: str

    @classmethod
    def hold(cls, reason: str) -> "Decision":
        return cls("hold", 0, 0, 0, reason)


class ClaudeCodeLLM:
    """Runs each agent turn through the Claude Code CLI that is logged in on this machine (`claude -p`).

    No API key needed: usage counts against the Claude plan Claude Code is signed in with.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.bin = shutil.which(cfg.claude_bin) or cfg.claude_bin
        self.usage = {"calls": 0, "cost_usd_equiv": 0.0}

    def ask(self, model: str, effort: str, system: str, prompt: str, schema: dict) -> dict:
        cmd = [
            self.bin, "-p", prompt,
            "--output-format", "json",
            "--json-schema", json.dumps(schema),
            "--system-prompt", system,
            "--model", model,
            "--effort", effort,
            "--tools", "",               # pure reasoning: no shell, files or web
            "--strict-mcp-config",       # don't load the server's MCP connectors
            "--setting-sources", "",     # ignore CLAUDE.md/settings on the box
            "--no-session-persistence",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.cfg.claude_timeout_s,
                              cwd=str(self.cfg.data_dir), stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout)[-400:]}")
        out = json.loads(proc.stdout)
        self.usage["calls"] += 1
        self.usage["cost_usd_equiv"] += float(out.get("total_cost_usd") or 0)
        if out.get("is_error"):
            raise RuntimeError(f"claude error: {str(out.get('result'))[:400]}")
        data = out.get("structured_output")
        if data is None:
            data = json.loads(out["result"])
        missing = [k for k in schema["required"] if k not in data]
        if missing:
            raise RuntimeError(f"missing fields {missing}")
        return data


def make_llm(cfg: Config):
    return ClaudeCodeLLM(cfg) if cfg.llm_backend == "claude_code" else LLM(cfg)


class LLM:
    """Anthropic API backend (needs ANTHROPIC_API_KEY). Used when LLM_BACKEND=api."""

    def __init__(self, cfg: Config):
        import anthropic

        self.cfg = cfg
        self.client = anthropic.Anthropic(api_key=cfg.anthropic_api_key)
        self.usage = {"input_tokens": 0, "output_tokens": 0}

    def ask(self, model: str, effort: str, system: str, prompt: str, schema: dict) -> dict:
        kwargs = dict(
            model=model,
            max_tokens=4000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        )
        if model.startswith(("claude-opus-5", "claude-sonnet-5-5", "claude-fable")):
            resp = self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
            )
        else:
            resp = self.client.messages.create(**kwargs)
        self.usage["input_tokens"] += resp.usage.input_tokens
        self.usage["output_tokens"] += resp.usage.output_tokens
        if resp.stop_reason in ("refusal", "max_tokens"):
            raise RuntimeError(f"model stopped with {resp.stop_reason}")
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text)


def _fmt(d: dict) -> str:
    return json.dumps(d, indent=1, default=str)


def run_debate(cfg: Config, llm: LLM, pair: str, market: dict, portfolio: dict) -> tuple[Decision, list[dict]]:
    """One full round: opening stances, rebuttals, risk review, final decision."""
    rules = FLOOR_RULES.format(maker=cfg.maker_fee_pct, taker=cfg.taker_fee_pct,
                               rt=round(cfg.round_trip_fee_pct, 2), best=round(2 * cfg.maker_fee_pct, 2))
    briefing = (
        f"PAIR: {pair}\n\nMARKET DATA (hourly candles, computed indicators):\n{_fmt(market)}\n\n"
        f"PORTFOLIO (AUD):\n{_fmt(portfolio)}\n\n"
        f"Automatic exits already in place: a stop-loss order resting on the exchange at -{cfg.stop_loss_pct}% "
        f"(sells at market), and a take-profit limit sell once the price reaches +{cfg.take_profit_pct}%."
    )
    transcript: list[dict] = []

    # Round 1: opening stances
    openings = {}
    for name, role in ANALYSTS.items():
        try:
            s = llm.ask(cfg.analyst_model, cfg.analyst_effort, f"{rules}\n\nYou are the {name}. {role}",
                        briefing + "\n\nGive your opening view on this pair right now.", STANCE_SCHEMA)
        except Exception as e:  # noqa: BLE001
            log.warning("%s failed: %s", name, e)
            continue
        openings[name] = s
        transcript.append({"round": "opening", "speaker": name, **s})
    if not openings:
        return Decision.hold("no analysts available"), transcript

    # Round 2: rebuttals, each analyst sees the others
    for name, role in ANALYSTS.items():
        if name not in openings:
            continue
        others = "\n".join(f"- {n}: {o['view']} ({o['confidence']:.2f}) {o['argument']}"
                           for n, o in openings.items() if n != name)
        try:
            s = llm.ask(cfg.analyst_model, cfg.analyst_effort, f"{rules}\n\nYou are the {name}. {role}",
                        briefing + f"\n\nYour opening: {openings[name]['argument']}\n\nYour colleagues said:\n{others}\n\n"
                        "Rebut or concede. Update your view if their points are stronger.", STANCE_SCHEMA)
        except Exception as e:  # noqa: BLE001
            log.warning("%s rebuttal failed: %s", name, e)
            continue
        transcript.append({"round": "rebuttal", "speaker": name, **s})

    debate_text = "\n".join(f"[{t['round']}] {t['speaker']}: {t['view']} ({t['confidence']:.2f}) {t['argument']}"
                            for t in transcript)

    # Risk review
    try:
        risk = llm.ask(cfg.head_trader_model, cfg.analyst_effort, f"{rules}\n\n{RISK_MANAGER}",
                       briefing + f"\n\nTHE DEBATE:\n{debate_text}\n\n"
                       f"Hard limits enforced in code: max {cfg.max_position_pct}% of equity per coin, "
                       f"{cfg.max_trades_per_day} trades/day. Give your review.", RISK_SCHEMA)
    except Exception as e:  # noqa: BLE001
        log.warning("Risk manager failed: %s", e)
        return Decision.hold("risk manager unavailable"), transcript
    transcript.append({"round": "risk", "speaker": "Risk Manager", **risk})

    # Final call
    try:
        d = llm.ask(cfg.head_trader_model, cfg.head_trader_effort, f"{rules}\n\n{HEAD_TRADER}",
                    briefing + f"\n\nTHE DEBATE:\n{debate_text}\n\nRISK MANAGER: veto={risk['veto']}, "
                    f"max_size_pct={risk['max_size_pct']}, objections: {risk['objections']}\n\nMake the call.",
                    DECISION_SCHEMA)
    except Exception as e:  # noqa: BLE001
        log.warning("Head trader failed: %s", e)
        return Decision.hold("head trader unavailable"), transcript
    transcript.append({"round": "decision", "speaker": "Head Trader", **d})

    decision = Decision(d["action"], float(d["size_pct"]), float(d["limit_offset_pct"]),
                        float(d["confidence"]), d["reason"])
    # The risk manager's cap and veto are binding on buys.
    if decision.action == "buy":
        if risk["veto"]:
            decision = Decision.hold(f"risk manager veto: {risk['objections']}")
        else:
            decision.size_pct = min(decision.size_pct, float(risk["max_size_pct"]))
    return decision, transcript
