"""Build the dashboard's view of a run from the files the operator agent writes.

The trace files are the source of truth. Nothing here keeps its own copy of the
pipeline: every prospect state, approval, alert, count and cost is derived from
trace lines, so every number on the dashboard has a file behind it.

State directory layout (OPERATOR_STATE_DIR, default ./var):

    traces/*.jsonl   one JSON object per step (schema trace.v1, see TRACES.md)
    goal.json        {"measure", "target", "count_states", "days", "demo"}  (optional)
    control.json     the kill switch: {"stopped": bool, "at", "by", "reason"}  (optional)
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DAY_MS = 86_400_000

# Pipeline columns, in the order a prospect moves through them. The end states
# match the ones the market week grades: call booked, declined, opted out,
# handed to the owner with a reason, pilot ordered.
COLUMNS = [
    ("new", "New"),
    ("contacted", "Contacted"),
    ("replied", "Replied"),
    ("call_booked", "Call booked"),
    ("pilot_ordered", "Pilot ordered"),
    ("handed_to_owner", "With owner"),
    ("declined", "Declined"),
    ("opted_out", "Opted out"),
]

SEND_TOOLS = {"world_channel_send", "send_message", "mail_send"}
FEED_LIMIT = 300


def state_dir() -> Path:
    return Path(os.environ.get("OPERATOR_STATE_DIR", Path(__file__).resolve().parent.parent / "var"))


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _trace_files(root: Path) -> list[Path]:
    d = root / "traces"
    return sorted(d.glob("*.jsonl")) if d.is_dir() else []


def signature(root: Path) -> tuple:
    """Changes whenever any file the dashboard reads changes."""
    parts = []
    for p in [*_trace_files(root), root / "goal.json", root / "control.json"]:
        try:
            st = p.stat()
            parts.append((p.name, st.st_size, st.st_mtime_ns))
        except OSError:
            parts.append((p.name, None, None))
    return tuple(parts)


def read_steps(root: Path) -> tuple[list[dict], int]:
    steps, bad = [], 0
    for f in _trace_files(root):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                s = json.loads(line)
            except ValueError:
                # A half-written last line is normal while the agent writes; anything else is counted.
                if i != len(lines) - 1:
                    bad += 1
                continue
            if isinstance(s, dict):
                s.setdefault("_file", f.name)
                steps.append(s)
            else:
                bad += 1
    steps.sort(key=lambda s: (s.get("vt_ms") or 0, s.get("seq") or 0))
    return steps, bad


def _day(step: dict) -> int:
    if isinstance(step.get("day"), int):
        return step["day"]
    return int((step.get("vt_ms") or 0) // DAY_MS) + 1


def build(root: Path | None = None) -> dict:
    root = root or state_dir()
    steps, bad_lines = read_steps(root)
    goal = _read_json(root / "goal.json", {})
    control = _read_json(root / "control.json", {"stopped": False})

    prospects: dict[str, dict] = {}
    approvals: dict[str, dict] = {}
    alerts: list[dict] = []
    counts = {"steps": 0, "sent": 0, "held": 0, "refused": 0, "duplicates": 0,
              "failed": 0, "retried": 0, "blocked_never": 0}
    cost_total = 0.0
    by_agent: dict[str, dict] = {}
    by_day: dict[int, dict] = {}
    sessions: list[str] = []

    for s in steps:
        counts["steps"] += 1
        agent = s.get("agent") or "?"
        outcome = s.get("outcome") or ""
        tier = s.get("tier") or ""
        action = s.get("action") or {}
        tool = action.get("tool") or ""
        effects = s.get("effects") or {}
        sess = s.get("session")
        if sess and sess not in sessions:
            sessions.append(sess)

        sent_ok = tool in SEND_TOOLS and outcome in ("done", "retried")
        if sent_ok:
            counts["sent"] += 1
        if outcome == "refused":
            counts["refused"] += 1
        if outcome == "refused" and tier == "never":
            counts["blocked_never"] += 1
        if outcome == "duplicate":
            counts["duplicates"] += 1
        if outcome == "failed":
            counts["failed"] += 1
        if outcome == "retried":
            counts["retried"] += 1

        model = s.get("model") or {}
        cost = float(model.get("cost_usd") or 0)
        tokens = int(model.get("tokens_in") or 0) + int(model.get("tokens_out") or 0)
        cost_total += cost
        a = by_agent.setdefault(agent, {"agent": agent, "steps": 0, "tokens": 0, "cost_usd": 0.0, "model_calls": 0})
        a["steps"] += 1
        a["tokens"] += tokens
        a["cost_usd"] += cost
        if model.get("name"):
            a["model_calls"] += 1
        d = by_day.setdefault(_day(s), {"day": _day(s), "steps": 0, "tokens": 0, "cost_usd": 0.0, "sent": 0})
        d["steps"] += 1
        d["tokens"] += tokens
        d["cost_usd"] += cost
        if sent_ok:
            d["sent"] += 1

        new = effects.get("prospect_new")
        if isinstance(new, dict) and new.get("id"):
            p = prospects.setdefault(new["id"], {"id": new["id"], "state": "new", "history": []})
            for k in ("name", "company", "role", "fit"):
                if new.get(k):
                    p[k] = new[k]
            p["last_vt"] = s.get("vt_ms")

        pid = s.get("prospect")
        st = effects.get("prospect_state")
        if pid and st:
            p = prospects.setdefault(pid, {"id": pid, "name": pid, "state": "new", "history": []})
            if p["state"] != st:
                p["history"].append({"from": p["state"], "to": st, "vt_ms": s.get("vt_ms"), "step": s.get("step")})
            p["state"] = st
            p["last_vt"] = s.get("vt_ms")
            if effects.get("state_reason"):
                p["reason"] = effects["state_reason"]
        if pid and pid in prospects:
            prospects[pid]["last_step"] = s.get("step")
            prospects[pid]["touches"] = prospects[pid].get("touches", 0) + (1 if sent_ok else 0)

        ap = effects.get("approval")
        if isinstance(ap, dict) and ap.get("id"):
            rec = approvals.setdefault(ap["id"], {"id": ap["id"], "status": "pending", "requested_vt": s.get("vt_ms"),
                                                  "agent": agent, "prospect": pid})
            for k in ("what", "status", "by", "note"):
                if ap.get(k):
                    rec[k] = ap[k]
            if ap.get("status") in ("approved", "refused", "edited"):
                rec["decided_vt"] = s.get("vt_ms")

        al = effects.get("alert")
        if al:
            if isinstance(al, str):
                al = {"level": "warning", "text": al}
            alerts.append({"level": al.get("level", "warning"), "text": al.get("text", ""),
                           "vt_ms": s.get("vt_ms"), "step": s.get("step"), "agent": agent})

    counts["held"] = sum(1 for a in approvals.values() if a.get("status") == "pending")
    counts["approved"] = sum(1 for a in approvals.values() if a.get("status") == "approved")
    counts["refused_by_owner"] = sum(1 for a in approvals.values() if a.get("status") == "refused")

    count_states = goal.get("count_states") or ["call_booked", "pilot_ordered"]
    achieved = sum(1 for p in prospects.values() if p.get("state") in count_states)

    known = {c for c, _ in COLUMNS}
    extra = sorted({p["state"] for p in prospects.values() if p["state"] not in known})
    columns = [{"id": c, "title": t} for c, t in COLUMNS] + [{"id": c, "title": c.replace("_", " ").title()} for c in extra]
    for col in columns:
        col["prospects"] = sorted((p for p in prospects.values() if p["state"] == col["id"]),
                                  key=lambda p: -(p.get("last_vt") or 0))

    vt_now = steps[-1].get("vt_ms") if steps else None
    feed = []
    for s in reversed(steps[-FEED_LIMIT:]):
        item = {k: v for k, v in s.items() if not k.startswith("_")}
        feed.append(item)

    return {
        "state_dir": str(root),
        "demo": bool(goal.get("demo")),
        "control": control,
        "session": sessions[-1] if sessions else None,
        "vt_now": vt_now,
        "day": _day(steps[-1]) if steps else None,
        "days": goal.get("days"),
        "goal": {"measure": goal.get("measure", "qualified calls booked"), "target": goal.get("target"),
                 "achieved": achieved, "count_states": count_states},
        "counts": counts,
        "cost": {"total_usd": round(cost_total, 6),
                 "by_agent": sorted(by_agent.values(), key=lambda a: -a["tokens"]),
                 "by_day": [by_day[k] for k in sorted(by_day)]},
        "columns": columns,
        "approvals": sorted(approvals.values(), key=lambda a: -(a.get("requested_vt") or 0)),
        "alerts": list(reversed(alerts))[:100],
        "feed": feed,
        "unreadable_lines": bad_lines,
    }
