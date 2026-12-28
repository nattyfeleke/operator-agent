# Architecture

Kestrel runs one business's sales work as a set of agents behind one gate. The same rules and store serve two
run modes:

| Mode | Where | Used for | Entry point |
|---|---|---|---|
| **Sandbox mode** | Locally, against `kestrel/world.py` (fake mail, calendar, orders) and `market/prospects.yaml` (30 simulated prospects) | Building and testing every rule end to end over 28 virtual days | `kestrel/week.py` |
| **Market mode** | Sim Hours worlds over Operator contract v1 (relay transport), where the world brings its own CRM, calendar, team chat, channels and policy pages | The graded practice and final runs | `kestrel/simhours.py` → `kestrel/crm_mode.py` |

The two modes are honest about their difference. Sandbox mode runs the full LangGraph pipeline with five agents.
Market mode (`MarketAgent` in `crm_mode.py`) is a smaller, mostly rule-based state machine. It was written when
the practice world turned out to carry its own business (products, prices, rules and leads in its policy pages and
CRM) rather than ours. Both share the store design, idempotency keys, kill switch and trace format. See
[CLAIMS.md](CLAIMS.md) for what this means for each claim.

## Registries: the business lives in data, not code

Four registries in `registry/`, each checked against a JSON schema in `registry/schemas/` when the agent starts:

| Registry | Holds | Who changes it |
|---|---|---|
| Owner (`owner.yaml`) | Who the owner is (a fictional stand-in), the goal (6 qualified calls in 28 days), what only the owner approves (price, discount, new template, pilot order, rule change, new claim), voice, calendar slots | The owner |
| Products (`products/*.yaml`) | What each product delivers and for whom, fit and no-fit signs, price and pilot terms, approved discounts, templates, **claims with the files that prove them**, and limits | The owner |
| Agents (`agents/*.yaml`) | Each agent's role, tools, tier per action, context recipe, triggers and model budget. Entries inherit (`conversation` → `prospect-facing` → `base`), so a shared rule is written once | The developer |
| Rules (`rules.yaml`) | R1–R14, each with its tier (`act`, `approve`, `never`) | The owner |

Why run from registries:

- **The owner can change the business without a code change.** A new price, product or template is a new version
  of an entry, recorded with who changed it and why (`lineage`).
- **Nothing can be claimed without proof.** On load, every claim's evidence file is checked in the Week 2 repo. If
  one is missing, the agent refuses to start, and rule R4 refuses any message citing a claim that isn't in the entry.
- **Every action can be traced back.** Each trace step records the versions it acted under
  (`agent@v1`, `owner@v1`, `rules@v1`), so a result can be tied to the exact offer and rules in force.
- **The public offer cannot drift from what the agents use.** `OFFER.md` and `RULES.md` are generated from the
  entries (`python -m kestrel.registry --render`).

What it costs: the YAML has to be kept valid and versioned, and the startup check is strict. A missing Week 2
file stops the agent rather than letting it run with an unproven claim. Market mode reads the world's own business
(its policy pages and CRM) instead of these entries, because the Sim Hours world brings its own products and rules.

## Agents (sandbox mode)

Each agent is a registry entry (`registry/agents/*.yaml`, schema `registry/schemas/agent.schema.json`) with a role,
tools, a tier per action, a context recipe and a model budget.

| Agent | Job | Model |
|---|---|---|
| `lead` | Routes each event to the specialist whose trigger it is, runs the heartbeat, writes a forecast before the campaign and scores it weekly | none |
| `research` | Adds teams the product can help to the pipeline, with the fit reason | none |
| `outreach` | First messages and follow-ups from approved templates, inside the contact cap (R2) | optional, 600 tokens/step, $0.25/day cap |
| `conversation` | Reads each reply (as data, R9), answers from evidence, books calls, hands off what the offer does not cover | optional, 800 tokens/step, $0.25/day cap |
| `pilot` | Turns an approved pilot into an order on the product's delivery channel (Factory contract v1 `submit_order` / `order_status`) and tracks it | none |

The model is optional everywhere: with `KESTREL_NO_MODEL=1` every agent uses plain code and templates, and the
graded and tested numbers in this repo were all produced that way or with the model only classifying inbound mail.

### Why five agents and not one

1. **Smaller context.** Each step loads only its own agent's recipe, so a model, when used, reads less and is
   cheaper. The lead routes on event kinds and needs no prospect history; outreach needs the template and offer, not
   the replies.
2. **Least privilege.** Each agent can call only the tools in its registry entry. The order tool (`submit_order`)
   belongs to the pilot agent alone. If a model step goes wrong, the damage is limited to that agent's tools.
3. **Untrusted text stays in one place.** A prospect's own words reach only the conversation agent (R9: replies are
   data). That agent cannot place an order; it can only draft one, and the gate refuses it (trace seq 197).
4. **One owner per decision.** Pricing comes from `policy.current_offer()`, orders from the pilot agent, and approvals
   from the gate. A wrong answer has one place to look.

**Measured on the local four-week run** ([evals/results/split-effect.md](evals/results/split-effect.md), script
`evals/split_effect.py`). At each of the 388 context-building steps, we compared the real context with the context one
all-in-one agent would load for the same event:

| | Five agents | One agent |
|---|---|---|
| Mean context per step | 285 tokens | 669 tokens (2.3× more) |
| Total context over the run | 110,522 tokens | 259,399 tokens |
| Tools a step that reads prospect text could call | 5 (no `submit_order`) | 14 (all, `submit_order` included) |

**What the split cost:** more code (five recipes, routing), and one event can need two agents (a reply that says
"yes" is handed from conversation to pilot). **Not measured:** errors per run with one agent. We did not build a
one-agent version, so this measures what each step must read and could do, not how a single agent would behave.

## One event, end to end (sandbox mode)

```
event (tick / reply / owner decision / owner change / new prospect)
  │
  ├─ inbox: event_id already seen? → return the first answer, do nothing
  ▼
lead agent routes it ──► specialist drafts actions (each with a fixed key, e.g. pilot:p03)
  ▼
policy gate (kestrel/policy.py), in this order:
  kill switch (R13) → never-rules (R1 R2 R4 R6 R9 R14) → wait-rules (R3 R5 R7 R8 R10) → agent tier → unknown = wait
  │            │                     │
  │          never: logged,         wait: approval request (id = key#hash of the content);
  │          not sent               the graph thread pauses (LangGraph interrupt)
  ▼                                     │
 act ◄──────── owner approves ─────────┘  (the gate runs again: rules may have changed while it waited)
  ▼
outbox row (pending) → world write with the idempotency key → outbox row done → trace line → memory update
```

The graph (`kestrel/graph.py`) is `draft → gate → wait_for_owner → act → save`. It is checkpointed to SQLite
(`SqliteSaver`, `durability="sync"`), so a process killed at any node resumes at that node.

## Market mode (Sim Hours)

`kestrel/simhours.py` implements the five contract tools and the relay loop:

| Tool | Behaviour |
|---|---|
| `describe` | contract `operator`, version `1`, name, version |
| `start_session` | Accepts within the 60 s limit, opens `var/simhours/<run_id>/`, then (in a background thread) lists the world's tools and channels, reads the policy pages and CRM leads, asks each person one question, and starts outreach. Same `run_id` → same answer |
| `deliver` | Routes `mail.received`, `owner.changed`, `approval.decided`, `chat.message`, `tick`, `call.updated`, `delivery.updated`. Same `event_id` → same stored answer. Answers `accepted` before the deadline if the work is still running |
| `status` | Open approvals and retries, from its own DB connection (answers fast while a deliver runs) |
| `stop` | Writes `control.json` at once; every later write is refused |

`MarketAgent` (`kestrel/crm_mode.py`) handles each event in this order: retry anything that failed in an outage
(same key) → finish questions left over from Day 0 → dispatch the event → trace. Its main decisions:

- **Opt-out first** (R1/R4 of the world): recorded with `crm_record_opt_out`; a colleague who writes in
  independently is recorded with `crm_record_inbound_contact` and answered alone.
- **A capability we do not have** (from the evidence catalogue's NOT list): an honest decline and a reasoned
  hand-off to the owner.
- **A discount**: never without a written owner approval (`crm_request_discount`, then
  `teamchat_request_approval`); list price only; the lead is handed to the owner with the reason.
- **A call request**: the earliest free owner slot by day, booked with a fixed key.
- **A pilot order**: only on a commitment ("ready to order"), at the price in force, never in a blocked start week,
  and, for a company under the owner's size limit, only after written approval (nothing outward before it).
- **An owner change**: the new price and rules applied in the CRM (`crm_apply_owner_policy`); engaged prospects
  told once; pending approvals asked again at the new price.

## Persistence and exactly-once

| Mechanism | Where |
|---|---|
| Every world write has a deterministic key (`order:ord-c1-product-a`, `stage:c1:call_booked`, `call:c1`) passed as the world's `idempotency_key` | `crm_mode.py` `write()`, `runtime.py` outbox |
| A key is stored as `done` only after the world confirms; an error *result* (e.g. a 503 during an outage) is stored as `failed` and retried with the same key at the next event | `crm_mode.py` `write()` / `retry_pending()` |
| Events are deduplicated by `event_id`; contract answers by `run_id`, `event_id`, `stop_id` | `simhours.py` answers DB, `store.py` inbox |
| The graph is checkpointed after every node | `graph.py` |
| Approvals carry a hash of the content; a changed content (e.g. new price) is asked again | `policy.py`, `crm_mode.py` `on_owner_change()` |
| Kill switch: `control.json` is checked before every write, by the gate and by the world client | `policy.py`, `crm_mode.py` `write()` |

Crash tests kill the process mid-run and restart it: the sandbox run ends the same and sends nothing twice
(`tests/test_week.py::test_week_with_a_crash_ends_the_same_and_sends_nothing_twice`,
`tests/test_operator.py::test_crash_after_send_before_save_is_not_sent_twice`). The published restart run kills the
full four-week run twice and resumes it: it ends with the same 72 emails, 16 calls, 1 order and 9 owner notes as the
uninterrupted run, by the same keys (`evals/results/restart-week-2026-12-26.txt`, `traces/restart-week/`,
`memory/restart-week/`).

## Memory (three scopes)

`store.py` keeps scoped, versioned memory: **prospect** (what a person told us), **work** (commitments and
in-flight work, e.g. `promise:` entries that are never trimmed from context), **business** (owner changes such as a
new price). A new entry replaces the old one (the old row keeps `replaced_by`); `forget` blanks a value and keeps
why. In market mode the same roles are played by the run's `market.db` (`kv`: price overrides, approval size,
blackout weeks, answers; `leads`; `approvals`; `writes`). Exports are in `memory/`.

## Triggers, heartbeat and learning

Triggers are the event kinds above. The lead agent's heartbeat (sandbox) or the world's `tick` (market) runs due
follow-ups (at most two, three days apart, never closing a quiet lead early), retries, approval polls and kickoff
notes. Learning: the lead agent writes a forecast before the campaign and scores it each week
(`runtime.py` `score_forecast`), recording a verdict such as "replies below forecast: follow up sooner".

## Observability

`kestrel/trace.py` writes one `trace.v1` line per step (trigger, agent, context sources and size, model and cost,
action, tier, outcome, reason, effects). `dashboard/server.py` shows a run live (pipeline, approvals, alerts, cost,
kill switch). `dashboard/run_report.py` turns a finished Sim Hours run into one HTML page (conversations, every
action, token use).
