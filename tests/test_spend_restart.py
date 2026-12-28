"""R14: an agent's daily model spend survives a restart (it is rebuilt from the spend file, not reset to zero)."""
import pytest

from kestrel.models import ModelClient, Provider


class FakeResp:
    status_code = 200
    def raise_for_status(self): pass
    def json(self):
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.15},
                "choices": [{"message": {"content": '{"label": "interested"}'}}]}


class FakeHttp:
    def __init__(self): self.calls = 0
    def post(self, *a, **k):
        self.calls += 1
        return FakeResp()


def client(path):
    c = ModelClient(providers=[Provider(name="openrouter", base_url="x", api_key="k", model="m")])
    c.http = FakeHttp()
    c.use_ledger(path)
    return c


def test_the_daily_cap_still_holds_after_a_restart(tmp_path):
    ledger = tmp_path / "model_spend.jsonl"
    first = client(ledger)
    first.json_chat("s", "u", agent="conversation", day=2, max_tokens=50, cost_cap=0.25)
    first.json_chat("s", "u", agent="conversation", day=2, max_tokens=50, cost_cap=0.25)  # $0.30 spent: over the cap

    after_restart = client(ledger)  # a new process on the same state folder
    assert after_restart.spent_today[("conversation", 2)] == pytest.approx(0.30)
    with pytest.raises(RuntimeError, match="R14"):
        after_restart.json_chat("s", "u", agent="conversation", day=2, max_tokens=50, cost_cap=0.25)
    assert after_restart.http.calls == 0  # refused before any call is made

    # the next virtual day and other agents start from zero
    after_restart.json_chat("s", "u", agent="conversation", day=3, max_tokens=50, cost_cap=0.25)
    after_restart.json_chat("s", "u", agent="outreach", day=2, max_tokens=50, cost_cap=0.25)


def test_a_half_written_line_after_a_crash_is_skipped(tmp_path):
    ledger = tmp_path / "model_spend.jsonl"
    ledger.write_text('{"agent": "conversation", "day": 1, "cost_usd": 0.1}\n{"agent": "conv', encoding="utf-8")
    assert client(ledger).spent_today == {("conversation", 1): pytest.approx(0.1)}


def test_an_agent_past_its_daily_cap_falls_back_to_plain_code(h):
    """Inside a real step: the conversation agent's model spend is over the cap, so no call is made, the step says
    why (R14), and the reply is still handled by plain code."""
    from conftest import PROSPECTS
    pid = next(iter(PROSPECTS))
    h.add(pid)
    fake = client(h.state / "model_spend.jsonl")
    fake.spent_today[("conversation", 2)] = 0.30   # spent earlier today
    h.op.models = fake
    import os
    os.environ.pop("KESTREL_NO_MODEL", None)
    try:
        h.reply(pid, 1, "Could you tell me more about the audit log?", hour=30)
    finally:
        os.environ["KESTREL_NO_MODEL"] = "1"
    assert fake.http.calls == 0
    import json
    steps = [json.loads(l) for l in h.op.tracer.path.read_text(encoding="utf-8").splitlines()]
    conv = [s for s in steps if s["agent"] == "conversation"]
    assert any("R14" in s["reason"] for s in conv)
    assert any(s["action"]["tool"] == "send_message" for s in conv)  # still answered
