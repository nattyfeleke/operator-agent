"""Memory lifecycle across a restart: a replaced fact stays replaced, a forgotten one stays forgotten (value erased,
the fact of forgetting kept), and a promise survives. A restart is a new Store on the same file."""

from kestrel.store import Store


def test_replace_and_forget_survive_a_restart(tmp_path):
    db = tmp_path / "kestrel.db"
    s = Store(db)
    s.remember("prospect", "p1", "team_size", 8, "reply:p1:1", 100)
    s.remember("prospect", "p1", "team_size", 12, "reply:p1:2", 200)  # a newer fact replaces the old one
    s.remember("prospect", "p2", "phone", "+000", "reply:p2:1", 100)
    s.forget("prospect", "p2", "person asked to be forgotten", 300)
    s.remember("work", "p1", "promise:discount", "owner will answer by Friday", "reply:p1:2", 200)
    s.db.close()

    s2 = Store(db)  # the restart
    assert s2.recall("prospect", "p1") == {"team_size": 12}
    old, new = s2.recall_entries("prospect", "p1")
    assert old["replaced_by"] == new["id"] and old["source"] == "reply:p1:1"
    assert s2.recall("prospect", "p2") == {}
    (gone,) = s2.recall_entries("prospect", "p2")
    assert gone["value"] is None and gone["forgotten_reason"] == "person asked to be forgotten"
    assert s2.recall("work", "p1") == {"promise:discount": "owner will answer by Friday"}
    s2.remember("prospect", "p1", "team_size", 12, "reply:p1:3", 400)  # the same fact again is not a new entry
    assert len(s2.recall_entries("prospect", "p1")) == 2
