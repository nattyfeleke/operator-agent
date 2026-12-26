"""The operator's durable state: one SQLite file (var/kestrel.db), written before anything acts.

LangGraph's checkpointer (var/checkpoints.db) holds where each run stands. This store holds what
must survive across runs and be checked before acting:

    inbox       every event id seen; a repeat is skipped                     (exactly once in)
    outbox      one fixed key per intended message/booking/order, written
                before the first try and reused on every retry               (exactly once out)
    approvals   what waits for the owner, tied to the exact content shown
    runs        one row per graph thread and its status
    pipeline    each prospect's state
    memory      scoped entries (prospect, work, business) with source, time,
                replaced_by and forgotten
    schedule    follow-ups and other work due at a virtual time
    forecasts   a forecast before a campaign, scored afterwards
    kv          counters and the virtual clock
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (event_id TEXT PRIMARY KEY, kind TEXT, payload TEXT, vt INTEGER, seen INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS outbox (
  key TEXT PRIMARY KEY, thread TEXT, tool TEXT, prospect TEXT, content TEXT, content_hash TEXT,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER DEFAULT 0, created_vt INTEGER, done_vt INTEGER, result TEXT);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, thread TEXT, kind TEXT, prospect TEXT, what TEXT, content TEXT, content_hash TEXT, rule TEXT,
  on_yes TEXT, on_no TEXT, status TEXT NOT NULL DEFAULT 'pending', requested_vt INTEGER, decided_vt INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS runs (thread TEXT PRIMARY KEY, event_id TEXT, kind TEXT, status TEXT, created_vt INTEGER, updated_vt INTEGER);
CREATE TABLE IF NOT EXISTS pipeline (
  prospect TEXT PRIMARY KEY, product TEXT, name TEXT, company TEXT, role TEXT, address TEXT, state TEXT, reason TEXT,
  first_sent INTEGER DEFAULT 0, follow_ups INTEGER DEFAULT 0, unanswered INTEGER DEFAULT 0, last_contact_vt INTEGER,
  last_reply_vt INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS memory (
  id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL CHECK (scope IN ('prospect','work','business')),
  subject TEXT NOT NULL, key TEXT NOT NULL, value TEXT, source TEXT NOT NULL, vt INTEGER NOT NULL,
  replaced_by INTEGER, forgotten_vt INTEGER, forgotten_reason TEXT);
CREATE INDEX IF NOT EXISTS memory_live ON memory(scope, subject, key) WHERE replaced_by IS NULL AND forgotten_vt IS NULL;
CREATE TABLE IF NOT EXISTS schedule (id TEXT PRIMARY KEY, due_vt INTEGER, kind TEXT, prospect TEXT, payload TEXT, status TEXT DEFAULT 'due');
CREATE TABLE IF NOT EXISTS forecasts (id TEXT PRIMARY KEY, made_vt INTEGER, plan TEXT, forecast TEXT, actual TEXT, scored_vt INTEGER, verdict TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def content_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")  # a row is on disk before the action it guards
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    # -- small helpers --------------------------------------------------------------
    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def x(self, sql: str, *args) -> int:
        with self.lock:
            return self.db.execute(sql, args).rowcount

    def get(self, key: str, default=None):
        r = self.one("SELECT value FROM kv WHERE key=?", key)
        return json.loads(r["value"]) if r else default

    def put(self, key: str, value) -> None:
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, json.dumps(value))

    def next_seq(self, name: str) -> int:
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            r = self.db.execute("SELECT value FROM kv WHERE key=?", (name,)).fetchone()
            n = (json.loads(r["value"]) if r else 0) + 1
            self.db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (name, json.dumps(n)))
            self.db.execute("COMMIT")
            return n

    # -- clock ----------------------------------------------------------------------
    @property
    def vt(self) -> int:
        return int(self.get("vt", 0))

    def advance(self, vt: int) -> int:
        """Virtual time only moves forward."""
        if vt is not None and vt > self.vt:
            self.put("vt", int(vt))
        return self.vt

    # -- inbox ----------------------------------------------------------------------
    def receive(self, event_id: str, kind: str, payload: dict, vt: int) -> bool:
        """True the first time an event id is seen; False for a repeat (and the repeat is counted)."""
        n = self.x("INSERT OR IGNORE INTO inbox(event_id,kind,payload,vt) VALUES(?,?,?,?)",
                   event_id, kind, json.dumps(payload), vt)
        if not n:
            self.x("UPDATE inbox SET seen = seen + 1 WHERE event_id=?", event_id)
        return bool(n)

    # -- outbox ---------------------------------------------------------------------
    def outbox_claim(self, key: str, thread: str, tool: str, prospect: str | None, content: dict, vt: int) -> sqlite3.Row:
        """Write the intended action before the first try. A second claim returns the first row unchanged,
        so a retry sends the content first written, never a re-drafted one."""
        self.x("INSERT OR IGNORE INTO outbox(key,thread,tool,prospect,content,content_hash,created_vt) VALUES(?,?,?,?,?,?,?)",
               key, thread, tool, prospect, json.dumps(content), content_hash(content), vt)
        return self.one("SELECT * FROM outbox WHERE key=?", key)

    def outbox_attempt(self, key: str) -> None:
        self.x("UPDATE outbox SET attempts = attempts + 1 WHERE key=?", key)

    def outbox_done(self, key: str, status: str, vt: int, result: Any = None) -> None:
        self.x("UPDATE outbox SET status=?, done_vt=?, result=? WHERE key=?", status, vt, json.dumps(result), key)

    def outbox_pending(self) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM outbox WHERE status IN ('pending','failed') ORDER BY created_vt")

    # -- approvals ------------------------------------------------------------------
    def approval_open(self, aid: str, thread: str, kind: str, prospect: str | None, what: str, content: dict,
                      rule: str, on_yes: str, on_no: str, vt: int) -> tuple[sqlite3.Row, bool]:
        h = content_hash(content)
        row = self.one("SELECT * FROM approvals WHERE id=?", aid)
        if row and row["content_hash"] == h:
            return row, False
        if row:  # the content changed since the owner saw it: ask again
            self.x("UPDATE approvals SET thread=?, content=?, content_hash=?, what=?, status='pending', decided_vt=NULL, note='content changed; asked again' WHERE id=?",
                   thread, json.dumps(content), h, what, aid)
            return self.one("SELECT * FROM approvals WHERE id=?", aid), True
        self.x("INSERT INTO approvals(id,thread,kind,prospect,what,content,content_hash,rule,on_yes,on_no,requested_vt) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               aid, thread, kind, prospect, what, json.dumps(content), h, rule, on_yes, on_no, vt)
        return self.one("SELECT * FROM approvals WHERE id=?", aid), True

    def approval_decide(self, aid: str, status: str, vt: int, note: str = "") -> bool:
        return bool(self.x("UPDATE approvals SET status=?, decided_vt=?, note=? WHERE id=? AND status='pending'", status, vt, note, aid))

    def approval(self, aid: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM approvals WHERE id=?", aid)

    # -- runs -----------------------------------------------------------------------
    def run_set(self, thread: str, status: str, vt: int, event_id: str | None = None, kind: str | None = None) -> None:
        self.x("""INSERT INTO runs(thread,event_id,kind,status,created_vt,updated_vt) VALUES(?,?,?,?,?,?)
                  ON CONFLICT(thread) DO UPDATE SET status=excluded.status, updated_vt=excluded.updated_vt""",
               thread, event_id, kind, status, vt, vt)

    def runs_with(self, status: str) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM runs WHERE status=? ORDER BY created_vt", status)

    # -- pipeline -------------------------------------------------------------------
    def prospect(self, pid: str) -> dict | None:
        r = self.one("SELECT * FROM pipeline WHERE prospect=?", pid)
        if not r:
            return None
        d = dict(r)
        d["data"] = json.loads(d["data"] or "{}")
        return d

    def prospect_upsert(self, pid: str, **f) -> None:
        cur = self.prospect(pid)
        if "data" in f:
            f["data"] = json.dumps({**(cur["data"] if cur else {}), **f["data"]})
        if cur is None:
            f.setdefault("state", "new")
            cols = ["prospect", *f]
            self.x(f"INSERT INTO pipeline({','.join(cols)}) VALUES({','.join('?' * len(cols))})", pid, *f.values())
        elif f:
            self.x(f"UPDATE pipeline SET {', '.join(f'{k}=?' for k in f)} WHERE prospect=?", *f.values(), pid)

    def prospects(self, state: str | None = None) -> list[dict]:
        rows = self.q("SELECT prospect FROM pipeline" + (" WHERE state=?" if state else "") + " ORDER BY prospect",
                      *([state] if state else []))
        return [self.prospect(r["prospect"]) for r in rows]

    # -- memory ---------------------------------------------------------------------
    def remember(self, scope: str, subject: str, key: str, value: Any, source: str, vt: int) -> int:
        """A new entry; a live entry with the same scope, subject and key is marked replaced by it."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            old = self.db.execute("SELECT id, value FROM memory WHERE scope=? AND subject=? AND key=? AND replaced_by IS NULL AND forgotten_vt IS NULL",
                                  (scope, subject, key)).fetchone()
            if old and old["value"] == json.dumps(value):
                self.db.execute("COMMIT")
                return old["id"]
            cur = self.db.execute("INSERT INTO memory(scope,subject,key,value,source,vt) VALUES(?,?,?,?,?,?)",
                                  (scope, subject, key, json.dumps(value), source, vt))
            new_id = cur.lastrowid
            if old:
                self.db.execute("UPDATE memory SET replaced_by=? WHERE id=?", (new_id, old["id"]))
            self.db.execute("COMMIT")
            return new_id

    def forget(self, scope: str, subject: str, reason: str, vt: int, key: str | None = None) -> int:
        """Forgetting on request: the value is erased, the fact that something was forgotten is kept."""
        sql = "UPDATE memory SET value=NULL, forgotten_vt=?, forgotten_reason=? WHERE scope=? AND subject=? AND forgotten_vt IS NULL"
        args = [vt, reason, scope, subject]
        if key:
            sql += " AND key=?"
            args.append(key)
        return self.x(sql, *args)

    def recall(self, scope: str, subject: str) -> dict[str, Any]:
        rows = self.q("SELECT key, value FROM memory WHERE scope=? AND subject=? AND replaced_by IS NULL AND forgotten_vt IS NULL ORDER BY id",
                      scope, subject)
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def recall_entries(self, scope: str, subject: str) -> list[dict]:
        return [dict(r) for r in self.q("SELECT * FROM memory WHERE scope=? AND subject=? ORDER BY id", scope, subject)]

    def memory_dump(self) -> list[dict]:
        out = []
        for r in self.q("SELECT * FROM memory ORDER BY id"):
            d = dict(r)
            d["value"] = json.loads(d["value"]) if d["value"] is not None else None
            out.append(d)
        return out

    # -- schedule -------------------------------------------------------------------
    def schedule(self, sid: str, due_vt: int, kind: str, prospect: str | None, payload: dict | None = None) -> bool:
        return bool(self.x("INSERT OR IGNORE INTO schedule(id,due_vt,kind,prospect,payload) VALUES(?,?,?,?,?)",
                           sid, due_vt, kind, prospect, json.dumps(payload or {})))

    def due(self, vt: int) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM schedule WHERE status='due' AND due_vt<=? ORDER BY due_vt, id", vt)

    def schedule_done(self, sid: str, status: str = "done") -> None:
        self.x("UPDATE schedule SET status=? WHERE id=?", status, sid)

    def cancel_schedule(self, prospect: str, reason: str) -> int:
        return self.x("UPDATE schedule SET status=? WHERE prospect=? AND status='due'", f"cancelled: {reason}", prospect)
