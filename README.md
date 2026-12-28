# Kestrel: an operator agent that sells the delivery harness

> **Evidence in Markdown.** Raw evidence is in `.txt`, `.jsonl` and `.json` files. Each one is also generated as
> Markdown by `evals/evidence_md.py`: [evals/results/RESULT_FILES.md](evals/results/RESULT_FILES.md) (every result
> file, verbatim), [traces/TRACES.md](traces/TRACES.md) (per-agent context and budgets, tiers, the injected
> instruction, promises in context, the second product, restart equivalence, cost per agent and per day) and
> [memory/MEMORY.md](memory/MEMORY.md) (scopes, replacement, forgetting, weekly snapshots).

Kestrel is a persistent, multi-agent sales operator for one small business. It sells the Week 2
[delivery harness](https://github.com/nattyfeleke/delivery-harness) (verified changes as a service) to simulated
software teams. It finds and writes to prospects, answers them from evidence, books calls, and turns signed pilots
into orders on the harness's own front door (Factory contract v1). It follows the owner's written rules. Anything
risky waits for the owner, and a kill switch stops every agent at once.

Test mode only: every prospect is simulated, every message stays inside a sandbox or a Sim Hours world, and no
money moves.

## Results at a glance

| What | Result | File |
|---|---|---|
| Final run (Sim Hours staff hold-out, mean of the 2 best of up to 6) | **100** in attempt 5 (22 of 22 cases, every axis at full marks; cost not measured). Two best: 100 and 86, mean 93 | [evals/results/final-runs.md](evals/results/final-runs.md), [grades/01a2b303-….json](evals/results/grades/01a2b303-0130-70c2-aa42-a8e74681763b.json) |
| Practice rehearsal (Sim Hours) | 93 best, in 5 runs (11 graded runs in total) | [evals/results/practice-runs.md](evals/results/practice-runs.md), [endpoint-runs-2026-12-26.json](evals/results/endpoint-runs-2026-12-26.json) |
| pass@k / pass^k | final, threshold 80: 3 of 5 pass, pass@3 = 1.00, pass^2 = 0.30 (n = 5) | [evals/results/passk-2026-12-26.txt](evals/results/passk-2026-12-26.txt) |
| Local 28-day market (30 simulated prospects) | goal 15 of 6 qualified calls; 72 messages; 0 model spend | [evals/results/week-run-2026-12-26.txt](evals/results/week-run-2026-12-26.txt), [local-week-summary](evals/results/local-week-summary-2026-12-26.txt) |
| Tests | 62 tests (S1–S4 scenarios, crash/restart, the contract, final-run lessons, spend cap across a restart, compaction, a trace for each autonomy line) | [evals/results/](evals/results/) |

Full detail, including what is **not** proven, is in [RESULTS.md](RESULTS.md) and [CLAIMS.md](CLAIMS.md).

## The documents

| File | What it answers |
|---|---|
| [OFFER.md](OFFER.md) | What is sold, at what price, with which evidence (generated from `registry/products/`) |
| [RULES.md](RULES.md) | The owner's 14 rules, their tier and where each is enforced (generated from `registry/rules.yaml`) |
| [ARCHITECTURE.md](ARCHITECTURE.md) | The agents, the two run modes, how one event flows, persistence and exactly-once |
| [CONTEXT.md](CONTEXT.md) | What each agent sees, from which source, at what size, and what is kept out |
| [AUTONOMY.md](AUTONOMY.md) | What the system does alone, what it tells the owner, what waits, what it never does |
| [FAILURES.md](FAILURES.md) | The failure scenarios (S1–S4) and the final-run failures, each with its cause, test and fix |
| [RESULTS.md](RESULTS.md) | Every result with the file behind it |
| [CLAIMS.md](CLAIMS.md) | Every claim with its evidence, and every known gap |
| [OWNER_NOTE.md](OWNER_NOTE.md) | For the owner: what to know before trusting the system |
| [traces/AUTONOMY_TRACES.md](traces/AUTONOMY_TRACES.md) | One trace for every line of AUTONOMY.md |
| [evals/results/split-effect.md](evals/results/split-effect.md) | What the split into five agents changes, measured |
| `market/` | The local simulated market: 30 prospects with set behaviours and expected end states, and the owner's script |
| `memory/` | Memory exported from the runs (three scopes: prospect, work, business) |
| `traces/` | One JSON line per step of the runs (`trace.v1`) |
| `evals/` | pass^k, grade summaries, saved test and run outputs, runs logs |

## Run it

Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest                                             # all tests (about 4 minutes)
KESTREL_NO_MODEL=1 uv run python -m kestrel.week --state var/try1   # the local 28-day market, no model calls
uv run python -m dashboard.server --state var/try1 --port 8801      # live dashboard, then open http://localhost:8801
uv run python -m kestrel.simhours                          # the Sim Hours operator endpoint over the relay (needs .env)
uv run python -m dashboard.run_report var/simhours/<run id>  # one-page report of a Sim Hours run
uv run python -m evals.passk                               # pass@k and pass^k from the recorded runs
```

`.env` (never committed): `KESTREL_RELAY_URL`, `KESTREL_RELAY_KEY`, optional `OPENROUTER_API_KEY` (free-tier model,
used only to help classify inbound mail), and `WEEK2_REPO` (path to the delivery-harness checkout, whose files are the
evidence for every claim).

## Code map

| Path | Job |
|---|---|
| `registry/` | Owner, products, agents and rules as YAML, each checked against a JSON schema in `registry/schemas/` |
| `kestrel/registry.py` | Loads and validates the registry; renders OFFER.md and RULES.md |
| `kestrel/store.py` | SQLite: inbox, outbox, approvals, pipeline, schedule, scoped memory |
| `kestrel/policy.py` | The gate: act / act and tell / wait for the owner / never |
| `kestrel/context.py` | Builds each agent's context from its recipe |
| `kestrel/agents.py` | Lead, research, outreach, conversation and pilot agents |
| `kestrel/graph.py`, `runtime.py` | The LangGraph graph (draft → gate → wait → act → save) and its runner |
| `kestrel/world.py`, `market.py`, `week.py` | The local sandbox world, simulated prospects and the 28-day run |
| `kestrel/simhours.py` | Operator contract v1: `describe`, `start_session`, `deliver`, `status`, `stop`, over the relay |
| `kestrel/crm_mode.py` | Market mode for Sim Hours worlds that bring their own CRM, calendar, chat and policy pages |
| `kestrel/models.py` | Free-tier model calls with a per-agent daily cost cap, saved so it survives a restart |
| `dashboard/` | Live dashboard and per-run report |
