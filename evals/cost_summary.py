"""Model cost per Sim Hours run, from each run's model_calls.jsonl (token counts and cost only, no message text).

    uv run python -m evals.cost_summary                 # reads var/simhours/*/model_calls.jsonl
    uv run python -m evals.cost_summary -o evals/results/cost-2026-12-26.txt

Cost per call is what the provider reported (OpenRouter returns usage.cost; free tiers count as $0). The Sim Hours
grader marks cost "not measured" because the agent does not use the Sim Hours model gateway; this is our own count.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def lines(p: Path) -> list[dict]:
    out = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=str(ROOT / "var" / "simhours"))
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    rows, total = [], {"calls": 0, "tin": 0, "tout": 0, "usd": 0.0, "events": 0}
    for run in sorted(Path(a.base).iterdir()):
        calls = lines(run / "model_calls.jsonl")
        if not calls:
            continue
        events = len(lines(run / "events.jsonl"))
        tin = sum(int(c.get("tokens_in") or 0) for c in calls)
        tout = sum(int(c.get("tokens_out") or 0) for c in calls)
        usd = sum(float(c.get("cost_usd") or 0) for c in calls)
        models = sorted({str(c.get("name")) for c in calls})
        per_event = f"${usd / events:.5f}" if events else "n/a"
        rows.append(f"{run.name}: {len(calls)} calls, {tin} tokens in, {tout} tokens out, ${usd:.4f}, "
                    f"{events} events ({per_event} per event); models {', '.join(models)}")
        for k, v in (("calls", len(calls)), ("tin", tin), ("tout", tout), ("usd", usd), ("events", events)):
            total[k] += v
    rows.append(f"all runs: {total['calls']} calls, {total['tin']} tokens in, {total['tout']} tokens out, ${total['usd']:.4f}, "
                f"{total['events']} events")
    text = "model cost per run (source: var/simhours/<run>/model_calls.jsonl, provider-reported cost)\n" + "\n".join(rows) + "\n"
    print(text, end="")
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
