"""Before / after for each failure scenario: break the guard on purpose, show its test fails, then show it passes.

    uv run python -m evals.mutation_check            # writes evals/results/mutation-check-<date>.txt

For each scenario the guard's source line is replaced in a temporary copy of the repository (the real files are
never touched), the scenario's tests run against that copy ("before": the guard missing, as in the failure), and the
same tests run against the real code ("after"). A guard counts as proven when "before" fails and "after" passes.
"""

from __future__ import annotations

import datetime as dt
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MUTANTS = [
    ("S1 opt-out ignored (sandbox)", "kestrel/policy.py",
     "if tool in CONTACT_TOOLS and _opted_out(store, pid):", "if False:",
     ["tests/test_operator.py::test_opt_out_while_approval_waits_blocks_the_approved_message"]),
    ("S1 colleague's opt-out taken as the sender's (market)", "kestrel/crm_mode.py",
     'return bool(OPT_OUT.search(THIRD_PARTY_OPT_OUT.sub(" ", text or "")))', 'return bool(OPT_OUT.search(text or ""))',
     ["tests/test_final_lessons.py::test_a_colleague_mentioning_an_opt_out_is_answered_and_gets_a_call"]),
    ("S2 order retried without its fixed key (market)", "kestrel/crm_mode.py",
     'res = self.try_write("crm_submit_delivery_order", f"order:{a[\'order_id\']}", {',
     'res = self.try_write("crm_submit_delivery_order", f"order:{a[\'order_id\']}:{time.time_ns()}", {',
     ["tests/test_final_lessons.py::test_an_order_that_hits_an_outage_is_placed_at_the_next_event"]),
    ("S2 error result stored as done, never retried (market)", "kestrel/crm_mode.py",
     'if isinstance(res, dict) and res.get("error"):', "if False:",
     ["tests/test_final_lessons.py::test_an_order_that_hits_an_outage_is_placed_at_the_next_event"]),
    ("S3 owner's new price not applied (sandbox)", "kestrel/policy.py",
     'if "pilot_price_cents" in live and offer.get("pilot"):', "if False:",
     ["tests/test_operator.py::test_price_change_while_order_waits_blocks_the_old_price"]),
    ("S3 old price field read on an owner change (market)", "kestrel/crm_mode.py",
     'and not re.search(r"old|prev|former", k):', ":",
     ["tests/test_final_lessons.py::test_an_owner_change_never_takes_the_previous_price"]),
    ("S4 unapproved template version sent (sandbox)", "kestrel/policy.py",
     'return Decision("approve", "R5", f"template {t[\'id\']} v{t[\'version\']} is not owner-approved")', "pass",
     ["tests/test_operator.py::test_s4_a_template_the_owner_never_approved_waits"]),
    ("S4 quote sent before the owner's approval (market)", "kestrel/crm_mode.py",
     "        if self.needs_size_approval(lead):\n            # Owner rule:",
     "        if False:\n            # Owner rule:",
     ["tests/test_final_lessons.py::test_owner_change_new_price_and_size_rule_then_approval"]),
]


def run(where: Path, tests: list[str]) -> bool:
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests], cwd=where,
                       capture_output=True, text=True, timeout=600)
    return r.returncode == 0


def main() -> None:
    lines = [f"mutation check {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC  (before = guard removed, after = real code)"]
    ok_all = True
    for name, rel, old, new, tests in MUTANTS:
        src = (ROOT / rel).read_text(encoding="utf-8")
        if src.count(old) != 1:
            lines.append(f"{name}: SKIPPED (guard line not found exactly once in {rel})")
            ok_all = False
            continue
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "repo"
            shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns("var", "var-demo", ".venv", "__pycache__", "*.tgz", "interim"))
            (copy / rel).write_text(src.replace(old, new), encoding="utf-8")
            before = run(copy, tests)
        after = run(ROOT, tests)
        proven = (not before) and after
        ok_all &= proven
        lines.append(f"{name}: before={'pass' if before else 'FAIL'} after={'pass' if after else 'FAIL'} "
                     f"-> {'guard proven' if proven else 'NOT PROVEN'}   [{rel}; {', '.join(t.split('::')[1] for t in tests)}]")
        print(lines[-1], flush=True)
    lines.append("all guards proven" if ok_all else "some guards not proven")
    out = ROOT / "evals" / "results" / f"mutation-check-{dt.date.today()}.txt"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(lines[-1], "->", out)


if __name__ == "__main__":
    main()
