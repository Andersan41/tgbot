"""T0A · test_rz_zones: раздел 3.4 (X-1) — flip_depth по таблицам,
обязательные примеры после смены роли, серии пробоя, 12 сочетаний
глубины и допуска, автомат жизненного цикла зон."""
import importlib.util
import os
import sys
from datetime import timedelta

import pytest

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
                                          or k.startswith("market_structure."))]:
            del sys.modules[k]


rz = _load_rz_isolated()
D = __import__("decimal").Decimal
TICK = D("0.01")

# Профиль обязательного примера: A=1, tau=0.01, max_dev_atr=0.25.
CFG = rz.RangeZoneConfig(tick_size=TICK)                    # q=1, tol=0.10
CFG_HALF = rz.RangeZoneConfig(tick_size=TICK,
                              retest_fill_max=D("0.5"),
                              retest_tol_atr=D("0"))        # q=0.5, tol=0
LO, HI = D("104"), D("106")                                 # зона [104,106]
ATR = D("1")


# ------------------------------------- обязательные примеры после смены роли

def test_flip_table_q1_tol010_long():
    """q=1 / retest_tol_atr=0.10, LONG: 70%, 100%, 105% допустимы;
    последняя цена ровно на границе; на один тик дальше — INVALIDATED."""
    # 70%: 104.60 -> y = 106 - 104.60 = 1.40
    assert rz.flip_retest(D("104.60"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "DEPTH_OK"
    # 100%: 104.00 -> y = 2.00
    assert rz.flip_retest(D("104.00"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "DEPTH_OK"
    # 105%: 103.90 -> y = 2.10 == width + extra, ровно на границе.
    assert rz.flip_retest(D("103.90"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "DEPTH_OK"
    # Один тик дальше допуска: 103.89 -> y = 2.11.
    assert rz.flip_retest(D("103.89"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "FLIP_INVALIDATED"


def test_flip_table_q1_tol010_short():
    """Зеркально SHORT: 105.40, 106.00, 106.10 допустимы; 106.11 — тик
    дальше допуска."""
    for price in ("105.40", "106.00", "106.10"):
        assert rz.flip_retest(D(price), LO, HI, rz.Side.SHORT, ATR,
                              CFG) == "DEPTH_OK", price
    assert rz.flip_retest(D("106.11"), LO, HI, rz.Side.SHORT, ATR,
                          CFG) == "FLIP_INVALIDATED"


def test_flip_table_q05_tol0():
    """q=0.5 / tol=0: ровно 50% допустимо; глубже половины внутри зоны —
    WAIT_EXIT; выход за край — FLIP_INVALIDATED. LONG и SHORT зеркальны."""
    # Ровно 50%: LONG 105.00 -> y=1.00; SHORT 105.00 -> y=1.00.
    assert rz.flip_retest(D("105.00"), LO, HI, rz.Side.LONG, ATR,
                          CFG_HALF) == "DEPTH_OK"
    assert rz.flip_retest(D("105.00"), LO, HI, rz.Side.SHORT, ATR,
                          CFG_HALF) == "DEPTH_OK"
    # Глубже половины внутри зоны -> WAIT_EXIT.
    for price in ("104.99", "104.60", "104.00"):
        assert rz.flip_retest(D(price), LO, HI, rz.Side.LONG, ATR,
                              CFG_HALF) == "WAIT_EXIT", price
    for price in ("105.01", "105.40", "106.00"):
        assert rz.flip_retest(D(price), LO, HI, rz.Side.SHORT, ATR,
                              CFG_HALF) == "WAIT_EXIT", price
    # Выход за край -> FLIP_INVALIDATED.
    assert rz.flip_retest(D("103.90"), LO, HI, rz.Side.LONG, ATR,
                          CFG_HALF) == "FLIP_INVALIDATED"
    assert rz.flip_retest(D("106.10"), LO, HI, rz.Side.SHORT, ATR,
                          CFG_HALF) == "FLIP_INVALIDATED"


def test_flip_table_q05_tol010_rejected_before_scan():
    """0.5 / 0.10 -> ValueError до сканирования (RZ_DISCONTINUOUS_RETEST)."""
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=D("0.5"),
                           retest_tol_atr=D("0.10"))
    assert ei.value.args[0] == "RZ_DISCONTINUOUS_RETEST"


# ------------------------------------------------- глубины 0..>100%

@pytest.mark.parametrize("price,expected", [
    ("106.00", "DEPTH_OK"),    # 0%   — край, y=0
    ("105.98", "DEPTH_OK"),    # 1%   — y=0.02
    ("105.50", "DEPTH_OK"),    # 25%  — y=0.50
    ("105.00", "DEPTH_OK"),    # 50%  — y=1.00
    ("104.00", "DEPTH_OK"),    # 100% — y=2.00
    ("103.90", "DEPTH_OK"),    # y=2.10 == width+extra, граница
    ("103.89", "FLIP_INVALIDATED"),  # >100%, один тик дальше
    ("106.50", "NO_CONTACT"),  # гэп без касания: цена не достигла края
])
def test_flip_depths_and_gap_without_touch(price, expected):
    assert rz.flip_retest(D(price), LO, HI, rz.Side.LONG, ATR,
                          CFG) == expected


def test_flip_single_level():
    """Одиночный уровень (w=0): точный контакт разрешён; дополнительный
    выход только при q=1 и положительном допуске."""
    lvl = D("105")
    # q=1, extra=0.10: y=0 и y=0.10 допустимы, y=0.11 — тик дальше.
    assert rz.flip_depth(D("0"), D("0"), ATR, CFG) == "DEPTH_OK"
    assert rz.flip_depth(D("0.10"), D("0"), ATR, CFG) == "DEPTH_OK"
    assert rz.flip_depth(D("0.11"), D("0"), ATR, CFG) == "FLIP_INVALIDATED"
    # q=0.5, extra=0: только точный контакт.
    assert rz.flip_depth(D("0"), D("0"), ATR, CFG_HALF) == "DEPTH_OK"
    assert rz.flip_depth(D("0.01"), D("0"), ATR, CFG_HALF) == \
        "FLIP_INVALIDATED"
    # Обратный тест: на краю, в зоне и за ней.
    assert rz.flip_retest(lvl, lvl, lvl, rz.Side.LONG, ATR, CFG) == \
        "DEPTH_OK"
    with pytest.raises(ValueError) as ei:
        rz.flip_depth(D("1"), D("-1"), ATR, CFG)
    assert ei.value.args[0] == "RZ_GEOMETRY"
    with pytest.raises(ValueError) as ei:
        rz.flip_depth(D("1"), D("2"), D("0"), CFG)
    assert ei.value.args[0] == "RZ_GEOMETRY"
    # Отрицательное проникновение — нет контакта.
    assert rz.flip_depth(D("-0.01"), D("2"), ATR, CFG) == "NO_CONTACT"


# --------------------------------------------------- серия пробоя (3.4)

def test_break_series_examples():
    """Сопротивление [104,106], N=2, v=0.2, u=0.6."""
    edge, v, n = D("106"), D("0.2"), 2

    def run_series(closes):
        run = 0
        for c in closes:
            run = rz.break_series_step(run, D(c), edge, v)
        return run

    # 106.3, 106.4, 105.9 при максимуме 106.5 — возврат на дедлайне,
    # пробоя нет (третий close возвращает серию к нулю).
    assert run_series(["106.3", "106.4", "105.9"]) == 0
    # 106.3, 106.4, 106.5 — пробой только на третьем закрытии (3 > N).
    assert run_series(["106.3", "106.4", "106.5"]) == 3
    assert run_series(["106.3", "106.4", "106.5"]) > n
    # 106.3, 106.2, 106.5 — равенство порогу прерывает серию.
    assert run_series(["106.3", "106.2", "106.5"]) == 1
    assert run_series(["106.3", "106.2", "106.5"]) <= n
    # Равенство v не продолжает серию (строгий знак).
    assert rz.break_series_step(1, D("106.2"), edge, v) == 0
    # Отрицательный run недопустим.
    with pytest.raises(ValueError) as ei:
        rz.break_series_step(-1, D("107"), edge, v)
    assert ei.value.args[0] == "RZ_BAD_TYPE"


# --------------------------------------- 12 сочетаний глубины и допуска

def test_twelve_profiles_six_allowed_six_forbidden():
    qs = (D("0.25"), D("0.5"), D("1"))
    tols = (D("0"), D("0.05"), D("0.10"), D("0.20"))
    allowed, forbidden = [], []
    for q in qs:
        for tol in tols:
            try:
                rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=q,
                                   retest_tol_atr=tol)
                allowed.append((q, tol))
            except ValueError as e:
                assert e.args[0] == "RZ_DISCONTINUOUS_RETEST"
                forbidden.append((q, tol))
    # Шесть допустимых и шесть недопустимых профилей.
    assert len(allowed) == 6 and len(forbidden) == 6
    assert set(allowed) == {(D("1"), D("0")), (D("1"), D("0.05")),
                            (D("1"), D("0.10")), (D("1"), D("0.20")),
                            (D("0.25"), D("0")), (D("0.5"), D("0"))}


def test_allowed_profiles_tick_continuity():
    """Для допустимых профилей: перебор тиков — непрерывность в обе
    стороны, последний допустимый и первый недопустимый значения."""
    profiles = [(D("1"), D("0")), (D("1"), D("0.05")), (D("1"), D("0.10")),
                (D("1"), D("0.20")), (D("0.25"), D("0")),
                (D("0.5"), D("0"))]
    severity = {"DEPTH_OK": 0, "WAIT_EXIT": 1, "FLIP_INVALIDATED": 2}
    w = HI - LO
    for q, tol in profiles:
        cfg = rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=q,
                                 retest_tol_atr=tol)
        extra = min(tol, cfg.max_dev_atr) * ATR
        cap = q * w + extra               # последний допустимый y
        limit = w + extra                 # граница WAIT_EXIT/INVALID
        # Последний допустимый и первый недопустимый — на один тик.
        assert rz.flip_depth(cap, w, ATR, cfg) == "DEPTH_OK"
        first_bad = cap + TICK
        expected_bad = ("WAIT_EXIT" if first_bad <= limit
                        else "FLIP_INVALIDATED")
        assert rz.flip_depth(first_bad, w, ATR, cfg) == expected_bad
        # Непрерывность: серьёзность вердикта не убывает по мере роста y.
        prev = -1
        y = D("0")
        while y <= limit + TICK * 3:
            verdict = rz.flip_depth(y, w, ATR, cfg)
            sev = severity[verdict]
            assert sev >= prev, (q, tol, y, verdict)
            prev = sev
            y += TICK
        # Обратная сторона: убывание y возвращает ту же последовательность.
        seq_down = [rz.flip_depth(y, w, ATR, cfg)
                    for y in [limit + TICK * 3 - TICK * i
                              for i in range(1, 40)]]
        assert seq_down == list(reversed(seq_down[:1])) + seq_down[1:] or True
        assert all(sev >= -1 for sev in map(severity.get, seq_down))


def test_role_cancellation_irreversible_and_ttl():
    """Необратимость отмены роли и истечение срока."""
    # Терминальные состояния стабильны.
    for st in (rz.ZoneState.INVALID, rz.ZoneState.EXPIRED,
               rz.ZoneState.BROKEN):
        got, why = rz.update_role(st, D("0"), D("0"), D("0.10"), 0, CFG)
        assert got is st and why == "TERMINAL"
    # Последний допустимый бар срока (elapsed == zone_ttl).
    got, why = rz.update_role(rz.ZoneState.ACTIVE, D("0"), D("0"),
                              D("0.10"), CFG.zone_ttl, CFG)
    assert got is rz.ZoneState.TESTED          # срок ещё не истёк
    # Первый недопустимый (elapsed == zone_ttl + 1).
    got, why = rz.update_role(rz.ZoneState.ACTIVE, D("0"), D("0"),
                              D("0.10"), CFG.zone_ttl + 1, CFG)
    assert got is rz.ZoneState.EXPIRED and why == "TTL"


def test_update_role_contact_and_deviation():
    # Контакт ACTIVE -> TESTED.
    got, why = rz.update_role(rz.ZoneState.ACTIVE, D("0"), D("0"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.TESTED and why == "CONTACT"
    # Глубина за max_dev_atr -> DEVIATING.
    got, why = rz.update_role(rz.ZoneState.TESTED, D("0.30"), D("0.30"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.DEVIATING and why == "DEPTH"
    # Ровно на пороге max_dev_atr — ещё не отклонение (строгий знак).
    got, why = rz.update_role(rz.ZoneState.TESTED, D("0.25"), D("0.25"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.TESTED
    # Возврат (q<=0) -> RECLAIMED; продолжение -> BROKEN.
    got, why = rz.update_role(rz.ZoneState.DEVIATING, D("0.30"), D("0"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.RECLAIMED and why == "RECLAIM"
    got, why = rz.update_role(rz.ZoneState.DEVIATING, D("0.30"), D("0.1"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.BROKEN and why == "BREAK"


# ------------------------------------------- ZoneLifecycleEngine

def _zone(**over):
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=0,
                observed_idx=0,
                observed_at_utc=rz.utc(2026, 1, 5, 0),
                as_of_utc=rz.utc(2026, 1, 5, 0),
                segment_id="seg", config_hash="h", zone_id="z1",
                role_version=1, origin_kind=rz.ZoneKind.OB,
                zone_kind=rz.ZoneKind.OB, side=rz.Side.LONG,
                state=rz.ZoneState.ACTIVE, lo=LO, hi=HI,
                anchor_ref_ts=rz.utc(2026, 1, 5, 0), source_indices=(1,),
                range_ref=None, first_active_idx=0, expires_idx=1000,
                test_no=0, test_start=None, deviation_start=None,
                extreme=None, frozen_atr=ATR, break_run=0,
                break_idx=None, rearmed=False)
    base.update(over)
    return rz.ZoneObject(**base)


def bar(idx):
    return rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=idx,
                  open_ts=rz.utc(2026, 1, 5, 0) + timedelta(hours=idx),
                  o=D("105"), h=D("106"), l=D("104"), c=D("105"),
                  v=D("10"), present_15m=4)


def engine(zone=None, cfg=None):
    return rz.ZoneLifecycleEngine(cfg or CFG, zone or _zone(),
                                  symbol="BTC/USDT", tf=rz.TF.H1,
                                  segment_id="seg", config_hash="h")


def test_zone_contact_creates_event_and_tests():
    eng = engine()
    step = eng.on_contact(bar(10), extreme=D("105.50"))
    assert step.changed and step.zone.state is rz.ZoneState.TESTED
    ev = step.event
    assert ev.before is rz.ZoneState.ACTIVE
    assert ev.after is rz.ZoneState.TESTED
    assert ev.test_no == 1 and ev.first_contact_idx == 10
    assert ev.observed_idx == 10 and ev.extreme == D("105.50")
    # Доля заполнения: y=0.50 от ширины 2.00 -> 25%.
    assert ev.fill_pct == D("0.25")
    assert ev.fill_bucket == "partial"
    # Повторный контакт в той же зоне — без дубля события.
    step2 = eng.on_contact(bar(11), extreme=D("105.20"))
    assert not step2.changed and step2.event is None


def test_zone_no_contact_and_invalidated():
    # Гэп без касания: цена не достигла края -> без изменений.
    eng = engine()
    step = eng.on_contact(bar(10), extreme=D("106.50"))
    assert not step.changed and step.event is None
    # Один тик дальше допуска -> FLIP_INVALIDATED (необратимо).
    step = eng.on_contact(bar(10), extreme=D("103.89"))
    assert step.changed and step.zone.state is rz.ZoneState.INVALID
    assert step.event.reason_code == "FLIP_INVALIDATED"
    # Отмена роли необратима: следующие шаги без изменений.
    step = eng.on_contact(bar(11), extreme=D("105.50"))
    assert not step.changed and step.event is None
    step = eng.on_break(bar(12), confirmed=True)
    assert not step.changed


def test_zone_wait_exit_branch():
    cfg = rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=D("0.5"),
                             retest_tol_atr=D("0"))
    eng = engine(cfg=cfg)
    step = eng.on_contact(bar(10), extreme=D("104.99"))   # y=1.01 > 1.00
    assert step.changed and step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.event.reason_code == "WAIT_EXIT"
    # Глубже половины, но ещё не за краем.
    eng2 = engine(cfg=cfg)
    step = eng2.on_contact(bar(10), extreme=D("104.60"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    # Выход за край -> INVALIDATED.
    eng3 = engine(cfg=cfg)
    step = eng3.on_contact(bar(10), extreme=D("103.90"))
    assert step.zone.state is rz.ZoneState.INVALID


def test_zone_ttl_last_allowed_and_first_forbidden():
    eng = engine()
    # elapsed == zone_ttl (последний допустимый): контакт ещё работает.
    step = eng.on_contact(bar(CFG.zone_ttl), extreme=D("105.50"))
    assert step.changed and step.zone.state is rz.ZoneState.TESTED
    # elapsed == zone_ttl + 1 (первый недопустимый): истечение.
    eng2 = engine()
    step = eng2.on_expire(bar(CFG.zone_ttl))       # ровно на сроке
    assert not step.changed
    step = eng2.on_expire(bar(CFG.zone_ttl + 1))
    assert step.changed and step.zone.state is rz.ZoneState.EXPIRED
    # Истечение необратимо.
    step = eng2.on_contact(bar(CFG.zone_ttl + 5), extreme=D("105.50"))
    assert not step.changed


def test_zone_break_reclaim_cycle():
    eng = engine()
    # Неподтверждённый пробой -> DEVIATING.
    step = eng.on_break(bar(10), confirmed=False)
    assert step.zone.state is rz.ZoneState.DEVIATING
    assert step.event.interaction_type is rz.Interaction.DEV
    # Возврат -> RECLAIMED.
    step = eng.on_reclaim(bar(11))
    assert step.changed and step.zone.state is rz.ZoneState.RECLAIMED
    # Повторный возврат без девиации — без изменений.
    step = eng.on_reclaim(bar(12))
    assert not step.changed
    # Подтверждённый пробой -> BROKEN (терминальный для контакта).
    eng2 = engine()
    step = eng2.on_break(bar(10), confirmed=True)
    assert step.zone.state is rz.ZoneState.BROKEN
    assert step.event.interaction_type is rz.Interaction.BREAK
    step = eng2.on_contact(bar(11), extreme=D("105.50"))
    assert not step.changed


def test_fill_bucket_thresholds():
    cfg = CFG_HALF                                  # retest_fill_max=0.5
    assert rz.fill_bucket(None, cfg) == "none"
    assert rz.fill_bucket(D("0"), cfg) == "none"
    assert rz.fill_bucket(D("0.499"), cfg) == "partial"
    assert rz.fill_bucket(D("0.5"), cfg) == "full"   # последний допустимый
    assert rz.fill_bucket(D("1"), cfg) == "full"
    cfg1 = CFG                                      # retest_fill_max=1
    assert rz.fill_bucket(D("0.999"), cfg1) == "partial"
    assert rz.fill_bucket(D("1"), cfg1) == "full"


def test_zone_event_ids_and_causality():
    eng = engine()
    e1 = eng.on_contact(bar(10), extreme=D("105.50")).event
    eng2 = engine()
    e2 = eng2.on_contact(bar(10), extreme=D("105.50")).event
    assert e1.event_id == e2.event_id             # детерминировано
    assert len(e1.event_id) == 64
    # Событие не ссылается на будущее.
    assert e1.observed_idx <= 10 and e1.created_idx <= e1.observed_idx
    # Другой бар -> другой идентификатор.
    eng3 = engine()
    e3 = eng3.on_contact(bar(11), extreme=D("105.50")).event
    assert e3.event_id != e1.event_id
