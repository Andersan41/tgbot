from scripts.compare_rz_shadow import journal
from test_rz_trace import trace,profile
import pytest


def test_duplicate_restart_and_conflict(tmp_path):
    _,e=trace()
    for _ in range(2):
        db=journal.AuditStore(tmp_path)
        db.append(e.as_dict(),profile(e))
        assert len(db.pending())==1
        assert db.db.execute("SELECT count(*) FROM rz_decisions").fetchone()[0]==7
        with pytest.raises(ValueError,match="CONFLICT"):
            db.append(dict(e.as_dict(),reason="changed"),profile(e))
        assert db.db.execute("SELECT count(*) FROM rz_events").fetchone()[0]==1
        db.close()
