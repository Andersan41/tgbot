from scripts.compare_rz_shadow import journal,shadow
from test_rz_trace import trace,profile


def test_overflow_restore_and_db_failure(tmp_path):
    f,e=trace()
    db=journal.AuditStore(tmp_path)
    w=shadow.ShadowWorker(profile(e,1))
    base=b"original"
    for event in (f.events[0],e):
        assert w.observe(base,event) is base
    assert w.counts["dropped"]==1 and w.recovery_from==e.available_utc
    w.drain(db)
    w.recover(db,f.events)
    assert len(db.pending())==1 and w.recovery_from is None
    db.close()
    assert w.observe(base,e) is base
    w.drain(db)
    assert w.halted and w.counts["storage_error"]==1
    assert w.observe(base,e) is base
