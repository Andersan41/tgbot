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

KW = dict(symbol="BTC/USDT", tf=rz.TF.H4, segment_id="seg",
          config_hash="h")


def zone(zid="z1", side=rz.Side.LONG, lo="100", hi="101", created=10,
         **kw):
    return rz.ZoneRef(zone_id=zid, kind=rz.ZoneKind.OB, side=side,
                      lo=D(lo), hi=D(hi), created_idx=created,
                      created_ts=rz.utc(1970,1,1) + timedelta(hours=4*(created+1)), **kw)


def event(eid="ev1", idx=20, scen=None, test_key="", detail="",
          ts=None, kind=""):
    return rz.EventNote(event_id=eid, idx=idx,
                        ts=ts or (rz.utc(1970,1,1) + timedelta(hours=4*(idx+1))),
                        scenario=scen or rz.Scenario.ICT,
                        test_key=test_key, zone_id="z1" if kind=="zone_reclaim" or scen is rz.Scenario.RETEST else "",
                        role_version=2 if scen is rz.Scenario.RETEST else 1, detail=detail,
                        kind=kind)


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
    # Тип границы — типизированное поле kind (не префикс ID).
    ev = event("opaque-7f3a", scen=rz.Scenario.DEV, kind="range_reclaim")
    assert rz.gen_deviation_reclaim(
        event=ev, side=rz.Side.LONG, ref_price=D("99"),
        dr_break_mode="immediate", range_id="r1", plan=None,
        now_idx=20, **KW) == ()


def test_dev_reclaim_window_candidate():
    ev = event("opaque-1", scen=rz.Scenario.DEV, test_key="edge-99",
               kind="range_reclaim")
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
        event=event("opaque-2", scen=rz.Scenario.DEV,
                    test_key="edge-99", kind="range_reclaim"),
        side=rz.Side.LONG,
        ref_price=D("99.5"), dr_break_mode="reclaim_window",
        range_id="r1", zone=z, plan=None, now_idx=20, **KW)
    assert out2[0].candidate_id == c.candidate_id


def test_dev_zone_reclaim_immediate_candidate():
    # ID начинается с "RANGE_", но тип — зона (kind=zone_reclaim):
    # префикс непрозрачного ID больше не определяет тип события.
    ev = event("RANGE_like_opaque", scen=rz.Scenario.DEV,
               kind="zone_reclaim")
    z = zone("z1", lo="99", hi="100", state=rz.ZoneState.RECLAIMED,
             reaction_idx=20, source_event_id=ev.event_id)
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
        event=event(idx=observed, scen=rz.Scenario.RETEST), zone=zone_, break_idx=break_idx,
        first_contact_idx=first_contact, observed_idx=observed,
        zone_entry=zone_entry, side=side or rz.Side.SHORT,
        ref_price=D("99"), reaction_ok=reaction_ok, plan=None,
        now_idx=now_idx, **KW)


def test_retest_happy_path_and_ordering():
    # Новая роль: подтверждённый обратный ретест (FLIP_RETESTED), не BROKEN.
    z = valid_retest()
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


def test_retest_requires_retested_state_and_reaction():
    active = zone("z1", side=rz.Side.LONG, state=rz.ZoneState.ACTIVE)
    assert rt(active) == ()
    # Простое BROKEN (BREAK_CONFIRMED) — не подтверждённый ретест.
    broken = zone("z1", side=rz.Side.LONG, state=rz.ZoneState.BROKEN)
    assert rt(broken) == ()
    retested = valid_retest()
    assert rt(retested, reaction_ok=None) == ()
    assert rt(retested, reaction_ok=False) == ()
    assert len(rt(retested, reaction_ok=True)) == 1


def test_retest_observe_and_break_close_are_labels_only():
    retested = valid_retest()
    assert rt(retested, zone_entry="observe") == ()
    assert rt(retested, zone_entry="break_close") == ()
    # Неизвестный способ входа тоже не даёт кандидата.
    assert rt(retested, zone_entry="market_now") == ()


def test_retest_lookahead_rejected():
    retested = valid_retest()
    try:
        rt(retested, observed=25, now_idx=20)
        raise AssertionError("RZ_LOOKAHEAD не поднят")
    except ValueError as e:
        assert str(e) == "RZ_LOOKAHEAD"


def valid_retest():
    return rz.ZoneRef("z1", rz.ZoneKind.BREAKER, rz.Side.SHORT, D("99"), D("100"), 10,
                      rz.utc(1970, 1, 2, 20), role_version=2, first_contact_idx=12,
                      state=rz.ZoneState.RETESTED, source_event_id="ev1",
                      break_idx=10, reaction_idx=15)


def test_retest_requires_h4_work_tf_not_h1_m15():
    from dataclasses import replace
    z = valid_retest()
    for tf in (rz.TF.H1, rz.TF.M15):
        assert not rz.gen_break_and_retest(
            event=event(idx=15, scen=rz.Scenario.RETEST), zone=z, break_idx=10,
            first_contact_idx=12, observed_idx=15,
            zone_entry="retest_close", side=rz.Side.SHORT,
            ref_price=D("99"), reaction_ok=True, plan=None,
            now_idx=20, symbol="BTC/USDT", tf=tf, segment_id="seg", config_hash="h")
    for bad in (dict(role_version=1), dict(source_event_id=""), dict(symbol="ETH/USDT"),
                dict(side=rz.Side.LONG), dict(reaction_idx=16), dict(segment_id="foreign")):
        assert not rt(replace(z, **bad))
    flow = rz.CloseFlow(CFG, symbol="BTC/USDT", segment_id="seg", config_hash="h")
    assert len(flow.on_close(h4_bar(20), new_candidates=rt(z)).emitted) == 1


# ------------------------------------------------------ CloseFlow (3.1)


def bar(idx):
    # Рабочий ТФ CloseFlow — H4 (2.1); бары — 16/16 слотов.
    return rz.Bar(symbol="BTC/USDT", tf=rz.TF.H4, idx=idx,
                  open_ts=rz.utc(1970,1,1) + timedelta(hours=4*idx),
                  o=D("100"), h=D("101"), l=D("99"), c=D("100"),
                  v=D("10"), present_15m=16)


h4_bar = bar


def ict_candidate():
    z = zone("z1")
    out = rz.gen_ict_reversal(
        event=event(idx=20), level=D("100.5"), zones=[z],
        side=rz.Side.LONG, ref_price=D("100.5"), plan=None,
        now_idx=20, **{**KW, "tf": rz.TF.H4})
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


def test_close_flow_identity_symbol_segment_version():
    """B09: проверяются инструмент, сегмент, версия профиля и ТФ; чужое
    не допускается (подмена символа, старая версия, чужой сегмент, H1)."""
    flow = rz.CloseFlow(CFG, symbol="BTC/USDT", tf=rz.TF.H4,
                        segment_id="seg", config_hash="h")
    z = zone("z1")
    mk = lambda **kw: rz.gen_ict_reversal(   # noqa: E731
        event=event(idx=20,ts=rz.utc(1970,1,1)+timedelta(hours=21 if kw.get("tf") is rz.TF.H1 else 84)),
        level=D("100.5"), zones=[zone(created=2)],
        side=rz.Side.LONG, ref_price=D("100.5"), plan=None,
        now_idx=20, symbol=kw.get("symbol", "BTC/USDT"),
        tf=kw.get("tf", rz.TF.H4),
        segment_id=kw.get("segment_id", "seg"),
        config_hash=kw.get("config_hash", "h"))[0]
    assert flow.on_close(h4_bar(20), new_candidates=[
        mk(symbol="ETH/USDT")]).emitted == ()
    assert flow.on_close(h4_bar(20), new_candidates=[
        mk(config_hash="old")]).emitted == ()
    assert flow.on_close(h4_bar(20), new_candidates=[
        mk(segment_id="other")]).emitted == ()
    assert flow.on_close(h4_bar(20), new_candidates=[
        mk(tf=rz.TF.H1)]).emitted == ()
    ok = mk()
    res = flow.on_close(h4_bar(20), new_candidates=[ok])
    assert [x.candidate_id for x in res.emitted] == [ok.candidate_id]


def test_close_flow_cancels_before_new_admissions_on_same_T():
    """B09: на одном и том же T сроки/отмены применяются до выдачи новых
    допусков; истёкшее намерение не остаётся в pending."""
    flow = rz.CloseFlow(CFG, symbol="BTC/USDT", tf=rz.TF.H4,
                        segment_id="seg", config_hash="h")
    c = ict_candidate()
    flow.submit(c, deadline_idx=19)
    flow.submit(c, deadline_idx=19)          # истекает на T=20
    res = flow.on_close(h4_bar(20), new_candidates=[c])
    assert [code for _, code in res.expired] == ["ORDER_TTL"]
    assert res.emitted == ()
    assert res.pending == ()
    # Повторная доставка того же ID не проходит.
    assert flow.on_close(h4_bar(21), new_candidates=[c]).emitted == ()


# ------------------------------------- контрольная последовательность №3

def _slot15(open_ts, o, h, l, c, v):
    return rz.Slot15(open_ts=open_ts, o=D(str(o)), h=D(str(h)),
                     l=D(str(l)), c=D(str(c)),
                     v=D(str(v)) if v is not None else None)


def _h4_zone(idx0):
    obs = rz.utc(1970, 1, 1) + timedelta(hours=idx0*4)
    return rz.ZoneObject(
        symbol="BTC/USDT", tf=rz.TF.H4, created_idx=0,
        observed_idx=idx0 - 1, observed_at_utc=obs, as_of_utc=obs,
        segment_id="seg", config_hash="h", zone_id="z1",
        role_version=1, origin_kind=rz.ZoneKind.OB,
        zone_kind=rz.ZoneKind.OB, side=rz.Side.LONG,
        state=rz.ZoneState.ACTIVE, lo=D("100"), hi=D("102"),
        anchor_ref_ts=obs, source_indices=(1,), range_ref=None,
        first_active_idx=idx0, expires_idx=idx0 + 119, test_no=0,
        test_start=None, deviation_start=None, extreme=None,
        frozen_atr=D("1"), break_run=0, break_idx=None, rearmed=False)


def _feed_h4(flow, start, slots_n, corrupt_k=None):
    outs = []
    vols = [D("5"), D("10"), D("25")]
    for k in range(slots_n):
        o_ts = start + timedelta(minutes=15 * k)
        if k == 3:
            o, h, l, c = "100", "108", "99.5", "107"
        else:
            o, h, l, c = "100", "101.5", "99.8", "101"
        if corrupt_k is not None and k >= corrupt_k:
            o, h, l, c = "1", "999", "0.5", "500"
        outs.append(flow.on_slot(o_ts + timedelta(minutes=15),
                                 _slot15(o_ts, o, h, l, c, vols[k % 3])))
    return outs


def test_control3_close_flow_m15_to_h4_route_and_core_calls():
    """Контроль №3: три разных объёма и резкий импульс внутри ещё
    незакрытого H4 не дают рабочих событий до 16-го M15; агрегаты, сумма
    V и вызовы RangeEngine/ZoneLifecycleEngine/CandleVolumeEvaluator —
    только на подходящем H4; шпион на CloseFlow видит каждый вызов;
    порча будущего бара не меняет прошлую выдачу."""
    cfg = rz.RangeZoneConfig(tick_size=D("0.01"))
    start = rz.utc(2026, 1, 5, 0, 0)
    flow = rz.CloseFlow(cfg, symbol="BTC/USDT", tf=rz.TF.H4,
                        segment_id="seg", config_hash="h")
    # Шпион на общий обработчик закрытий.
    spy_calls = []
    orig = flow.on_slot

    def spy(T, slot, *a, **kw):
        spy_calls.append((rz.as_utc(T), slot is not None))
        return orig(T, slot, *a, **kw)

    flow.on_slot = spy
    idx0 = int((start - rz.utc(1970, 1, 1, 0, 0)).total_seconds() // 14400)
    flow.attach_range(rz.RangeEngine(cfg, symbol="BTC/USDT", tf=rz.TF.H4,
                                     segment_id="seg", config_hash="h"))
    flow.attach_zone(rz.ZoneLifecycleEngine(
        cfg, _h4_zone(idx0), symbol="BTC/USDT", tf=rz.TF.H4,
        segment_id="seg", config_hash="h"))
    slots = []
    vols = [D("5"), D("10"), D("25")]
    for k in range(16):
        o_ts = start + timedelta(minutes=15 * k)
        if k == 3:
            o, h, l, c = "100", "108", "99.5", "107"
        else:
            o, h, l, c = "100", "101.5", "99.8", "101"
        slots.append((o_ts + timedelta(minutes=15),
                      _slot15(o_ts, o, h, l, c, vols[k % 3])))
    # До 16-го M15 нет рабочих событий и вызовов ядра на H4.
    for T, sl in slots[:-1]:
        res = flow.on_slot(T, sl)
        assert not any(c2.tf is rz.TF.H4 for c2 in res.closures)
        assert flow.calls == {"range": 0, "zone": 0, "candle": 0}
    # 16-й M15 закрывает первый H4: фактические агрегаты и сумма V.
    res = flow.on_slot(*slots[-1])
    h4 = [c2 for c2 in res.closures if c2.tf is rz.TF.H4]
    assert len(h4) == 1
    cl = h4[0]
    assert cl.quality == "FULL" and cl.bucket.present == 16
    b = cl.bar
    assert b.o == slots[0][1].o and b.c == slots[-1][1].c
    assert b.h == max(s.h for _, s in slots)
    assert b.l == min(s.l for _, s in slots)
    assert b.v == sum((s.v for _, s in slots), D(0))
    assert b.idx == idx0 and b.present_15m == 16
    assert flow.calls == {"range": 1, "zone": 1, "candle": 0}
    # Второй полный H4 добавляет пару для CandleVolumeEvaluator.
    for k in range(16, 32):
        o_ts = start + timedelta(minutes=15 * k)
        flow.on_slot(o_ts + timedelta(minutes=15),
                     _slot15(o_ts, "101", "102", "100.5", "101.5", 7))
    assert flow.calls == {"range": 2, "zone": 2, "candle": 1}
    assert len(spy_calls) == 32 and all(ok for _, ok in spy_calls)
    # Порча будущего бара не меняет прошлую выдачу.
    fa = rz.CloseFlow(cfg, symbol="BTC/USDT", tf=rz.TF.H4,
                      segment_id="seg", config_hash="h")
    fb = rz.CloseFlow(cfg, symbol="BTC/USDT", tf=rz.TF.H4,
                      segment_id="seg", config_hash="h")
    base = [rz.canonical_json(c2) for r in _feed_h4(fa, start, 16)
            for c2 in r.closures]
    mutated = [rz.canonical_json(c2) for r in _feed_h4(fb, start, 18,
                                                       corrupt_k=16)
               for c2 in r.closures if True]
    # Прошлые (первые 16 слотов) закрытия совпадают байт-в-байт.
    assert mutated[:len(base)] == base


def test_control3_monday_order_w1_d1_h4_h1():
    """Контроль №3: на понедельнике 00:00 UTC закрытия идут строго
    W1 -> D1 -> H4 -> H1 (сначала старшие ограничения и разрывы)."""
    cfg = rz.RangeZoneConfig(tick_size=D("0.01"))
    flow = rz.CloseFlow(cfg, symbol="BTC/USDT", tf=rz.TF.H4,
                        segment_id="seg", config_hash="h")
    week_start = rz.utc(2025, 12, 29, 0, 0)   # понедельник прошлой недели
    monday = rz.utc(2026, 1, 5, 0, 0)
    order = []
    n = int((monday - week_start).total_seconds() // 900)
    for k in range(n):
        o_ts = week_start + timedelta(minutes=15 * k)
        T = o_ts + timedelta(minutes=15)
        res = flow.on_slot(T, _slot15(o_ts, "100", "101", "99",
                                      "100.5", 5))
        if T == monday:
            order = [(c2.tf, c2.order) for c2 in res.closures]
    assert [tf for tf, _ in order] == [rz.TF.W1, rz.TF.D1,
                                       rz.TF.H4, rz.TF.H1]
    assert [o for _, o in order] == [0, 1, 2, 3]
    # W1/D1 — реальные полные корзины с флагом partial_htf_bucket=False.
    w1 = [c2 for c2 in res.closures if c2.tf is rz.TF.W1][0]
    d1 = [c2 for c2 in res.closures if c2.tf is rz.TF.D1][0]
    assert w1.quality == "FULL" and w1.bar.partial_htf_bucket is False
    assert d1.quality == "FULL" and d1.bar.partial_htf_bucket is False


def test_control2_threshold_exact_and_neighbours():
    from dataclasses import replace
    for atr, equality in [(D("1.2"),D("106.24")), (D(1),D("106.20"))]:
        cfg=replace(CFG,break_buf_atr=D(".20"),max_dev_atr=D(".50"))
        for change,expected in [(D("-.01"),0),(D(0),0),(D(".01"),2)]:
            z=replace(_h4_zone(10),side=rz.Side.SHORT,lo=D(104),hi=D(106),frozen_atr=atr)
            eng=rz.ZoneLifecycleEngine(cfg,z,symbol=z.symbol,tf=z.tf,segment_id="seg",config_hash="h")
            for i,c in [(10,D("106.3")),(11,equality+change)]:
                step=eng.on_contact(replace(h4_bar(i),o=D(105),l=D("104.8"),h=D("106.5"),c=c),atr=atr)
            assert step.zone.break_run==expected
