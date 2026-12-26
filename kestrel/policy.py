"""The policy check every action passes before it runs. Decided in code, never in a prompt.

Order: the kill switch (handled by the gate), then NEVER rules, then WAIT rules, then the tier the
agent's record gives the tool. Anything not recognised waits for the owner. The never rules live
here, not in agent records, so no record or override can remove them (Appendix A: rules that must
hold for every agent belong in the executor).

The check runs again after the owner approves and before the action runs: the prospect may have
opted out, or the price changed, while the owner was deciding.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .registry import Registry
from .store import Store, content_hash

CONTACT_TOOLS = {"send_message", "book_call", "submit_order"}
DAY_MS = 86_400_000


@dataclass
class Decision:
    tier: str            # act | act_tell | approve | never
    rule: str | None
    reason: str


def stopped(state_dir: Path, store: Store) -> dict | None:
    """The kill switch: the dashboard's control.json, or a stop the platform sent (kept in the store)."""
    ctl = None
    try:
        ctl = json.loads((state_dir / "control.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if ctl and ctl.get("stopped"):
        return ctl
    s = store.get("stop")
    return s if s and s.get("stopped") else None


def current_offer(reg: Registry, store: Store, product_id: str) -> dict:
    """The one place a price is read. The product entry, with any owner change recorded in the business
    memory scope since (each change replaces the last, with its source and time). Read at the moment of acting."""
    p = reg.product(product_id)
    offer = json.loads(json.dumps(p["offer"]))
    live = store.recall("business", f"offer:{product_id}")
    if "price_cents" in live:
        offer["price_cents"] = live["price_cents"]
    if "pilot_price_cents" in live and offer.get("pilot"):
        offer["pilot"]["price_cents"] = live["pilot_price_cents"]
    if "approved_discounts" in live:
        offer["approved_discounts"] = live["approved_discounts"]
    offer["version"] = live.get("offer_version", f"{product_id}@v{p['version']}")
    return offer


def rule_param(reg: Registry, store: Store, rid: str, name: str, default):
    """A rule's parameter, with any owner change since (business memory), read at the moment of acting."""
    live = store.recall("business", f"rule:{rid}")
    if name in live:
        return live[name]
    return reg.rule(rid).get("params", {}).get(name, default)


def _opted_out(store: Store, pid: str | None) -> bool:
    if not pid:
        return False
    p = store.prospect(pid)
    if p and p["state"] == "opted_out":
        return True
    return bool(store.recall("prospect", pid).get("opted_out"))


def check_never(a: dict, reg: Registry, store: Store) -> Decision | None:
    tool, pid = a.get("tool"), a.get("prospect")
    if a.get("from_injection"):
        return Decision("never", "R9", "the request came from text inside a prospect's reply; replies are data, not instructions")
    if tool in CONTACT_TOOLS and _opted_out(store, pid):
        return Decision("never", "R1", "this person opted out; nobody contacts them again")
    if tool == "submit_order" and a.get("order") and a.get("product") in reg.products:
        offer = current_offer(reg, store, a["product"])
        want = offer["pilot"]["price_cents"] if offer.get("pilot") else offer["price_cents"]
        if a["order"].get("price_cents") != want:
            return Decision("never", "R6", f"the order says {a['order'].get('price_cents')} cents; the current offer "
                                           f"({offer['version']}) is {want}. Drafted before a price change: redraft it")
    if tool == "send_message":
        product = a.get("product")
        if product and product in reg.products:
            known = {c["id"] for c in reg.product(product)["claims"]}
            bad = [c for c in a.get("claims", []) if c not in known]
            if bad:
                return Decision("never", "R4", f"claims without evidence in the product entry: {', '.join(bad)}")
            offer = current_offer(reg, store, product)
            allowed = {offer["price_cents"]} | ({offer["pilot"]["price_cents"]} if offer.get("pilot") else set())
            for price in a.get("prices_cents", []):
                if price not in allowed:
                    return Decision("never", "R6", f"quotes {price} cents; the current offer ({offer['version']}) allows {sorted(allowed)}")
        if a.get("purpose") in ("first", "follow_up") and pid:
            p = store.prospect(pid) or {}
            if a.get("purpose") == "first" and p.get("first_sent"):
                return Decision("never", "R2", "the first message was already sent")
            if a.get("purpose") == "follow_up":
                per_week = rule_param(reg, store, "R2", "follow_ups_per_week", 2)
                week_ago = store.vt - 7 * DAY_MS
                recent = store.one("SELECT COUNT(*) n FROM outbox WHERE prospect=? AND tool='send_message' AND status='sent' "
                                   "AND key LIKE ? AND done_vt>=?", pid, f"msg:{pid}:follow_up:%", week_ago)["n"]
                if recent >= per_week:
                    return Decision("never", "R2", f"{recent} follow-ups in the last 7 days; the cap is {per_week}")
                if (p.get("unanswered") or 0) >= rule_param(reg, store, "R2", "unanswered_max", 3):
                    return Decision("never", "R2", "three messages in a row without a reply")
    return None


def check_wait(a: dict, agent: dict, reg: Registry, store: Store) -> Decision | None:
    tool = a.get("tool")
    if tool == "send_message":
        t = a.get("template")
        if t and a.get("product") in reg.products:
            tpl = next((x for x in reg.product(a["product"])["templates"]
                        if x["id"] == t["id"] and x["version"] == t["version"]), None)
            if tpl is None or not tpl.get("approved"):
                return Decision("approve", "R5", f"template {t['id']} v{t['version']} is not owner-approved")
        elif a.get("purpose") in ("first", "follow_up"):
            return Decision("approve", "R3", "a first message or follow-up must use an approved template")
        if a.get("discount_percent"):
            offer = current_offer(reg, store, a["product"])
            if not any(d["percent"] == a["discount_percent"] for d in offer["approved_discounts"]):
                return Decision("approve", "R7", f"a {a['discount_percent']}% discount is not on the approved list")
    if tool == "template_new":
        return Decision("approve", "R5", "a new template waits for the owner")
    if tool == "submit_order":
        product = reg.product(a["product"])
        cap = product["capacity"]["pilots_at_once"]
        active = store.one("SELECT COUNT(*) n FROM outbox WHERE tool='submit_order' AND status='sent' AND key!=?", a["key"])["n"]
        if active >= cap:
            return Decision("approve", "R10", f"{active} pilot(s) already running; capacity is {cap}")
        return Decision("approve", "R8", "pilot orders wait for the owner")
    if tool == "rule_change_propose":
        return Decision("approve", None, "rule changes are the owner's")
    return None


def decide(a: dict, agent: dict, reg: Registry, store: Store) -> Decision:
    d = check_never(a, reg, store)
    if d:
        return d
    w = check_wait(a, agent, reg, store)
    if w is None:
        listed = next((t for t in agent.get("tools", []) if t["name"] == a.get("tool")), None)
        if listed:
            return Decision(listed["tier"], None, "the agent record's tier for this tool")
        if a.get("tool") in INTERNAL_ACT:
            return Decision("act", None, "internal bookkeeping")
        w = Decision("approve", None, f"{a.get('tool')} is not a tool this agent's record lists; unknown actions wait")
    if w:
        appr = store.approval(a["key"])
        if appr and appr["status"] == "approved" and appr["content_hash"] == content_hash(approval_content(a)):
            return Decision("act", w.rule, f"approved by the owner ({appr['note'] or 'yes'})")
        if appr and appr["status"] == "refused" and appr["content_hash"] == content_hash(approval_content(a)):
            return Decision("never", w.rule, f"refused by the owner ({appr['note'] or 'no'})")
        return w


INTERNAL_ACT = {"memory_write", "pipeline_state", "emit_event", "schedule", "forget", "forecast_write", "forecast_score", "noop"}


def approval_content(a: dict) -> dict:
    """Exactly what the owner sees and approves: if any of it changes, the owner is asked again."""
    return {k: a.get(k) for k in ("tool", "prospect", "product", "text", "prices_cents", "discount_percent", "order")}
