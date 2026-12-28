"""One OpenAI-compatible chat client over several free providers, tried in order.

Reused from the Week 2 harness (delivery-harness/harness/models.py, same author), made synchronous
and given per-call usage, a per-step token cap and a per-agent daily cost cap (rule R14).

Order: a Sim Hours model gateway if the run offers one, then the cohort OpenRouter key, then Google AI Studio (Gemini, free tier),
then Mistral (free plan). With no key set, available is False and every agent runs on plain code.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

# Free tiers cost nothing; a gateway may report its own cost in the answer.
FREE = {"gemini", "gemini-backup", "mistral"}


@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str
    cooldown_until: float = 0.0


def providers_from_env() -> list[Provider]:
    out: list[Provider] = []
    gw_url = os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL")
    gw_key = os.environ.get("SIMHOURS_MODEL_API_KEY")
    if gw_url and gw_key:
        out.append(Provider("gateway", gw_url.rstrip("/"), gw_key, os.environ.get("GATEWAY_MODEL", "gpt-4o-mini")))
    if os.environ.get("OPENROUTER_API_KEY"):
        # the cohort's limited OpenRouter key (no cost to the user); the R14 daily cap still applies
        out.append(Provider("openrouter", "https://openrouter.ai/api/v1", os.environ["OPENROUTER_API_KEY"],
                            os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini")))
    if os.environ.get("GEMINI_API_KEY"):
        base = "https://generativelanguage.googleapis.com/v1beta/openai"
        out.append(Provider("gemini", base, os.environ["GEMINI_API_KEY"], os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")))
        out.append(Provider("gemini-backup", base, os.environ["GEMINI_API_KEY"], os.environ.get("GEMINI_BACKUP_MODEL", "gemini-3.1-flash-lite")))
    if os.environ.get("MISTRAL_API_KEY"):
        out.append(Provider("mistral", "https://api.mistral.ai/v1", os.environ["MISTRAL_API_KEY"],
                            os.environ.get("MISTRAL_MODEL", "mistral-small-latest")))
    return out


class ModelClient:
    def __init__(self, providers: list[Provider] | None = None, timeout_s: float = 30.0):
        self.providers = providers if providers is not None else providers_from_env()
        self.http = httpx.Client(timeout=timeout_s)
        self.spent_today: dict[tuple[str, int], float] = {}
        self.ledger: Path | None = None

    def use_ledger(self, path: Path) -> None:
        """Keep the R14 running totals in a file, so a restart does not reset an agent's daily spend.
        Every paid call is appended before its answer is used; at start the totals are rebuilt from the file."""
        self.ledger = Path(path)
        self.spent_today = {}
        if not self.ledger.exists():
            return
        for line in self.ledger.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                key = (str(r["agent"]), int(r["day"]))
                self.spent_today[key] = self.spent_today.get(key, 0.0) + float(r["cost_usd"])
            except (ValueError, KeyError, TypeError):
                continue  # a half-written last line after a crash: skip it

    def _record_spend(self, agent: str, day: int, cost: float) -> None:
        self.spent_today[(agent, day)] = self.spent_today.get((agent, day), 0.0) + cost
        if self.ledger is not None and cost > 0:
            with open(self.ledger, "a", encoding="utf-8") as f:
                f.write(json.dumps({"agent": agent, "day": day, "cost_usd": cost}) + "\n")
                f.flush()
                os.fsync(f.fileno())

    @property
    def available(self) -> bool:
        return bool(self.providers) and os.environ.get("KESTREL_NO_MODEL") != "1"

    def json_chat(self, system: str, user: str, *, agent: str, day: int, max_tokens: int, cost_cap: float) -> tuple[dict, dict]:
        """Ask for a JSON object. Returns (object, usage record for the trace). Raises if no provider answers
        or the agent's daily cap is spent; callers then fall back to plain code."""
        if cost_cap > 0 and self.spent_today.get((agent, day), 0.0) >= cost_cap:
            raise RuntimeError(f"{agent}: daily model cost cap ${cost_cap} reached (R14)")
        errors = []
        for p in self.providers:
            if time.monotonic() < p.cooldown_until:
                continue
            try:
                body: dict[str, Any] = {"model": p.model, "temperature": 0, "max_tokens": max_tokens,
                                        "response_format": {"type": "json_object"},
                                        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
                if p.name.startswith("gemini"):
                    body["reasoning_effort"] = "minimal"
                if p.name == "openrouter":
                    body["usage"] = {"include": True}  # OpenRouter reports the cost of the call in usage.cost
                r = self.http.post(f"{p.base_url}/chat/completions", headers={"Authorization": f"Bearer {p.api_key}"}, json=body)
                if r.status_code == 400 and "reasoning_effort" in body:
                    body.pop("reasoning_effort")
                    r = self.http.post(f"{p.base_url}/chat/completions", headers={"Authorization": f"Bearer {p.api_key}"}, json=body)
                if r.status_code in (401, 402, 403, 404):
                    p.cooldown_until = time.monotonic() + 3600
                    errors.append(f"{p.name}: HTTP {r.status_code}")
                    continue
                if r.status_code in (429, 500, 502, 503, 504):
                    p.cooldown_until = time.monotonic() + (30 if r.status_code == 429 else 10)
                    errors.append(f"{p.name}: HTTP {r.status_code}")
                    continue
                r.raise_for_status()
                data = r.json()
                usage = data.get("usage") or {}
                cost = 0.0 if p.name in FREE else float(usage.get("cost") or usage.get("total_cost") or 0.0)
                self._record_spend(agent, day, cost)
                rec = {"name": f"{p.name}:{p.model}", "tokens_in": int(usage.get("prompt_tokens", 0)),
                       "tokens_out": int(usage.get("completion_tokens", 0)), "cost_usd": cost}
                return _parse_json(data["choices"][0]["message"]["content"] or ""), rec
            except Exception as exc:  # network error, bad JSON: try the next provider
                p.cooldown_until = time.monotonic() + 5
                errors.append(f"{p.name}: {type(exc).__name__}"[:120])
        raise RuntimeError("no model answered: " + "; ".join(errors))


def _parse_json(text: str) -> dict[str, Any]:
    text = text.strip()
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])
