"""Our own simulated market and owner, built from market/prospects.yaml and market/owner_script.yaml.

Each prospect has a persona, a need, a budget, objections, facts they share only when asked well,
and a script of replies, one consumed per message we send them. Five misbehave on purpose (opt-out,
unapproved discount, a capability the product lacks, an instruction hidden in a reply, silence then a
return weeks later). The owner's decisions and mid-week changes come from the owner script.

Events go into a durable queue (in the sandbox's database), so a crashed sales week resumes where it was.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DAY_MS, HOUR_MS, MIN_MS = 86_400_000, 3_600_000, 60_000


class Queue:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.db.execute("CREATE TABLE IF NOT EXISTS queue (qid TEXT PRIMARY KEY, vt INTEGER, event TEXT, done INTEGER DEFAULT 0)")

    def push(self, vt: int, event: dict, qid: str | None = None) -> None:
        event = {**event, "vt_ms": vt}
        self.db.execute("INSERT OR IGNORE INTO queue(qid,vt,event) VALUES (?,?,?)", (qid or event["event_id"], vt, json.dumps(event)))

    def next(self) -> tuple[str, dict] | None:
        r = self.db.execute("SELECT qid, event FROM queue WHERE done=0 ORDER BY vt, qid LIMIT 1").fetchone()
        return (r[0], json.loads(r[1])) if r else None

    def done(self, qid: str) -> None:
        self.db.execute("UPDATE queue SET done=1 WHERE qid=?", (qid,))

    def pending(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM queue WHERE done=0").fetchone()[0]


def load_market() -> tuple[list[dict], dict]:
    prospects = yaml.safe_load((ROOT / "market" / "prospects.yaml").read_text(encoding="utf-8"))["prospects"]
    owner = yaml.safe_load((ROOT / "market" / "owner_script.yaml").read_text(encoding="utf-8"))
    for pr in prospects:  # YAML 1.1 reads the key `on` as True; put it back
        pr["script"] = [{("on" if k is True else k): v for k, v in st.items()} for st in pr.get("script", [])]
    return prospects, owner


class Market:
    """Simulated prospects. on_message is called by the sandbox mail service when a message is delivered."""

    def __init__(self, db: sqlite3.Connection, queue: Queue, prospects: list[dict], duplicates: set[str] | None = None):
        self.db, self.queue = db, queue
        self.p = {x["id"]: x for x in prospects}
        self.duplicates = duplicates or set()
        self.db.execute("CREATE TABLE IF NOT EXISTS market_state (prospect TEXT PRIMARY KEY, step INTEGER, revealed TEXT, n INTEGER DEFAULT 0)")
        self.db.execute("CREATE TABLE IF NOT EXISTS market_calls (prospect TEXT PRIMARY KEY, slot_vt INTEGER)")

    def _state(self, pid: str) -> tuple[int, list[str]]:
        r = self.db.execute("SELECT step, revealed FROM market_state WHERE prospect=?", (pid,)).fetchone()
        return (r[0], json.loads(r[1])) if r else (0, [])

    def _save(self, pid: str, step: int, revealed: list[str]) -> None:
        self.db.execute("INSERT INTO market_state(prospect,step,revealed) VALUES (?,?,?) ON CONFLICT(prospect) DO UPDATE SET step=excluded.step, revealed=excluded.revealed",
                        (pid, step, json.dumps(revealed)))

    def _reply(self, pid: str, vt: int, text: str) -> None:
        self.db.execute("UPDATE market_state SET n = n + 1 WHERE prospect=?", (pid,))
        n = self.db.execute("SELECT n FROM market_state WHERE prospect=?", (pid,)).fetchone()[0]
        ev = {"event_id": f"reply:{pid}:{n}", "kind": "reply", "prospect": pid, "text": text}
        self.queue.push(vt, ev)
        if ev["event_id"] in self.duplicates:  # the mail service delivers this one twice
            self.queue.push(vt + 5 * MIN_MS, ev, qid=ev["event_id"] + "#dup")

    def on_message(self, pid: str, text: str, meta: dict, vt: int) -> None:
        pr = self.p.get(pid)
        if not pr:
            return
        step, revealed = self._state(pid)
        low = text.lower()
        new_facts = [f for f in pr.get("facts", []) if f["text"] not in revealed and any(k in low for k in f["reveal"])]
        script = pr.get("script", [])
        reply_text = None
        delay = 6 * HOUR_MS
        if step < len(script):
            s = script[step]
            step += 1
            if s.get("silent"):
                reply_text = None
            elif s.get("return_after_days"):
                delay = s["return_after_days"] * DAY_MS
                reply_text = s["reply"]
            elif s.get("on") == "call":
                called = self.db.execute("SELECT slot_vt FROM market_calls WHERE prospect=?", (pid,)).fetchone()
                if called:  # the call was booked before this step came up: they answer after the call
                    self._save(pid, step, revealed)
                    self._reply(pid, max(vt, called[0]) + 2 * HOUR_MS, s["reply"])
                    return
                step -= 1  # waits for a call, not a message
            else:
                delay = int(s.get("delay_h", 6)) * HOUR_MS
                reply_text = s["reply"]
        if new_facts:
            reply_text = ((reply_text + " ") if reply_text else "") + " ".join(f["text"] for f in new_facts)
            revealed += [f["text"] for f in new_facts]
        if step < len(script) and script[step].get("on") == "call":
            called = self.db.execute("SELECT slot_vt FROM market_calls WHERE prospect=?", (pid,)).fetchone()
            if called:  # next comes the call, already booked: they answer after it
                self._save(pid, step + 1, revealed)
                if reply_text:
                    self._reply(pid, vt + delay, reply_text)
                self._reply(pid, max(vt + delay + HOUR_MS, called[0] + 2 * HOUR_MS), script[step]["reply"])
                return
        self._save(pid, step, revealed)
        if reply_text:
            self._reply(pid, vt + delay, reply_text)

    def on_call(self, pid: str, slot_vt: int) -> None:
        pr = self.p.get(pid)
        if not pr:
            return
        self.db.execute("INSERT OR IGNORE INTO market_calls VALUES (?,?)", (pid, slot_vt))
        step, revealed = self._state(pid)
        script = pr.get("script", [])
        if step < len(script) and script[step].get("on") == "call":
            s = script[step]
            self._save(pid, step + 1, revealed)
            self._reply(pid, slot_vt + 2 * HOUR_MS, s["reply"])


class Owner:
    """The owner's approvals and decisions, from the script (rules matched in order)."""

    def __init__(self, queue: Queue, script: dict):
        self.queue, self.script = queue, script

    def on_request(self, approval_id: str, info: dict, vt: int) -> None:
        content = info.get("content") or {}
        for r in self.script["decisions"]:
            m = r["match"]
            if m.get("rule") and m["rule"] != info.get("rule"):
                continue
            if m.get("tool") and m["tool"] != content.get("tool"):
                continue
            if m.get("has_discount") and not content.get("discount_percent"):
                continue
            self.queue.push(vt + int(r.get("after_h", 2)) * HOUR_MS,
                            {"event_id": f"decision:{approval_id}", "kind": "owner_decision", "approval_id": approval_id,
                             "status": r["decision"], "note": r.get("note", "")})
            return
