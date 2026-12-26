"""The services the operator works through, as one interface with two implementations:

    SandboxWorld   our own simulated market (this file): a mail sandbox, a calendar, the owner's
                   approvals queue and reports, a pipeline record and a delivery service with the
                   order fields of Factory contract v1. Nothing leaves the sandbox.
    SimHoursWorld  the market Sim Hours provides, over its MCP tools (kestrel/simhours.py).

Every write takes the action's fixed key, and the sandbox refuses a second write with a key it has
seen (as a real service with idempotency keys does), so a retry after a crash cannot send twice.
Faults can be switched on for a time window to test recovery.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Callable

from .graph import WorldError

DAY_MS = 86_400_000


class SandboxWorld:
    def __init__(self, path: Path, clock: Callable[[], int], market=None, owner=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS mail (key TEXT PRIMARY KEY, prospect TEXT, addr TEXT, text TEXT, vt INTEGER, meta TEXT);
            CREATE TABLE IF NOT EXISTS calls (key TEXT PRIMARY KEY, prospect TEXT, slot_vt INTEGER, vt INTEGER);
            CREATE TABLE IF NOT EXISTS orders (key TEXT PRIMARY KEY, order_id TEXT, prospect TEXT, data TEXT, vt INTEGER);
            CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, info TEXT, vt INTEGER);
            CREATE TABLE IF NOT EXISTS owner_notes (key TEXT PRIMARY KEY, text TEXT, level TEXT, vt INTEGER);
            CREATE TABLE IF NOT EXISTS pipeline_log (n INTEGER PRIMARY KEY AUTOINCREMENT, prospect TEXT, state TEXT, reason TEXT, vt INTEGER);
            CREATE TABLE IF NOT EXISTS faults (service TEXT, start_vt INTEGER, end_vt INTEGER, code TEXT);
            CREATE TABLE IF NOT EXISTS attempts (n INTEGER PRIMARY KEY AUTOINCREMENT, service TEXT, key TEXT, vt INTEGER, outcome TEXT);
        """)
        self.clock, self.market, self.owner = clock, market, owner

    # --------------------------------------------------------------- faults
    def add_fault(self, service: str, start_vt: int, end_vt: int, code: str = "503") -> None:
        self.db.execute("INSERT INTO faults VALUES (?,?,?,?)", (service, start_vt, end_vt, code))

    def _fault(self, service: str, key: str) -> None:
        now = self.clock()
        f = self.db.execute("SELECT code FROM faults WHERE service=? AND start_vt<=? AND end_vt>?", (service, now, now)).fetchone()
        self.db.execute("INSERT INTO attempts(service,key,vt,outcome) VALUES (?,?,?,?)", (service, key, now, f["code"] if f else "ok"))
        if f:
            raise WorldError(f"{service} answered {f['code']}")

    # --------------------------------------------------------------- services
    def send(self, *, to: str, text: str, key: str, prospect: str, meta: dict) -> dict:
        self._fault("mail", key)
        now = self.clock()
        new = self.db.execute("INSERT OR IGNORE INTO mail VALUES (?,?,?,?,?,?)", (key, prospect, to, text, now, json.dumps(meta))).rowcount
        if new and self.market:
            self.market.on_message(prospect, text, meta, now)
        return {"message_id": key, "deduplicated": not new}

    def book_call(self, *, prospect: str, slot_vt: int, key: str) -> dict:
        self._fault("calendar", key)
        new = self.db.execute("INSERT OR IGNORE INTO calls VALUES (?,?,?,?)", (key, prospect, slot_vt, self.clock())).rowcount
        if new and self.market:
            self.market.on_call(prospect, slot_vt)
        return {"booking_id": key, "slot_vt": slot_vt, "deduplicated": not new}

    def request_approval(self, approval_id: str, info: dict) -> dict:
        new = self.db.execute("INSERT OR IGNORE INTO approvals VALUES (?,?,?)", (approval_id, json.dumps(info), self.clock())).rowcount
        if new and self.owner:
            self.owner.on_request(approval_id, info, self.clock())
        return {"queued": True}

    def notify_owner(self, *, key: str, text: str, level: str, prospect: str | None) -> dict:
        self.db.execute("INSERT OR IGNORE INTO owner_notes VALUES (?,?,?,?)", (key, text, level, self.clock()))
        return {"ok": True}

    def submit_order(self, *, order: dict, key: str) -> dict:
        self._fault("delivery", key)
        oid = order["order_id"]
        self.db.execute("INSERT OR IGNORE INTO orders VALUES (?,?,?,?,?)", (key, oid, order.get("contact"), json.dumps(order), self.clock()))
        row = self.db.execute("SELECT * FROM orders WHERE key=?", (key,)).fetchone()
        return {"order_id": row["order_id"], "status": "accepted"}

    def order_status(self, *, order_id: str) -> dict:
        self._fault("delivery", order_id)
        row = self.db.execute("SELECT vt FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            return {"order_id": order_id, "status": "unknown"}
        age = (self.clock() - row["vt"]) / DAY_MS
        status = "discovering" if age < 1.5 else "building" if age < 4 else "released (first change accepted)"
        return {"order_id": order_id, "status": status}

    def pipeline_update(self, prospect: str, state: str | None, reason: str | None) -> None:
        self.db.execute("INSERT INTO pipeline_log(prospect,state,reason,vt) VALUES (?,?,?,?)", (prospect, state, reason, self.clock()))

    # --------------------------------------------------------------- what the sandbox recorded (for RESULTS and tests)
    def count(self, table: str, where: str = "1=1", *args) -> int:
        return self.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]

    def rows(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]
