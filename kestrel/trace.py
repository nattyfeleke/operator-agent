"""One trace line per step, in the format the dashboard reads (dashboard/README.md, trace.v1).

Every step records what triggered it, which agent ran, what entered its context (sources, size and
budget, what was kept out), which model at what cost, what it did, the policy tier and the reason.
Lines are appended and flushed at once; the file is never rewritten.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .store import Store


class Tracer:
    def __init__(self, state_dir: Path, store: Store, session: str):
        self.dir = state_dir / "traces"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.store, self.session = store, session
        self.path = self.dir / f"{session}.jsonl"

    def write(self, *, agent: str, summary: str, trigger: dict | None = None, tool: str = "", tier: str = "act",
              outcome: str = "done", reason: str = "", prospect: str | None = None, context: dict | None = None,
              model: dict | None = None, effects: dict | None = None, rule: str | None = None,
              evidence: list[str] | None = None, thread: str | None = None, versions: dict | None = None,
              key: str | None = None) -> dict:
        seq = self.store.next_seq("trace_seq")
        rec = {
            "schema": "trace.v1", "session": self.session, "seq": seq, "step": f"s-{seq:05d}",
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "vt_ms": self.store.vt,
            "trigger": trigger or {}, "agent": agent, "thread": thread,
            "context": context or {}, "model": model,
            "action": {"tool": tool, "summary": summary, **({"key": key} if key else {})},
            "tier": tier, "outcome": outcome, "reason": reason,
        }
        if prospect:
            rec["prospect"] = prospect
        if effects:
            rec["effects"] = effects
        if rule:
            rec["policy_rule"] = rule
        if evidence:
            rec["evidence"] = evidence
        if versions:
            rec["versions"] = versions
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return rec
