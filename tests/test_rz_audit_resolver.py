from test_rz_trace import trace,profile,future_bar
from scripts.compare_rz_shadow import journal,shadow
from execution.costs import CostParams
from datetime import timedelta
from dataclasses import replace
import sqlite3
import pytest


def test_atomic_legs_restart_and_sl_first(tmp_path):
    _,e=trace()
    db=journal.AuditStore(tmp_path)
    db.append(e.as_dict(),profile(e))
    bar=replace(future_bar(e),l=e.plan.sl)
    def resolve():
        return shadow.resolve_pending(db,{bar.symbol:[bar]},as_of=bar.open_ts+timedelta(minutes=15),costs=CostParams())
    db.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON rz_outcomes
                  BEGIN SELECT RAISE(ABORT,'power loss'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        resolve()
    assert db.pending() and db.db.execute("SELECT count(*) FROM rz_legs").fetchone()[0]==0
    db.db.execute("DROP TRIGGER fail")
    db.close()
    db=journal.AuditStore(tmp_path)
    row,=resolve()
    assert row["reason"]=="SL" and not resolve()
    assert db.db.execute("SELECT count(*) FROM rz_legs").fetchone()[0]==1
    db.close()


@pytest.mark.parametrize("hit",[False,True])
def test_last_bar_before_censoring(hit,tmp_path):
    _,e=trace()
    db=journal.AuditStore(tmp_path)
    db.append(e.as_dict(),profile(e))
    b=future_bar(e)
    bars=[replace(b,idx=b.idx+i,open_ts=b.open_ts+timedelta(minutes=15*i),c=b.o,
                  h=b.h if i==671 and hit else b.o+1) for i in range(672)]
    out,=shadow.resolve_pending(db,{b.symbol:bars},as_of=b.open_ts+timedelta(days=7),costs=CostParams())
    assert out["status"]==("RESOLVED" if hit else "CENSORED_TTL")
    assert (out["net_r"] is not None)==hit
    db.close()
