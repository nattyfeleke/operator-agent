"""Shared helpers: a fresh operator in a temp folder, with the sandbox world and no market or owner script.

Tests drive it event by event through Operator.deliver(), the same door the week runner and the Sim Hours
adapter use. No model is called (KESTREL_NO_MODEL=1), so every test is deterministic.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

os.environ["KESTREL_NO_MODEL"] = "1"

from kestrel.market import load_market  # noqa: E402
from kestrel.runtime import Operator  # noqa: E402
from kestrel.world import SandboxWorld  # noqa: E402

DAY_MS, HOUR_MS = 86_400_000, 3_600_000
PROSPECTS = {p["id"]: p for p in load_market()[0]}


class Crash(BaseException):
    """Stands in for the process dying: not an Exception, so nothing in the code catches it."""


class Harness:
    def __init__(self, state: Path):
        self.state = state
        self.open()

    def open(self) -> None:
        """Start (or restart) the process: a new Operator over the same files."""
        holder: dict = {}
        self.world = SandboxWorld(self.state / "sandbox.db", clock=lambda: holder["op"].store.vt)
        self.op = Operator(self.state, self.world, "test")
        holder["op"] = self.op

    def restart(self) -> int:
        self.op._ckpt.close()
        self.op.store.db.close()
        self.world.db.close()
        self.open()
        return self.op.recover()

    def ev(self, event_id: str, kind: str, hour: float | None = None, **kw) -> dict:
        e = {"event_id": event_id, "kind": kind, **kw}
        if hour is not None:
            e["vt_ms"] = int(hour * HOUR_MS)
        return self.op.deliver(e)

    def add(self, pid: str, contact: bool = True) -> None:
        p = PROSPECTS[pid]
        data = {k: p.get(k) for k in ("id", "name", "company", "role", "address", "need", "builds", "stack", "team_size", "budget")}
        self.ev(f"new:{pid}", "new_prospect", hour=8, prospect=pid, data=data)
        if contact:
            self.ev(f"cd:{pid}", "contact_due", hour=9, prospect=pid)

    def reply(self, pid: str, n: int, text: str, hour: float) -> dict:
        return self.ev(f"reply:{pid}:{n}", "reply", hour=hour, prospect=pid, text=text)

    def decide(self, approval_id: str, status: str, hour: float) -> dict:
        return self.ev(f"decision:{approval_id}:{status}:{hour}", "owner_decision", hour=hour, approval_id=approval_id, status=status)

    # ---- what reached the world
    def mail(self, pid: str | None = None) -> list[dict]:
        sql, args = "SELECT key, prospect, text FROM mail", ()
        if pid:
            sql, args = sql + " WHERE prospect=?", (pid,)
        return self.world.rows(sql + " ORDER BY vt", *args)

    def count(self, table: str) -> int:
        return self.world.count(table)

    def state_of(self, pid: str) -> str | None:
        p = self.op.store.prospect(pid)
        return p["state"] if p else None

    def traces(self) -> list[dict]:
        import json
        out = []
        for f in (self.state / "traces").glob("*.jsonl"):
            out += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
        return sorted(out, key=lambda r: r["seq"])

    def approval(self, aid: str):
        return self.op.store.approval(aid)


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path / "state")


@pytest.fixture(autouse=True)
def keep_trace(request, tmp_path):
    """With KESTREL_TRACE_DIR set, copy each test's trace to <dir>/<test name>.jsonl (evals/autonomy_traces.py uses it)."""
    yield
    out = os.environ.get("KESTREL_TRACE_DIR")
    if not out:
        return
    lines = []
    for f in sorted(tmp_path.rglob("traces/*.jsonl")):
        lines += f.read_text(encoding="utf-8").splitlines()
    if lines:
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / f"{request.node.name}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
