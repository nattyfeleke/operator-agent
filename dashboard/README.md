# Live dashboard

A local page that shows what the operator agent is doing while it runs: the pipeline, every step as it
happens, what waits for the owner, alerts, model use, and a kill switch.

Standard library only (Python 3.12+). It listens on `127.0.0.1` only.

## Run it

From the `operator-agent` folder, in two terminals:

```bash
python -m dashboard.demo                         # terminal 1: scripted demo feed (writes var-demo/)
python -m dashboard.server --state var-demo      # terminal 2: then open http://localhost:8800
```

For the real agent, leave out `--state` (it reads `var/`, or `OPERATOR_STATE_DIR`).
Add `?once` to the URL for a single load without the live stream (screenshots).

The demo is **not a run**: every line it writes carries `"demo": true`, and the page shows a DEMO banner.
Its numbers must never be quoted in RESULTS.md or CLAIMS.md.

## Where the numbers come from

Nothing is stored by the dashboard. Every figure is derived from the agent's trace files on each change
(`state.py`). The prospect states, approvals, alerts, counts and costs therefore always match the
traces/ folder that is handed in.

| Tile | Derived from |
|---|---|
| Goal | prospects whose last `effects.prospect_state` is in `goal.json` `count_states` |
| Messages sent | steps with a send tool and outcome `done` or `retried` |
| Waiting for owner | approvals whose last status is `pending` |
| Blocked by policy | steps with outcome `refused` (and how many on a `never` tier) |
| Duplicates skipped | steps with outcome `duplicate` |
| Faults | steps with outcome `failed` (and `retried`) |
| Model cost | sum of `model.cost_usd`; tokens are `tokens_in + tokens_out` |

## The kill switch

**STOP ALL** writes `control.json` (`{"stopped": true, "at", "by", "reason"}`, replaced atomically) and
appends the press to `control.log.jsonl`. The agent checks `control.json` before every action and does
nothing until it reads `"stopped": false` again (**RESUME**). A POST without the page's `X-Dashboard`
header is refused (403), so another web page cannot press it.

## Trace format (`trace.v1`)

One JSON object per line in `<state>/traces/*.jsonl`, appended, never rewritten.

```json
{
  "schema": "trace.v1",
  "session": "sess-01",
  "seq": 42,
  "step": "s-0042",
  "ts": "2026-12-25T06:10:00+00:00",
  "vt_ms": 129600000,
  "trigger": {"kind": "reply", "ref": "evt-881"},
  "agent": "conversation",
  "context": {"sources": ["prospect:p04", "offer@v2"], "tokens": 1840, "budget": 6000, "kept_out": ["other prospects"]},
  "model": {"name": "gemini-flash-lite", "tokens_in": 1840, "tokens_out": 210, "cost_usd": 0.0},
  "action": {"tool": "world_channel_send", "summary": "Answered Tom's stack question"},
  "tier": "act",
  "outcome": "done",
  "reason": "claim limited to what the evidence shows",
  "policy_rule": "R4",
  "evidence": ["week2/RESULTS.md"],
  "prospect": "p02",
  "effects": {
    "prospect_new": {"id": "p02", "name": "…", "company": "…", "role": "…"},
    "prospect_state": "replied",
    "state_reason": "…",
    "approval": {"id": "a-2", "what": "…", "status": "pending | approved | refused | edited", "note": "…"},
    "alert": {"level": "critical | serious | warning | good | info", "text": "…"}
  }
}
```

- `trigger.kind`: `start`, `reply`, `schedule`, `heartbeat`, `owner`, `pilot_status`, `new_prospect`, `kill_switch`.
- `tier`: `act`, `act_tell`, `approve` (wait for the owner), `never`.
- `outcome`: `done`, `held`, `refused`, `duplicate`, `failed`, `retried`, `stopped`.
- `model` is `null` for a step that ran plain code.
- Pipeline states: `new`, `contacted`, `replied`, `call_booked`, `pilot_ordered`, `handed_to_owner`,
  `declined`, `opted_out` (any other state gets its own column).
- `goal.json`: `{"measure", "target", "days", "count_states", "demo"}`.

## Run report (after a Sim Hours run)

```bash
uv run python -m dashboard.run_report var/simhours/<run id>     # writes var/simhours/<run id>/report.html
```

One HTML file, no server: open it in a browser. It shows the goal and counts, each lead's stage history,
every conversation as a thread (questions and answers, emails in and out, messages to the owner), every
action in order (click a row for the raw call and result), and model calls with tokens and cost.
It reads only the run folder (`world_calls.jsonl`, `traces/`, `market.db`, `events.jsonl`, `asks.jsonl`,
`model_calls.jsonl`, `metrics.jsonl`) and never `session.json`, which holds the world token.
Runs made before 2026-12-26 have no `asks.jsonl` or `model_calls.jsonl`: their answers are shortened
and their token use shows as "not logged".
