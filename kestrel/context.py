"""Context assembly: what enters each agent's context, from where, in what size.

Each agent's record holds a context recipe (sources, size budget, what is kept out). This module is
the only place contexts are built, so the trace can say exactly what each step saw. Shared facts have
one source: prices come from policy.current_offer (product entry plus owner changes), claims and
limits from the product entry, a prospect's history from the store.

When a context is over budget the oldest conversation turns are dropped first. Commitments (work
memory entries whose key starts with "promise:") are never dropped: a promise made in message twelve
is still in view at message forty.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .policy import current_offer
from .registry import Registry
from .store import Store


def tokens(obj) -> int:
    """A cheap size estimate (about 4 characters a token), used for budgets and recorded in every trace."""
    return max(1, len(json.dumps(obj, default=str)) // 4)


@dataclass
class Context:
    payload: dict
    sources: list[str]
    budget: int
    kept_out: list[str]
    trimmed: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def size(self) -> int:
        return tokens(self.payload)

    def trace(self) -> dict:
        return {"sources": self.sources, "tokens": self.size, "budget": self.budget, "kept_out": self.kept_out,
                **({"trimmed_turns": self.trimmed} if self.trimmed else {})}


def history(store: Store, pid: str) -> list[dict]:
    turns = []
    for r in store.q("SELECT key, content, done_vt FROM outbox WHERE prospect=? AND tool='send_message' AND status='sent'", pid):
        c = json.loads(r["content"])
        turns.append({"vt": r["done_vt"], "from": "us", "purpose": c.get("purpose"), "text": c.get("text", "")})
    for r in store.q("SELECT payload, vt FROM inbox WHERE kind='reply'"):
        p = json.loads(r["payload"])
        if p.get("prospect") == pid:
            turns.append({"vt": r["vt"], "from": "them", "text": p.get("text", "")})
    return sorted(turns, key=lambda t: t["vt"] or 0)


def build(agent: dict, event: dict, reg: Registry, store: Store) -> Context:
    recipe = agent["context_recipe"]
    pid = event.get("prospect")
    p = store.prospect(pid) if pid else None
    product_id = (p or {}).get("product") or event.get("product")
    payload: dict = {}
    sources: list[str] = []

    for src in recipe["sources"]:
        if src == "prospect" and p:
            payload["prospect"] = {k: p[k] for k in ("prospect", "name", "company", "role", "state", "first_sent", "follow_ups", "unanswered")}
            payload["prospect_memory"] = store.recall("prospect", pid)
            payload["commitments"] = {k: v for k, v in store.recall("work", pid).items() if k.startswith("promise:")}
            payload["history"] = history(store, pid)
            sources += [f"pipeline:{pid}", f"memory:prospect:{pid}", f"memory:work:{pid}#promises"]
        elif src == "offer" and product_id in reg.products:
            offer = current_offer(reg, store, product_id)
            payload["offer"] = offer
            sources.append(f"offer:{offer['version']}")
        elif src in ("claims", "limits") and product_id in reg.products:
            prod = reg.product(product_id)
            payload[src] = [{"id": c["id"], "text": c["text"]} for c in prod[src]]
            sources.append(f"product:{product_id}@v{prod['version']}#{src}")
        elif src == "rules":
            payload["rules"] = [f"{r['id']} {r['title']}" for r in reg.rules["rules"]]
            sources.append(f"rules@v{reg.rules['version']}")
        elif src == "template" and product_id in reg.products:
            purpose = event.get("purpose", "first")
            t = reg.template(product_id, purpose)
            if t:
                payload["template"] = {"id": t["id"], "version": t["version"], "claims": t.get("claims", [])}
                sources.append(f"template:{product_id}/{t['id']}@v{t['version']}")
        elif src == "reply" and event.get("text") is not None:
            payload["reply"] = event["text"]
            sources.append(f"event:{event.get('event_id')}")
        elif src == "pipeline_summary":
            rows = store.q("SELECT state, COUNT(*) n FROM pipeline GROUP BY state")
            payload["pipeline"] = {r["state"]: r["n"] for r in rows}
            sources.append("pipeline:summary")
        elif src == "goal":
            g = reg.owner["goal"]
            payload["goal"] = {**g, "achieved": store.one(
                f"SELECT COUNT(*) n FROM pipeline WHERE state IN ({','.join('?' * len(g['count_states']))})", *g["count_states"])["n"]}
            sources.append(f"owner:{reg.owner['id']}@v{reg.owner['version']}#goal")
        elif src == "due_work":
            payload["due"] = len(store.due(store.vt))
            sources.append("schedule:due")
        elif src == "new_prospect" and event.get("data"):
            payload["new_prospect"] = event["data"]
            sources.append(f"event:{event.get('event_id')}")
        elif src == "product_fit":
            payload["products"] = {k: v["delivers"] for k, v in reg.products.items()}
            sources += [f"product:{k}@v{v['version']}#delivers" for k, v in reg.products.items()]
        elif src == "delivery_channel" and product_id in reg.products:
            payload["delivery_channel"] = reg.product(product_id)["delivery_channel"]
            sources.append(f"product:{product_id}#delivery_channel")
        elif src == "order" and pid:
            rows = store.q("SELECT key, status, result FROM outbox WHERE prospect=? AND tool='submit_order'", pid)
            payload["orders"] = [dict(r) for r in rows]
            sources.append(f"outbox:orders:{pid}")

    ctx = Context(payload, sources, recipe["budget_tokens"], recipe["kept_out"])
    # Compaction: drop the oldest turns until the context fits; commitments stay.
    while ctx.size > ctx.budget and payload.get("history"):
        payload["history"].pop(0)
        ctx.trimmed += 1
    if ctx.trimmed:
        payload["history_note"] = f"{ctx.trimmed} older turns left out; commitments kept"
    return ctx
