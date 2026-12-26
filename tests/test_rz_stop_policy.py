from decimal import Decimal as D

import pytest

from scripts.rz_replay import build_plan, rz
from test_rz_execution_15m import T, bar, sim


def make(*, side="LONG", atr=".8", price="100.04", mid="102", cap=None):
    return build_plan(cfg=rz.RangeZoneConfig(tick_size=D(".05")), side=side,
                      entry=D(price), at=T, anchor=D("99.74" if side == "LONG" else "100.26"),
                      atr=D(atr), target=D(104 if side == "LONG" else 96),
                      entry_kind=rz.Entry.LIMIT, source="sweep_extreme", cost_id="fixture",
                      midpoint=D(mid), bot_cap=cap)


def test_rounding_caps_and_floor():
    p = make()
    assert p.limit_price == 100 and p.sl == 99 and p.tp1 == 102
    assert make(cap=D("2")).tp1 is None
    assert make(side="SHORT", price="99.96", mid="98").sl == 101
    with pytest.raises(ValueError, match="RZ_SL_CAP"):
        make(atr=".30")
    with pytest.raises(ValueError, match="RZ_EQ"):
        make(mid="100")


def test_actual_fill_cannot_disappear():
    r = sim([bar(0, 101)], midpoint=D(101))
    assert r.reason == "EMERGENCY" and r.fill == 101 and r.exit_at == T
    assert sim([bar(0)], midpoint=D(100)).status == "REJECTED"
    assert sim([bar(0)], base_min_rr=D(5)).reason == "RZ_RR_NET_LOW"
