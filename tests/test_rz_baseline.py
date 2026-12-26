from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import sys

import pytest

from scripts.measure_rz_baseline import (
    Control, choose, load_registry, portfolio, synthetic_inputs,
)
from scripts.rz_replay import STEP, rz


def setup():
    reg = load_registry()
    ops, series = synthetic_inputs(reg)
    return ops, series, ops[6].decision, Control(reg)


def test_real_ict_algorithms_and_cost_snapshot():
    before = set(sys.modules)
    ops, bars, split, control = setup()
    rows = portfolio(ops, bars, split, control)
    assert {x["side"] for x in rows} == {"LONG", "SHORT"}
    assert len(rows) == 10 and all(r["status"] == "RESOLVED" for r in rows)
    a, b = rows[:2]
    assert a["audit"]["setup"]["setup_type"] == "reversal"
    assert a["audit"]["probability"]["p_tp"] == pytest.approx(.68)
    assert b["audit"]["probability"]["p_tp"] == pytest.approx(.63)
    assert a["audit"]["risk_args"]["tp1"] == 102 and a["risk"] == D(".6")
    assert float(a["net_r"]) == pytest.approx(.7996875)
    assert float(b["net_r"]) == pytest.approx(-1.2003125)
    assert not {"config.settings", "scheduler.scanner", "storage.database"} & (set(sys.modules)-before)


def test_preconditions_and_broken_causal_sweep():
    ops, bars, split, ctl = setup()
    op = deepcopy(ops[0])
    del op.ict["gates"]["compression_regime"]
    assert portfolio([op], bars, split, ctl)[0]["reason"] == "RZ_GATE_compression_regime"
    op = deepcopy(ops[0])
    op.ict["pattern"]["sweeps"][0].candle_index = 17
    assert portfolio([op], bars, split, ctl)[0]["reason"] == "RZ_NO_REVERSAL"
    assert portfolio([replace(op, ict={})], bars, split, ctl)[0]["reason"] == "RZ_NO_ICT_TAPE"


def test_priority_conflict_tie_and_unavailable_risk():
    ops, bars, split, ctl = setup()
    op = ops[0]
    a = replace(op, scenario=rz.Scenario.DEV.value, id="a", risk_available=False)
    b = replace(a, id="b", risk_available=True)
    assert choose([(b, 2), (a, 2)]) == (a, "RZ_LOST_PRIORITY")
    assert choose([(b, 3), (a, 2)])[0] == b
    assert choose([(b, 2), (replace(a, side="SHORT"), 2)]) == (None, "RZ_SIDE_CONFLICT")
    rows = portfolio([b, a], {}, split, ctl)
    assert [x["reason"] for x in rows] == ["RZ_LOST_PRIORITY", "RZ_RISK_DENIED"]
    rows = portfolio([a, op], bars, split, ctl)
    assert rows[0]["reason"] == "RZ_BASE_PRIORITY" and rows[1]["status"] == "RESOLVED"


@pytest.mark.parametrize("delta,reason", [
    (timedelta(minutes=240), "RZ_COOLDOWN"),
    (timedelta(minutes=480), "RZ_NO_REVERSAL"),
])
def test_cooldown_and_swept_before_detector(delta, reason):
    ops, bars, split, ctl = setup()
    a = ops[0]
    b = replace(a, id="again", decision=a.decision+delta,
                plan=replace(a.plan, earliest_open_utc=a.decision+delta))
    rows = portfolio([a, b], bars, split, ctl)
    assert rows[1]["reason"] == reason


def test_outstanding_position_and_no_carry_between_samples():
    ops, bars, split, ctl = setup()
    a = ops[0]
    b = replace(a, id="new", decision=a.decision+STEP,
                plan=replace(a.plan, earliest_open_utc=a.decision+STEP))
    assert portfolio([a, b], {a.id: []}, split, ctl)[1]["reason"] == "RZ_SYMBOL_BUSY"
    assert portfolio([a, b], {a.id: [], b.id: []}, b.decision, ctl)[1]["status"] == "CENSORED_END"
