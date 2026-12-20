"""T0B · test_rz_candidates: раздел 3.6 — генераторы кандидатов
ICT_REVERSAL, DEVIATION_RECLAIM, BREAK_AND_RETEST и CloseFlow (3.1 on_close).
"""
import importlib.util
import os
import sys
from datetime import timedelta
from decimal import Decimal as D

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)


def _load_rz_isolated():
    pkg_dir = os.path.join(ROOT, "market_structure", "range_zones")
    init_path = os.path.join(pkg_dir, "__init__.py")
    name = "_rz_isolated"
    spec = importlib.util.spec_from_file_location(
        name, init_path, submodule_search_locations=[str(pkg_dir)])
    mod = importlib.util.module_from_spec(spec)
    before = set(sys.modules)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
        new = set(sys.modules) - before
        assert not any(m == "config" or m.startswith("config.")
                       for m in new)
        assert not any(m == "market_structure"
                       or m.startswith("market_structure.") for m in new)
        return mod
    finally:
        for k in [k for k in sys.modules
                  if k == name or k.startswith(name + ".")]:
            del sys.modules[k]
        for k in [k for k in sys.modules
                  if k not in before and (k == "config"
                                          or k.startswith("config.")
                                          or k == "market_structure"
                                          or k.startswith(
                                              "market_structure."))]:
            del sys.modules[k]


rz = _load_rz_isolated()
BASE = rz.utc(2026, 1, 5, 0, 0)
D = __import__("decimal").Decimal
CFG = rz.RangeZoneConfig(tick_size=D("0.01"))

KW = dict(symbol="BTC/USDT", tf=rz.TF.H1, segment_id="seg",
          config_hash="h")


def zone(zid="z1", side=rz.Side.LONG, lo="100", hi="101", created=10,
         **kw):
    return rz.ZoneRef(zone_id=zid, kind=rz.ZoneKind.OB, side=side,
                      lo=D(lo), hi=D(hi), created_idx=created,
                      created_ts=BASE, **kw)


def event(eid="ev1", idx=20, scen=None, test_key="", detail="",
          ts=None):
    return rz.EventNote(event_id=eid, idx=idx,
                        ts=ts or (BASE + timedelta(hours=int(idx))),
                        scenario=scen or rz.Scenario.ICT,
                        test_key=test_key, zone_id="", detail=detail)


# ------------------------------------------------------- ICT_REVERSAL


def test_ict_links_only_matching_zones():
    z_a = zone("za", lo="99", hi="101")
    z_b = zone("zb", lo="100.5", hi="102")
    z_wrong_side = zone("zs", side=rz.Side.SHORT, lo="99", hi="101")
    z_far = zone("zf", lo="105", hi="106")
    out = rz.gen_ict_reversal(
        event=event(), level=D("100.5"),
        zones=[z_b, z_a, z_wrong_side, z_far], side=rz.Side.LONG,
        ref_price=D("100.5"), plan=None, now_idx=20, **KW)
    # порядок — по zone_id (детерминированно)
    assert [c.zone_refs for c in out] == [("za",), ("zb",)]
    assert all(c.scenario_id is rz.Scenario.ICT for c in out)
    assert all(c.variant_id == "reversal" for c in out)
    assert len({c.candidate_id for c in out}) == 2
    assert all(c.ref_price == D("100.5") for c in out)


def test_ict_no_link_no_candidate():
    z = zone(lo="105", hi="106")
    assert rz.gen_ict_reversal(event=event(), level=D("100"),
                               zones=[z], side=rz.Side.LONG,
                               ref_price=D("100"), plan=None, now_idx=20,
                               **KW) == ()
    # зона, созданная позже события, не связана
    z_future = zone("znew", created=21)
    assert rz.gen_ict_reversal(event=event(), level=D("100.5"),
                               zones=[z_future], side=rz.Side.LONG,
                               ref_price=D("100.5"), plan=None, now_idx=30,
                               **KW) == ()


def test_ict_excludes_dead_zone_states():
    for st in (rz.ZoneState.INVALID, rz.ZoneState.EXPIRED):
        z = zone("z1", state=st)
        assert rz.gen_ict_reversal(
            event=event(), level=D("100.5"), zones=[z],
            side=rz.Side.LONG, ref_price=D("100.5"), plan=None,
            now_idx=20, **KW) == ()
    z_ok = zone("z1", state=rz.ZoneState.TESTED)
    assert len(rz.gen_ict_reversal(
        event=event(), level=D("100.5"), zones=[z_ok],
        side=rz.Side.LONG, ref_price=D("100.5"), plan=None, now_idx=20,
        **KW)) == 1


def test_ict_event_ids_and_dedup():
    z = zone("z1")
    out = rz.gen_ict_reversal(
        event=event("ev-main"), level=D("100.5"), zones=[z, z],
        side=rz.Side.LONG, ref_price=D("100.5"), plan=None,
        interactions=("int-1", "ev-main"), internal_sweep_id="sw-1",
        now_idx=20, **KW)
    assert len(out) == 1                     # одна зона — один кандидат
    c = out[0]
    assert c.event_ids[:2] == ("ev-main", "int-1")
    assert "sw-1" in c.event_ids
    assert "z1" in c.event_ids
    assert len(set(c.event_ids)) == len(c.event_ids)


def test_ict_lookahead_rejected():
    z = zone("z1")
    try:
        rz.gen_ict_reversal(event=event(idx=25), level=D("100.5"),
                            zones=[z], side=rz.Side.LONG,
                            ref_price=D("100.5"), plan=None,
                            now_idx=20, **KW)
        raise AssertionError("RZ_LOOKAHEAD не поднят")
    except ValueError as e:
        assert str(e) == "RZ_LOOKAHEAD"


# ------------------------------------------------ DEVIATION_RECLAIM


def test_dev_wick_puncture_is_separate_level_event():
    assert rz.gen_deviation_reclaim(
        event=event(detail="wick_puncture"), side=rz.Side.LONG,
        ref_price=D("99"), dr_break_mode="reclaim_window",
        range_id="r1", plan=None, now_idx=20, **KW) == ()


def test_dev_immediate_rejects_range_edge():
    ev = event("RANGE_dev_1", scen=rz.Scenario.DEV)
    assert rz.gen_deviation_reclaim(
        event=ev, side=rz.Side.LONG, ref_price=D("99"),
        dr_break_mode="immediate", range_id="r1", plan=None,
        now_idx=20, **KW) == ()


def test_dev_reclaim_window_candidate():
    ev = event("RANGE_dev_1", scen=rz.Scenario.DEV, test_key="edge-99")
    z = zone("z1", lo="99", hi="100")
    out = rz.gen_deviation_reclaim(
        event=ev, side=rz.Side.LONG, ref_price=D("99.5"),
        dr_break_mode="reclaim_window", range_id="r1", zone=z,
        plan=None, now_idx=20, **KW)
    assert len(out) == 1
    c = out[0]
    assert c.scenario_id is rz.Scenario.DEV
    assert c.variant_id == "reclaim_window"
    assert c.range_refs == ("r1",)
    assert c.zone_refs == ("z1",)
    assert c.base_key == "edge-99"
    # та же граница/причина -> тот же ID
    out2 = rz.gen_deviation_reclaim(
        event=event("RANGE_dev_2", scen=rz.Scenario.DEV,
                    test_key="edge-99"), side=rz.Side.LONG,
        ref_price=D("99.5"), dr_break_mode="reclaim_window",
        range_id="r1", zone=z, plan=None, now_idx=20, **KW)
    assert out2[0].candidate_id == c.candidate_id


def test_dev_zone_reclaim_immediate_candidate():
    ev = event("ZONE_dev_1", scen=rz.Scenario.DEV)
    z = zone("z1", lo="99", hi="100")
    out = rz.gen_deviation_reclaim(
        event=ev, side=rz.Side.LONG, ref_price=D("99.5"),
        dr_break_mode="immediate", zone=z, plan=None, now_idx=20, **KW)
    assert len(out) == 1
    assert out[0].variant_id == "immediate"
    assert out[0].range_refs == ()
    assert out[0].zone_refs == ("z1",)


def test_dev_lookahead_rejected():
    try:
        rz.gen_deviation_reclaim(
            event=event(idx=30), side=rz.Side.LONG, ref_price=D("99"),
            dr_break_mode="reclaim_window", zone=zone("z1"),
            plan=None, now_idx=20, **KW)
        raise AssertionError("RZ_LOOKAHEAD не поднят")
    except ValueError as e:
        assert str(e) == "RZ_LOOKAHEAD"


# ------------------------------------------------ BREAK_AND_RETEST


def rt(zone_, *, break_idx=10, first_contact=12, observed=15,
       zone_entry="retest_close", reaction_ok=True, now_idx=20, side=None):
    return rz.gen_break_and_retest(
        event=event(idx=observed), zone=zone_, break_idx=break_idx,
        first_contact_idx=first_contact, observed_idx=observed,
        zone_entry=zone_entry, side=side or rz.Side.SHORT,
        ref_price=D("99"), reaction_ok=reaction_ok, plan=None,
        now_idx=now_idx, **KW)


def test_retest_happy_path_and_ordering():
    z = zone("z1", side=rz.Side.LONG, lo="99", hi="100",
             state=rz.ZoneState.BROKEN)
    out = rt(z)
    assert len(out) == 1
    c = out[0]
    assert c.scenario_id is rz.Scenario.RETEST
    assert c.variant_id == "retest_close"
    assert c.created_idx == 10                # break_idx
    assert c.observed_idx == 15
    assert c.zone_refs == ("z1",)
    # break_idx == first_contact -> недопустимо (нужно строго меньше)
    assert rt(z, first_contact=10) == ()
    # first_contact > observed
    assert rt(z, first_contact=16, observed=15) == ()


def test_retest_requires_broken_state_and_reaction():
    active = zone("z1", side=rz.Side.LONG, state=rz.ZoneState.ACTIVE)
    assert rt(active) == ()
    broken = zone("z1", side=rz.Side.LONG, state=rz.ZoneState.BROKEN)
    assert rt(broken, reaction_ok=None) == ()
    assert rt(broken, reaction_ok=False) == ()
    assert len(rt(broken, reaction_ok=True)) == 1


def test_retest_observe_and_break_close_are_labels_only():
    broken = zone("z1", side=rz.Side.LONG, state=rz.ZoneState.BROKEN)
    assert rt(broken, zone_entry="observe") == ()
    assert rt(broken, zone_entry="break_close") == ()


def test_retest_lookahead_rejected():
    broken = zone("z1", side=rz.Side.LONG, state=rz.ZoneState.BROKEN)
    try:
        rt(broken, observed=25, now_idx=20)
        raise AssertionError("RZ_LOOKAHEAD не поднят")
    except ValueError as e:
        assert str(e) == "RZ_LOOKAHEAD"


# ------------------------------------------------------ CloseFlow (3.1)


def bar(idx):
    return rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=idx,
                  open_ts=BASE + timedelta(hours=int(idx)),
                  o=D("100"), h=D("101"), l=D("99"), c=D("100"),
                  v=D("10"), present_15m=4)


def ict_candidate():
    z = zone("z1")
    out = rz.gen_ict_reversal(
        event=event(idx=20), level=D("100.5"), zones=[z],
        side=rz.Side.LONG, ref_price=D("100.5"), plan=None,
        now_idx=20, **KW)
    return out[0]


def test_close_flow_delivers_and_dedups():
    flow = rz.CloseFlow(CFG)
    c = ict_candidate()
    r1 = flow.on_close(bar(20), new_candidates=[c])
    assert [x.candidate_id for x in r1.emitted] == [c.candidate_id]
    assert c.candidate_id in flow.delivered_ids
    # повторная доставка гасится
    r2 = flow.on_close(bar(21), new_candidates=[c])
    assert r2.emitted == ()
    # submit уже доставленного игнорируется
    flow.submit(c, deadline_idx=30)
    assert flow.pending == ()


def test_close_flow_deadline_inclusive_and_pending():
    flow = rz.CloseFlow(CFG)
    c = ict_candidate()
    flow.submit(c, deadline_idx=25)
    assert flow.on_close(bar(24)).pending == flow.pending
    assert len(flow.pending) == 1
    res = flow.on_close(bar(25))           # последний допустимый — ещё жив
    assert len(res.pending) == 1 and res.expired == ()
    res = flow.on_close(bar(26))
    assert res.pending == ()
    assert [code for _, code in res.expired] == ["ORDER_TTL"]


def test_close_flow_parent_lost_and_zone_broken():
    flow = rz.CloseFlow(CFG)
    c = ict_candidate()
    flow.submit(c, deadline_idx=40, parent_lost=True)
    res = flow.on_close(bar(21))
    assert [code for _, code in res.expired] == ["PARENT_LOST"]
    c2 = ict_candidate()
    flow2 = rz.CloseFlow(CFG)
    flow2.submit(c2, deadline_idx=40, zone_broken=True)
    res2 = flow2.on_close(bar(21))
    assert [code for _, code in res2.expired] == ["ZONE_BROKEN"]


def test_close_flow_rejects_future_candidate():
    flow = rz.CloseFlow(CFG)
    c = ict_candidate()                    # observed_idx = 20
    try:
        flow.on_close(bar(19), new_candidates=[c])
        raise AssertionError("RZ_LOOKAHEAD не поднят")
    except ValueError as e:
        assert str(e) == "RZ_LOOKAHEAD"


def test_close_flow_submit_deadline_wrong_order():
    # new_candidates с observed_idx <= bar.idx выдаются сразу
    flow = rz.CloseFlow(CFG)
    c = ict_candidate()
    res = flow.on_close(bar(20), new_candidates=[c])
    assert len(res.emitted) == 1
    assert res.expired == ()
