from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from test_rz_admission import Bench, GRANT, HASH, T
from monitoring.range_zone_health import compare, Window


REFERENCE = Window(HASH, GRANT.symbols, 500, 300, 200, ((T, D(100)),), (D(".5"),) * 100)
RECENT = replace(REFERENCE, p95=((T, D(105)), (T + timedelta(hours=1), D(105))))


@pytest.mark.parametrize("changes,reason", [
    (dict(admitted=249), "RZ_DRIFT_ADMITTED"),
    (dict(filled=251), "RZ_DRIFT_FILLED"),
    (dict(net_r=(D(".9"),) * 70 + (D(".249"),) * 50), "RZ_DRIFT_NET_R"),
    (dict(p95=((T, D(106)), (T + timedelta(hours=1), D(106)))), "RZ_DRIFT_P95"),
    (dict(symbols=frozenset({"DIFFERENT"})), "RZ_COHORT"),
])
def test_daily_drift_trips_stop(changes, reason):
    result = compare(REFERENCE, replace(RECENT, **changes), full_days=28)
    assert result.status == "DISABLE" and reason in result.reasons
    with Bench().open() as lab:
        assert lab.heartbeat(result).reason == "RZ_DRIFT"
        assert lab.heartbeat().reason == "RZ_OFF"


def test_threshold_equality_small_samples_and_nonconsecutive_hours():
    exact = replace(RECENT, admitted=350, filled=250, net_r=(D(".25"),) * 100)
    assert compare(REFERENCE, exact, full_days=28).status == "REVIEW"
    assert compare(REFERENCE, exact, full_days=27).status == "HOLD"
    small = replace(RECENT, opportunities=99, admitted=20, filled=5, net_r=())
    assert compare(REFERENCE, small, full_days=28).status == "HOLD"
    gap = replace(RECENT, p95=((T, D(110)), (T + timedelta(hours=2), D(120))))
    assert compare(REFERENCE, gap, full_days=28).status == "HOLD"
    one = replace(RECENT, p95=((T, D(110)), (T + timedelta(hours=1), D(105))))
    assert compare(REFERENCE, one, full_days=28).status == "REVIEW"
