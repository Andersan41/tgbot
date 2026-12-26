from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from test_rz_admission import Bench, CLEAR, STAMP, ALTERNATE, Limits, candidate


@pytest.mark.parametrize("side,direction", [("LONG", "buy"), ("SHORT", "sell")])
def test_exact_risk_api_no_resizing(side, direction):
    b = Bench()
    with b.open() as lab:
        p = candidate(side=side)
        assert lab.reserve(STAMP, CLEAR, (p,)).reason == "RZ_RESERVED"
        args, = b.calls
        assert args["portfolio"].active_count == 0 and args["portfolio"].total_risk_pct == 0
        assert {k: v for k, v in args.items() if k != "portfolio"} == dict(
            entry_price=100., sl=float(p.risk.sl), tp=float(p.risk.tp),
            atr_pct=2., atr=2., p_tp=.61, confidence=.6, mss_quality=74.,
            sl_source="sweep", direction=direction, tp1=float(p.risk.tp1),
            partial_share=.5, costs=b.costs)
        assert lab.snapshot()["orders"][0]["risk"] == "0.5"


@pytest.mark.parametrize("changes", [
    dict(calibration_id=""), dict(confidence=D(0)), dict(mss_quality=D(101)),
    dict(p_tp=D("NaN")), dict(atr=D(0)), dict(entry=D("Infinity")),
    dict(sl=D(100)), dict(tp1=D(107)), dict(partial_share=D(1)),
])
def test_missing_estimate_or_geometry_denied_before_evaluator(changes):
    b, p = Bench(), candidate()
    with b.open() as lab:
        result = lab.reserve(STAMP, CLEAR, (replace(p, risk=replace(p.risk, **changes)),))
        assert result.reason != "RZ_RESERVED"
        assert not b.calls and not lab.snapshot()["orders"]


@pytest.mark.parametrize("ok,risk", [(False, .3), (True, .61), (True, 0), (True, float("nan"))])
def test_risk_denial_no_second_candidate(ok, risk):
    b = Bench()
    b.answer = SimpleNamespace(should_trade=ok, risk_pct=risk)
    with b.open() as lab:
        pair = (candidate("best"), candidate("second", rr="1.9"))
        result = lab.reserve(STAMP, CLEAR, pair)
        assert result.reason != "RZ_RESERVED" and result.key == "best"
        assert len(b.calls) == 1 and not lab.snapshot()["orders"]
        assert lab.reserve(STAMP, CLEAR, pair[1:]).reason == "RZ_SLOT_CONSUMED"


@pytest.mark.parametrize("changes,reason", [
    (dict(active=1), "RZ_ACTIVE_LIMIT"),
    (dict(directional_pct=D(".8")), "RZ_DIRECTIONAL_LIMIT"),
    (dict(portfolio_pct=D(".8")), "RZ_PORTFOLIO_LIMIT"),
])
def test_fresh_reserved_budget_counted(changes, reason):
    with Bench().open(limits=replace(Limits(), **changes)) as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RESERVED"
        other = replace(STAMP, symbol=ALTERNATE)
        assert lab.reserve(other, CLEAR, (candidate("second", stamp=other),)).reason == reason


def test_daily_loss_limit_exact_and_evaluator_loss():
    b = Bench()
    with b.open() as lab:
        with lab._tx() as con:
            con.execute("INSERT INTO pnl VALUES(?,?)", (b.now.date().isoformat(), "-2.0"))
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_DAILY_LIMIT"
    b.risk.evaluator = None
    with b.open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RISK_UNAVAILABLE"
