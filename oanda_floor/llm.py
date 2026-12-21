"""Model calls. Claude runs through the Claude Code CLI logged in on the server (`claude -p`), Grok through the
Grok Build CLI signed in to Jack's grok.com subscription (`grok -p`). No API keys.

Every call returns a dict that must contain the schema's required keys; anything else raises, and callers treat a
failed desk as "no view" rather than guessing.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time

from .config import Config

log = logging.getLogger(__name__)


class Budget:
    """Daily cap on model calls so a loop bug can't burn the plan."""

    def __init__(self, cfg: Config, store):
        self.cfg, self.store = cfg, store

    def take(self) -> bool:
        day = time.strftime("%Y-%m-%d")
        st = self.store.get("llm_budget", {"day": day, "n": 0})
        if st["day"] != day:
            st = {"day": day, "n": 0}
        if st["n"] >= self.cfg.max_llm_calls_per_day:
            return False
        st["n"] += 1
        self.store.set("llm_budget", st)
        return True


def extract_json(text: str) -> dict:
    """First JSON object in text (models sometimes wrap it in prose or code fences)."""
    text = text.strip()
    try:
        v = json.loads(text)
        if isinstance(v, dict):
            return v
    except ValueError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        return json.loads(m.group(1))
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    raise ValueError("no JSON object in model output")


def _check(data: dict, schema: dict) -> dict:
    missing = [k for k in schema.get("required", []) if k not in data]
    if missing:
        raise RuntimeError(f"missing fields {missing}")
    return data


class Claude:
    def __init__(self, cfg: Config, budget: Budget):
        self.cfg, self.budget = cfg, budget
        self.bin = shutil.which(cfg.claude_bin) or cfg.claude_bin

    def ask(self, model: str, system: str, prompt: str, schema: dict, effort: str = "low", web: bool = False) -> dict:
        if not self.budget.take():
            raise RuntimeError("daily model-call budget used up")
        cmd = [self.bin, "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(schema),
               "--system-prompt", system, "--model", model, "--effort", effort,
               "--tools", "WebSearch,WebFetch" if web else "",
               "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]
        if web:
            cmd += ["--allowedTools", "WebSearch,WebFetch"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.cfg.claude_timeout_s * (3 if web else 1),
                              cwd=str(self.cfg.data_dir), stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}")
        out = json.loads(proc.stdout)
        if out.get("is_error"):
            raise RuntimeError(f"claude error: {str(out.get('result'))[:300]}")
        data = out.get("structured_output")
        if data is None:
            data = extract_json(out.get("result", ""))
        return _check(data, schema)

    def write(self, model: str, system: str, prompt: str, effort: str = "low", web: bool = False) -> str:
        """Free-text answer (playbooks, briefs)."""
        if not self.budget.take():
            raise RuntimeError("daily model-call budget used up")
        cmd = [self.bin, "-p", prompt, "--output-format", "json", "--system-prompt", system, "--model", model,
               "--effort", effort, "--tools", "WebSearch,WebFetch" if web else "", "--strict-mcp-config",
               "--setting-sources", "", "--no-session-persistence"]
        if web:
            cmd += ["--allowedTools", "WebSearch,WebFetch"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.cfg.claude_timeout_s * (3 if web else 1),
                              cwd=str(self.cfg.data_dir), stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}")
        out = json.loads(proc.stdout)
        if out.get("is_error"):
            raise RuntimeError(f"claude error: {str(out.get('result'))[:300]}")
        return str(out.get("result", "")).strip()


class Grok:
    """Grok via its CLI, run headless in an empty working folder.

    GROK_EXTRA_ARGS lets the server owner restrict tools (e.g. '--tools web_search,web_fetch') without a code change.
    """

    def __init__(self, cfg: Config, budget: Budget):
        self.cfg, self.budget = cfg, budget
        self.workdir = cfg.data_dir / "grok-sandbox"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.extra = shlex.split(os.getenv("GROK_EXTRA_ARGS", "--tools web_search,web_fetch"))

    @property
    def available(self) -> bool:
        return bool(shutil.which(self.cfg.grok_bin) or os.path.exists(self.cfg.grok_bin))

    def _run(self, prompt: str) -> str:
        if not self.available:
            raise RuntimeError("grok CLI not found")
        if not self.budget.take():
            raise RuntimeError("daily model-call budget used up")
        cmd = ["timeout", str(self.cfg.grok_timeout_s), self.cfg.grok_bin, "-p", prompt, "-m", self.cfg.grok_model,
               "--output-format", "json", *self.extra]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.cfg.grok_timeout_s + 30,
                              cwd=str(self.workdir), stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise RuntimeError(f"grok exited {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}")
        raw = proc.stdout.strip()
        try:
            out = json.loads(raw)
        except ValueError:
            return raw
        if isinstance(out, dict):
            for k in ("result", "text", "content", "output", "response", "message"):
                if isinstance(out.get(k), str):
                    return out[k]
        if isinstance(out, list):  # stream of events: take the last text-looking item
            for item in reversed(out):
                if isinstance(item, dict):
                    for k in ("result", "text", "content"):
                        if isinstance(item.get(k), str):
                            return item[k]
        return raw

    def ask(self, system: str, prompt: str, schema: dict) -> dict:
        full = (f"{system}\n\n{prompt}\n\nReply with ONLY one JSON object matching this JSON schema, no prose:\n"
                f"{json.dumps(schema)}")
        return _check(extract_json(self._run(full)), schema)

    def write(self, system: str, prompt: str) -> str:
        return self._run(f"{system}\n\n{prompt}").strip()
