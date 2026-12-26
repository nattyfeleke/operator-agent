"""Run the simulated sales week: a four-week sales cycle, compressed, in our own sandbox market.

    uv run python -m kestrel.week --state var/week                  # a fresh run (or resume one)
    uv run python -m kestrel.week --state var/week --crash-after 40  # die on purpose after 40 events
    uv run python -m kestrel.week --state var/week                  # ...then resume it exactly where it was

Prospect replies, owner decisions and changes, service faults and duplicate deliveries all come from
market/. Every event goes through Operator.deliver(), the same door the Sim Hours adapter uses.
At the end of each simulated week, memory and the pipeline are written to <state>/memory/week-N.json.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path

from .market import Market, Owner, Queue, load_market
from .runtime import Operator
from .world import SandboxWorld

DAY_MS, HOUR_MS = 86_400_000, 3_600_000
HEARTBEAT_H = 3


def setup(state: Path, session: str):
    state.mkdir(parents=True, exist_ok=True)
    prospects, script = load_market()
    holder: dict = {}
    world = SandboxWorld(state / "sandbox.db", clock=lambda: holder["op"].store.vt)
    queue = Queue(world.db)
    world.market = Market(world.db, queue, prospects, set(script.get("duplicates", [])))
    world.owner = Owner(queue, script)
    op = Operator(state, world, session)
    holder["op"] = op
    return op, world, queue, prospects, script


def seed(op: Operator, world: SandboxWorld, queue: Queue, prospects: list[dict], script: dict, days: int) -> None:
    if op.store.get("seeded"):
        return
    t0 = 8 * HOUR_MS
    for i, p in enumerate(prospects):
        data = {k: p.get(k) for k in ("id", "name", "company", "role", "address", "need", "builds", "stack", "team_size", "budget")}
        queue.push(t0 + i * 60_000, {"event_id": f"new:{p['id']}", "kind": "new_prospect", "prospect": p["id"], "data": data})
    queue.push(t0 + 45 * 60_000, {"event_id": "start:week", "kind": "start", "data": {"outreach_per_day": 10}})
    for c in script.get("changes", []):
        queue.push((c["day"] - 1) * DAY_MS + c["hour"] * HOUR_MS,
                   {"event_id": f"owner_change:day{c['day']}", "kind": "owner_change",
                    "data": {"subject": c["subject"], "entries": c["entries"], "what": c["what"]}})
    for f in script.get("faults", []):
        base = (f["day"] - 1) * DAY_MS
        world.add_fault(f["service"], base + f["from_hour"] * HOUR_MS, base + f["to_hour"] * HOUR_MS, f.get("code", "503"))
    for h in range(t0 // HOUR_MS + 1, days * 24, HEARTBEAT_H):
        queue.push(h * HOUR_MS, {"event_id": f"hb:{h}", "kind": "heartbeat"})
    op.store.put("seeded", True)


def snapshot(op: Operator, state: Path, week: int) -> None:
    out = state / "memory"
    out.mkdir(exist_ok=True)
    st = op.store
    snap = {"week": week, "vt_ms": st.vt, "session": op.session,
            "memory": st.memory_dump(),
            "pipeline": [{k: v for k, v in p.items()} for p in st.prospects()],
            "open_commitments": [dict(r) for r in st.q("SELECT subject, key, value, source, vt FROM memory WHERE key LIKE 'promise:%' "
                                                           "AND replaced_by IS NULL AND forgotten_vt IS NULL")],
            "approvals": [dict(r) for r in st.q("SELECT id, what, rule, status, requested_vt, decided_vt, note FROM approvals ORDER BY requested_vt")]}
    (out / f"week-{week}.json").write_text(json.dumps(snap, indent=1, default=str), encoding="utf-8")


def run(state: Path, days: int = 28, crash_after: int | None = None, session: str = "sales-week") -> Operator:
    op, world, queue, prospects, script = setup(state, session)
    resumed = op.recover()
    seed(op, world, queue, prospects, script, days)
    n = 0
    snapped = set(op.store.get("snapped", []))
    while True:
        nxt = queue.next()
        if not nxt:
            break
        qid, ev = nxt
        if ev["vt_ms"] > days * DAY_MS:
            break
        week = ev["vt_ms"] // (7 * DAY_MS)
        for w in range(1, week + 1):
            if w not in snapped:
                snapshot(op, state, w)
                snapped.add(w)
                op.store.put("snapped", sorted(snapped))
        op.deliver(ev)
        queue.done(qid)
        n += 1
        if crash_after is not None and n >= crash_after:
            print(f"crash on purpose after {n} events", flush=True)
            os._exit(3)
    op.store.advance(days * DAY_MS)
    for w in range(1, days // 7 + 1):
        if w not in snapped:
            snapshot(op, state, w)
            snapped.add(w)
    op.store.put("snapped", sorted(snapped))
    print(json.dumps({"events": n, "resumed_runs": resumed, **op.status()}, indent=1))
    return op


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the simulated sales week in the sandbox market")
    ap.add_argument("--state", default="var/week")
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--crash-after", type=int)
    ap.add_argument("--session", default="sales-week")
    a = ap.parse_args()
    os.environ.setdefault("KESTREL_NO_MODEL", os.environ.get("KESTREL_NO_MODEL", "0"))
    run(Path(a.state), a.days, a.crash_after, a.session)


if __name__ == "__main__":
    main()
