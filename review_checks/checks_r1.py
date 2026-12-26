"""Additional independent acceptance cases for v0.6. Run from the feature worktree.
python -B -m pytest -q -p no:cacheprovider -o pythonpath=tests codex_audit/v0.6.1_R1/checks_r1.py
"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json

import pytest

import test_rz_admission as lab
import test_rz_counter as counter
import test_rz_ranges as q
import test_rz_trace as tr
from scripts.measure_rz_baseline import _resolve, Opportunity


def h4_tape(cfg, overrides, n, short):
    tf = q.rz.TF.H4
    flow = q.rz.CloseFlow(cfg, symbol="BTC/USDT")
    for idx in range(n):
        o, h, l, c = overrides.get(idx, (102,105,100,102))
        if short:
            o, h, l, c = 220-o, 220-l, 220-h, 220-c
        for j in range(16):
            t = q._slot(idx, tf) + timedelta(minutes=15*j)
            prices = (o,h,l,c) if j == 0 else (c,c,c,c)
            slot = q.rz.Slot15(t, *map(lambda x: D(str(x)), prices), D(10))
            flow.on_slot(t + timedelta(minutes=15), slot)
    bos, = [e.as_dict()["details"] for e in flow.events if e.kind == "bos"]
    return flow.frame(tf).r, bos


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("pivot", [18,19,20])
def test_a1_first_open(short, pivot):
    rows = {16:(102,105,98,102), pivot:(103,110,100,105), 21:(102,106,95,103),
            23:(105,106,100,103), 25:(103,112,101,111), 26:(111,111,101,110),
            27:(110,111,101,110)}
    r, bos = h4_tape(q.CFG, rows, 28, short)
    assert bos["target"]["idx"] == pivot and bos["impulse_idx"] == 25
    sweep_open = q._slot(21,q.rz.TF.H4)
    if pivot == 18:
        assert r.anchor_ref_ts == sweep_open and r.state == q.rz.RangeState.ACTIVE
    else:
        assert r.anchor_ref_ts != sweep_open and r.state != q.rz.RangeState.ACTIVE


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("selector", ["last","extreme","strongest_first"])
def test_a4_two_strict_sweeps(short, selector):
    rows = {i:(104,106,103,104) for i in range(16)}
    rows.update(enumerate([
        (104,110,103,106), (106,107,104,105), (105,106,101,102), (102,103,101.5,102),
        (102,107,102,106), (106,108,105,107), (107,108,104,106), (106,107,95,105),
        (105,109,105,106), (106,109,100,106), (106,112,105,111), (111,111,105,107),
        (107,108,105,106)], 16))
    cfg = replace(q.CFG, anchor_event="sweep_after_test", test_selector=selector)
    r, bos = h4_tape(cfg, rows, len(rows), short)
    assert bos["target"]["idx"] == 16 and bos["impulse_idx"] == 26
    assert any(e["kind"] == "fvg" and e["entry_idx"] == 22 and e["t"] == 22
               and not e["broken"] for e in bos["episodes"])
    scores = {e["t"]: D(e["strength"]) for e in bos["episodes"] if e["kind"] == "sweep"}
    assert scores[23] > scores[25] > 0
    expected = 25 if selector == "last" else 23
    assert r.state == q.rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == q._slot(expected,q.rz.TF.H4), (scores, bos["sweep"])


@pytest.mark.parametrize("first", [None,11])
def test_a5_history_roll(first):
    e = q.engine(replace(q.CFG, anchor_confirm="on_bos", left_mode="near",
                         left_interaction_tol_atr=D("0.1")))
    e.on_bar(q.bar(4,102,110,95,109),atr_prev=D(2))
    q._hist(e,range(5,10))
    q._bos(e,contacts=(q._ec("low","L4",4,95),))
    e.on_bar(q.bar(11,109,111.5,100,111),atr_prev=D(10))
    contact = replace(q._ec("high","Y",12,"112.2"), known_utc=q._slot(11),
                      first_contact_idx=first)
    e.on_bar(q.bar(12,109,112,100,111),atr_prev=D(10),edge_contacts=(contact,))
    assert e.state == q.rz.RangeState.ACTIVE and e.left_high_id == "Y"
    for i in range(13,1040):
        e.on_bar(q.bar(i,108,111,100,110),atr_prev=D(4))
        assert e.state == q.rz.RangeState.ACTIVE and e.high_idx == 12
        assert e.left_high_id == "Y", (i, e.left_high_id)


@pytest.mark.parametrize("tie", ["first","last"])
@pytest.mark.parametrize("claimed", [2,8,10])
def test_a6_edge_index(tie, claimed):
    e = q.engine(replace(q.CFG,anchor_confirm="on_bos",extreme_tie=tie))
    q._hist(e,range(2,4))
    e.on_bar(q.bar(4,102,108,95,107))
    q._hist(e,range(5,8),h=109)
    e.on_bar(q.bar(8,102,110,101,109))
    q._hist(e,[9],h=109)
    ep = replace(q.EPISODES[0],seg_high=D(110),seg_high_idx=claimed)
    c = q._ec("high",f"H{claimed}",claimed,110)
    q._bos(e,eps=(ep,),contacts=(q._ec("low","L4",4,95),c))
    expected = 8 if tie == "first" else 10
    if claimed == expected:
        assert e.state == q.rz.RangeState.ACTIVE and e.high_idx == expected
    else:
        assert e.state != q.rz.RangeState.ACTIVE and e.left_high_id != c.object_id
        assert e.high_idx in (None,expected)


@pytest.mark.parametrize("short", [False,True])
@pytest.mark.parametrize("case", ["valid","unknown","valid_mid","missing_mid"])
def test_a2_restart(short,case,tmp_path):
    _, event = tr.trace(short)
    if case.endswith("_mid"):
        # A synthetic trend plan for which the midpoint alone forbids filling at EQ.
        raw = event.as_dict()
        sl = D("115.5" if short else "104.5")
        p = replace(event.plan,sl=sl,sl_raw=sl)
        raw["decision"]["plan"] = raw["metadata"]["rz"]["plan"] = json.loads(tr.rz.canonical_json(p))
        event = replace(event,candidate=replace(event.candidate,plan=p),payload=json.dumps(raw))
        opened = D(raw["dr"]["eq"])
    else:
        opened = event.plan.reference_entry+D("-1.35" if short else "1.35")
    b = replace(tr.future_bar(event),o=opened)
    costs = tr.CostParams(fee_rate=.0006)
    c = event.candidate
    op = Opportunity(c.candidate_id,b.symbol,event.available_utc,c.side.value,event.plan,
                     D(".01"),event.plan.reference_entry,scenario=c.scenario_id.value,
                     midpoint=D(event.as_dict()["dr"]["eq"]))
    direct = _resolve(op,[b],costs)
    store = tr.journal.AuditStore(tmp_path)
    try:
        worker = tr.shadow.ShadowWorker(tr.profile(event))
        worker.observe(b"ICT",event)
        worker.drain(store)
        ref, payload, _ = store.pending()[0]
        record = json.loads(payload)
        if case == "unknown":
            record["scenario"] = "SCENARIO_FUTURE"
        if case == "missing_mid":
            for k in ("scenario","branch","midpoint"):
                record.pop(k,None)
        if case in ("unknown","missing_mid"):
            store.db.execute("UPDATE rz_plans SET payload=? WHERE plan_ref=?",
                             (tr.journal.dump(record),ref))
            store.db.commit()
    finally:
        store.close()
    store = tr.journal.AuditStore(tmp_path)
    try:
        row, = tr.shadow.resolve_pending(store,{b.symbol:(b,)},
                  as_of=b.open_ts+timedelta(minutes=15),costs=costs)
    finally:
        store.close()
    if case in ("unknown","missing_mid") and row["status"] == "REJECTED":
        assert row["reason"] and row["fill"] is None and row["net_r"] is None
        return
    assert direct["reason"] == "EMERGENCY"
    assert (row["reason"],D(row["net_r"])) == (direct["reason"],direct["net_r"])


@pytest.mark.parametrize("short", [False,True])
@pytest.mark.parametrize("case", ["normal","counter_limit","wrong_branch"])
def test_a3_reservation(short,case):
    if case == "counter_limit":
        event, = counter.run(not short)[1]
        assert event.plan.entry_kind == tr.rz.Entry.LIMIT
    else:
        _, event = tr.trace(short)
        assert event.plan.entry_kind == tr.rz.Entry.NEXT_OPEN
    if case == "wrong_branch":
        data = event.as_dict()
        assert event.candidate.variant_id.startswith("trend/")
        data["decision"]["branch"] = data["metadata"]["rz"]["branch"] = "counter/grid"
        event = replace(event, payload=json.dumps(data))
    code = event.candidate.config_hash
    grant = replace(lab.GRANT, symbols=frozenset({event.candidate.symbol}),profile_sha256=code,
                    passed_t0_t1_t2=(code,)*3,costs_id=event.plan.cost_snapshot_id,
                    valid_from=event.available_utc,until=event.available_utc+timedelta(hours=1))
    estimate = lab.rz.Estimate(event.candidate.candidate_id,grant.calibration_id,
                               D(".61"),D(".60"),D(74))
    costs = tr.CostParams()
    try:
        p = lab.rz.from_flow(event,grant,estimate,costs)
    except ValueError as exc:
        assert case != "normal" and str(exc).startswith("RZ_")
        return
    b = lab.Bench(grant)
    b.now = event.available_utc
    b.health = replace(b.health,observed_at=b.now,profile_sha256=code)
    b.risk = lab.RiskAdapter(b,costs,costs_id=grant.costs_id,calibration_id=grant.calibration_id)
    with b.open() as sandbox:
        result = sandbox.reserve(p.stamp,lab.CLEAR,(p,))
        if case == "normal":
            assert result.reason == "RZ_RESERVED"
        else:
            assert result.reason != "RZ_RESERVED", (case,result)
            snap = sandbox.snapshot()
            assert not b.calls and not snap["orders"] and not snap["signals"]
