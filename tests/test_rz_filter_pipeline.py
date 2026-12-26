"""T0B · test_rz_filter_pipeline: раздел 4.1 — матрица ScenarioFilterPipeline.

Независимые фильтры, все доступные решения вычисляются даже после
первого отказа, первичная причина — по порядку таблицы, состояния
SKIP/PASS/WOULD_BLOCK/BLOCK/UNKNOWN, коды причин, OFF до регистрации.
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
CFG = rz.RangeZoneConfig(tick_size=D("0.01"))
Mode = rz.Mode
Decision = rz.Decision
Scenario = rz.Scenario

ALL_PRECOND = {
    "reversal_chain": True,
    "full_data": True, "active_version": True, "positive_geometry": True,
    "protection": True, "risk_threshold": True, "continuous_segment": True,
    "role_active": True, "proven_exit_reclaim": True, "no_role_change": True,
    "close_beyond_buffer": True, "role_change_confirmed": True,
    "retest_allowed": True, "bounce_present": True,
    "parent_active": True, "parent_direction": True, "left_anchor": True,
    "price_position": True, "variant_fixed": True, "fresh_h1_confirm": True,
    "pair_valid": True, "pair_ttl_ok": True, "parent_saved": True,
    "direction_ok": True, "entry_rule_set": True, "target_unbroken": True,
}


def pre(**over):
    d = dict(ALL_PRECOND)
    d.update(over)
    return d


def _closed(idx):
    """Закрытие слота H1 idx (сетка от 01.01.1970 UTC, A01/2.1.5)."""
    return rz.utc(1970, 1, 1, 0, 0) + timedelta(hours=int(idx) + 1)


def cand(scenario=Scenario.ICT, *, variant="reversal", side=rz.Side.LONG,
         side_price="100", event_ids=("e1",)):
    return rz.ScenarioCandidate(
        symbol="BTC/USDT", tf=rz.TF.H1, created_idx=10, observed_idx=20,
        observed_at_utc=_closed(20), as_of_utc=_closed(20),
        segment_id="seg", config_hash="h",
        candidate_id=f"cand-{scenario.value}-{variant}-{event_ids}",
        scenario_id=scenario, variant_id=variant, side=side,
        signal_bar_open_utc=rz.utc(1970, 1, 1, 0, 0) + timedelta(hours=20),
        base_key="base",
        range_refs=(), zone_refs=("z1",), event_ids=event_ids,
        evidence=None, ref_price=D(side_price),
        d1_zone_aligned=None, h4_zone_depth=None, plan=None)


def ctx(**over):
    base = dict(preconditions=pre())
    base.update(over)
    return rz.FilterContext(**base)


def pipe(modes=None, *, cfg=None, h4_depth_limit=D("0.25")):
    return rz.ScenarioFilterPipeline(
        cfg or CFG, modes=modes, h4_depth_limit=h4_depth_limit,
        segment_id="seg", config_hash="h")


def by_id(res):
    return {d.filter_id: d for d in res.decisions}


# ------------------------------------------------------------ OFF / SKIP


def test_filters_off_by_default():
    res = pipe().evaluate(cand(), ctx())
    assert len(res.decisions) == len(rz.FILTER_ORDER)
    assert all(d.mode is Mode.OFF for d in res.decisions)
    assert all(d.result is Decision.SKIP for d in res.decisions)
    assert all(d.reason_code == "RZ_FILTER_OFF" for d in res.decisions)
    assert res.allowed is True
    assert res.position_count == 1
    assert res.unknown_count == 0
    assert res.technical_warning is False


def test_preconditions_missing_gives_skip_with_reason():
    # DEV: все предпосылки, кроме role_active
    c = cand(Scenario.DEV, variant="reclaim_window")
    cfg_spike = rz.RangeZoneConfig(tick_size=D("0.01"),
                                   spike_policy="veto")
    res = pipe({f: Mode.LIVE for f in rz.FILTER_ORDER},
               cfg=cfg_spike).evaluate(
        c, ctx(preconditions=pre(role_active=False)))
    assert not res.allowed
    assert res.position_count == 0
    assert all(d.result is Decision.SKIP for d in res.decisions)
    assert all(d.reason_code == "RZ_ROLE_LOST" for d in res.decisions)
    assert res.primary.result is Decision.SKIP
    assert res.technical_warning is False


def test_preconditions_branch_keys():
    # ветвь cascade/trend требует parent_active и др.
    c = cand(Scenario.CASCADE, variant="trend/direct")
    res = pipe().evaluate(c, ctx(preconditions=pre(parent_active=False)))
    assert not res.allowed
    assert res.decisions[0].reason_code == "RZ_NOT_ACTIVE"
    # ветвь cascade/counter требует pair_valid
    c2 = cand(Scenario.CASCADE, variant="counter/fib_only")
    res2 = pipe().evaluate(c2, ctx(preconditions=pre(pair_valid=False)))
    assert not res2.allowed
    assert res2.decisions[0].reason_code == "RZ_PAIR_INVALID"
    # RETEST требует bounce_present
    c3 = cand(Scenario.RETEST, variant="retest_close")
    res3 = pipe().evaluate(c3, ctx(preconditions=pre(bounce_present=False)))
    assert res3.decisions[0].reason_code == "RZ_NO_BOUNCE"


# --------------------------------------------------- порядок и состояния


def test_all_decisions_computed_and_primary_table_order():
    modes = {"d1_zone_aligned": Mode.LIVE, "min_rr_to_target": Mode.LIVE,
             "volume_engulf_confirm": Mode.LIVE}
    res = pipe(modes).evaluate(
        cand(), ctx(d1_p=D("0.6"), x2_confirm=False, rr_net=D("0.4")))
    d = by_id(res)
    assert d["d1_zone_aligned"].result is Decision.BLOCK
    assert d["volume_engulf_confirm"].result is Decision.BLOCK
    assert d["min_rr_to_target"].result is Decision.BLOCK
    # первичной становится самая ранняя по таблице
    assert res.primary.filter_id == "d1_zone_aligned"
    assert res.primary.reason_code == "RZ_D1_MISALIGNED"
    assert res.primary.blocks_live is True
    assert res.allowed is False
    assert res.position_count == 0


def test_shadow_would_block_is_not_a_block():
    modes = {"volume_engulf_confirm": Mode.SHADOW}
    res = pipe(modes).evaluate(cand(), ctx(x2_confirm=False))
    d = res.decisions
    vol = by_id(res)["volume_engulf_confirm"]
    assert vol.mode is Mode.SHADOW
    assert vol.result is Decision.WOULDBLOCK
    assert vol.reason_code == "RZ_X2_FAIL"
    assert vol.would_block is True
    assert vol.blocks_live is False
    assert res.allowed is True
    assert res.position_count == 1
    assert res.primary.filter_id == "volume_engulf_confirm"
    assert len(d) == len(rz.FILTER_ORDER)


def test_veto_and_live_block():
    for mode in (Mode.VETO, Mode.LIVE):
        res = pipe({"volume_engulf_confirm": mode}).evaluate(
            cand(), ctx(x2_confirm=False))
        vol = by_id(res)["volume_engulf_confirm"]
        assert vol.result is Decision.BLOCK
        assert vol.blocks_live is True
        assert res.allowed is False


def test_unknown_no_context_and_data_gap():
    modes = {"min_rr_to_target": Mode.LIVE}
    c = cand(Scenario.RETEST, variant="retest_close")
    res = pipe(modes).evaluate(c, ctx())
    d = by_id(res)["min_rr_to_target"]
    assert d.result is Decision.UNKNOWN
    assert d.reason_code == "RZ_NO_CONTEXT"
    assert res.unknown_count == 1
    assert res.allowed is False            # новая ветвь с обязательным условием
    # data_gap меняет код на RZ_DATA_GAP
    res2 = pipe(modes).evaluate(c, ctx(data_gap=True))
    assert by_id(res2)["min_rr_to_target"].reason_code == "RZ_DATA_GAP"
    # отсутствие H4/D1 контекста -> тоже UNKNOWN
    res3 = pipe({"d1_zone_aligned": Mode.LIVE}).evaluate(
        c, ctx(d1_available=False))
    assert by_id(res3)["d1_zone_aligned"].result is Decision.UNKNOWN
    assert by_id(res3)["d1_zone_aligned"].reason_code == "RZ_NO_CONTEXT"


def test_ict_unknown_skips_new_ban():
    modes = {"min_rr_to_target": Mode.LIVE}
    res = pipe(modes).evaluate(cand(Scenario.ICT), ctx())
    assert by_id(res)["min_rr_to_target"].result is Decision.UNKNOWN
    assert res.allowed is True              # ICT: счётчик, не запрет
    assert res.unknown_count == 1
    assert res.position_count == 1


def test_independent_block_beats_unknown_both_orders():
    """B12: независимый BLOCK обязан оставаться запретом даже при
    UNKNOWN другого фильтра — в обоих порядках таблицы и для ICT."""
    # UNKNOWN первичен (d1), BLOCK позже (volume): ICT не возвращается в allowed.
    modes_u_first = {"d1_zone_aligned": Mode.LIVE,
                     "volume_engulf_confirm": Mode.LIVE}
    res = pipe(modes_u_first).evaluate(
        cand(Scenario.ICT), ctx(d1_available=False, x2_confirm=False))
    assert by_id(res)["d1_zone_aligned"].result is Decision.UNKNOWN
    assert by_id(res)["volume_engulf_confirm"].result is Decision.BLOCK
    assert res.primary.filter_id == "d1_zone_aligned"    # порядок таблицы
    assert res.primary.result is Decision.UNKNOWN
    assert res.allowed is False             # BLOCK сильнее ICT-исключения
    assert res.position_count == 0
    assert res.unknown_count == 1
    # Обратный порядок: BLOCK первичен (volume), UNKNOWN позже (min_rr).
    modes_b_first = {"volume_engulf_confirm": Mode.LIVE,
                     "min_rr_to_target": Mode.LIVE}
    res2 = pipe(modes_b_first).evaluate(
        cand(Scenario.ICT), ctx(x2_confirm=False, rr_net=None))
    assert res2.primary.filter_id == "volume_engulf_confirm"
    assert res2.primary.result is Decision.BLOCK
    assert res2.allowed is False and res2.position_count == 0
    # Новая ветвь с UNKNOWN первичным и без BLOCK — тоже запрет.
    res3 = pipe({"d1_zone_aligned": Mode.LIVE}).evaluate(
        cand(Scenario.DEV, variant="immediate"), ctx(d1_available=False))
    assert res3.primary.result is Decision.UNKNOWN
    assert res3.allowed is False


def test_unknown_branch_scenario_rejected():
    """B12: неизвестная ветвь/вариант отклоняется (нет пустого списка
    предпосылок, дающего молчаливый допуск)."""
    c_unknown = cand(Scenario.DEV, variant="mystery_mode")
    res = pipe().evaluate(c_unknown, ctx())
    assert res.allowed is False and res.position_count == 0
    assert all(d.result is Decision.SKIP for d in res.decisions)
    assert all(d.reason_code == "RZ_UNKNOWN_BRANCH" for d in res.decisions)
    assert res.primary.reason_code == "RZ_UNKNOWN_BRANCH"
    # CASCADE с неизвестным подвидом / без ветви.
    for variant in ("trend/unknown_kind", "counter/", "weird", "trend"):
        c2 = cand(Scenario.CASCADE, variant=variant)
        r2 = pipe().evaluate(c2, ctx())
        assert r2.allowed is False
        assert r2.primary.reason_code == "RZ_UNKNOWN_BRANCH", variant
    # RETEST-метки (observe/break_close) как ветвь решения не допускаются.
    r3 = pipe().evaluate(cand(Scenario.RETEST, variant="observe"), ctx())
    assert r3.allowed is False
    assert r3.primary.reason_code == "RZ_UNKNOWN_BRANCH"
    # Известная ветвь с выполненными предпосылками — допускается.
    r4 = pipe().evaluate(cand(Scenario.DEV, variant="immediate"), ctx())
    assert r4.allowed is True and r4.position_count == 1


def test_error_gives_unavailable_and_warning():
    res = pipe().evaluate(cand(), ctx(error=True))
    assert len(res.decisions) == 1
    d = res.decisions[0]
    assert d.result is Decision.UNKNOWN
    assert d.reason_code == "RZ_UNAVAILABLE"
    assert res.technical_warning is True
    assert res.allowed is False
    assert res.position_count == 0


# --------------------------------------------------------- отдельные фильтры


def test_d1_zone_aligned_boundaries():
    p = pipe({"d1_zone_aligned": Mode.LIVE})
    # LONG: строго < 0.5
    assert by_id(p.evaluate(cand(), ctx(d1_p=D("0.49"))))[
        "d1_zone_aligned"].result is Decision.PASS
    r = by_id(p.evaluate(cand(), ctx(d1_p=D("0.5"))))["d1_zone_aligned"]
    assert r.result is Decision.BLOCK
    assert r.reason_code == "RZ_D1_MISALIGNED"
    assert r.measured == D("0.5")
    # SHORT: строго > 0.5
    sh = cand(side=rz.Side.SHORT)
    assert by_id(p.evaluate(sh, ctx(d1_p=D("0.5"))))[
        "d1_zone_aligned"].result is Decision.BLOCK
    assert by_id(p.evaluate(sh, ctx(d1_p=D("0.51"))))[
        "d1_zone_aligned"].result is Decision.PASS
    # вне [0,1]: исходное значение сохраняется (OUTSIDE)
    r_out = by_id(p.evaluate(cand(), ctx(d1_p=D("1.2"))))[
        "d1_zone_aligned"]
    assert r_out.result is Decision.BLOCK
    assert r_out.measured == D("1.2")
    assert r_out.threshold is None


def test_h4_zone_depth_mirror_and_threshold():
    """B12: допустимый предел в [0, 0.5); по умолчанию 0.25. На границе
    0.25 — PASS, на тик/долю выше — BLOCK; SHORT зеркалит 1−p."""
    # По умолчанию 0.25 (не 1): ровно 0.25 проходит, 0.2501 — нет.
    p_def = pipe({"h4_zone_depth": Mode.LIVE})
    assert p_def.h4_depth_limit == D("0.25")
    r_eq = by_id(p_def.evaluate(cand(), ctx(h4_p=D("0.25"))))[
        "h4_zone_depth"]
    assert r_eq.result is Decision.PASS and r_eq.threshold == D("0.25")
    r_up = by_id(p_def.evaluate(cand(), ctx(h4_p=D("0.2501"))))[
        "h4_zone_depth"]
    assert r_up.result is Decision.BLOCK and r_up.reason_code == "RZ_H4_DEPTH"
    assert r_up.measured == D("0.2501")
    # Границы допустимого диапазона предела: 0.5 и отрицательный — ошибка.
    for bad in (D("0.5"), D("0.6"), D("-0.01")):
        try:
            pipe(h4_depth_limit=bad)
            raise AssertionError("RZ_H4_DEPTH_LIMIT не поднят")
        except ValueError as e:
            assert str(e) == "RZ_H4_DEPTH_LIMIT"
    # Явный предел 0.4: зеркало для SHORT и обе стороны порога.
    p = pipe({"h4_zone_depth": Mode.LIVE}, h4_depth_limit=D("0.4"))
    r = by_id(p.evaluate(cand(), ctx(h4_p=D("0.6"))))["h4_zone_depth"]
    assert r.result is Decision.BLOCK and r.reason_code == "RZ_H4_DEPTH"
    assert r.measured == D("0.6") and r.threshold == D("0.4")
    assert by_id(p.evaluate(cand(), ctx(h4_p=D("0.4"))))[
        "h4_zone_depth"].result is Decision.PASS
    sh = cand(side=rz.Side.SHORT)
    r_sh = by_id(p.evaluate(sh, ctx(h4_p=D("0.6"))))["h4_zone_depth"]
    assert r_sh.result is Decision.PASS and r_sh.measured == D("0.4")
    assert by_id(p.evaluate(sh, ctx(h4_p=D("0.4"))))[
        "h4_zone_depth"].result is Decision.BLOCK
    # 1 - 0.61 = 0.39 <= 0.4 — проходит (на тик ближе к границе — отказ).
    assert by_id(p.evaluate(sh, ctx(h4_p=D("0.61"))))[
        "h4_zone_depth"].result is Decision.PASS
    assert by_id(p.evaluate(sh, ctx(h4_p=D("0.59"))))[
        "h4_zone_depth"].result is Decision.BLOCK


def test_volume_engulf_confirm_states():
    p = pipe({"volume_engulf_confirm": Mode.LIVE})
    assert by_id(p.evaluate(cand(), ctx(x2_confirm=True)))[
        "volume_engulf_confirm"].result is Decision.PASS
    r = by_id(p.evaluate(cand(), ctx(x2_confirm=False)))[
        "volume_engulf_confirm"]
    assert r.result is Decision.BLOCK and r.reason_code == "RZ_X2_FAIL"
    # x2_confirm=None -> UNKNOWN даже без data_gap
    r_none = by_id(p.evaluate(cand(), ctx(x2_confirm=None)))[
        "volume_engulf_confirm"]
    assert r_none.result is Decision.UNKNOWN
    assert r_none.reason_code == "RZ_NO_CONTEXT"
    # x2_available=False -> UNKNOWN (что бы ни было в x2_confirm)
    r_un = by_id(p.evaluate(cand(), ctx(x2_available=False,
                                        x2_confirm=True)))[
        "volume_engulf_confirm"]
    assert r_un.result is Decision.UNKNOWN


def test_anti_climax_filter():
    cfg_spike = rz.RangeZoneConfig(tick_size=D("0.01"),
                                   spike_policy="wait_one")
    p = pipe({"anti_climax_filter": Mode.LIVE}, cfg=cfg_spike)
    assert by_id(p.evaluate(cand(), ctx(climax=False)))[
        "anti_climax_filter"].result is Decision.PASS
    r = by_id(p.evaluate(cand(), ctx(climax=True)))[
        "anti_climax_filter"]
    assert r.result is Decision.BLOCK
    assert r.reason_code == "RZ_WAIT_CONFIRM"
    # Внешний флаг без реальной следующей свечи не доказывает подтверждение
    assert by_id(p.evaluate(cand(), ctx(climax=True, wait_confirmed=True)))[
        "anti_climax_filter"].result is Decision.BLOCK
    # veto: тот же признак — код RZ_CLIMAX
    cfg_veto = rz.RangeZoneConfig(tick_size=D("0.01"),
                                  spike_policy="veto")
    pv = pipe({"anti_climax_filter": Mode.LIVE}, cfg=cfg_veto)
    rv = by_id(pv.evaluate(cand(), ctx(climax=True)))[
        "anti_climax_filter"]
    assert rv.result is Decision.BLOCK and rv.reason_code == "RZ_CLIMAX"
    # climax=None -> UNKNOWN
    assert by_id(p.evaluate(cand(), ctx(climax=None)))[
        "anti_climax_filter"].result is Decision.UNKNOWN
    # spike_policy=off при включённом фильтре — ошибка конфигурации
    try:
        pipe({"anti_climax_filter": Mode.LIVE})
        raise AssertionError("RZ_SPIKE_POLICY не поднят")
    except ValueError as e:
        assert str(e) == "RZ_SPIKE_POLICY"


def test_reclaim_only_for_ict():
    p = pipe({"reclaim": Mode.LIVE})
    r = by_id(p.evaluate(cand(Scenario.ICT), ctx(reclaim_done=False)))[
        "reclaim"]
    assert r.result is Decision.BLOCK and r.reason_code == "RZ_NO_RECLAIM"
    assert by_id(p.evaluate(cand(Scenario.ICT), ctx(reclaim_done=True)))[
        "reclaim"].result is Decision.PASS
    r_na = by_id(p.evaluate(cand(Scenario.DEV, variant="immediate"),
                            ctx()))["reclaim"]
    assert r_na.result is Decision.SKIP
    assert r_na.reason_code == "RZ_NOT_APPLICABLE"


def test_min_rr_threshold():
    p = pipe({"min_rr_to_target": Mode.LIVE})
    thr = CFG.min_rr
    r = by_id(p.evaluate(cand(), ctx(rr_net=thr)))[
        "min_rr_to_target"]
    assert r.result is Decision.PASS and r.threshold == thr
    r_low = by_id(p.evaluate(cand(), ctx(rr_net=thr - D("0.01"))))[
        "min_rr_to_target"]
    assert r_low.result is Decision.BLOCK
    assert r_low.reason_code == "RZ_RR_NET_LOW"


def test_max_zone_retests_filter():
    p = pipe({"max_zone_retests": Mode.LIVE})
    assert by_id(p.evaluate(cand(), ctx(test_no=None)))[
        "max_zone_retests"].result is Decision.SKIP
    assert by_id(p.evaluate(cand(), ctx(test_no=1)))[
        "max_zone_retests"].result is Decision.PASS
    mx = CFG.max_zone_retests
    assert by_id(p.evaluate(cand(), ctx(test_no=mx)))[
        "max_zone_retests"].result is Decision.PASS
    r0 = by_id(p.evaluate(cand(), ctx(test_no=0)))[
        "max_zone_retests"]
    assert r0.result is Decision.BLOCK
    assert r0.reason_code == "RZ_RETEST_LIMIT"
    r_over = by_id(p.evaluate(cand(), ctx(test_no=mx + 1)))[
        "max_zone_retests"]
    assert r_over.result is Decision.BLOCK
    assert r_over.measured == D(mx + 1)


def test_position_is_not_multiplied_by_tags():
    res = pipe().evaluate(
        cand(event_ids=("e1", "e2", "e3", "e4")), ctx())
    assert res.position_count == 1
    assert res.allowed is True


def test_bad_filter_id_rejected():
    try:
        rz.ScenarioFilterPipeline(CFG, modes={"no_such_filter": Mode.LIVE})
        raise AssertionError("RZ_BAD_FILTER_ID не поднят")
    except ValueError as e:
        assert str(e) == "RZ_BAD_FILTER_ID"


def test_filter_order_matches_spec_table():
    assert rz.FILTER_ORDER == (
        "d1_zone_aligned", "h4_zone_depth", "volume_engulf_confirm",
        "anti_climax_filter", "reclaim", "min_rr_to_target",
        "max_zone_retests")
    reason_codes = {
        "d1_zone_aligned": "RZ_D1_MISALIGNED",
        "h4_zone_depth": "RZ_H4_DEPTH",
        "volume_engulf_confirm": "RZ_X2_FAIL",
        "anti_climax_filter": "RZ_CLIMAX",
        "reclaim": "RZ_NO_RECLAIM",
        "min_rr_to_target": "RZ_RR_NET_LOW",
        "max_zone_retests": "RZ_RETEST_LIMIT",
    }
    assert set(reason_codes) == set(rz.FILTER_ORDER)


def test_b12_shadow_order_independent_cartesian():
    from itertools import product
    mandatory = (Mode.VETO, Mode.LIVE)
    for ict, first, second, third in product((True,False), Mode, Mode, Mode):
        c = cand() if ict else cand(Scenario.DEV, variant="immediate")
        modes = {"d1_zone_aligned":first,"h4_zone_depth":second,"volume_engulf_confirm":third}
        res = pipe(modes).evaluate(c,ctx(d1_p=D(".9"),h4_p=None,x2_confirm=False))
        assert res.allowed == (first not in mandatory and third not in mandatory
                               and (ict or second not in mandatory))
        assert res.position_count == int(res.allowed)


def test_b12_wait_requires_proven_next_bar():
    cfg = rz.RangeZoneConfig(tick_size=D(".01"),spike_policy="wait_one",volume_kind="trades")
    p = pipe({"anti_climax_filter": Mode.LIVE},cfg=cfg)
    def candle(i, close, vol):
        return rz.Bar("BTC/USDT",rz.TF.H1,i,_closed(i-1),D(100),D(close)+1,D(99),
                      D(close),D(vol),present_15m=4)
    c = cand(Scenario.DEV, variant="immediate")
    current = candle(20,102,10)
    def check(bar, segment="seg", deadline=21, candidate=c):
        result = p.evaluate(candidate,ctx(climax=True, wait_bar=current,next_bar=bar,
                                          next_segment=segment,deadline_idx=deadline))
        return by_id(result)["anti_climax_filter"].result
    assert check(candle(21,106,25)) is Decision.PASS
    assert check(candle(22,106,25)) is Decision.BLOCK
    assert check(candle(21,106,25),"other") is Decision.BLOCK
    assert check(candle(21,106,25),deadline=20) is Decision.BLOCK
    assert check(candle(21,106,25),candidate=cand()) is Decision.BLOCK
    assert check(candle(21,102,25)) is Decision.BLOCK
    assert check(candle(21,106,1)) is Decision.BLOCK
