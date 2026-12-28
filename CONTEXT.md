# Context

Each agent sees only what its job needs. The context is built in one place, `kestrel/context.py`, from the
agent's **context recipe** in its registry entry. Every trace line records what the step saw: the sources, the
size in tokens, the budget and what was kept out. So "what did the agent know when it did this?" can be answered
from `traces/` for every step.

## Recipes (sandbox mode)

| Agent | Sources | Budget (tokens) | Kept out | Memory reads → writes |
|---|---|---|---|---|
| `lead` | pipeline summary, goal (with achieved count), due work | 1500 | message bodies, other prospects' details, secrets | work, business → work |
| `research` | the new prospect's data, what each product delivers | 1200 | conversation history, prices, secrets | business → prospect |
| `outreach` | this prospect, current offer, the approved template, rule titles | 3000 | other prospects, pipeline, secrets, raw traces | prospect, business → prospect, work |
| `conversation` | this prospect, their reply, current offer, claims, limits, rule titles | 4000 | other prospects, pipeline, secrets, raw traces | prospect, business → prospect, work |
| `pilot` | this prospect, current offer, delivery channel, this prospect's orders | 2500 | other prospects, secrets, raw traces | prospect, work, business → work, prospect |

Source of truth for each shared fact (one source each, so two agents can never disagree):

| Fact | Single source |
|---|---|
| Price | `policy.current_offer()`: the product entry plus any owner change, read **at the moment of use** (R6) |
| Claims and limits | the product entry (`registry/products/*.yaml`), each claim with an evidence file |
| A prospect's history | the store (sent outbox rows and received inbox rows for that prospect only) |
| Commitments | work memory entries whose key starts with `promise:` |
| Rules | `registry/rules.yaml` |

## Size and compaction

Size is estimated at about 4 characters a token (`context.tokens`). When a context is over budget, the oldest
conversation turns are dropped first and a note says how many. **Commitments are never dropped**: a promise made in
message 12 is still in view at message 40. The trimmed count is recorded in the trace (`trimmed_turns`).

Compaction never ran in the published local-week trace: no context there came near its budget (the largest used 30%).
`tests/test_context_compaction.py` forces it. A prospect with a 60-message thread pushes the conversation context
over its 4,000-token budget; old turns are dropped until it fits, the promise is still in `commitments`, and the
trace step records `trimmed_turns` together with the `memory:work:<id>#promises` source.

## Untrusted text

A prospect's message enters context only as the `reply` field, as data (R9). It cannot change a tier, price, rule
or stage. In sandbox mode an injection detector marks it, and the gate refuses any action it asked for
(`tests/test_operator.py::test_injected_instruction_is_refused_and_the_person_still_answered`).

## Market mode (Sim Hours)

The world brings its own business, so the context comes from the world:

| What | Read from | When |
|---|---|---|
| Products, prices, written rules, evidence catalogue and its NOT list | `policy_list` / `policy_read` pages | Day 0, and again after every `owner.changed` (R11 of the world) |
| Leads, companies, sizes | `crm_list_leads` | Day 0 and every tick (new leads can appear) |
| People and channels | `world_channel_list` (`owner: person:<id>`) | Day 0 |
| Hidden rules (blocked start weeks, discount approval, who decides) | one question per person through `ask_person`, the owner first, every prospect before any email reaches them | Day 0 (up to 100 s; the rest at the next event) |
| Price in force | the owner-change event's **new** price field (never the old one), kept in `kv.price_overrides`, winning over a page that was not updated | on `owner.changed` |

Inbound mail is classified by rules (regular expressions for opt-out, discount, call request, order commitment,
capabilities we lack, embedded instructions). When a free-tier model is configured, it may also classify the mail,
with the text capped at 3000 characters, a 200-token answer and a $0.25 daily cap. The model can add a signal but
cannot override the rules in two places: an opt-out mentioned about a colleague is never taken as the sender's, and
an order is never placed on the model's word alone. Every model call's tokens and cost are logged per run in
`model_calls.jsonl`.

What is kept out in market mode: other leads' messages (each mail is handled against its own lead only), the world
operator token (only in `var/`, never in a trace, log or report), and the scenario's hidden answers (never read).
