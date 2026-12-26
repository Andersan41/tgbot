"""T0B · test_rz_cascade: раздел 3.6 — SCENARIO_DR_V2_CASCADE.

trend: согласованность контекста, активный родитель, подтверждённая
зона, полная история старой зоны, окно confirm_ttl, ветви h1_*.
counter: жёсткие условия пары (TTL, порядок, вложенность, контакты),
цель впереди, ENTER_*/WAIT/REJECT из counter_entry.
"""
import importlib.util
import os
import sys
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
BASE = rz.utc(1970, 1, 1, 0, 0)

CFG = rz.RangeZoneConfig(tick_size=D("0.01"), confirm_ttl=8, pair_ttl=8,
                         entry_fill_frac=D("0.5"))

KW = dict(symbol="BTC/USDT", tf=rz.TF.H1, segment_id="seg",
          config_hash="h")


def zone(zid="z1", side=rz.Side.LONG, lo="100", hi="101", created=10,
         kind=rz.ZoneKind.OB, **kw):
    kw.setdefault("source_event_id", "ev-"+zid)
    kw.setdefault("parent_version", 1)
    return rz.ZoneRef(zone_id=zid, kind=kind, side=side,
                      lo=D(lo), hi=D(hi), created_idx=created,
                      created_ts=BASE, **kw)


def parent(side=rz.Side.LONG, state=rz.RangeState.ACTIVE, rid="r1",
           lo="90", hi="110", created=5):
    return rz.RangeRef(range_id=rid, side=side, state=state,
                       dr_low=D(lo), dr_high=D(hi), eq=D("100"),
                       version=1, created_idx=created, anchor_ref_ts=BASE)


def trend(zones, *, context_dir="bull", variant="direct", h1=None,
          now_idx=24, now_slot=24, test_slot=16, par=None, **kw):
    args = dict(parent=par or parent(), context_dir=context_dir,
                zones=zones, variant=variant, h1=h1, cfg=CFG,
                now_idx=now_idx, now_slot=now_slot, test_slot=test_slot,
                **KW)
    args.update(kw)
    return rz.gen_cascade_trend(**args)


# ------------------------------------------------------------- trend


def test_direct_trend_candidate():
    z = zone(test_no=1)
    out = trend([z], par=parent(side=rz.Side.LONG))
    assert len(out) == 1
    cand = out[0]
    assert cand.scenario_id is rz.Scenario.CASCADE
    assert cand.variant_id == "trend/direct"
    assert cand.side is rz.Side.LONG
    assert cand.range_refs == ("r1",)
    assert cand.zone_refs == ("z1",)
    # вход: OB берёт entry_fill_frac от верха зоны (LONG: hi - f*w)
    assert cand.ref_price == D("100.5")


def test_trend_fvg_entry_uses_zero_frac():
    z = zone(kind=rz.ZoneKind.FVG, test_no=1)
    out = trend([z])
    assert len(out) == 1
    # FVG: f=0 -> верх зоны для LONG
    assert out[0].ref_price == D("101")


def test_trend_context_mismatch_and_neutral():
    assert trend([], context_dir="bear") == ()
    # нейтральный контекст допустим (нет направления против)
    assert len(trend([zone(test_no=1)], context_dir="neutral")) == 1
    assert len(trend([zone(test_no=1)], context_dir="bull")) == 1
    try:
        trend([zone()], context_dir="sideways")
        raise AssertionError("RZ_BAD_CONTEXT_DIR не поднят")
    except ValueError as e:
        assert str(e) == "RZ_BAD_CONTEXT_DIR"


def test_trend_parent_must_be_active():
    for st in (rz.RangeState.PENDING_STRETCH, rz.RangeState.WAIT_PIVOT,
               rz.RangeState.COMPLETED, rz.RangeState.INVALIDATED):
        assert trend([zone(test_no=1)], par=parent(state=st)) == ()


def test_trend_requires_own_confirmed_zone():
    assert trend([]) == ()                                   # нет зон
    assert trend([zone(side=rz.Side.SHORT, test_no=1)]) == ()  # чужая
    assert trend([zone(test_no=0)]) == ()                     # без теста
    z = zone(test_no=0, state=rz.ZoneState.TESTED)
    assert len(trend([z])) == 1                              # состояние есть


def test_trend_stale_zone_needs_full_history():
    stale = zone(test_no=1, used=True, full_history=False)
    assert trend([stale]) == ()
    fresh = zone(test_no=1, used=True, full_history=True)
    assert trend([fresh]) == ()
    assert len(trend([zone(used=False, test_no=1)])) == 1


def test_trend_confirm_ttl_window():
    z = zone(test_no=1)
    # в пределах confirm_ttl (включительно)
    assert len(trend([z], test_slot=10, now_slot=10 + CFG.confirm_ttl)) == 1
    assert trend([z], test_slot=10,
                 now_slot=10 + CFG.confirm_ttl + 1) == ()
    assert trend([z], test_slot=None, now_slot=10 ** 6) == ()


def _h1(*, ob_price="101", near=True, bounce=True, ob=zone("h1ob",
                                                           created=22),
        bos_leg_low="100.2", bos_leg_high="100.8"):
    return rz.H1Sequence(sweep_idx=20, sweep_price=D("99.5"), bos_idx=21,
                         bos_leg_low=D(bos_leg_low),
                         bos_leg_high=D(bos_leg_high), ob=ob,
                         ob_test_idx=23, ob_test_price=D(ob_price),
                         near_edge_tested=True if near else None,
                         bounce_up=True if bounce else None)


def test_trend_h1_edge_requires_sequence():
    z = zone(test_no=1)
    assert trend([z], variant="h1_edge", h1=None) == ()
    # нарушение порядка sweep < bos < ob < ob_test
    bad = _h1()
    bad = rz.H1Sequence(**{**bad.__dict__, "bos_idx": 19})
    assert trend([z], variant="h1_edge", h1=bad) == ()


def test_trend_h1_edge_valid_and_wrong_test_price():
    z = zone(test_no=1, source_event_id="evt-4h")  # LONG, lo=100 hi=101
    ob_h1 = zone("h1ob", created=22, source_event_id="evt-h1")
    ok = _h1(ob_price="101", ob=ob_h1)             # E(f=0) = hi = 101
    out = trend([z], variant="h1_edge", h1=ok)
    assert len(out) == 1
    assert out[0].variant_id == "trend/h1_edge"
    assert out[0].event_ids == ("evt-4h", "evt-h1")
    assert "h1ob" not in out[0].zone_refs      # зона 4h остаётся основной
    assert trend([z], variant="h1_edge", h1=_h1(ob_price="100.5")) == ()


def test_trend_h1_edge_requires_matching_side():
    z = zone(test_no=1)
    ob_short = zone("h1ob", side=rz.Side.SHORT, created=22)
    assert trend([z], variant="h1_edge", h1=_h1(ob=ob_short)) == ()


def test_trend_h1_close_requires_bounce_and_leg():
    z = zone(test_no=1)
    assert trend([z], variant="h1_close", h1=None) == ()
    assert trend([z], variant="h1_close",
                 h1=_h1(bounce=False)) == ()
    assert trend([z], variant="h1_close",
                 h1=_h1(near=False)) == ()
    # нога BOS вне 4h-зоны
    assert trend([z], variant="h1_close",
                 h1=_h1(bos_leg_low="95", bos_leg_high="95.5")) == ()
    out = trend([z], variant="h1_close", h1=_h1())
    assert len(out) == 1
    assert out[0].variant_id == "trend/h1_close"


# ------------------------------------------------------------ counter


def hourly(sid, *, parent_id="r1", d="102", u="105", confirm=10, bos=9,
           contacts_low=2, contacts_high=2, opposite=False):
    if sid == "h2" and d == "102":
        d = "101"
    return rz.HourlyStructure(structure_id=sid, parent_id=parent_id,
                              direction="down", d=D(d), u=D(u),
                              confirm_idx=confirm, bos_idx=bos,
                              contacts_low=contacts_low,
                              contacts_high=contacts_high,
                              opposite_bos_between=opposite)


def pair_ok():
    r1 = hourly("h1")
    r2 = hourly("h2", confirm=14, bos=13)
    return rz.PairState(r1=r1, r2=r2, side=rz.Side.SHORT,
                        parent=parent(), t1=10, t2=14, closes=((13,D("101.5")),))


def counter(pair=None, *, entry=("ENTER_GRID", "OK", D("104")),
            now_idx=14, now_slot=14, m4=D("100"), lows=(D("101"),), highs=(D("105"),),
            entry_variant="fib_only", **kw):
    args = dict(pair=pair or pair_ok(), parent=parent(),
                entry_variant=entry_variant, entry=entry, cfg=CFG,
                now_idx=now_idx, now_slot=now_slot,
                lows_since_anchor=lows, highs_since_anchor=highs,
                m4=m4, **KW)
    args.update(kw)
    return rz.gen_cascade_counter(**args)


def test_counter_candidate_happy_path():
    out = counter()
    assert len(out) == 1
    cand = out[0]
    assert cand.variant_id == "counter/fib_only"
    assert cand.side is rz.Side.SHORT
    assert cand.range_refs == ("r1",)
    assert cand.zone_refs == ("h2",)
    assert cand.event_ids == ("h1", "h2")
    assert cand.ref_price == D("104")


def test_counter_pair_rejections():
    p = pair_ok()
    same = rz.PairState(**{**p.__dict__,
                           "r1": p.r2})              # одинаковые ID
    assert counter(pair=same) == ()
    # другой родитель
    r1 = hourly("h1", parent_id="other")
    p2 = rz.PairState(r1=r1, r2=p.r2, side=p.side, parent=p.parent,
                      t1=10, t2=14)
    assert counter(pair=p2) == ()
    # порядок подтверждений
    r2_bad = hourly("h2", confirm=10, bos=9)
    p3 = rz.PairState(r1=p.r1, r2=r2_bad, side=p.side, parent=p.parent,
                      t1=10, t2=10)
    assert counter(pair=p3) == ()
    # TTL пары: dt > pair_ttl
    r2_late = hourly("h2", confirm=10 + CFG.pair_ttl + 1, bos=13)
    p4 = rz.PairState(r1=p.r1, r2=r2_late, side=p.side, parent=p.parent,
                      t1=10, t2=r2_late.confirm_idx)
    assert counter(pair=p4, now_slot=r2_late.confirm_idx) == ()
    # встречный BOS между R1 и R2
    r2_opp = hourly("h2", confirm=14, bos=13, opposite=True)
    p5 = rz.PairState(r1=p.r1, r2=r2_opp, side=p.side, parent=p.parent,
                      t1=10, t2=14)
    assert counter(pair=p5) == ()
    # вне диапазона родителя
    r2_out = hourly("h2", d="120", u="130", confirm=14, bos=13)
    p6 = rz.PairState(r1=p.r1, r2=r2_out, side=p.side, parent=p.parent,
                      t1=10, t2=14)
    assert counter(pair=p6) == ()
    # пара ещё не подтверждена к now_slot
    assert counter(now_slot=13) == ()
    # слабые контакты при pair_rule != weak_first
    r1_weak = hourly("h1", contacts_low=0)
    p7 = rz.PairState(r1=r1_weak, r2=p.r2, side=p.side, parent=p.parent,
                      t1=10, t2=14)
    assert counter(pair=p7) == ()


def test_counter_requires_enter_decision():
    assert counter(entry=("WAIT", "RZ_OB_WAIT", None)) == ()
    assert counter(entry=("REJECT", "RZ_NO_PLAN", None)) == ()
    assert counter(entry=("ENTER_GRID", "OK", None)) == ()
    try:
        counter(now_idx=-1)
        raise AssertionError("RZ_BAD_INDEX не поднят")
    except ValueError as e:
        assert str(e) == "RZ_BAD_INDEX"


def test_counter_target_must_stay_ahead():
    # SHORT: цель (середина 100) впереди -> вход > 100, lows > 100
    assert len(counter(m4=D("100"), lows=[D("105")],
                       highs=[D("109")])) == 1
    # середина уже достигнута (low <= m4)
    assert counter(m4=D("100"), lows=[D("99")]) == ()
    # цена не на нужной стороне середины
    assert counter(m4=D("100"), entry=("ENTER_GRID", "OK", D("99"))) == ()


# ------------------------------------------------------- counter_entry


def test_counter_entry_fib_only():
    g = D("104")
    assert rz.counter_entry("fib_only", ob=None, ob_deadline_slot=20,
                            now_slot=14, t2=14, grid_level=g,
                            grid_unused=True, rr_ok=True,
                            ob_rr_ok=None,
                            next_bar_after_window=False) == \
        ("ENTER_GRID", "OK", g)
    assert rz.counter_entry("fib_only", ob=None, ob_deadline_slot=20,
                            now_slot=14, t2=14, grid_level=None,
                            grid_unused=True, rr_ok=True, ob_rr_ok=None,
                            next_bar_after_window=False)[0] == "REJECT"
    assert rz.counter_entry("fib_only", ob=None, ob_deadline_slot=20,
                            now_slot=14, t2=14, grid_level=g,
                            grid_unused=False, rr_ok=True, ob_rr_ok=None,
                            next_bar_after_window=False)[1] == "RZ_LEVEL_USED"
    assert rz.counter_entry("fib_only", ob=None, ob_deadline_slot=20,
                            now_slot=14, t2=14, grid_level=g,
                            grid_unused=True, rr_ok=False, ob_rr_ok=None,
                            next_bar_after_window=False)[1] == "RZ_RR_NET_LOW"


def test_counter_entry_ob_only_and_ob_first():
    ob = zone("ob1", lo="99", hi="100")
    base = dict(ob_deadline_slot=20, t2=14, grid_level=D("104"),
                grid_unused=True, next_bar_after_window=False)

    def entry(variant, *, now_slot=14, ob=ob, ob_rr_ok=True, rr_ok=True,
              next_bar=False):
        return rz.counter_entry(
            variant, ob=ob, now_slot=now_slot, t2=14,
            ob_deadline_slot=20, grid_level=D("104"), grid_unused=True,
            rr_ok=rr_ok, ob_rr_ok=ob_rr_ok,
            next_bar_after_window=next_bar)

    # ob_only: блока ещё нет и окно не истекло -> WAIT; истекло -> REJECT
    assert entry("ob_only", ob=None, now_slot=14)[:2] == \
        ("WAIT", "RZ_OB_WAIT")
    assert entry("ob_only", ob=None, now_slot=21)[:2] == \
        ("REJECT", "RZ_NO_OB")
    assert entry("ob_only") == ("ENTER_OB", "OK", D("100"))
    assert entry("ob_only", ob_rr_ok=False)[:2] == \
        ("REJECT", "RZ_RR_NET_LOW")
    # ob_first: найденный OB важнее сетки; плохой RR OB не лечится сеткой
    assert entry("ob_first") == ("ENTER_OB", "OK", D("100"))
    assert entry("ob_first", ob_rr_ok=False)[:2] == \
        ("REJECT", "RZ_RR_NET_LOW")
    # блока нет: до дедлайна WAIT, после — сетка только со следующего бара
    assert entry("ob_first", ob=None, now_slot=14)[:2] == \
        ("WAIT", "RZ_OB_WAIT")
    assert entry("ob_first", ob=None, now_slot=21)[:2] == \
        ("WAIT", "RZ_GRID_WAIT")
    assert entry("ob_first", ob=None, now_slot=21, next_bar=True) == \
        ("ENTER_GRID", "OK", D("104"))
    del base


def test_counter_entry_best_known_rr_prefers_ob():
    ob = zone("ob1", lo="99", hi="100")

    def entry(*, ob=ob, ob_rr_ok=True, rr_ok=True, grid_unused=True,
              now_slot=14):
        return rz.counter_entry(
            "best_known_rr", ob=ob, now_slot=now_slot, t2=14,
            ob_deadline_slot=20, grid_level=D("104"),
            grid_unused=grid_unused, rr_ok=rr_ok, ob_rr_ok=ob_rr_ok,
            next_bar_after_window=False, ob_rr=D("2"), grid_rr=D("1.7"))

    assert entry() == ("ENTER_OB", "OK", D("100"))
    # OB плохой, сетка хорошая -> сетка
    assert entry(ob_rr_ok=False) == ("ENTER_GRID", "OK", D("104"))
    # оба плохие: до дедлайна WAIT, после REJECT
    assert entry(ob_rr_ok=False, rr_ok=False)[:2] == \
        ("WAIT", "RZ_OB_WAIT")
    assert entry(ob=None, rr_ok=False, grid_unused=False,
                 now_slot=21)[:2] == ("REJECT", "RZ_NO_PLAN")
    try:
        rz.counter_entry("nope", ob=None, ob_deadline_slot=0, now_slot=0,
                         t2=0, grid_level=None, grid_unused=False,
                         rr_ok=None, ob_rr_ok=None,
                         next_bar_after_window=False)
        raise AssertionError("RZ_BAD_COUNTER_ENTRY не поднят")
    except ValueError as e:
        assert str(e) == "RZ_BAD_COUNTER_ENTRY"


# ---------------------------------------- B11: pair_location, версии, контакты


def test_pair_location_uses_parent_d4_u4_and_matrix_names():
    """B11: p4(x, D4, U4) нормируется по общему родителю H4; имена режимов
    high_gt_0.5/0.6/0.7 и whole_half; старый баг p4(u1,d1,u1)=1 исключён."""
    base = dict(u1=D("105"), u2=D("104"), d1=D("95"), d2=D("94"),
                m4=D("100"), d4=D("90"), u4=D("110"))
    # Продажа: p4(105)=0.75, p4(104)=0.70 по родителю [90,110].
    assert rz.pair_location_ok("high_gt_0.5", rz.Side.SHORT, D("0.5"),
                               **base) is True
    assert rz.pair_location_ok("high_gt_0.6", rz.Side.SHORT, D("0.6"),
                               **base) is True
    assert rz.pair_location_ok("high_gt_0.7", rz.Side.SHORT, D("0.7"),
                               **base) is False   # 0.70 == 0.7 не строго >
    # Покупка зеркально: p4(95)=0.25, p4(94)=0.20 < 1−q.
    buy = dict(base)
    assert rz.pair_location_ok("high_gt_0.5", rz.Side.LONG, D("0.5"),
                               **buy) is True
    assert rz.pair_location_ok("high_gt_0.7", rz.Side.LONG, D("0.7"),
                               **buy) is True
    eq_buy = dict(base, d2=D("96"))              # p4(96)=0.30 == 1−0.7
    assert rz.pair_location_ok("high_gt_0.7", rz.Side.LONG, D("0.7"),
                               **eq_buy) is False
    # Старый баг: p4(u1, d1, u1) = 1 всегда. Здесь p4(100)=0.5 по
    # родителю -> строгое > 0.5 не проходит.
    flat = dict(base, u1=D("100"), u2=D("100"), d1=D("95"), d2=D("95"))
    assert rz.pair_location_ok("high_gt_0.5", rz.Side.SHORT, D("0.5"),
                               **flat) is False
    # whole_half: вся структура в половине родителя (M4=100).
    assert rz.pair_location_ok("whole_half", rz.Side.SHORT, D("0"),
                               **base) is False      # min(d)=94 не > 100
    assert rz.pair_location_ok("whole_half", rz.Side.SHORT, D("0"),
                               **dict(base, d1=D("105"), d2=D("106"))) \
        is True
    assert rz.pair_location_ok("whole_half", rz.Side.LONG, D("0"),
                               **dict(base, u1=D("95"), u2=D("96"))) is True
    # Без диапазона родителя нормировка невозможна.
    try:
        rz.pair_location_ok("high_gt_0.5", rz.Side.SHORT, D("0.5"),
                            u1=D("105"), u2=D("104"), d1=D("95"),
                            d2=D("94"), m4=D("100"))
        raise AssertionError("RZ_PAIR_LOCATION_RANGE не поднят")
    except ValueError as e:
        assert str(e) == "RZ_PAIR_LOCATION_RANGE"
    # Несогласованное имя режима/порог и неизвестное правило.
    for rule, q in (("high_gt_0.6", D("0.5")), ("unknown_rule", D("0.5"))):
        try:
            rz.pair_location_ok(rule, rz.Side.SHORT, q, **base)
            raise AssertionError("RZ_BAD_PAIR_LOCATION не поднят")
        except ValueError as e:
            assert str(e) == "RZ_BAD_PAIR_LOCATION"


def test_counter_pair_contacts_versions_and_now_slot():
    """B11: по два контакта у обеих структур (weak_first — только у R1 и
    только нижний), две версии одного ID родителя не образуют пару,
    now_slot=10 < t2=14 запрещён, t1/t2 сверяются с подтверждениями."""
    p = pair_ok()
    assert counter(now_slot=10) == ()           # now_slot < t2
    # Другая версия того же range_id — не одна действующая версия.
    p_ver = rz.PairState(r1=p.r1, r2=p.r2, side=p.side,
                         parent=rz.RangeRef(**{**p.parent.__dict__,
                                               "version": 2}),
                         t1=10, t2=14)
    assert counter(pair=p_ver) == ()
    # t1/t2 обязаны совпадать с confirm_idx структур.
    p_bad_t = rz.PairState(r1=p.r1, r2=p.r2, side=p.side,
                           parent=p.parent, t1=9, t2=14)
    assert counter(pair=p_bad_t) == ()
    # R2 с недостающими контактами — запрет.
    r2_weak = hourly("h2", confirm=14, bos=13, contacts_high=1)
    p_r2 = rz.PairState(r1=p.r1, r2=r2_weak, side=p.side,
                        parent=p.parent, t1=10, t2=14)
    assert counter(pair=p_r2) == ()
    # weak_first: отсутствие только нижнего контакта R1 допустимо.
    cfg_w = rz.RangeZoneConfig(tick_size=D("0.01"), confirm_ttl=8,
                               pair_ttl=8, pair_rule="weak_first")
    r1_weak = hourly("h1", contacts_low=0, contacts_high=2)
    pw = rz.PairState(r1=r1_weak, r2=p.r2, side=p.side, parent=p.parent,
                      t1=10, t2=14, closes=p.closes)
    assert len(counter(pair=pw, cfg=cfg_w)) == 1
    # ...отсутствие верхнего контакта R1 не допускается.
    r1_up = hourly("h1", contacts_low=2, contacts_high=0)
    pu = rz.PairState(r1=r1_up, r2=p.r2, side=p.side, parent=p.parent,
                      t1=10, t2=14)
    assert counter(pair=pu, cfg=cfg_w) == ()


def test_b10_all_zones_and_linked_confirmations():
    from dataclasses import replace
    a=zone("A",test_no=1,lo="99",hi="100.5")
    b=zone("B",test_no=1)
    seq=_h1()
    def route(zones, h=seq):
        return trend(zones,variant="h1_edge",h1=h)
    out=route([a,b])
    assert [x.zone_refs for x in out]==[("A",),("B",)]
    assert route([b,a,b])==out
    assert route([replace(a,hi=D("100.1")),b])==(out[1],)
    assert route([replace(a,segment_id="other"),b])==(out[1],)
    assert route([replace(a,symbol="ETH/USDT"),b])==(out[1],)
    assert not route([replace(a,parent_version=2)])
    assert not route([replace(a,contact_slot=20)])
    assert not route([a,b], replace(seq,ob=replace(seq.ob,side=rz.Side.SHORT)))
    assert not route([a,b], replace(seq,ob=replace(seq.ob,source_event_id="")))
    assert set(out[0].event_ids)=={"ev-A","ev-h1ob"}
    assert set(out[1].event_ids)=={"ev-B","ev-h1ob"}
    assert out[0].candidate_id!=out[1].candidate_id


def test_b11_counter_t2_and_rr():
    from dataclasses import replace
    args=dict(ob=zone("hourly",created=14),ob_deadline_slot=16,
              now_slot=14,t2=14,grid_level=D(104),grid_unused=True,
              rr_ok=True,ob_rr_ok=True,next_bar_after_window=False)
    for mode in ("ob_only","ob_first","best_known_rr","fib_only"):
        assert rz.counter_entry(mode,**dict(args,now_slot=10))[1]=="RZ_PAIR_NOT_CONFIRMED"
    assert rz.counter_entry("best_known_rr",**args)[1]=="RZ_RR_UNKNOWN"
    assert rz.counter_entry("best_known_rr",**args,ob_rr=D(2),grid_rr=D(3))[0]=="ENTER_GRID"
    assert rz.counter_entry("best_known_rr",**args,ob_rr=D(3),grid_rr=D(2))[0]=="ENTER_OB"
    assert rz.counter_entry("ob_first",**dict(args,ob=None,rr_ok=False,
        now_slot=17,next_bar_after_window=True))[1]=="RZ_RR_NET_LOW"
    short=replace(args["ob"],side=rz.Side.SHORT)
    assert rz.counter_entry("ob_only",**dict(args,ob=short))[2]==short.lo
    assert not counter(m4=None)
    assert not counter(lows=())
    assert not counter(pair=replace(pair_ok(),closes=()))
    assert not counter(pair=replace(pair_ok(),r2=replace(pair_ok().r2,parent_version=2)))
    for q in (D(".5"),D(".6"),D(".7")):
        for side in rz.Side:
            for step in (D("-.01"),D(0),D(".01")):
                level=D(90)+D(20)*q+step
                d=D(200)-level
                assert rz.pair_location_ok("high_gt_"+str(q),side,q,
                    u1=level,u2=level,d1=d,d2=d,m4=D(100),d4=D(90),u4=D(110)) == (step>0)
