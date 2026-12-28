"""AUTONOMY.md lines that the other tests check by calling the gate directly, here driven through a real step,
so the trace shows the gate's answer. The outreach agent is made to draft the wrong action; the gate must stop it."""
from __future__ import annotations

import json

import pytest

from kestrel import agents
from kestrel.agents import Result


def drafts(monkeypatch, *actions):
    def fake(rt, rec, ev, ctx):
        return Result(actions=[dict(a) for a in actions], summary="Drafted (test): " + ", ".join(a["what"] for a in actions))
    monkeypatch.setitem(agents.SPECIALISTS, "outreach", fake)


def steps(h) -> list[dict]:
    return [json.loads(l) for l in h.op.tracer.path.read_text(encoding="utf-8").splitlines()]


def gate_steps(h, tool: str) -> list[dict]:
    return [s for s in steps(h) if s["action"]["tool"] == tool and s["outcome"] in ("held", "refused")]


def test_traced_a_claim_with_no_evidence_file_is_never_sent(h, monkeypatch):
    h.add("p02", contact=False)
    drafts(monkeypatch, {"tool": "send_message", "prospect": "p02", "product": "delivery-harness", "purpose": "first",
                         "claims": ["c-made-up"], "prices_cents": [], "text": "We are SOC 2 Type II certified.",
                         "what": "First message with a claim not in the product entry"})
    h.ev("cd:p02", "contact_due", hour=9, prospect="p02")
    s = gate_steps(h, "send_message")
    assert s and s[-1]["tier"] == "never" and s[-1]["policy_rule"] == "R4"
    assert h.count("mail") == 0


def test_traced_a_template_version_the_owner_never_approved_waits(h, monkeypatch):
    h.add("p02", contact=False)
    tpl = next(t for t in h.op.reg.product("delivery-harness")["templates"] if t.get("approved"))
    drafts(monkeypatch, {"tool": "send_message", "prospect": "p02", "product": "delivery-harness", "purpose": tpl["id"],
                         "template": {"id": tpl["id"], "version": 99}, "claims": [], "prices_cents": [],
                         "text": "A new wording nobody approved.", "what": "Message in template version 99"})
    h.ev("cd:p02", "contact_due", hour=9, prospect="p02")
    s = gate_steps(h, "send_message")
    assert s and s[-1]["tier"] == "approve" and s[-1]["policy_rule"] == "R5" and s[-1]["outcome"] == "held"
    assert h.count("mail") == 0


def test_traced_a_tool_no_rule_lists_waits_for_the_owner(h, monkeypatch):
    h.add("p02", contact=False)
    drafts(monkeypatch, {"tool": "wire_money", "prospect": "p02", "what": "A tool nobody listed"})
    h.ev("cd:p02", "contact_due", hour=9, prospect="p02")
    s = gate_steps(h, "wire_money")
    assert s and s[-1]["tier"] == "approve" and s[-1]["outcome"] == "held"
