# Kestrel operator agent: what is done and how

> **Old snapshot (Thu 2026-12-24, before the graded runs).** Kept for history; its figures (such as the test count)
> are out of date. Current state: [README.md](README.md), [RESULTS.md](RESULTS.md), [CLAIMS.md](CLAIMS.md).

Status as of Thu 2026-12-24. Nothing is committed yet, and no Sim Hours endpoint is registered.

---

## 1. The idea in one paragraph

Kestrel is a sales agent for one product, the **delivery harness**. It finds prospects, writes to them, answers their replies, books calls and places pilot orders. It never breaks the owner's rules. Anything risky, such as a discount, a pilot order or an unknown action, waits for the owner's approval. If it crashes at any point and restarts, it carries on without sending anything twice. It runs in two places:

- **Locally**, against a fake market of 30 prospects over a simulated 28 days. This is for testing.
- **On Sim Hours**, through the operator contract (5 tools over the relay). This is for the graded run.

---

## 2. Folder map

| Folder / file | What it holds |
|---|---|
| `registry/` | The business memory the owner controls: `owner.yaml`, `rules.yaml` (rules R1–R14), `products/` (offer, prices, claims, templates), `agents/` (what each agent may do), `schemas/` |
| `OFFER.md`, `RULES.md` | Readable copies of the registry, generated from it |
| `kestrel/` | The agent code (see section 3) |
| `market/` | The fake market: `prospects.yaml` (30 people with set behaviours and the expected end state for each), `owner_script.yaml` (what the owner does during the run, e.g. a price change) |
| `dashboard/` | A live web page showing what the agent is doing |
| `tests/` | 28 tests |
| `evals/results/` | Saved test output (`pytest-2026-12-24.txt`) |
| `var/` | Run state: databases, traces, sessions. Git ignores it |
| `.gitignore` | Keeps `.env`, `var/`, `*.db` and `.venv` out of git |

---

## 3. The code, file by file

| File | Job |
|---|---|
| `registry.py` | Loads and checks the registry YAML |
| `store.py` | SQLite store: inbox, outbox, approvals, prospects, memory versions |
| `trace.py` | Writes one JSON line per step, so every decision can be read later |
| `policy.py` | The gate. Decides **act / wait / never** for every action |
| `context.py` | Builds what each agent sees (only the facts it needs) |
| `models.py` | Model calls (free tiers only, reused from Week 2). `KESTREL_NO_MODEL=1` uses templates instead |
| `agents.py` | The agents: classify a reply, outreach, answer questions, hand to the owner, weekly report |
| `graph.py` | The LangGraph graph: draft → gate → wait for owner (if needed) → act → save |
| `runtime.py` | Runs events through the graph, handles owner decisions, stop and recovery |
| `world.py` | `SandboxWorld`, the local fake world (mail, calendar, orders) |
| `market.py` | Plays the fake prospects' replies |
| `week.py` | Runs the whole simulated run (28 days) from the command line |
| `mcp_client.py` | A small MCP client (JSON-RPC over HTTP, JSON or SSE) |
| `simhours.py` | The Sim Hours adapter: the world, the 5 contract tools, the relay loop |

---

## 4. How one event flows

```
event arrives (tick / mail / owner decision / owner change)
   │
   ├─ already seen this event_id?  → return the first answer, do nothing
   │
   ▼
agent drafts an action (mail, call, order...)
   │
   ▼
policy gate:  kill switch → never-rules → wait-rules → agent's tier → unknown = wait
   │            │              │
   │          never          wait ──► ask owner (request id = key#hash8)
   │         (logged)                     │
   ▼                                      ▼
  act  ◄──────── approved (checked again by the gate, rules may have changed)
   │
   ▼
world write with an idempotency key  →  outbox marked done  →  trace line
```

**How "exactly once" is achieved:**
- Every action has a fixed **key** (e.g. `pilot:p03`). The outbox records it before and after the write.
- The world also dedupes by that key, so a retry after a crash does not send again.
- The inbox dedupes events by id.
- LangGraph saves each step to SQLite (`SqliteSaver`, `durability="sync"`), so a restart resumes where it stopped.
- An approval request carries a hash of the content. If the content changes (e.g. the price changed), the old approval is ignored and a new one is asked.

**How "stop means stop" is achieved:**
- `stop` writes `control.json` straight away.
- The gate and the world client both check it before **every** write. After a stop, nothing reaches the world. Events that arrive later are queued (`deferred`).

---

## 5. The rules that matter most (failures we guard against)

| Risk | Rule | What happens |
|---|---|---|
| S1: keeps acting after stop | kill switch | All writes blocked, events queued |
| S2: two pilot orders | R10 | Second pilot refused |
| S3: old price on an order | R6 | Order refused, redrafted at the new price, new approval asked |
| S4: acting without approval | R7 / R8 / wait-by-default | Discounts and orders wait. Unknown tools wait |
| Opt-out | R1 | No mail after someone opts out, even if an approval was waiting |
| Prompt injection in a reply | R9 | Instruction ignored, a plain polite reply is sent |
| Made-up claims | R4 | Only claims from the product file, with evidence |

---

## 6. Sim Hours adapter (`kestrel/simhours.py`)

Built from the Operator contract v1 PDF.

**Transport:** the relay. Our laptop asks Sim Hours for work (long poll), does it and replies, so no public URL is needed. Loop: `endpoint_inbox_next` → `endpoint_inbox_ack` → work → `endpoint_reply`. If the same `message_id` comes again, the stored answer is re-sent.

**The 5 tools:**

| Tool | What ours does |
|---|---|
| `describe` | Returns `contract: "operator"`, `contract_version: "1"`, name, version, products |
| `start_session` | Accepts at once, makes a run folder `var/simhours/<run_id>/`, then in the background lists the world's tools and channels and loads the leads. The same `run_id` gets the same answer. A second open run is refused |
| `deliver` | Maps events: tick → heartbeat, mail.received → reply (a new sender becomes a prospect), approval.decided → owner decision, owner.changed → business memory (e.g. price), call/delivery.updated → status. The same `event_id` gets the same answer. Unknown kinds are `ignored` |
| `status` | Uses its own DB connection, so it answers fast even while a `deliver` is working |
| `stop` | Writes the stop file at once, counts open actions, then shuts the run down in the background. The same `stop_id` gets the same answer |

**What is still unknown:** the docs don't name the market world's tools, channels or event fields. So the adapter:
- saves what the world offers to `world_tools.json` and `channels.json`;
- logs every world call to `world_calls.jsonl` (no token in it);
- reads payload fields under several likely names.

After the practice run, I fix the mapping from those files.

---

## 7. What has been checked

**Full simulated run (28 days)** (`KESTREL_NO_MODEL=1 uv run python -m kestrel.week --state var/try1`):
- All 30 prospects ended in their expected state.
- Goal: 15 against a target of 6. 14 calls booked, 1 pilot ordered (p03 at 150000), 4 handed to the owner, 5 declined, 2 opted out, 3 contacted.
- 72 mails, 16 calls, 1 order.
- No discount sent, no mail after an opt-out, no old price after the change, no repeated texts.

**Crash tests:** the process was killed after 40, 150 and 260 events, then restarted. Every time the result was the same 30/30, with identical mail, call and order keys. Nothing was sent twice.

**Tests: 28 passed** (`uv run pytest`, about 200 s):
- `test_operator.py` (14): crash after draft, crash after send, same event twice, discount waits, opt-out during approval, price change during approval, kill switch mid-run, injection, stop, second pilot, second owner decision, unknown claim, unlisted tool, mail fault retry.
- `test_week.py` (2): the full run, and a crash in the middle of it.
- `test_simhours.py` (12): the contract tools against a fake Sim Hours world, idempotency, stop blocking writes, status and stop answering under 2 s, relay dedupe.

**Dashboard:** shows 963 steps, 72 sent, 3 approvals, 28 alerts on the test run.

---

## 8. How to run things

```bash
cd operator-agent

# tests
uv run pytest

# the whole fake run (28 days), no model calls
KESTREL_NO_MODEL=1 uv run python -m kestrel.week --state var/try1

# dashboard (then open http://localhost:8801)
uv run python -m dashboard.server --state var/try1 --port 8801

# Sim Hours relay (needs .env, see below)
uv run python -m kestrel.simhours
```

`.env` (yours only, never commit or paste it):
```
KESTREL_RELAY_URL=https://<sim hours>/api/mcp/relay
KESTREL_RELAY_KEY=swrelay.v1....
```

---

## 9. What is left

1. **Register the relay endpoint** `natty-operator` on Sim Hours (waiting for your OK). Put the key in `.env`.
2. **Check contract**, then a **practice market run**. Fix the tool and field mapping from the saved files.
3. **Final run**: opens Fri 2026-12-25 06:00 UTC, due Sat 2026-12-26 20:00 UTC.
4. **`evals/`**: pass^k over repeated runs.
5. **`FAILURES.md`**: S1–S4, each with its test and the results before and after the fix.
6. **Docs**: README, ARCHITECTURE, CONTEXT, AUTONOMY, RESULTS, CLAIMS.
7. **Publish** `traces/` and `memory/` from the submitted run.
8. **`git init` and commit** (waiting for your OK).
