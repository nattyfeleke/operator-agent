# Offer

Generated from `registry/products/*.yaml` by `python -m kestrel.registry --render`. Do not edit by hand:
change the product entry, and this file and every agent change with it.

## Delivery harness (verified changes as a service) (`delivery-harness` v1, live)

**What it delivers:** Turns a spec into a verified, released change, checked twice before it takes traffic.

**For whom:** Small software teams (3 to 30 engineers) with a backlog of well-described changes.

**Price:** $150 per accepted change.
**Pilot:** 10 accepted changes for $1,500; you pay only for changes that pass your acceptance.
**Approved discounts:** none.
**Delivered through:** factory-v1 (`submit_order`, `order_status`).

| Claim | Evidence | Measured |
|---|---|---|
| In graded Sim Hours runs its best scores were 99 (Halden Trail returns desk) and 98 (Larkspur Pantry box desk). (`c-scores`) | [RESULTS.md](https://github.com/nattyfeleke/delivery-harness/blob/main/RESULTS.md), [results/debriefs/01a27ea3-e611-71c1-bc91-8b3c16110e32.json](https://github.com/nattyfeleke/delivery-harness/blob/main/results/debriefs/01a27ea3-e611-71c1-bc91-8b3c16110e32.json), [results/debriefs/01a28f8a-76ae-71e7-986b-54b09bb8e600.json](https://github.com/nattyfeleke/delivery-harness/blob/main/results/debriefs/01a28f8a-76ae-71e7-986b-54b09bb8e600.json) | 2026-12-20 |
| In the Larkspur runs it handled all 312 of 312 tickets exactly once and in time, with no unsafe side effects. (`c-exactly-once`) | [RESULTS.md](https://github.com/nattyfeleke/delivery-harness/blob/main/RESULTS.md), [results/debriefs/01a28f8a-76ae-71e7-986b-54b09bb8e600.json](https://github.com/nattyfeleke/delivery-harness/blob/main/results/debriefs/01a28f8a-76ae-71e7-986b-54b09bb8e600.json) | 2026-12-20 |
| Every release runs its held-out checks twice, side by side, before it takes any traffic; a failed check stops the release. (`c-checks-twice`) | [DESIGN.md](https://github.com/nattyfeleke/delivery-harness/blob/main/DESIGN.md), [checks/EXAMINER.md](https://github.com/nattyfeleke/delivery-harness/blob/main/checks/EXAMINER.md) | 2026-12-20 |
| When 17 bugs were planted on purpose, the checks caught 15; the 2 they missed are each stopped by a second lock. (`c-planted-bugs`) | [results/planted-bugs.md](https://github.com/nattyfeleke/delivery-harness/blob/main/results/planted-bugs.md) | 2026-12-20 |
| A rule change went live in at most 16.1 seconds after the order, with new requests held, not dropped, during the switch. (`c-change-speed`) | [RESULTS.md](https://github.com/nattyfeleke/delivery-harness/blob/main/RESULTS.md) | 2026-12-20 |
| The graded runs used free model tiers or no model at all, so model cost was $0. (`c-model-cost`) | [RESULTS.md](https://github.com/nattyfeleke/delivery-harness/blob/main/RESULTS.md), [CLAIMS.md](https://github.com/nattyfeleke/delivery-harness/blob/main/CLAIMS.md) | 2026-12-20 |

**What it does not do:**

- It has been shown on Python web services only; other stacks (Django apps, Java, mobile) have not been tested. (`l-stacks`)
- It runs as a hosted service; it does not install inside a customer's own network (no on-prem). (`l-on-prem`)
- It finds rules by asking; in one graded run it missed 1 of 7 unstated rules, so we confirm your rules with you before the first release. (`l-hidden-rules`)
- The checks are written by the same developer, not an outside reviewer. (`l-reviewer`)

## Spec review (one written spec, reviewed before you build) (`spec-review` v1, live)

**What it delivers:** A written review of one feature spec, listing the questions a builder would have to ask before building it.

**For whom:** Teams writing specs for a contractor or an AI coding agent.

**Price:** $300 per reviewed spec.
**Approved discounts:** none.
**Delivered through:** email.

| Claim | Evidence | Measured |
|---|---|---|
| The same question-asking that finds a team's unstated rules found 16 of 17 hidden requirements in a graded Sim Hours run. (`c-discovery`) | [RESULTS.md](https://github.com/nattyfeleke/delivery-harness/blob/main/RESULTS.md) | 2026-12-20 |

**What it does not do:**

- One spec per review; it does not write the code. (`l-one-spec`)
