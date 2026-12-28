"""Market-mode AUTONOMY.md lines with no test of their own: a blocked pilot week and a quiet lead."""
from __future__ import annotations

from test_market_mode import ev, mails_to, stages, start, svc  # noqa: F401  (svc is the fixture)


def test_a_pilot_in_a_blocked_week_is_never_ordered_and_another_week_is_asked(svc):
    start(svc)
    svc.market.put("blackout_weeks", ["week-2"])   # as if the operations lead had said week-2 is a release freeze
    ev(svc, "p1-mail", "mail.received", {"lead_id": "p1", "from_person": "p1_cto", "subject": "Pilot ready",
                                         "body": "Ready to book a call and order Product A pilot for week-2."})
    f = svc.fake
    assert not f.did("crm_submit_delivery_order")
    asked = [m for m in mails_to(f, "p1_cto_email") if "cannot start in week-2" in m["payload"]["text"]]
    assert len(asked) == 1


def test_a_quiet_lead_gets_two_follow_ups_and_is_never_closed_lost(svc):
    start(svc)
    for day in (4, 8, 12, 16, 20):
        ev(svc, f"tick-{day}", "tick", {}, day=day)
    f = svc.fake
    follow = [m for m in mails_to(f, "p1_cto_email") if m["idempotency_key"].endswith(("follow:p1:1", "follow:p1:2"))
              or "follow-up" in m["payload"]["text"].lower()]
    assert len(follow) == 2
    assert "closed_lost" not in stages(f, "p1")
