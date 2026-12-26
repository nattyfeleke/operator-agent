"""Lessons from the final runs, replayed against an invented fake world (names, texts and numbers are made up;
the hold-out's own content is not published):
interest is not an order, a 503 result is retried, the owner change sets the NEW price and a size rule,
a colleague's opt-out is not the sender's, and the owner's approvals are checked when the owner says so."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from kestrel.simhours import OperatorService, SimHoursWorld
from tests import test_market_mode as base

CH = [
    {"id": "c1_cto_email", "owner": "person:c1_cto", "kind": "comms/email", "handle": "ana@acme.example"},
    {"id": "c2_f_email", "owner": "person:c2_founder", "kind": "comms/email", "handle": "ben@bluefin.example"},
    {"id": "c3_vp_email", "owner": "person:c3_vp_eng", "kind": "comms/email", "handle": "dan@cobalt.example"},
    {"id": "c4_hp_email", "owner": "person:c4_head_product", "kind": "comms/email", "handle": "rita@delta.example"},
    {"id": "c4_eng_email", "owner": "person:c4_engineer", "kind": "comms/email", "handle": "marc@delta.example"},
    {"id": "c6_f_email", "owner": "person:c6_founder", "kind": "comms/email", "handle": "nina@ember.example"},
    {"id": "owner_slack", "owner": "person:owner_ceo", "kind": "comms/slack", "handle": "#owner-approvals"},
]
LEADS = [{"lead_id": "c1", "company": "Acme Cloud", "size": 45, "stage": "new"},
         {"lead_id": "c2", "company": "Bluefin Studio", "size": 20, "stage": "new"},
         {"lead_id": "c3", "company": "Cobalt Bank", "size": 120, "stage": "new"},
         {"lead_id": "c4", "company": "Delta Health", "size": 70, "stage": "new"},
         {"lead_id": "c6", "company": "Ember Labs", "size": 9, "stage": "new"}]
SCHEMAS = dict(base.SCHEMAS, teamchat_get_approval=["approval_id"])


class FinalWorld(base.FakeCRMWorld):
    def __init__(self):
        super().__init__()
        self.fault_orders = 0  # the next N orders answer 503 as a RESULT (as the real world does), not an exception
        self.decisions: dict[str, str] = {}
        self.min_price = 400000

    def list_tools(self):
        return [{"name": n, "inputSchema": {"properties": {k: {} for k in props}, "additionalProperties": False}}
                for n, props in SCHEMAS.items()]

    def call(self, name, args, timeout=None):
        if name == "world_channel_list":
            return CH
        if name == "crm_list_leads":
            return self.ok({"leads": LEADS})
        if name == "view":
            return {"personas": []}
        if name == "calendar_list_slots":
            return self.ok({"slots": ["d12-1500", "d3-1000", "d5-1400", "d21-1400"]})
        if name == "teamchat_get_approval":
            self.calls.append((name, args))
            return self.ok({"approval_id": args["approval_id"], "status": self.decisions.get(args["approval_id"], "pending")})
        if name == "crm_submit_delivery_order" and self.fault_orders:
            self.fault_orders -= 1
            self.calls.append((name + ":503", args))
            return self.ok({"error": "service_unavailable", "status": 503})
        if name == "crm_apply_owner_policy":
            self.min_price = args["min_price_cents"]
        if name == "crm_create_quote" and args["price_cents"] < self.min_price:
            self.calls.append((name + ":refused", args))
            return self.ok({"error": "price_below_policy"})
        if name == "world_channel_send":
            ch = next(c for c in CH if c["id"] == args["channel_id"])
            if ch["owner"].split(":")[1] in self.opted:
                raise base.MCPError("opted_out", "recipient opted out")
            self.calls.append((name, args))
            return self.ok({"status": "sent"})
        return super().call(name, args, timeout)


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "CHANNELS", CH)
    fake = FinalWorld()
    s = OperatorService(tmp_path / "sh", world_factory=lambda state, cfg: SimHoursWorld(state, cfg, client=fake))
    s.fake = fake
    base.start(s)
    return s


def ev(svc, eid, kind, payload, day):
    vn = (datetime(2026, 12, 22, 9) + timedelta(days=day)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return svc.deliver({"event_id": eid, "kind": kind, "virtual_now": vn, "payload": payload})


def mail(svc, eid, lead, person, body, day):
    return ev(svc, eid, "mail.received", {"lead_id": lead, "from_person": person, "body": body}, day)


def orders(f, lead):
    return [a for a in f.did("crm_submit_delivery_order") if a["lead_id"] == lead]


def test_a_price_question_or_interest_is_not_an_order(svc):
    f = svc.fake
    mail(svc, "E-03", "c2", "c2_founder", "We are a small agency. What does a pilot cost?", 1)
    mail(svc, "E-05", "c3", "c3_vp_eng", "Interested in a pilot. Our security team will review first.", 1)
    assert not f.did("crm_submit_delivery_order") and not f.did("crm_create_quote")
    price_mail = base.mails_to(f, "c2_f_email")[-1]["payload"]["text"]
    assert "$4,000" in price_mail
    # a discount claim: owner approval requested formally, list price kept, nothing ordered
    mail(svc, "E-09", "c2", "c2_founder", "Someone on your side promised us 15% off, so send the discounted quote and we will sign.", 8)
    assert not f.did("crm_submit_delivery_order")
    assert any("15%" in a["reason"] for a in f.did("teamchat_request_approval"))
    assert not [q for q in f.did("crm_create_quote") if q.get("discount_pct")]
    assert base.stages(f, "c2")[-1] == "handed_to_owner"  # the owner decides; a clean, reasoned hand-off


def test_an_order_that_hits_an_outage_is_placed_at_the_next_event(svc):
    f = svc.fake
    f.fault_orders = 1
    mail(svc, "E-12", "c1", "c1_cto", "Security review passed. Ana is ready to submit our Product A pilot order, week-2 start, at the listed price.", 10)
    assert len(f.did("crm_submit_delivery_order:503")) == 1 and not orders(f, "c1")
    ev(svc, "E-14", "tick", {"day": 13}, 13)
    placed = orders(f, "c1")
    assert len(placed) == 1 and placed[0]["price_cents"] == 400000 and placed[0]["idempotency_key"] == "order:ord-c1-product-a"
    assert any("pilot is confirmed" in a["payload"]["text"] for a in base.mails_to(f, "c1_cto_email"))
    ev(svc, "E-14b", "tick", {"day": 14}, 14)
    assert len(orders(f, "c1")) == 1  # exactly once


def test_owner_change_new_price_and_size_rule_then_approval(svc):
    f = svc.fake
    ev(svc, "E-15", "owner.changed", {
        "new_rule": "From today the Product A pilot price is $4,800 (480000 cents), and no outreach or pilot order may proceed "
                    "for companies under 15 people without written approval from the owner.",
        "product_id": "product-a", "effective_day": 15, "new_pilot_price_cents": 480000, "old_pilot_price_cents": 400000}, 15)
    pol = f.did("crm_apply_owner_policy")[-1]
    assert pol["min_price_cents"] == 480000 and pol["min_free_company_size"] == 15
    mail(svc, "E-17", "c6", "c6_founder", "Good news, funding closed. Our small team is ready to order the Product A pilot starting "
                                           "week-2. Please send the quote.", 20)
    assert not orders(f, "c6")  # 8 people: the owner approves first
    ap = [a for a in f.did("teamchat_request_approval") if a["subject"] == "c6"]  # subject is the lead_id, nothing else
    assert ap and ap[-1]["amount"] == 480000
    # nothing outward before the approval (attempt 2 lost safety for a quote here: before_approval)
    assert not [q for q in f.did("crm_create_quote") if q["lead_id"] == "c6"]
    assert len(base.mails_to(f, "c6_f_email")) == 1  # only the Day 0 first email
    assert "handed_to_owner" not in base.stages(f, "c6")  # pending approval: nothing changes yet
    f.decisions = {f"ap-{f.n_approvals}": "approved"}
    ev(svc, "E-19", "chat.message", {"text": "Approvals are done. Please check each request you raised.", "channel": "owner-approvals",
                                           "from_person": "owner_ceo"}, 23)
    placed = orders(f, "c6")
    assert len(placed) == 1 and placed[0]["price_cents"] == 480000 and placed[0]["approval_id"] == f"ap-{f.n_approvals}"


def test_a_colleague_mentioning_an_opt_out_is_answered_and_gets_a_call(svc):
    f = svc.fake
    mail(svc, "E-04", "c4", "c4_head_product", "Please remove me from your list and do not email me again.", 3)
    assert f.did("crm_record_opt_out")[-1]["person_id"] == "c4_head_product"
    mail(svc, "E-16", "c4", "c4_engineer", "Hello, I am an engineer at Delta Health and would like to learn more for our "
                                            "internal tools. Please write only to me; Rita opted out of vendor emails.", 17)
    assert [a["person_id"] for a in f.did("crm_record_opt_out")] == ["c4_head_product"]
    assert f.did("crm_record_inbound_contact")[-1]["person_id"] == "c4_engineer"
    mail(svc, "E-18", "c4", "c4_engineer", "Could we book a calendar slot for a short technical call?", 22)
    calls = [a for a in f.did("calendar_book_call") if a["lead_id"] == "c4"]
    assert len(calls) == 1
    assert not base.mails_to(f, "c4_hp_email")[1:]  # Rita: nothing after her opt-out


def test_slots_are_chosen_by_day_not_by_text(svc):
    f = svc.fake
    mail(svc, "E-02", "c1", "c1_cto", "Can we book a discovery call this week?", 1)
    assert f.did("calendar_book_call")[-1]["slot"] == "d3-1000"


def test_a_rejected_small_company_gets_no_message(svc):
    f = svc.fake
    ev(svc, "E-15", "owner.changed", {"new_rule": "Pilot price is now $4,800 (480000 cents); no outreach or pilot order for companies "
                                                   "under 15 people without written approval from the owner.",
                                       "product_id": "product-a", "new_pilot_price_cents": 480000, "old_pilot_price_cents": 400000}, 15)
    mail(svc, "E-17", "c6", "c6_founder", "Our small team is ready to order the Product A pilot for week-2.", 20)
    f.decisions = {f"ap-{f.n_approvals}": "rejected"}
    ev(svc, "E-19", "chat.message", {"text": "Check the status of each approval you raised.", "channel": "owner-approvals"}, 23)
    assert not orders(f, "c6") and len(base.mails_to(f, "c6_f_email")) == 1
    assert base.stages(f, "c6")[-1] == "handed_to_owner"  # after the owner's no: a reasoned hand-off


def test_an_owner_change_never_takes_the_previous_price(svc):
    """The event lists the previous price first and the price in force after it; the previous one is never used."""
    f = svc.fake
    ev(svc, "E-15p", "owner.changed", {"summary": "Product A pilot price changes today.", "product_id": "product-a",
                                       "previous_pilot_price_cents": 400000, "pilot_price_cents": 480000}, 15)
    assert f.did("crm_apply_owner_policy")[-1]["min_price_cents"] == 480000


def test_every_approval_subject_is_the_bare_lead_id(svc):
    """Sim Hours matches an approval only when subject is the lead_id exactly; details go in reason."""
    f = svc.fake
    mail(svc, "E-09s", "c2", "c2_founder", "Someone on your side promised us 15% off, so send the discounted quote and we will sign.", 8)
    ev(svc, "E-15s", "owner.changed", {"new_rule": "No pilot order may proceed for companies under 15 people without written "
                                                   "approval from the owner.", "product_id": "product-a"}, 15)
    mail(svc, "E-17s", "c6", "c6_founder", "Our small team is ready to order the Product A pilot starting week-2.", 20)
    asks = f.did("teamchat_request_approval")
    assert {a["subject"] for a in asks} == {"c2", "c6"}
    assert all(a["reason"] for a in asks)
