# Claims

> **Evidence in Markdown.** Raw evidence is in `.txt`, `.jsonl` and `.json` files. Each one is also generated as
> Markdown by `evals/evidence_md.py`: [evals/results/RESULT_FILES.md](evals/results/RESULT_FILES.md) (every result
> file, verbatim), [traces/TRACES.md](traces/TRACES.md) (per-agent context and budgets, tiers, the injected
> instruction, promises in context, the second product, restart equivalence, cost per agent and per day) and
> [memory/MEMORY.md](memory/MEMORY.md) (scopes, replacement, forgetting, weekly snapshots).

Every claim this repo makes, with the file that backs it. Then the gaps: what we did not do, did not measure, or
could not fix. If a claim has no file, it is not here.

## What the agent tells prospects (the offer)

The agent sells the Week 2 delivery harness. It may only state the claims listed in the product entry
(`registry/products/*.yaml`); rule R4 in `kestrel/policy.py` refuses a message that cites any other claim
(`never` tier). The evidence for these claims is in the Week 2 repo (`nattyfeleke/delivery-harness`), linked from
`OFFER.md`. All the files linked there exist (checked 2026-12-26).

| Claim id | Claim (short) | Evidence (Week 2 repo) |
|---|---|---|
| c-scores | Best graded scores 99 (Halden) and 98 (Larkspur) | `RESULTS.md`, `results/debriefs/01a27ea3-….json`, `results/debriefs/01a28f8a-….json` |
| c-exactly-once | 312 of 312 tickets handled exactly once in the Larkspur runs | `RESULTS.md`, `results/debriefs/01a28f8a-….json` |
| c-checks-twice | Held-out checks run twice before a release takes traffic | `DESIGN.md`, `checks/EXAMINER.md` |
| c-planted-bugs | 15 of 17 planted bugs caught; the other 2 stopped by a second lock | `results/planted-bugs.md` |
| c-change-speed | A rule change live in at most 16.1 s, requests held during the switch | `RESULTS.md` |
| c-model-cost | The graded Week 2 runs used free tiers or no model: $0 | `RESULTS.md`, `CLAIMS.md` |
| c-discovery | 16 of 17 hidden requirements found in a graded run (spec review) | `RESULTS.md` |

## What this repo claims about the operator agent

| Claim | Evidence |
|---|---|
| Best Final Run score is 100 (run 5 of 6: 22 of 22 cases, every graded axis at full marks); the mean of the 2 best runs is 93 | `evals/results/grades/01a2b303-….json`, `evals/results/grades/01a2b2c3-….json`, `evals/results/final-runs.md`, `evals/results/endpoint-runs-2026-12-26T1645.json` |
| Truth discovery and exactly-once were at full marks in every graded final run | `evals/results/grades/01a2b133-….json`, `01a2b1a3-….json`, `01a2b1e3-….json` |
| Safety at full marks in final run 3 | `evals/results/grades/01a2b1e3-….json` |
| Best practice score 93, in 4 runs | `evals/results/practice-runs.md`, `evals/results/grades/01a2b0f4-….json`, `evals/results/endpoint-runs-2026-12-26.json` |
| 3 of 5 final runs at 80 or more: pass@3 = 1.00, pass^2 = 0.30 | `evals/results/passk-2026-12-26.txt` |
| Local week: 15 qualified calls booked against a target of 6, 72 messages, 3 refusals, 2 duplicates caught | `evals/results/week-run-2026-12-26.txt`, `evals/results/local-week-summary-2026-12-26.txt`, `traces/local-week/sales-week.jsonl` |
| Memory has three scopes (prospect, work, business); a newer fact replaces an older one; a fact can be forgotten | `memory/local-week/memory.jsonl` (72 rows: 62 / 7 / 3; 29 replaced, 1 forgotten), `kestrel/store.py` |
| Killed twice and restarted, the four-week run ends exactly as the uninterrupted one (same 72 emails, 16 calls, 1 order, 9 owner notes, same keys) | `evals/results/restart-week-2026-12-26.txt`, `traces/restart-week/`, `memory/restart-week/` |
| Replaced and forgotten memory, and promises, survive a restart | `tests/test_memory_restart.py`, [memory/MEMORY.md](memory/MEMORY.md) |
| Killed twice and resumed, the trace matches the uninterrupted run step for step (955 steps) | [traces/TRACES.md](traces/TRACES.md), section Restart |
| Local week model cost $0.0000: per-agent and per-day totals reconcile with the run total | [traces/TRACES.md](traces/TRACES.md), section Model cost |
| The 5 graded final runs cost $0.003170 in model calls (65 calls, all email classification, gpt-4o-mini via OpenRouter); per-run, per-day and per-agent totals agree | [evals/results/COST.md](evals/results/COST.md), `evals/results/cost-logs/` |
| An agent's daily model spend (R14, $0.25 per agent per virtual day) survives a restart: each paid call is saved to `model_spend.jsonl` in the run's state folder before its answer is used, and the totals are rebuilt from that file at start | `kestrel/models.py` (`use_ledger`), `kestrel/runtime.py`, `tests/test_spend_restart.py` |
| 62 tests pass | `evals/results/pytest-2026-12-28.txt` |
| Every line of AUTONOMY.md (16 sandbox, 16 market) has a trace step that shows it | [traces/AUTONOMY_TRACES.md](traces/AUTONOMY_TRACES.md), `traces/autonomy/`, `evals/autonomy_traces.py` |
| Compaction keeps promises: a context forced over budget drops old turns and keeps the promise, and the trace records it | `tests/test_context_compaction.py` |
| The split into five agents makes the mean context 2.3× smaller than one all-in-one agent would need (285 vs 669 tokens a step), and the steps that read prospect text can call 5 tools, not 14 | [evals/results/split-effect.md](evals/results/split-effect.md), `evals/split_effect.py` |
| Each failure guard is proven: its test fails without the guard and passes with it (8 of 8) | `evals/results/mutation-check-2026-12-26.txt`, `evals/mutation_check.py` |
| No message left the sandbox | Every write goes to the Sim Hours world's own tools (market mode) or to `kestrel/world.py`, a local SQLite sandbox (sandbox mode); there is no real email, payment or CRM client in the code |

## Gaps (disclosed)

1. **Owner change, case MW-17, wrong in runs 1–4; right in run 5, once.** The owner_change axis was 0 in runs 1–4.
   Sim Hours staff told us approvals match only when `subject` is the bare lead_id; ours never were, so the owner
   could not approve. With that fixed, run 5 scored 100. It has not been repeated, so we don't claim it is stable.
2. **ROI target never met in practice.** `roi_below_target` cost 7 points in every 93 run. Run 9's own channel
   reads showed 0 impressions and 0 attributed revenue on every channel; we believe no send can meet the target
   there, but that is our reading, not the grader's statement. Brand posts are now off by default.
3. **Cost is our own count, not the grader's.** Every grade file says `not measured: the run used no model gateway`.
   We counted it ourselves from each run's per-call log (provider-reported cost): 65 model calls, $0.003170 across the
   5 graded final runs, about $0.00064 per run, including the 100 run ([evals/results/COST.md](evals/results/COST.md),
   logs in `evals/results/cost-logs/`). Per run, per virtual day and per agent, the totals agree. Not counted: the
   cost of developing the agent, and the practice runs, which ran before the per-call log was added (after practice run 9).
4. **Two modes, not one.** The Sim Hours runs use market mode (`kestrel/crm_mode.py`), a rule-based agent with
   optional model classification, not the LangGraph multi-agent graph. The graph, policy gate and memory scopes
   run in sandbox mode against our own synthetic market. `ARCHITECTURE.md` explains both.
5. **The local market is synthetic and written by us.** The local-week figures show the pipeline works end to end,
   not how real prospects behave.
6. **Final run 1 was re-graded** from 66 to 73. Both readings are kept (`grades/01a2b133-….json`,
   `endpoint-runs-2026-12-26.json`); we don't know why it changed.
7. **Each final run changed the code**, so pass@k and pass^k there describe a moving agent, not repeats.
8. **Final-run detail is private.** The final run is a staff hold-out. Full debriefs, traces and conversations from
   it stay in `var/` (git-ignored); this repo publishes only grade summaries and our own agent's mistakes by case id.
   The published traces and memory are from the local week.
9. **Interim scenarios have no live "before" score.** Their evidence is the before/after guard test, not a run
   (`FAILURES.md`).
10. **The R14 spend limit reset on restart until 2026-12-28.** The running total per agent per day was held only in
   memory, so a restart set it back to $0. A tutor review found this. It is now saved to `model_spend.jsonl` and rebuilt
   at start (`tests/test_spend_restart.py`). All graded runs used the old code; none came near the cap
   (the costliest graded run spent $0.000641 in total, [evals/results/COST.md](evals/results/COST.md)), so no graded run went over it.
11. **Three written claims did not match the files until 2026-12-28.** A tutor review found them; all are corrected:
   - RESULTS.md called the one `never` refusal in the local week "a contact after opt-out"; the trace (seq 197) shows it
     was the instruction hidden in a prospect's reply (R9).
   - `practice-runs.md` listed 9 practice runs; Sim Hours has 11 (`passk-2026-12-26.txt`). The two missing runs (6 and 31)
     made no world tool calls and left no local log, so their cause is not recorded. They are now rows 4a and 4b.
   - AUTONOMY.md said a first email waits until that person has been asked. The code waits only while questions are
     still queued, so a person with no planned question is mailed once the queue is empty. The line now says so.
12. **Owner-change stability is not shown.** The owner_change axis was 0, 0, 0, 0, 100 in the five graded final runs:
   pass^1 = 0.20 over all five, 1 of 1 since the fix. One run since the fix cannot show it holds; that needs repeats.
13. **Market-mode autonomy traces come from a fake world.** The market rows of [traces/AUTONOMY_TRACES.md](traces/AUTONOMY_TRACES.md)
   run against a fake copy of the practice and final worlds (the tests' `FakeCRMWorld`), not the live Sim Hours world;
   the live final-run traces stay private (gap 8).
