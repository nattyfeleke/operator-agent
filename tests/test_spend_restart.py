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
