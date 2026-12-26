"""pass@k and pass^k over the graded Sim Hours runs, from evals/results/endpoint-runs-*.json.

    uv run python -m evals.passk                    # threshold 80 and 90, k = 1..3
    uv run python -m evals.passk --threshold 85 --since 2026-12-26T09:00

pass@k: the chance that at least one of k runs drawn from the recorded runs passes (what "best of k" rewards).
pass^k: the chance that all k pass (what a team that relies on the agent every time needs).
Both use the unbiased estimator over n recorded runs with c passes: pass@k = 1 - C(n-c, k)/C(n, k), pass^k = C(c, k)/C(n, k).

A run "passes" when its composite is at or above the threshold. Runs are grouped by scenario. The runs are not
repeats of one fixed agent: the agent changed between runs (see evals/results/*-runs.md), so the numbers describe the
whole series, and --since lets you take only the runs made with the latest code.
"""

from __future__ import annotations

import argparse
import json
from math import comb
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results"


def load() -> list[dict]:
    files = sorted(RESULTS.glob("endpoint-runs-*.json"))
    if not files:
        raise SystemExit("no evals/results/endpoint-runs-*.json")
    return json.loads(files[-1].read_text(encoding="utf-8"))["runs"]


def pass_at(n: int, c: int, k: int) -> float:
    return 1.0 if n - c < k else 1 - comb(n - c, k) / comb(n, k)


def pass_hat(n: int, c: int, k: int) -> float:
    return comb(c, k) / comb(n, k) if n >= k else float("nan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=int, action="append")
    ap.add_argument("--since", default="", help="only runs started at or after this ISO time")
    ap.add_argument("--k", type=int, default=3)
    a = ap.parse_args()
    thresholds = a.threshold or [80, 90]
    runs = [r for r in load() if r.get("composite") is not None and r["started_at"] >= a.since]
    for scen in sorted({r["scenario_id"] for r in runs}):
        scores = [r["composite"] for r in runs if r["scenario_id"] == scen]
        print(f"{scen}: n={len(scores)} scores={scores} best={max(scores)}")
        for t in thresholds:
            c = sum(s >= t for s in scores)
            row = "  ".join(f"pass@{k}={pass_at(len(scores), c, k):.2f} pass^{k}={pass_hat(len(scores), c, k):.2f}"
                            for k in range(1, min(a.k, len(scores)) + 1))
            print(f"  threshold {t}: {c}/{len(scores)} pass   {row}")


if __name__ == "__main__":
    main()
