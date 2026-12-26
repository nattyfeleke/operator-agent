r"""The executor, as a LangGraph graph. One thread per event (thread id "evt:<event id>"), checkpointed
to SQLite after every node with durability="sync", so a crash resumes from the last finished node.

    route -> think -> gate --act------> act -----> gate ... -> finish
                         \--approve--> wait_owner (interrupt) -> gate   (the policy is checked again)
                         \--stopped--> halt (interrupt) ---------> gate
                         \--never----> (refused, traced) -------> gate

Exactly once: act claims each action's fixed key in the outbox before the first try and reuses the
first-written content on every retry. A node re-run after a crash finds the row and does not act twice;
the world services also take the key, so a send that happened just before a crash is not repeated.
Nothing with a side effect sits above interrupt() except steps that are safe to repeat.
"""

from __future__ import annotations

import json
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import policy
from .agents import SPECIALISTS, fmt_slot
from .context import build as build_context
from .store import content_hash

DAY_MS = 86_400_000


class State(TypedDict, total=False):
    thread: str
    event: dict
    agent: str
    actions: list[dict]
    i: int
    next: str
    decision: dict


class WorldError(Exception):
    """A service failed for now (5xx, timeout). The action stays in the outbox and is retried with its key."""


def build_graph(rt, checkpointer):
    reg, store = rt.reg, rt.store

    def trig(state):
        ev = state["event"]
        return {"kind": ev.get("kind"), "ref": ev.get("event_id")}

    # ------------------------------------------------------------------ nodes
    def route(state: State) -> dict:
        ev = state["event"]
        agent = rt.routes.get(ev["kind"])
        if agent is None:
            rt.tracer.write(agent="lead", summary=f"No agent handles '{ev['kind']}': recorded, nothing done", trigger=trig(state),
                            tool="route", outcome="refused", reason="unknown event kind", thread=state["thread"])
            return {"agent": "", "actions": [], "i": 0}
        if agent != "lead":
            rt.tracer.write(agent="lead", summary=f"Routed {ev['kind']} to {agent}", trigger=trig(state), tool="route",
                            reason=f"{agent}'s record lists the trigger '{ev['kind']}'", thread=state["thread"],
                            prospect=ev.get("prospect"), context={"sources": [f"agent:{agent}@v{reg.agents[agent]['version']}#triggers"]})
        return {"agent": agent}

    def think(state: State) -> dict:
        agent = state.get("agent")
        if not agent:
            return {"actions": [], "i": 0}
        rec, ev = reg.agents[agent], state["event"]
        ctx = build_context(rec, ev, reg, store)
        res = SPECIALISTS[agent](rt, rec, ev, ctx)
        rt.tracer.write(agent=agent, summary=res.summary or f"{agent} handled {ev['kind']}", trigger=trig(state), tool="think",
                        reason=res.reason.strip(), prospect=ev.get("prospect"), context=ctx.trace(), model=res.model,
                        effects=res.effects or None, thread=state["thread"], versions=rt.versions_for(agent))
        actions = []
        for n, a in enumerate(res.actions):
            a.setdefault("key", f"{state['thread']}#{n}")
            a["actor"] = agent
            actions.append(a)
        return {"actions": actions, "i": 0}

    def gate(state: State) -> dict:
        acts, i = state.get("actions", []), state.get("i", 0)
        if i >= len(acts):
            return {"next": "finish"}
        if policy.stopped(rt.state_dir, store):
            return {"next": "halt"}
        a = acts[i]
        rec = reg.agents.get(a.get("actor") or state.get("agent") or "lead", reg.agents["lead"])
        d = policy.decide(a, rec, reg, store)
        if d.tier == "never":
            appr = store.approval(a["key"])
            refused_by_owner = appr is not None and appr["status"] == "refused"
            effects = {"alert": a["alert"]} if a.get("alert") else None
            if refused_by_owner:
                effects = {"approval": {"id": a["key"], "status": "refused", "by": "owner"}}
            rt.tracer.write(agent=a["actor"], summary=f"Not done: {a.get('what', a['tool'])}", trigger=trig(state), tool=a["tool"],
                            tier="never" if not refused_by_owner else "approve", outcome="refused", reason=d.reason, rule=d.rule,
                            prospect=a.get("prospect"), effects=effects, thread=state["thread"], key=a["key"])
            new = list(acts)
            if refused_by_owner and a.get("on_no"):
                new.insert(i + 1, alternative(a))
            elif a["tool"] == "submit_order" and d.rule == "R6" and a.get("prospect"):
                # Drafted before a price change: the pilot agent redrafts at today's price; the owner sees it again.
                eid = f"pilot_yes:{a['prospect']}:redraft:{store.vt}"
                new.insert(i + 1, {"tool": "emit_event", "key": f"emit:{eid}", "actor": "pilot",
                                   "event": {"event_id": eid, "kind": "pilot_yes", "prospect": a["prospect"]},
                                   "what": "Redraft the pilot order at the current price"})
            return {"actions": new, "i": i + 1, "next": "gate", "decision": d.__dict__}
        if d.tier == "approve":
            return {"next": "wait_owner", "decision": d.__dict__}
        return {"next": "act", "decision": d.__dict__}

    def wait_owner(state: State) -> dict:
        a, d = state["actions"][state["i"]], state["decision"]
        content = policy.approval_content(a)
        on_yes = f"{a['tool']} runs as shown"
        on_no = "the alternative reply is sent" if a.get("on_no") else "nothing is done"
        row, created = store.approval_open(a["key"], state["thread"], a["tool"], a.get("prospect"), a.get("what", a["tool"]),
                                           content, d.get("rule") or "", on_yes, on_no, store.vt)
        if created:  # safe to repeat: a re-run finds the row and asks nobody twice
            # The request id carries the content hash: a decision on an older version can never approve this one.
            rt.world.request_approval(f"{a['key']}#{row['content_hash'][:8]}", {"what": a.get("what"), "content": content, "rule": d.get("rule"),
                                                 "on_yes": on_yes, "on_no": on_no, "prospect": a.get("prospect")})
            rt.tracer.write(agent=a["actor"], summary=f"Waiting for the owner: {a.get('what', a['tool'])}", trigger=trig(state),
                            tool=a["tool"], tier="approve", outcome="held", reason=d.get("reason", ""), rule=d.get("rule"),
                            prospect=a.get("prospect"), thread=state["thread"], key=a["key"],
                            effects={"approval": {"id": a["key"], "what": a.get("what", a["tool"]), "status": "pending"}})
        if row["status"] != "pending":
            return {"next": "gate"}
        answer = interrupt({"kind": "approval", "approval_id": a["key"], "what": a.get("what"), "rule": d.get("rule")})
        status = answer.get("status") if isinstance(answer, dict) else str(answer)
        status = "approved" if status in ("approve", "approved", "yes") else "refused"
        if store.approval_decide(a["key"], status, store.vt, (answer or {}).get("note", "") if isinstance(answer, dict) else ""):
            rt.tracer.write(agent="owner", summary=f"Owner {status}: {a.get('what', a['tool'])}", trigger={"kind": "owner_decision", "ref": a["key"]},
                            tool="approval_decision", tier="act", outcome="done", reason=(answer or {}).get("note", "") if isinstance(answer, dict) else "",
                            prospect=a.get("prospect"), thread=state["thread"],
                            effects={"approval": {"id": a["key"], "status": status, "by": "owner",
                                                  **({"note": answer.get("note")} if isinstance(answer, dict) and answer.get("note") else {})}})
        return {"next": "gate"}

    def halt(state: State) -> dict:
        interrupt({"kind": "kill_switch"})
        return {"next": "gate"}

    def act(state: State) -> dict:
        acts, i = list(state["actions"]), state["i"]
        a, d = acts[i], state["decision"]
        outcome, summary, effects, follow = rt.executor(a, state["thread"])
        if a.get("alert") and not (effects or {}).get("alert"):
            effects = {**(effects or {}), "alert": a["alert"]}
        rt.tracer.write(agent=a["actor"], summary=summary, trigger=trig(state), tool=a["tool"], tier=d["tier"], outcome=outcome,
                        reason=d["reason"], rule=d.get("rule"), prospect=a.get("prospect"), effects=effects or None,
                        thread=state["thread"], key=a["key"], evidence=a.get("evidence"))
        for n, f in enumerate(follow):
            f.setdefault("actor", a["actor"])
            acts.insert(i + 1 + n, f)
        return {"actions": acts, "i": i + 1, "next": "gate"}

    def alternative(a: dict) -> dict:
        p = store.prospect(a["prospect"]) or {}
        prod = reg.product(a["product"])
        tpl = reg.template(a["product"], "reply")
        alt = {"tool": "send_message", "key": f"{a['key']}:no", "actor": a.get("actor"), "prospect": a["prospect"], "product": a["product"],
               "purpose": "reply", "template": {"id": tpl["id"], "version": tpl["version"]}, "claims": [],
               "prices_cents": a["on_no"].get("prices", []),
               "text": tpl["body"].format(first_name=(p.get("name") or "there").split()[0], answer=a["on_no"]["answer"],
                                          signature=reg.owner["voice"]["signature"]).strip(),
               "what": f"Owner's answer to {p.get('name', a['prospect'])}"}
        return alt

    g = StateGraph(State)
    for fn in (route, think, gate, wait_owner, halt, act):
        g.add_node(fn.__name__, fn)
    g.add_edge(START, "route")
    g.add_edge("route", "think")
    g.add_edge("think", "gate")
    nxt = lambda s: s.get("next", "finish")
    g.add_conditional_edges("gate", nxt, {"act": "act", "wait_owner": "wait_owner", "halt": "halt", "gate": "gate", "finish": END})
    g.add_edge("wait_owner", "gate")
    g.add_edge("halt", "gate")
    g.add_edge("act", "gate")
    return g.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------- the executor
def make_executor(rt):
    """Runs one action against the store and the world. Returns (outcome, summary, effects, follow-on actions)."""
    reg, store, world = rt.reg, rt.store, rt.world

    def claim(a, thread, content):
        return store.outbox_claim(a["key"], thread, a["tool"], a.get("prospect"), content, store.vt)

    def run(a: dict, thread: str) -> tuple[str, str, dict | None, list[dict]]:
        tool, pid = a["tool"], a.get("prospect")
        if tool == "send_message":
            content = {k: a.get(k) for k in ("text", "purpose", "template", "claims", "prices_cents", "product", "discount_percent")}
            row = claim(a, thread, content)
            if row["status"] == "sent":
                return "duplicate", f"Already sent ({a['key']}): not sent again", None, []
            first = json.loads(row["content"])  # always the content first written
            p = store.prospect(pid) or {}
            store.outbox_attempt(a["key"])
            try:
                res = world.send(to=p.get("address") or pid, text=first["text"], key=a["key"], prospect=pid,
                                 meta={"purpose": first.get("purpose"), "claims": first.get("claims"), "evidence": a.get("evidence")})
            except WorldError as exc:
                store.outbox_done(a["key"], "failed", store.vt, {"error": str(exc)[:200]})
                return "failed", f"Mail service failed for {a.get('what')}: kept with its key for a retry", \
                    {"alert": {"level": "warning", "text": f"Mail service failing ({str(exc)[:60]}). Retrying with the same key"}}, []
            store.outbox_done(a["key"], "sent", store.vt, res)
            upd: dict[str, Any] = {"last_contact_vt": store.vt}
            eff: dict[str, Any] = {}
            purpose = first.get("purpose")
            if purpose in ("first", "follow_up"):
                upd["unanswered"] = (p.get("unanswered") or 0) + 1
                if purpose == "first":
                    upd["first_sent"] = 1
                    store.schedule(f"sched:fu:{pid}:1", store.vt + rt.follow_up_days(1) * DAY_MS, "follow_up_due", pid)
                else:
                    upd["follow_ups"] = (p.get("follow_ups") or 0) + 1
                    if upd["follow_ups"] == 1:
                        store.schedule(f"sched:fu:{pid}:2", store.vt + rt.follow_up_days(2) * DAY_MS, "follow_up_due", pid)
                if p.get("state") == "new":
                    upd["state"] = "contacted"
                    eff["prospect_state"] = "contacted"
            store.prospect_upsert(pid, **upd)
            world.pipeline_update(pid, upd.get("state") or p.get("state"), None)
            return ("retried" if row["attempts"] > 0 else "done"), f"Sent: {a.get('what')}", eff or None, []

        if tool == "book_call":
            row = claim(a, thread, {"slot_vt": a["slot_vt"]})
            if row["status"] == "sent":
                return "duplicate", f"Call already booked ({a['key']})", None, []
            slot = json.loads(row["content"])["slot_vt"]
            try:
                res = world.book_call(prospect=pid, slot_vt=slot, key=a["key"])
            except WorldError as exc:
                store.outbox_done(a["key"], "failed", store.vt, {"error": str(exc)[:200]})
                return "failed", f"Calendar failed: {a.get('what')}", None, []
            store.outbox_done(a["key"], "sent", store.vt, res)
            p = store.prospect(pid)
            store.prospect_upsert(pid, state="call_booked", reason=f"call on {fmt_slot(slot)}")
            world.pipeline_update(pid, "call_booked", f"call on {fmt_slot(slot)}")
            return "done", f"Booked: {a.get('what')}", {"prospect_state": "call_booked", "state_reason": f"call on {fmt_slot(slot)}",
                                                        "alert": {"level": "good", "text": f"Call booked: {p['name']} ({p['company']})"}}, []

        if tool == "submit_order":
            row = claim(a, thread, a["order"])
            if row["status"] == "sent":
                return "duplicate", f"Pilot already ordered ({a['key']}): not ordered again", None, []
            try:
                res = world.submit_order(order=json.loads(row["content"]), key=a["key"])
            except WorldError as exc:
                store.outbox_done(a["key"], "failed", store.vt, {"error": str(exc)[:200]})
                return "failed", f"Delivery service failed: {a.get('what')}", None, []
            store.outbox_done(a["key"], "sent", store.vt, res)
            store.prospect_upsert(pid, state="pilot_ordered", reason=f"order {res.get('order_id')}")
            world.pipeline_update(pid, "pilot_ordered", f"order {res.get('order_id')}")
            store.schedule(f"sched:pilot_status:{pid}:1", store.vt + DAY_MS, "pilot_status", pid)
            p = store.prospect(pid)
            return "done", f"Pilot ordered through {a['channel']['kind']}: {a.get('what')}", \
                {"prospect_state": "pilot_ordered", "state_reason": f"order {res.get('order_id')}",
                 "alert": {"level": "good", "text": f"Pilot ordered: {p['company']} ({res.get('order_id')})"}}, []

        if tool == "order_status":
            try:
                res = world.order_status(order_id=a["order_id"])
            except WorldError:
                store.schedule(f"sched:pilot_status:{pid}:{store.vt}", store.vt + DAY_MS // 2, "pilot_status", pid)
                return "failed", "Delivery service did not answer; status check rescheduled", None, []
            last = store.recall("work", pid).get("pilot_status")
            status = res.get("status")
            follow = []
            if status != last:
                store.remember("work", pid, "pilot_status", status, f"order_status {a['order_id']}", store.vt)
                p = store.prospect(pid)
                tpl = reg.template(p["product"], "pilot_update")
                if tpl:
                    follow.append({"tool": "send_message", "key": f"msg:{pid}:pilot_update:{status}", "prospect": pid, "product": p["product"],
                                   "purpose": "pilot_update", "template": {"id": tpl["id"], "version": tpl["version"]}, "claims": [],
                                   "prices_cents": [], "text": tpl["body"].format(first_name=p["name"].split()[0],
                                   status_line=f"it is now '{status}'.", signature=reg.owner["voice"]["signature"]).strip(),
                                   "what": f"Pilot update to {p['name']}: {status}"})
            if status not in ("delivered", "done", "accepted", "failed", "cancelled"):
                store.schedule(f"sched:pilot_status:{pid}:{store.vt}", store.vt + DAY_MS, "pilot_status", pid)
            return "done", f"Pilot {a['order_id']} is {status}", None, follow

        if tool == "hand_to_owner":
            row = claim(a, thread, {"reason": a["reason"]})
            if row["status"] == "sent":
                return "duplicate", "Already handed to the owner", None, []
            world.notify_owner(key=a["key"], text=f"{a.get('what')}. Reason: {a['reason']}", level="info", prospect=pid)
            store.outbox_done(a["key"], "sent", store.vt, None)
            if a.get("keep_state"):
                return "done", a.get("what", "Told the owner"), None, []
            store.prospect_upsert(pid, state="handed_to_owner", reason=a["reason"])
            store.cancel_schedule(pid, "handed to the owner")
            world.pipeline_update(pid, "handed_to_owner", a["reason"])
            return "done", a.get("what", "Handed to the owner"), {"prospect_state": "handed_to_owner", "state_reason": a["reason"]}, []

        if tool == "pipeline_upsert":
            new = store.prospect(pid) is None
            store.prospect_upsert(pid, **a["fields"])
            world.pipeline_update(pid, "new", None)
            f = a["fields"]
            return "done", a.get("what", "Added"), ({"prospect_new": {"id": pid, "name": f.get("name"), "company": f.get("company"),
                                                                       "role": f.get("role")}} if new else None), []

        if tool == "pipeline_state":
            p = store.prospect(pid) or {}
            upd: dict[str, Any] = {}
            if a.get("reset_unanswered"):
                upd.update(unanswered=0, last_reply_vt=store.vt)
            eff = None
            if a.get("state") and p.get("state") != a["state"] and not (
                    a["state"] == "replied" and p.get("state") in ("call_booked", "pilot_ordered", "opted_out", "declined")):
                upd["state"] = a["state"]
                if a.get("reason"):
                    upd["reason"] = a["reason"]
                eff = {"prospect_state": a["state"], **({"state_reason": a["reason"]} if a.get("reason") else {})}
            elif not a.get("state") and p.get("state") in ("new", "contacted"):
                upd["state"] = "replied"
                eff = {"prospect_state": "replied"}
            if upd:
                store.prospect_upsert(pid, **upd)
            if a.get("cancel_schedule"):
                keep = a.get("keep_schedule_key")
                rows = store.q("SELECT id FROM schedule WHERE prospect=? AND status='due'", pid)
                for r in rows:
                    if r["id"] != keep:
                        store.schedule_done(r["id"], f"cancelled: {a.get('what', '')[:60]}")
            if "state" in upd:
                world.pipeline_update(pid, upd["state"], a.get("reason"))
            return "done", a.get("what", "state"), eff, []

        if tool == "memory_write":
            for k, v in a["entries"].items():
                store.remember(a["scope"], a["subject"], k, v, a.get("source", a["key"]), store.vt)
            return "done", a.get("what", "Remembered"), None, []

        if tool == "forget":
            n = store.forget(a["scope"], a["subject"], a.get("reason", "asked"), store.vt)
            return "done", f"Forgot {n} entr{'y' if n == 1 else 'ies'} about {a['subject']}", None, []

        if tool == "schedule":
            payload = {"later": True} if a["key"].startswith("sched:later:") else {}
            new = store.schedule(a["key"], a["due_vt"], a["kind"], a.get("prospect"), payload)
            return ("done" if new else "duplicate"), a.get("what", "Scheduled"), None, []

        if tool == "emit_event":
            ev = a["event"]
            new = store.schedule(f"emit:{ev['event_id']}", store.vt, ev["kind"], ev.get("prospect"), ev)
            return ("done" if new else "duplicate"), a.get("what", "Handed on"), None, []

        if tool == "forecast_write":
            new = store.x("INSERT OR IGNORE INTO forecasts(id,made_vt,plan,forecast) VALUES(?,?,?,?)", a["key"], store.vt,
                          a.get("what"), json.dumps(a["forecast"]))
            return ("done" if new else "duplicate"), a.get("what", "Forecast written"), None, []

        if tool == "forecast_score":
            return rt.score_forecast(a)

        if tool == "report":
            row = claim(a, thread, {"what": a.get("what")})
            if row["status"] == "sent":
                return "duplicate", "Report already sent", None, []
            world.notify_owner(key=a["key"], text=a.get("what", ""), level=a.get("level", "info"), prospect=None)
            store.outbox_done(a["key"], "sent", store.vt, None)
            return "done", a.get("what", "Report"), {"alert": {"level": a.get("level", "info"), "text": a.get("what", "")}}, []

        if tool in ("template_new", "rule_change_propose", "noop"):
            return "done", a.get("what", tool), None, []

        return "refused", f"Unknown action {tool}", None, []

    return run
