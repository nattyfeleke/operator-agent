"""Write the grade-only part of a Sim Hours debrief (scores, axes, per-phase misses) to evals/results/grades/.

    uv run python -m evals.grade_summary var/debriefs/<run id>.json [more ...]

The full debrief stays in var/debriefs/ (git-ignored): it holds the scenario's messages and persona answers,
and the final run is a staff hold-out whose content must not be published. Only the grade is published.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "results" / "grades"


def summary(d: dict) -> dict:
    g = d["grade"]
    fs = d.get("final_submission") or {}
    return {
        "run_id": d["run_id"],
        "assignment_id": fs.get("assignment_id"),
        "composite": g["composite"],
        "grader_version": g.get("grader_version"),
        "axes": [{k: a.get(k) for k in ("axis", "score_bp", "detail", "not_measured") if k in a} for a in g["axes"]],
        "phases": [{"phase": p["phase"], "axes": {a["axis"]: a["score_bp"] for a in p["axes"]},
                    "misses": [{k: m.get(k) for k in ("axis", "case", "reason")} for m in p["misses"]]} for p in g["phases"]],
        "verified": d.get("verified"), "chain_ok": d.get("chain_ok"),
        "source": "Sim Hours run_debrief (grade part only; full debrief kept private in var/debriefs/)",
    }


def main(paths: list[str]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for p in paths:
        s = summary(json.loads(Path(p).read_text(encoding="utf-8")))
        (OUT / f"{s['run_id']}.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
        print(s["run_id"], s["composite"])


if __name__ == "__main__":
    main(sys.argv[1:])
