"""The whole simulated sales week, start to end, and the same week with a crash in the middle."""

from __future__ import annotations

import sqlite3

import yaml

from kestrel.market import ROOT
from kestrel.week import run

EXPECTED = {p["id"]: p["expected_end"] for p in yaml.safe_load((ROOT / "market" / "prospects.yaml").read_text(encoding="utf-8"))["prospects"]}


def ends(state) -> dict:
    db = sqlite3.connect(state / "kestrel.db")
    got = dict(db.execute("SELECT prospect, state FROM pipeline").fetchall())
    db.close()
    return {pid: got.get(pid, "not_added") for pid in EXPECTED}


def world_rows(state) -> dict:
    db = sqlite3.connect(state / "sandbox.db")
    out = {t: sorted(r[0] for r in db.execute(f"SELECT key FROM {t}")) for t in ("mail", "calls", "orders")}
    db.close()
    return out


def test_week_reaches_every_end_state_the_market_allows(tmp_path):
    st = tmp_path / "week"
    op = run(st)
    assert ends(st) == EXPECTED
    assert op.status()["goal"]["achieved"] >= 6
    assert len(list((st / "memory").glob("week-*.json"))) == 4


def test_week_with_a_crash_ends_the_same_and_sends_nothing_twice(tmp_path, monkeypatch):
    clean, crashed = tmp_path / "clean", tmp_path / "crashed"
    run(clean)
    import kestrel.week as wk

    class Died(BaseException):
        pass

    def die(code):
        raise Died()

    monkeypatch.setattr(wk.os, "_exit", die)
    try:
        run(crashed, crash_after=120)
    except Died:
        pass
    run(crashed)  # restart: recovers and finishes
    assert ends(crashed) == EXPECTED
    assert world_rows(crashed) == world_rows(clean)
