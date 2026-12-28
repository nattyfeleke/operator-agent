"""Compaction: a context over budget drops the oldest turns, and promises are still in view."""
from __future__ import annotations

import json

from conftest import PROSPECTS
from kestrel.context import build


def flood(h, pid: str, n: int) -> None:
    """n long replies from the prospect, written straight into the inbox (as if a long thread had happened)."""
    for i in range(n):
        h.op.store.x("INSERT INTO inbox(event_id,kind,payload,vt) VALUES(?,?,?,?)", f"old:{pid}:{i}", "reply",
                     json.dumps({"prospect": pid, "text": f"Old message {i}: " + "we keep talking about the rollout plan. " * 12}), i)


def test_a_context_over_budget_drops_old_turns_and_keeps_the_promise(h):
    pid = next(iter(PROSPECTS))
    h.add(pid)
    h.op.store.remember("work", pid, "promise:answer:early", "answer the audit-log question by Friday", "test", 0)
    flood(h, pid, 60)

    rec = h.op.reg.agents["conversation"]
    ctx = build(rec, {"prospect": pid, "text": "Any news?", "event_id": "e-now"}, h.op.reg, h.op.store)
    assert ctx.trimmed > 0                       # compaction ran
    assert ctx.size <= ctx.budget                # and the context now fits
    assert ctx.payload["commitments"] == {"promise:answer:early": "answer the audit-log question by Friday"}
    assert "commitments kept" in ctx.payload["history_note"]
    assert ctx.trace()["trimmed_turns"] == ctx.trimmed

    # the same through a real step: the trace records the trimming and the promise source
    h.reply(pid, 99, "Any news on the audit log?", hour=30)
    steps = [s for s in _trace(h) if s["agent"] == "conversation" and s.get("context", {}).get("trimmed_turns")]
    assert steps, "no conversation step recorded trimmed turns"
    assert f"memory:work:{pid}#promises" in steps[-1]["context"]["sources"]


def _trace(h) -> list[dict]:
    return [json.loads(l) for l in h.op.tracer.path.read_text(encoding="utf-8").splitlines()]
