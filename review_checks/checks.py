"""Independent offline checks for the Astra return. Run explicitly from the unpacked project root."""
import json
import runpy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

ranges = SimpleNamespace(**runpy.run_path("tests/test_rz_ranges.py"))
tr = SimpleNamespace(**runpy.run_path("tests/test_rz_trace.py"))
lab = SimpleNamespace(**runpy.run_path("tests/test_rz_admission.py"))
rz, tf = ranges.rz, ranges.rz.TF.H4


def tape(cfg, rows, short, count):
    flow = rz.CloseFlow(cfg, symbol="BTC/USDT")
    atr = {}
    for i in range(count):
        o, h, l, c = rows.get(i, (102, 105, 100, 102))
        if short:
            o, h, l, c = 220-o, 220-l, 220-h, 220-c
        for j in range(16):
            t = ranges._slot(i, tf) + timedelta(minutes=15*j)
            values = (o, h, l, c) if not j else (c, c, c, c)
            slot = rz.Slot15(t, *map(D, values), D(10))
            flow.on_slot(t + timedelta(minutes=15), slot)
        atr[i] = flow.frame(tf).before
    (bos,) = [e.as_dict()["details"] for e in flow.events if e.kind == "bos"]
    return flow.frame(tf).r, bos, atr


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_target_time(short, late):
    rows = {16: (102,105,98,102), 21: (102,106,95,103), 23: (105,106,100,103),
            25: (103,112,101,111), 26: (111,111,101,110), 27: (110,111,101,110),
            22 if late else 18: (103,110,100,105)}
    r, bos, _ = tape(ranges.CFG, rows, short, 28)
    assert bos["target"]["idx"] == (22 if late else 18)
    assert bos["impulse_idx"] == 25
    if late:
        assert r.anchor_ref_ts != ranges._slot(21, tf)
        assert r.state != rz.RangeState.ACTIVE
    else:
        assert r.anchor_ref_ts == ranges._slot(21, tf)
        assert r.state == rz.RangeState.ACTIVE


@pytest.mark.parametrize("short", [False, True])
def test_strength(short):
    rows = {16: (102,113,100,102), 17: (102,105,99,102), 21: (102,105,95,103),
            25: (103,105,96,103), 28: (103,120,101,118), 29: (118,119,101,110),
            30: (110,115,101,110)}
    cfg = replace(ranges.CFG, test_selector="strongest_first", impulse_window=3)
    r, bos, atr = tape(cfg, rows, short, 31)
    expected = {21: D(10)/atr[21], 25: D(24)/atr[25]}
    got = {ep["t"]: D(ep["strength"]) for ep in bos["episodes"] if ep["kind"] == "sweep"}
    assert r.state == rz.RangeState.ACTIVE and expected[25] > expected[21]
    assert r.anchor_ref_ts == ranges._slot(25, tf), (got, expected)
    assert got == expected


@pytest.mark.parametrize("first", [None, 9])
def test_near(first):
    q = ranges
    e = q.engine(replace(q.CFG, anchor_confirm="on_bos", left_mode="near",
                         left_interaction_tol_atr=D("0.1")))
    e.on_bar(q.bar(4,102,110,95,109), atr_prev=D(2))
    q._hist(e, range(5,9))
    e.on_bar(q.bar(9,102,110,101.5,109), atr_prev=D(10))
    a10 = (D(130)+D("8.5"))/14
    a11 = (13*a10+D("8.5"))/14
    e.on_bos(q._B10, "up", D(108), "tgt1", q.EPISODES, atr_prev=a10,
             edge_contacts=(q._ec("low","L4",4,95),))
    obj = replace(q._ec("high","H11",11,"112.99"), known_utc=q._slot(9),
                  first_contact_idx=first)
    e.on_bar(q.bar(11,109,112,95,111), atr_prev=a11, edge_contacts=(obj,))
    assert e.left_high_id is None and e.state != rz.RangeState.ACTIVE


@pytest.mark.parametrize("high", [110, 120])
def test_segment(high):
    q = ranges
    e = q.engine(replace(q.CFG, anchor_confirm="on_bos"))
    e.on_bar(q.bar(4,102,110,95,109))
    q._hist(e,range(5,8))
    e.on_bar(q.bar(8,102,high,101,109))
    q._hist(e,[9])
    ep = replace(q.EPISODES[0], seg_high=D(110), seg_high_idx=10)
    q._bos(e, eps=(ep,), contacts=(q._ec("low","L4",4,95), q._ec("high","H10",10,110)))
    if high == 110:
        assert e.state == rz.RangeState.ACTIVE and e.dr_high == 110
    else:
        assert e.state != rz.RangeState.ACTIVE and e.left_high_id != "H10"


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("amount", [0, 2])
def test_shadow_fill(short, amount, tmp_path):
    from scripts.measure_rz_baseline import _resolve, Opportunity

    _, event = tr.trace(short)
    opened = event.plan.reference_entry + (-amount if short else amount)
    b = replace(tr.future_bar(event), o=opened)
    c = event.candidate
    op = Opportunity(c.candidate_id, b.symbol, event.available_utc, c.side.value,
                     event.plan, D(".01"), event.plan.reference_entry,
                     scenario=c.scenario_id.value, midpoint=D(event.as_dict()["dr"]["eq"]))
    direct = _resolve(op, [b], tr.CostParams())
    store = tr.journal.AuditStore(tmp_path)
    try:
        worker = tr.shadow.ShadowWorker(tr.profile(event))
        worker.observe(b"ICT", event)
        worker.drain(store)
        row, = tr.shadow.resolve_pending(store, {b.symbol:[b]},
            as_of=b.open_ts+timedelta(minutes=15), costs=tr.CostParams())
    finally:
        store.close()
    assert direct["reason"] == ("EMERGENCY" if amount else "TP2")
    assert (row["reason"], D(row["net_r"])) == (direct["reason"], direct["net_r"])


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("kind", ["normal", "limit", "min_rr"])
def test_admission(short, kind):
    _, event = tr.trace(short)
    code = event.candidate.config_hash
    grant = replace(lab.GRANT, symbols=frozenset({event.candidate.symbol}), profile_sha256=code,
                    passed_t0_t1_t2=(code,)*3, costs_id=event.plan.cost_snapshot_id,
                    valid_from=event.available_utc, until=event.available_utc+timedelta(hours=1))
    estimate = lab.rz.Estimate(event.candidate.candidate_id, grant.calibration_id,
                               D(".61"), D(".60"), D(74))
    if kind == "limit":
        plan = replace(event.plan, entry_kind=tr.rz.Entry.LIMIT,
                       limit_price=event.plan.reference_entry+(1 if short else -1),
                       limit_deadline_utc=event.available_utc+timedelta(hours=1))
        event = replace(event, candidate=replace(event.candidate, plan=plan))
    if kind == "min_rr":
        data = event.as_dict()
        for d in (data["decision"], data["metadata"]["rz"]):
            d["plan"]["min_rr"] = "3"
        event = replace(event, payload=json.dumps(data))
    costs = tr.CostParams()
    if kind != "normal":
        with pytest.raises(ValueError):
            lab.rz.from_flow(event, grant, estimate, costs)
        return
    plan = lab.rz.from_flow(event, grant, estimate, costs)
    assert plan.candidate_id == event.candidate.candidate_id
