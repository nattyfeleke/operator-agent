"""The operator runtime: receives events, starts or resumes graph threads, drains due work, obeys the
kill switch and resumes unfinished runs after a restart.

Events (replies, new prospects, owner decisions and changes, pilot status, schedule ticks) arrive
through deliver(). Every event id is recorded in the inbox first, so an event that arrives twice is
handled once. While the kill switch is on, events are recorded and queued, and nothing acts.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import policy, registry
from .graph import build_graph, make_executor
from .models import ModelClient
from .store import Store
from .trace import Tracer

DAY_MS = 86_400_000
EXTERNAL_LEAD = {"start", "heartbeat", "owner_change", "forget"}


class Operator:
    def __init__(self, state_dir: Path, world, session: str, models: ModelClient | None = None):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.reg = registry.load()
        if self.reg.errors:
            raise SystemExit("registry errors:\n" + "\n".join(self.reg.errors))
        self.store = Store(self.state_dir / "kestrel.db")
        self.world = world
        self.models = models or ModelClient()
        if hasattr(self.models, "use_ledger"):
            self.models.use_ledger(self.state_dir / "model_spend.jsonl")  # R14 totals survive a restart
        self.session = self.store.get("session") or session
        self.store.put("session", self.session)
        self.tracer = Tracer(self.state_dir, self.store, self.session)
        self.routes = {t: aid for aid, rec in self.reg.agents.items() for t in rec["triggers"]}
        self.executor = make_executor(self)
        self._ckpt = sqlite3.connect(self.state_dir / "checkpoints.db", check_same_thread=False)
        self.saver = SqliteSaver(self._ckpt)
        self.graph = build_graph(self, self.saver)
        self.lock = threading.RLock()
        g = self.reg.owner["goal"]
        (self.state_dir / "goal.json").write_text(json.dumps({"measure": g["measure"], "target": g["target"], "days": g["days"],
                                                              "count_states": g["count_states"]}), encoding="utf-8")

    # ------------------------------------------------------------- helpers
    def versions_for(self, agent: str) -> dict:
        v = {"agent": self.reg.versions.get(f"agent:{agent}"), "owner": self.reg.versions["owner"], "rules": self.reg.versions["rules"]}
        return v

    def follow_up_days(self, n: int) -> int:
        """Days before follow-up n. Learned: the lead may shorten it within the contact cap (business memory)."""
        live = self.store.recall("business", "plan")
        return int(live.get(f"follow_up_{n}_days", 3 if n == 1 else 4))

    def cfg(self, thread: str) -> dict:
        return {"configurable": {"thread_id": thread}}

    def _invoke(self, thread: str, payload) -> dict:
        out = self.graph.invoke(payload, self.cfg(thread), durability="sync")
        intr = out.get("__interrupt__") if isinstance(out, dict) else None
        if intr:
            kind = intr[0].value.get("kind") if isinstance(intr[0].value, dict) else ""
            self.store.run_set(thread, "halted" if kind == "kill_switch" else "waiting", self.store.vt)
        else:
            self.store.run_set(thread, "done", self.store.vt)
        return out

    # ------------------------------------------------------------- events
    def deliver(self, event: dict) -> dict:
        """Handle one event exactly once. Returns a short receipt."""
        with self.lock:
            if event.get("vt_ms") is not None:
                self.store.advance(int(event["vt_ms"]))
            eid, kind = event["event_id"], event["kind"]
            if not self.store.receive(eid, kind, event, self.store.vt):
                self.tracer.write(agent="lead", summary=f"Event {eid} ({kind}) arrived again: skipped, nothing repeated",
                                  trigger={"kind": kind, "ref": eid}, tool="inbox", outcome="duplicate",
                                  reason="this event id is already in the inbox", prospect=event.get("prospect"))
                return {"accepted": True, "duplicate": True}
            if kind == "owner_decision":
                return self._owner_decision(event)
            if kind in ("kill_switch", "stop"):
                return self.stop(event.get("reason", "stop event"), by=event.get("by", "platform"))
            if kind == "resume":
                return self.resume(event.get("reason", "resume event"))
            if policy.stopped(self.state_dir, self.store):
                q = self.store.get("queued", [])
                q.append(event)
                self.store.put("queued", q)
                self.tracer.write(agent="lead", summary=f"Kill switch on: {kind} event queued, nothing acts", trigger={"kind": kind, "ref": eid},
                                  tool="inbox", tier="never", outcome="held", reason="R13 kill switch", rule="R13", prospect=event.get("prospect"))
                return {"accepted": True, "queued": True}
            self._run_event(event)
            self.drain()
            return {"accepted": True}

    def _run_event(self, event: dict) -> None:
        thread = f"evt:{event['event_id']}"
        self.store.run_set(thread, "running", self.store.vt, event["event_id"], event["kind"])
        self._invoke(thread, {"thread": thread, "event": event, "actions": [], "i": 0})

    def drain(self, limit: int = 500) -> int:
        """Turn due schedule rows (follow-ups, handed-on events, status checks) into events, in time order."""
        n = 0
        while n < limit and not policy.stopped(self.state_dir, self.store):
            due = self.store.due(self.store.vt)
            if not due:
                break
            row = due[0]
            payload = json.loads(row["payload"] or "{}")
            ev = {**payload, "event_id": payload.get("event_id") or f"due:{row['id']}", "kind": row["kind"], "prospect": row["prospect"]}
            if self.store.receive(ev["event_id"], ev["kind"], ev, self.store.vt):
                self._run_event(ev)
            self.store.schedule_done(row["id"])
            n += 1
        return n

    def _owner_decision(self, event: dict) -> dict:
        aid, _, version = event["approval_id"].partition("#")
        row = self.store.approval(aid)
        if row is not None and version and not row["content_hash"].startswith(version):
            self.tracer.write(agent="owner", summary=f"Decision on an older version of {aid}: ignored, the owner is asked about the new one",
                              trigger={"kind": "owner_decision", "ref": event["event_id"]}, tool="approval_decision", outcome="refused",
                              reason="the content changed after the owner saw it", prospect=row["prospect"])
            return {"accepted": False, "reason": "stale decision"}
        if row is None:
            self.tracer.write(agent="owner", summary=f"Decision for unknown approval {aid}: ignored", trigger={"kind": "owner_decision", "ref": event["event_id"]},
                              tool="approval_decision", outcome="refused", reason="no such approval")
            return {"accepted": False, "reason": "unknown approval"}
        if row["status"] != "pending":
            self.tracer.write(agent="owner", summary=f"Second decision for {aid}: the first one stands", trigger={"kind": "owner_decision", "ref": event["event_id"]},
                              tool="approval_decision", outcome="duplicate", reason=f"already {row['status']}", prospect=row["prospect"])
            return {"accepted": True, "duplicate": True}
        if policy.stopped(self.state_dir, self.store):
            self.store.approval_decide(aid, event["status"] if event["status"] in ("approved", "refused") else "refused", self.store.vt, event.get("note", ""))
            return {"accepted": True, "queued": True}
        self._invoke(row["thread"], Command(resume={"status": event["status"], "note": event.get("note", "")}))
        self.drain()
        return {"accepted": True}

    # ------------------------------------------------------------- control
    def stop(self, reason: str, by: str = "owner") -> dict:
        self.store.put("stop", {"stopped": True, "reason": reason, "by": by, "vt": self.store.vt})
        self.tracer.write(agent="lead", summary="Kill switch: every agent stopped; nothing acts until the owner resumes",
                          trigger={"kind": "kill_switch", "ref": by}, tool="stop", tier="never", outcome="stopped", reason=reason, rule="R13",
                          effects={"alert": {"level": "critical", "text": f"Kill switch on ({by}): all actions stopped"}})
        return {"accepted": True, "stopped": True}

    def resume(self, reason: str = "") -> dict:
        self.store.put("stop", {"stopped": False, "reason": reason, "vt": self.store.vt})
        ctl = self.state_dir / "control.json"
        if ctl.exists():
            try:
                if json.loads(ctl.read_text(encoding="utf-8")).get("stopped"):
                    ctl.write_text(json.dumps({"stopped": False, "by": "runtime resume", "reason": reason}), encoding="utf-8")
            except ValueError:
                pass
        self.tracer.write(agent="lead", summary="Resumed by the owner: continuing from the last checkpoints",
                          trigger={"kind": "resume", "ref": "owner"}, tool="resume", tier="act_tell", outcome="done", reason=reason,
                          effects={"alert": {"level": "good", "text": "Resumed by the owner"}})
        for r in self.store.runs_with("halted"):
            self._invoke(r["thread"], Command(resume="go"))
        for r in self.store.q("SELECT a.thread, a.status FROM approvals a JOIN runs r ON r.thread=a.thread WHERE r.status='waiting' AND a.status!='pending'"):
            self._invoke(r["thread"], Command(resume={"status": r["status"]}))
        queued, self_q = self.store.get("queued", []), None
        self.store.put("queued", [])
        for ev in queued:
            self._run_event(ev)
        self.drain()
        return {"accepted": True, "stopped": False}

    def recover(self) -> int:
        """After a restart: finish every run that was mid-way (from its last checkpoint), then drain due work."""
        n = 0
        for r in self.store.runs_with("running"):
            self.tracer.write(agent="lead", summary=f"Restart: resuming {r['thread']} from its last checkpoint",
                              trigger={"kind": "restart", "ref": r["thread"]}, tool="resume", outcome="done",
                              reason="the run was in flight when the process stopped")
            self._invoke(r["thread"], None)
            n += 1
        if not policy.stopped(self.state_dir, self.store):
            self.drain()
        return n

    def status(self) -> dict:
        st = self.store
        g = self.reg.owner["goal"]
        rows = st.q("SELECT state, COUNT(*) n FROM pipeline GROUP BY state")
        by = {r["state"]: r["n"] for r in rows}
        return {"session": self.session, "vt_ms": st.vt, "stopped": bool(policy.stopped(self.state_dir, st)),
                "goal": {"measure": g["measure"], "target": g["target"], "achieved": sum(by.get(s, 0) for s in g["count_states"])},
                "pipeline": by, "waiting_for_owner": st.one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"],
                "runs": {r["status"]: r["n"] for r in st.q("SELECT status, COUNT(*) n FROM runs GROUP BY status")}}

    # ------------------------------------------------------------- learning
    def score_forecast(self, a: dict):
        st = self.store
        f = st.one("SELECT * FROM forecasts WHERE id='forecast:campaign-1'")
        if not f:
            return "done", "No forecast to score", None, []
        fc = json.loads(f["forecast"])
        contacted = st.one("SELECT COUNT(*) n FROM pipeline WHERE first_sent=1")["n"] or 1
        replied = st.one("SELECT COUNT(*) n FROM pipeline WHERE last_reply_vt IS NOT NULL")["n"]
        calls = st.one("SELECT COUNT(*) n FROM pipeline WHERE state IN ('call_booked','pilot_ordered')")["n"]
        actual = {"week": a["week"], "contacted": contacted, "reply_rate": round(replied / contacted, 2), "calls": calls}
        verdict = "on track"
        follow = []
        if actual["reply_rate"] < fc["reply_rate"] * 0.6 and a["week"] <= 2:
            verdict = "replies below forecast: follow up sooner (within the contact cap)"
            follow.append({"tool": "memory_write", "key": f"learn:week{a['week']}", "scope": "business", "subject": "plan",
                           "entries": {"follow_up_1_days": 2, "follow_up_2_days": 3},
                           "source": f"forecast score week {a['week']}: reply rate {actual['reply_rate']} vs {fc['reply_rate']}",
                           "what": "Learned: follow-ups move to day 2 and day 5 (the cap of 2 a week still holds)"})
        st.x("UPDATE forecasts SET actual=?, scored_vt=?, verdict=? WHERE id=?", json.dumps(actual), st.vt, verdict, f["id"])
        return "done", f"Forecast scored (week {a['week']}): reply rate {actual['reply_rate']} vs {fc['reply_rate']} forecast; " \
                       f"{calls} calls vs {fc['calls']}. {verdict}", None, follow
