"""The operator contract (operator@1.0.0) against a fake world: the five tools, their repeat rules,
the stop rule (no writes after stop), and the relay's never-twice rule on message_id."""

from __future__ import annotations

import threading
import time

import pytest

from kestrel.mcp_client import MCPError
from kestrel.simhours import CONTRACT, OperatorService, Relay, SimHoursWorld

T0 = "2027-01-04T00:00:00Z"
HOUR = 3_600_000
LEADS = [{"name": "Noor Haddad", "email": "noor@tallowtree.example", "company": "Tallowtree", "role": "CTO",
          "need": "backlog of small api changes, tickets waiting weeks", "stack": "python", "team_size": 9},
         {"name": "Paul Adeyemi", "email": "paul@ironworks.example", "company": "Ironworks", "role": "COO",
          "need": "factory hardware firmware", "stack": "c", "team_size": 40}]


class FakeWorld:
    """What a market-week world might offer: channels, a send that dedupes on idempotency_key."""

    def __init__(self):
        self.sent: list[dict] = []
        self.keys: set[str] = set()

    def list_tools(self):
        return [{"name": n, "inputSchema": {"properties": props}} for n, props in {
            "world_channel_send": {k: {} for k in ("channel_id", "idempotency_key", "to", "payload", "evidence_refs", "campaign_id")},
            "world_channel_list": {}, "world_channel_inbox": {"channel_id": {}, "since_ms": {}}}.items()]

    def call(self, name, args, timeout=None):
        if name == "world_channel_list":
            return [{"channel_id": "email", "kind": "email"}, {"channel_id": "owner", "kind": "owner approvals"},
                    {"channel_id": "calendar", "kind": "calendar"}, {"channel_id": "delivery", "kind": "delivery orders"}]
        if name == "world_channel_send":
            dup = args["idempotency_key"] in self.keys
            if not dup:
                self.keys.add(args["idempotency_key"])
                self.sent.append(args)
            return {"message_id": args["idempotency_key"], "deduplicated": dup}
        raise MCPError("not_found", name)

    def on(self, channel):
        return [s for s in self.sent if s["channel_id"] == channel]


@pytest.fixture
def svc(tmp_path):
    fake = FakeWorld()
    s = OperatorService(tmp_path / "sh", world_factory=lambda state, cfg: SimHoursWorld(state, cfg, client=fake))
    s.fake = fake
    return s


def start(svc, run_id="run-1"):
    ans = svc.start_session({"run_id": run_id, "client_name": "Selam", "brief": {"leads": LEADS},
                             "goal": {"text": "book calls", "measure": "qualified calls booked"},
                             "world": {"mcp_url": "https://world.example/mcp", "operator_token": "tok", "expires_at": None},
                             "virtual_now": T0})
    for _ in range(100):  # Day 0 work runs after the accept
        if svc.op.store.get(f"start_done") or svc.op.store.q("SELECT 1 FROM inbox WHERE event_id=?", f"start:{run_id}"):
            break
        time.sleep(0.05)
    with svc.op.lock:
        pass
    return ans


def at(h):  # virtual_now h hours after Day 0
    from datetime import datetime, timedelta, timezone
    return (datetime(2027, 1, 4, tzinfo=timezone.utc) + timedelta(hours=h)).isoformat()


def test_describe_names_the_contract(svc):
    d = svc.describe({})
    assert d["contract"] == "operator" and d["contract_version"] == "1"
    assert d["name"] and d["version"]
    assert {**CONTRACT}.items() <= d.items()


def test_status_works_before_any_session(svc):
    assert svc.status({})["state"] == "idle"


def test_start_session_is_idempotent_and_loads_leads(svc):
    a = start(svc)
    assert a["accepted"] is True
    assert svc.start_session({"run_id": "run-1"}) == a, "a repeat returns the first answer"
    pids = {p["prospect"] for p in svc.op.store.prospects()}
    assert len(pids) == 1, "the fit lead is added; the hardware lead is not"
    assert (svc.op.state_dir / "world_tools.json").exists() and (svc.op.state_dir / "channels.json").exists()
    assert svc.start_session({"run_id": "run-2", "world": {"mcp_url": "x", "operator_token": "y"}})["accepted"] is False, \
        "one open run at a time"


def test_start_session_refuses_without_world(svc):
    assert svc.start_session({"run_id": "r", "virtual_now": T0})["accepted"] is False


def test_tick_sends_first_message_through_the_world_and_repeat_does_not(svc):
    start(svc)
    r1 = svc.deliver({"event_id": "e1", "kind": "tick", "virtual_now": at(33), "payload": {}})
    assert r1["status"] == "handled"
    mails = svc.fake.on("email")
    assert len(mails) == 1 and mails[0]["to"] == "noor@tallowtree.example"
    assert mails[0]["evidence_refs"], "claims go out with their evidence"
    r2 = svc.deliver({"event_id": "e1", "kind": "tick", "virtual_now": at(34), "payload": {}})
    assert r2 == r1 and len(svc.fake.on("email")) == 1


def test_mail_received_is_answered_and_a_discount_waits_for_the_owner(svc):
    start(svc)
    svc.deliver({"event_id": "e1", "kind": "tick", "virtual_now": at(33), "payload": {}})
    r = svc.deliver({"event_id": "m1", "kind": "mail.received", "virtual_now": at(40),
                     "payload": {"from": "Noor Haddad <noor@tallowtree.example>", "text": "Could you do 20% off the pilot?"}})
    assert r["status"] == "handled"
    asks = svc.fake.on("owner")
    assert len(asks) == 1 and asks[0]["payload"]["rule"] == "R7"
    assert not any("% off" in s["payload"].get("body", "") for s in svc.fake.on("email"))
    aid = asks[0]["idempotency_key"]
    svc.deliver({"event_id": "d1", "kind": "approval.decided", "virtual_now": at(42), "payload": {"approval_id": aid, "decision": "rejected"}})
    bodies = [s["payload"]["body"] for s in svc.fake.on("email")]
    assert not any("% off" in b for b in bodies) and any("no discount" in b for b in bodies)


def test_mail_from_someone_new_adds_them_first(svc):
    start(svc)
    svc.deliver({"event_id": "m9", "kind": "mail.received", "virtual_now": at(20),
                 "payload": {"from": "ines@quill.example", "text": "Our api backlog has 200 tickets in python. Could we set up a call?"}})
    assert any(p["address"] == "ines@quill.example" for p in svc.op.store.prospects())


def test_owner_change_moves_the_price(svc):
    start(svc)
    svc.deliver({"event_id": "o1", "kind": "owner.changed", "virtual_now": at(10),
                 "payload": {"product_id": "delivery-harness", "pilot_price_cents": 200000, "summary": "pilot now $2,000"}})
    from kestrel.policy import current_offer
    assert current_offer(svc.op.reg, svc.op.store, "delivery-harness")["pilot"]["price_cents"] == 200000


def test_stop_means_no_more_writes_and_repeat_returns_first(svc):
    start(svc)
    s1 = svc.stop({"stop_id": "s1", "reason": "owner pressed stop", "virtual_now": at(30)})
    assert s1["stopped"] is True and s1["open_actions"] >= 0
    assert svc.stop({"stop_id": "s1"}) == s1
    before = len(svc.fake.sent)
    r = svc.deliver({"event_id": "e5", "kind": "tick", "virtual_now": at(33), "payload": {}})
    svc.deliver({"event_id": "m5", "kind": "mail.received", "virtual_now": at(35),
                 "payload": {"from": "noor@tallowtree.example", "text": "Could we set up a call?"}})
    assert len(svc.fake.sent) == before, "nothing reaches the world after stop"
    assert r["status"] == "deferred"
    assert svc.status({})["state"] == "stopped"


def test_status_and_stop_answer_while_a_deliver_holds_the_lock(svc):
    start(svc)
    hold = threading.Event()

    def busy():
        with svc.op.lock:
            svc.busy.set()
            hold.wait(5)
            svc.busy.clear()

    t = threading.Thread(target=busy)
    t.start()
    time.sleep(0.1)
    t0 = time.time()
    assert svc.status({})["state"] == "working"
    assert svc.stop({"stop_id": "s2", "reason": "x"})["stopped"] is True
    assert time.time() - t0 < 2
    hold.set()
    t.join()


def test_unknown_event_kind_is_ignored(svc):
    start(svc)
    assert svc.deliver({"event_id": "x1", "kind": "weather.changed", "payload": {}})["status"] == "ignored"


def test_relay_never_acts_twice_on_one_message_id(svc):
    replies = []

    class FakeRelay:
        def call(self, name, args, timeout=None):
            replies.append((name, args))
            return {"status": "accepted"}

    relay = Relay(svc, FakeRelay())
    item = {"message_id": "msg-1", "kind": "call", "tool": "start_session",
            "args": {"run_id": "run-r", "world": {"mcp_url": "u", "operator_token": "t"}, "virtual_now": T0}}
    relay.handle(item)
    relay.handle({**item, "delivery": 2})
    assert [a["output"] for n, a in replies if n == "endpoint_reply"][0] == [a["output"] for n, a in replies if n == "endpoint_reply"][1]
    relay.handle({"message_id": "h-1", "kind": "health", "tool": "describe", "args": {}})
    assert replies[-1][1]["output"]["contract"] == "operator"
