from scripts.compare_rz_shadow import journal,shadow
from test_rz_trace import trace,profile
import sqlite3
import pytest


def test_foreign_schema_refused(tmp_path):
    path=tmp_path/"rz_shadow_v1.sqlite3"
    db=sqlite3.connect(path)
    db.execute("CREATE TABLE other(n INTEGER)")
    db.commit()
    db.close()
    before=path.read_bytes()
    with pytest.raises(ValueError,match="FOREIGN"):
        journal.AuditStore(tmp_path)
    assert path.read_bytes()==before


def test_payload_is_immutable(tmp_path):
    _,e=trace()
    w=shadow.ShadowWorker(profile(e))
    signal={"risk":2,"notify":[],"cooldown":9}
    assert w.observe(signal,e) is signal
    e.as_dict()["decision"]["allowed"]=False
    db=journal.AuditStore(tmp_path)
    w.drain(db)
    assert db.rows()[0]["plan"]["reference_entry"]=="108"
    assert signal=={"risk":2,"notify":[],"cooldown":9}
    assert {r[0] for r in db.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}==journal.TABLES
    db.close()
