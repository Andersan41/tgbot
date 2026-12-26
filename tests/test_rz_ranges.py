"""T0A · test_rz_ranges: раздел 3.3 — автомат диапазонов. Каждый переход
в обе стороны, равенство и отклонение на один тик, последний допустимый и
первый недопустимый бары."""
import copy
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
CFG = rz.RangeZoneConfig(tick_size=TICK)
CFG_RECLAIM = rz.RangeZoneConfig(tick_size=TICK, dr_break_mode="reclaim_window")
CFG_EXPAND = rz.RangeZoneConfig(tick_size=TICK, both_wicks="expand_both")
BASE = rz.utc(1970, 1, 1, 0, 0)      # эпоха UTC для индексов слотов


def bar(idx, o, h, l, c, tf=rz.TF.H1):
    return rz.Bar(symbol="BTC/USDT", tf=tf, idx=idx,
                  open_ts=BASE + rz.TF_DURATION[tf] * int(idx),
                  o=D(str(o)), h=D(str(h)), l=D(str(l)), c=D(str(c)),
                  v=D("10"),
                  present_15m=4 if tf is rz.TF.H1 else 16)


def engine(cfg=CFG, tf=rz.TF.H1):
    return rz.RangeEngine(cfg, symbol="BTC/USDT", tf=tf,
                          segment_id="seg", config_hash="h")


EPISODES = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                             kind="fvg", fill=D("0.3")),)


def to_active(eng, bos_idx=10, atr_prev=D("2")):
    """SEEK -> PENDING_STRETCH -> ACTIVE (левая граница 95, правая
    дотягивается баром bos_idx+1). atr_prev замораживает A версии.

    R3: до BOS есть история окон (5..9), у баров есть левые ссылки и
    контакты краёв; подтверждение правых баров верха (idx=11, r=2) —
    не раньше бара 13, касание низа там же. seg_high не задаётся:
    112 появляется только с бара 11 и был бы lookahead; 110 с
    основания не переживает окно 95."""
    b = bar(bos_idx, "102", "110", "101.5", "109")
    _hist(eng, range(5, bos_idx))
    evs = eng.on_bos(b, "up", D("108"), "tgt1", EPISODES,
                     atr_prev=atr_prev, left_low_id="L4",
                     left_high_id="H11",
                     edge_contacts=(_ec("low", "L4", 4, "95"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    b2 = bar(bos_idx + 1, "109", "112", "95", "111")
    evs += eng.on_bar(b2, edge_contacts=(_ec("high", "H11", 11, "112"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH   # правых баров нет
    evs += eng.on_bar(bar(bos_idx + 2, "111", "111", "106", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # 13 = 11 + r — верх подтверждён; касание низа (low == 95).
    evs += eng.on_bar(bar(bos_idx + 3, "110", "111", "95", "111"))
    assert eng.state is rz.RangeState.ACTIVE
    return evs


# ------------------------------------------------------------- BOS-границы

def test_bos_equality_and_one_tick():
    """C == F+δ не проходит (равенство); на один тик выше — проходит."""
    eng = engine()
    b_eq = bar(10, "102", "108", "101.5", "108")     # c == level, δ=0
    evs = eng.on_bos(b_eq, "up", D("108"), "tgt1", EPISODES,
                     atr_prev=D("2"))
    assert evs == [] and eng.state is rz.RangeState.SEEK
    b_plus = bar(11, "102", "108.01", "101.5", "108.01")
    evs = eng.on_bos(b_plus, "up", D("108"), "tgt1", EPISODES,
                     atr_prev=D("2"))
    assert evs and eng.state is rz.RangeState.PENDING_STRETCH
    # Зеркально вниз: c == F-δ не проходит.
    eng2 = engine()
    b_eq_dn = bar(10, "108", "108.5", "108", "108")
    evs = eng2.on_bos(b_eq_dn, "down", D("108"), "tgt1", EPISODES,
                      atr_prev=D("2"))
    assert evs == [] and eng2.state is rz.RangeState.SEEK
    b_dn = bar(11, "108", "108.5", "107.99", "107.99")
    evs = eng2.on_bos(b_dn, "down", D("108"), "tgt2", EPISODES,
                      atr_prev=D("2"))
    assert evs and eng2.side is rz.Side.SHORT


def test_bos_requires_atr_and_direction():
    eng = engine()
    b = bar(10, "102", "110", "101.5", "109")
    with pytest.raises(ValueError) as ei:
        eng.on_bos(b, "up", D("108"), "t", EPISODES, atr_prev=None)
    assert ei.value.args[0] == "RZ_ATR_REQUIRED"
    with pytest.raises(ValueError) as ei:
        eng.on_bos(b, "sideways", D("108"), "t", EPISODES, atr_prev=D("2"))
    assert ei.value.args[0] == "RZ_BAD_DIRECTION"


def test_cycle_bos_count_series():
    """cycle_bos_count=2: один BOS недостаточен; серия того же направления
    проходит, противоположное направление обнуляет серию."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, cycle_bos_count=2)
    eng = engine(cfg)
    b1 = bar(10, "102", "110", "101.5", "109")
    eng.on_bos(b1, "up", D("108"), "t1", EPISODES, atr_prev=D("2"))
    assert eng.state is rz.RangeState.SEEK        # первый — ещё не серия
    # Противоположный BOS сбрасывает серию.
    b2 = bar(11, "109", "109.5", "107", "107.5")
    eng.on_bos(b2, "down", D("108"), "t2", EPISODES, atr_prev=D("2"))
    assert eng.state is rz.RangeState.SEEK
    # Второй BOS того же направления (после сброса — первый новой серии).
    b3 = bar(12, "107.5", "112", "107", "111")
    eng.on_bos(b3, "up", D("110"), "t3", EPISODES, atr_prev=D("2"))
    assert eng.state is rz.RangeState.SEEK        # t3 — первый новой серии
    b4 = bar(13, "111", "115", "110.5", "114")
    eng.on_bos(b4, "up", D("113"), "t4", EPISODES, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH


# ------------------------------------------------- SEEK -> PENDING -> ACTIVE

def test_activation_and_eq_exact():
    eng = engine()
    evs = to_active(eng)
    kinds = [e.kind for e in evs]
    assert "ANCHOR" in kinds and "CONTACT" in kinds
    # eq — ровно середина, без потери точности (умножение на 2 обратно).
    assert eng.eq * 2 == eng.dr_low + eng.dr_high
    assert eng.eq == D("103.5")
    snap = eng.snapshot(bar(13, "110", "111", "95", "111"))
    assert snap["state"] is rz.RangeState.ACTIVE
    assert snap["version"] >= 1


def test_no_anchor_pending_and_parent_loss():
    eng = engine()
    b = bar(10, "102", "110", "101.5", "109")
    evs = eng.on_bos(b, "up", D("108"), "tgt1", (), atr_prev=D("2"))
    # Опор нет -> PENDING_STRETCH с меткой no_anchor.
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Потеря родителя возвращает в SEEK на следующем баре.
    eng.note_parent(None, lost=True)
    evs2 = eng.on_bar(bar(11, "109", "112", "105", "111"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "PARENT_LOST" for e in evs2)


def test_stretch_deadline_last_allowed_and_first_forbidden():
    """Растяжение: на баре b+stretch_ttl доставка последнего доказательства ещё
    активирует диапазон (последний допустимый), отсутствие касания ->
    EXPIRED (первый недопустимый).

    R3: есть история окон, левые ссылки и контакты краёв; правые бары
    верха (idx=11, r=2) закрываются на 13, окна чисты (h < 113) —
    доказательство H11 доставлено только на дедлайне."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)

    def _bos(eng):
        _hist(eng, range(5, 10))
        eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                   "tgt1", EPISODES, atr_prev=D("2"),
                   left_low_id="L4", left_high_id="H11",
                   edge_contacts=(_ec("low", "L4", 4, "95"),))

    def _bars_11_13(eng):
        # Бары 11..13: верх 113/11 без касания (low выше 95).
        eng.on_bar(bar(11, "109", "113", "100", "112"))
        for i in (12, 13):
            eng.on_bar(bar(i, "111", "112", "106", "111"))
        assert eng.state is rz.RangeState.PENDING_STRETCH

    # Случай A: касание ровно на дедлайне -> ACTIVE.
    # A-7: бар 14 не вводит равный максимум 113 (иначе extreme_tie=last
    # переносит high_idx на 14 и правые бары профиля не готовы) — цель
    # теста (касание низа на дедлайне) сохранена.
    eng = engine(cfg)
    _bos(eng)
    _bars_11_13(eng)
    # Дедлайн = 10 + 4 = 14: касание low=95 -> ACTIVE.
    evs = eng.on_bar(bar(14, "111", "112", "95", "111"),
                     edge_contacts=(_ec("high", "H11", 11, "113"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "CONTACT" for e in evs)
    # Случай B: тот же дедлайн без касания -> EXPIRED.
    eng2 = engine(cfg)
    _bos(eng2)
    _bars_11_13(eng2)
    evs = eng2.on_bar(bar(14, "112", "113", "100", "113"))
    assert eng2.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)
    # Случай C: касание после дедлайна (первый недопустимый бар).
    eng3 = engine(cfg)
    _bos(eng3)
    _bars_11_13(eng3)
    eng3.on_bar(bar(14, "112", "113", "100", "113"))   # дедлайн без касания
    assert eng3.state is rz.RangeState.EXPIRED
    # Касание после дедлайна не оживляет терминальное состояние.
    evs = eng3.on_bar(bar(15, "114", "116", "95", "115"))
    assert eng3.state is rz.RangeState.EXPIRED
    assert evs == [] or all(e.kind != "CONTACT" for e in evs)


def test_wait_pivot_confirms_on_right_bars():
    """WAIT_PIVOT: до fractal_lr правых баров состояние сохраняется;
    подтверждение опоры переводит в PENDING_STRETCH, затем касание
    опорного края активирует диапазон. Опора завершается строго до b.

    Изменение ожидания (R3-04): подтверждение на баре 12 дотягивает
    верх 114/12 — для r=3 правые бары закрываются только на 15, а срок
    b+ttl=14 не продлевается, поэтому при ttl=4 активация уже
    невозможна (EXPIRED на дедлайне). Положительный контроль — тот же
    сценарий с ttl=8: ACTIVE ровно на 15 (последний правый бар до
    дедлайна 18) и не позже."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4,
                             fractal_lr=(3, 3))

    def _bos(eng):
        ep = (rz.AnchorEpisode(t=9, extreme_idx=9, extreme_price=D("95"),
                               kind="sweep", fill=D("0.4")),)
        eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                   "tgt1", ep, atr_prev=D("2"),
                   left_low_id="L9", left_high_id="H12",
                   edge_contacts=(_ec("low", "L9", 9, "95"),))
        assert eng.state is rz.RangeState.WAIT_PIVOT
        assert eng.expires_idx == 10 + eng.cfg.stretch_ttl

    def _confirm(eng):
        # Бар 11: правых баров ещё нет (нужен idx >= 9+3).
        evs = eng.on_bar(bar(11, "109", "113", "105", "112"))
        assert eng.state is rz.RangeState.WAIT_PIVOT
        assert evs == []
        # Бар 12: опора подтверждена -> PENDING_STRETCH, край дотянут.
        evs = eng.on_bar(bar(12, "112", "114", "105", "113"),
                         edge_contacts=(_ec("high", "H12", 12, "114"),))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        assert eng.dr_low == D("95")
        assert eng.dr_high == D("114")
        assert any("pivot_confirmed" in (e.detail or "") for e in evs)

    # ttl=4: верх 114/12 подтверждается на 15 > дедлайна 14 -> EXPIRED,
    # хотя касание есть и на 13, и на 14.
    eng = engine(cfg)
    _bos(eng)
    _confirm(eng)
    evs = eng.on_bar(bar(13, "113", "113", "95", "113"))
    assert eng.state is rz.RangeState.PENDING_STRETCH   # need=15
    evs = eng.on_bar(bar(14, "113", "113", "95", "113"))  # дедлайн + касание
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)
    # Положительный контроль: тот же сценарий с ttl=8 (разрешённое
    # значение): подтверждение правых баров на 15 -> ACTIVE ровно на 15
    # (дедлайн 18) и не позже.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=8,
                              fractal_lr=(3, 3))
    eng2 = engine(cfg2)
    _bos(eng2)
    _confirm(eng2)
    eng2.on_bar(bar(13, "113", "113", "95", "113"))
    eng2.on_bar(bar(14, "113", "113", "95", "113"))
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    evs = eng2.on_bar(bar(15, "113", "113", "95", "113"))  # need=15
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.range_id and len(eng2.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


# ------------------------------------------------------ ACTIVE: обе стороны

def test_active_break_equality_and_one_tick():
    """LONG: закрытие ровно на нижней границе держит диапазон (последний
    допустимый), на один тик ниже — инвалидирует (первый недопустимый)."""
    eng = engine()
    to_active(eng)                              # dr_low=95, dr_high=112
    assert eng.state is rz.RangeState.ACTIVE
    # Равенство: c == dr_low -> остаёмся в ACTIVE.
    evs = eng.on_bar(bar(20, "111", "112", "95", "95"))
    assert eng.state is rz.RangeState.ACTIVE
    assert evs == [] or all(e.kind != "RANGE_INVALIDATED" for e in evs)
    # Один тик ниже -> INVALIDATED (immediate).
    evs = eng.on_bar(bar(21, "95", "95.5", "94.99", "94.99"))
    assert eng.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)


def test_active_break_upper_mirror():
    eng = engine()
    to_active(eng)
    # Зеркально для верхней границы: c == dr_high держит.
    eng.on_bar(bar(20, "111", "113", "110", "112"))
    assert eng.state is rz.RangeState.ACTIVE
    # Один тик выше -> инвалидация по направлению LONG (закрытие снизу).
    # Для закрытия сверху нужна гипотеза SHORT — проверим через SHORT.
    # R3: история окон, левые ссылки и контакты; активация на баре 13.
    eng2 = engine()
    _hist(eng2, range(5, 10))
    b = bar(10, "108", "108.5", "101", "102")
    eng2.on_bos(b, "down", D("104"), "tgt1",
                (rz.AnchorEpisode(t=5, extreme_idx=4,
                                  extreme_price=D("115"), kind="fvg",
                                  fill=D("0.3")),),
                atr_prev=D("2"),
                left_low_id="L11", left_high_id="H4",
                edge_contacts=(_ec("high", "H4", 4, "115"),))
    eng2.on_bar(bar(11, "102", "115", "101", "103"))   # касание + дотяжка
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    eng2.on_bar(bar(12, "111", "114", "106", "112"))
    eng2.on_bar(bar(13, "110", "115", "106", "114"),
                edge_contacts=(_ec("low", "L11", 11, "101"),))
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.dr_high == D("115") and eng2.dr_low == D("101")
    # c == dr_high -> держит.
    eng2.on_bar(bar(20, "103", "115", "102.5", "115"))
    assert eng2.state is rz.RangeState.ACTIVE
    # Один тик выше -> INVALIDATED.
    evs = eng2.on_bar(bar(21, "115", "115.02", "114", "115.01"))
    assert eng2.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)


def test_wick_expansion_and_version():
    eng = engine()
    to_active(eng)                              # [95, 112], eq=103.5
    v0 = eng.version
    evs = eng.on_bar(bar(20, "111", "115", "110", "112"))
    assert eng.dr_high == D("115")              # край по тени
    assert eng.version == v0 + 1
    assert any(e.kind == "WICK_EXPANSION" for e in evs)
    assert eng.eq * 2 == eng.dr_low + eng.dr_high
    # Нижняя тень расширяет вниз.
    eng.on_bar(bar(21, "112", "114", "93", "110"))
    assert eng.dr_low == D("93")
    assert eng.eq * 2 == eng.dr_low + eng.dr_high


def test_both_wicks_pause_and_expand():
    cfg = CFG                                  # both_wicks=pause
    eng = engine(cfg)
    to_active(eng)
    evs = eng.on_bar(bar(20, "111", "120", "90", "112"))   # обе тени
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "WICK_EXPANSION" for e in evs)
    # expand_both: оба края на тень, состояние остаётся рабочим.
    eng2 = engine(CFG_EXPAND)
    to_active(eng2)
    eng2.on_bar(bar(20, "111", "120", "90", "112"))
    assert eng2.dr_high == D("120") and eng2.dr_low == D("90")
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.eq * 2 == eng2.dr_low + eng2.dr_high


def test_gap_label_open_outside_close_inside():
    eng = engine()
    to_active(eng)
    # Открытие ниже нижней границы, закрытие внутри: метка гэпа
    # (и расширение по тени, если low пробил край).
    evs = eng.on_bar(bar(20, "94", "101", "93.5", "100"))
    assert any(e.kind == "GAP" and e.detail == "open_below" for e in evs)
    assert eng.state is rz.RangeState.ACTIVE
    # Зеркально: открытие выше верхней границы.
    evs = eng.on_bar(bar(21, "113", "114", "110", "111"))
    assert any(e.kind == "GAP" and e.detail == "open_above" for e in evs)
    assert eng.state is rz.RangeState.ACTIVE


# ------------------------------------------- reclaim_window: обе стороны

def test_deviating_reclaim_last_allowed_and_late():
    """reclaim_window: отклонение -> DEVIATING; возврат в срок ->
    ACTIVE; возврат позже d+max_dev_bars -> SEEK.

    A=8 (to_active) даёт u=0.25*8=2 ровно на глубину эпизода e=2
    (минимум 93 при D=95) — граница допустимости 0 < e <= u."""
    cfg = CFG_RECLAIM                           # max_dev_bars=2
    eng = engine(cfg)
    to_active(eng, atr_prev=D("8"))             # dr_low=95, A=8
    # Бар 20: закрытие ниже -> DEVIATING (start=20).
    evs = eng.on_bar(bar(20, "95", "95.5", "93", "94"))
    assert eng.state is rz.RangeState.DEVIATING
    assert any(e.kind == "DEVIATING" for e in evs)
    # Бар 21 (в пределах срока): всё ещё ниже — терпимо.
    eng.on_bar(bar(21, "94", "94.5", "93.5", "93.8"))
    assert eng.state is rz.RangeState.DEVIATING
    # Бар 22 == 20+2 (последний допустимый): возврат -> ACTIVE.
    evs = eng.on_bar(bar(22, "94", "100", "93.9", "99"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)
    # Повторная девиация и несвоевременный возврат (первый недопустимый).
    # После возврата экстремум эпизода поглощён: D=93 (минимум 93).
    eng.on_bar(bar(30, "99", "99.5", "91.5", "92"))        # start=30
    assert eng.state is rz.RangeState.DEVIATING
    eng.on_bar(bar(31, "92", "92.5", "91.8", "92.2"))
    # Закрытие в полосе буфера (92.6..93) гасит серию, но не возврат:
    # подтверждения нет, срок ещё открыт.
    eng.on_bar(bar(32, "92.2", "92.95", "92.1", "92.8"))   # ==30+2, полоса
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(33, "92.8", "100", "92.7", "99")) # поздний возврат
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_EXPIRED" for e in evs)


def test_deviating_break_after_deadline_invalidates():
    """Серия закрытий строго за буфером подтверждает пробой сама по себе:
    третий выход (бар 23) даёт INVALIDATED независимо от срока."""
    cfg = CFG_RECLAIM
    eng = engine(cfg)
    to_active(eng)
    eng.on_bar(bar(20, "95", "95.5", "93", "94"))          # start=20
    assert eng.state is rz.RangeState.DEVIATING
    eng.on_bar(bar(21, "94", "94.5", "93.5", "93.8"))
    # Бар 23 (>20+2) с закрытием ниже — подтверждённый пробой серией.
    evs = eng.on_bar(bar(23, "93.8", "94", "92", "92.5"))
    assert eng.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)


def test_deviation_short_mirror():
    cfg = CFG_RECLAIM
    eng = engine(cfg)
    # SHORT-диапазон: [101, 115], A=4 -> u=1, v=0.2.
    # R3: история окон, левые ссылки и контакты; активация на баре 13
    # (правые бары низа idx=11, r=2), касание верха там же.
    _hist(eng, range(5, 10))
    eng.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
               "tgt1",
               (rz.AnchorEpisode(t=5, extreme_idx=4,
                                 extreme_price=D("115"), kind="fvg",
                                 fill=D("0.3")),),
               atr_prev=D("4"),
               left_low_id="L11", left_high_id="H4",
               edge_contacts=(_ec("high", "H4", 4, "115"),))
    eng.on_bar(bar(11, "102", "115", "101", "103"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(12, "111", "114", "106", "112"))
    eng.on_bar(bar(13, "110", "115", "106", "114"),
               edge_contacts=(_ec("low", "L11", 11, "101"),))
    assert eng.state is rz.RangeState.ACTIVE
    # Закрытие выше dr_high -> DEVIATING; экстремум 116 даёт e=1=u.
    eng.on_bar(bar(20, "115", "116", "114", "116"))
    assert eng.state is rz.RangeState.DEVIATING
    # Возврат в срок -> ACTIVE (граница допустимости 0 < e <= u).
    evs = eng.on_bar(bar(21, "116", "116", "112", "113"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)
    # Поздний возврат -> SEEK. Серия гаснет неза-сериями: равенство
    # 116.2 == U+v и полоса буфера не подтверждают пробой.
    eng.on_bar(bar(30, "116", "116.4", "115.9", "116.3"))   # start=30
    assert eng.state is rz.RangeState.DEVIATING
    eng.on_bar(bar(31, "116.3", "116.4", "116.15", "116.2"))  # равенство
    eng.on_bar(bar(32, "116.2", "116.3", "116.05", "116.1"))  # полоса
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(33, "116", "116.5", "112", "113"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_EXPIRED" for e in evs)


# ------------------------------------- A06: контрольная последовательность №2

def _ctrl2_resistance():
    """Сопротивление [104,106]: A=1.2 -> u=0.6 (max_dev_atr=0.5),
    v=0.24 (break_buf_atr=0.20). В адд. заявлено v=0.2; закрытия
    106.3/106.4/106.2/106.5 ведут себя одинаково при 0.24: 106.2 ниже
    106.24 прерывает серию так же, как равенство 106.2 == 106.2 при
    v=0.2 (проверяется ниже)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, dr_break_mode="reclaim_window",
                             max_dev_bars=2, max_dev_atr=D("0.5"),
                             break_buf_atr=D("0.20"))
    eng = engine(cfg)
    # R3: история окон (h=105.5 < U=106 для SHORT), левые ссылки и
    # контакты; правые бары низа (idx=11, r=2) закрываются
    # на 13 — активация там же с касанием верха.
    _hist(eng, range(5, 10), o="105", h="105.5", l="104.5", c="105")
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("106"),
                           kind="fvg", fill=D("0.3")),)
    eng.on_bos(bar(10, "106", "106.5", "103.5", "104"), "down", D("105"),
               "tgt1", ep, atr_prev=D("1.2"),
               left_low_id="L11", left_high_id="H4",
               edge_contacts=(_ec("high", "H4", 4, "106"),))
    eng.on_bar(bar(11, "105", "106", "104", "105.5"),
               edge_contacts=(_ec("low", "L11", 11, "104"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(12, "105", "105.8", "104.5", "105.5"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(13, "105", "106", "104.5", "105.9"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_low == D("104") and eng.dr_high == D("106")
    return eng


def test_control2_reclaim_on_third_bar_absorbs_extreme():
    """Контроль №2: серия 106.3, 106.4 (максимум 106.5), 105.9 даёт
    возврат на третьем баре; поглощается экстремум эпизода (U=106.5,
    M=105.25). Обратный контакт не раньше следующего бара: на баре
    возврата только reclaim."""
    eng = _ctrl2_resistance()
    v0 = eng.version
    evs = eng.on_bar(bar(20, "106.1", "106.3", "106.0", "106.3"))
    assert eng.state is rz.RangeState.DEVIATING       # ещё не подтверждён
    assert any(e.kind == "DEVIATING" and e.detail == "close_above"
               for e in evs)
    evs = eng.on_bar(bar(21, "106.3", "106.5", "106.2", "106.4"))
    assert eng.state is rz.RangeState.DEVIATING       # серия из двух — нет
    evs = eng.on_bar(bar(22, "106.4", "106.45", "105.85", "105.9"))
    assert eng.state is rz.RangeState.ACTIVE
    assert [e.kind for e in evs] == ["RANGE_DEVIATION_RECLAIM"]
    assert eng.dr_high == D("106.5") and eng.dr_low == D("104")
    assert eng.eq == D("105.25")
    assert eng.version == v0 + 2                     # выход + возврат
    # Обратный контакт не раньше следующего бара: касание края даёт
    # первое событие только со следующего бара.
    evs = eng.on_bar(bar(23, "105.9", "106.6", "105.8", "106.2"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "WICK_EXPANSION" for e in evs)


def test_control2_confirmed_break_only_on_third():
    """Контроль №2: серия 106.3, 106.4, 106.5 подтверждает пробой
    только на третьем баре (приоритет подтверждённой серии)."""
    eng = _ctrl2_resistance()
    evs = eng.on_bar(bar(20, "106.1", "106.3", "106.0", "106.3"))
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(21, "106.3", "106.5", "106.2", "106.4"))
    assert eng.state is rz.RangeState.DEVIATING
    assert not any(e.kind in ("RANGE_INVALIDATED", "COMPLETED")
                   for e in evs)
    evs = eng.on_bar(bar(22, "106.4", "106.6", "106.3", "106.5"))
    assert eng.state is rz.RangeState.INVALIDATED    # против гипотезы
    assert any(e.kind == "RANGE_INVALIDATED" and e.detail == "dev_break"
               for e in evs)
    assert not any(e.kind in ("COMPLETED", "RANGE_DEVIATION_RECLAIM")
                   for e in evs)


def test_control2_equality_interrupts_series():
    """Контроль №2: равенство 106.2 прерывает серию — после него нужно
    снова три выхода, а не один."""
    eng = _ctrl2_resistance()
    eng.on_bar(bar(20, "106.1", "106.3", "106.0", "106.3"))     # серия 1
    evs = eng.on_bar(bar(21, "106.3", "106.35", "106.15", "106.2"))
    assert eng.state is rz.RangeState.DEVIATING       # 106.2 гасит серию
    eng.on_bar(bar(22, "106.3", "106.45", "106.2", "106.4"))     # снова 1
    evs = eng.on_bar(bar(23, "106.4", "106.55", "106.3", "106.5"))
    assert eng.state is rz.RangeState.DEVIATING       # только 2 — нет
    assert not any(e.kind == "RANGE_INVALIDATED" for e in evs)
    evs = eng.on_bar(bar(24, "106.5", "106.7", "106.45", "106.6"))
    assert eng.state is rz.RangeState.INVALIDATED     # третий после сброса
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)


def test_control2_too_deep_return_and_opposite_pass():
    """Контроль №2 (A06): возврат глубже замороженного u=0.6 отменяет
    гипотезу; проход через весь DR за противоположную сторону — тоже."""
    # e = 106.7-106 = 0.7 > u=0.6 -> возврат недопустим.
    eng = _ctrl2_resistance()
    eng.on_bar(bar(20, "106.1", "106.7", "106.0", "106.3"))
    eng.on_bar(bar(21, "106.3", "106.5", "106.2", "106.4"))
    evs = eng.on_bar(bar(22, "106.4", "106.45", "105.85", "105.9"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_CANCEL" and e.detail == "too_deep"
               for e in evs)
    assert not any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)
    # Проход возвратом через весь DR ниже 104 -> отмена без сделки.
    eng2 = _ctrl2_resistance()
    eng2.on_bar(bar(20, "106.1", "106.3", "106.0", "106.3"))
    evs = eng2.on_bar(bar(21, "106.4", "106.5", "103.75", "103.8"))
    assert eng2.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_CANCEL" and e.detail == "through_dr"
               for e in evs)
    assert not any(e.kind in ("RANGE_DEVIATION_RECLAIM", "RANGE_INVALIDATED",
                              "COMPLETED") for e in evs)


def test_control2_equality_at_edge_is_not_return():
    """Контроль №2 (A06): закрытие ровно на крае возврата уровень не
    пересекает — это не возврат; возврат возможен строгим пересечением."""
    eng = _ctrl2_resistance()
    eng.on_bar(bar(20, "106.1", "106.3", "106.0", "106.3"))
    evs = eng.on_bar(bar(21, "106.3", "106.35", "105.99", "106"))
    assert eng.state is rz.RangeState.DEVIATING       # C == U: не возврат
    assert not any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)
    evs = eng.on_bar(bar(22, "106", "106.1", "105.9", "105.9"))
    assert eng.state is rz.RangeState.ACTIVE          # строго ниже U
    assert any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)


def test_with_direction_series_completes():
    """A06 (3.3): выход по направлению в reclaim_window завершается только
    подтверждённой серией — COMPLETED на третьем баре, не раньше."""
    eng = engine(CFG_RECLAIM)                         # LONG [95,112], A=2
    to_active(eng)
    evs = eng.on_bar(bar(20, "111", "113", "110.5", "113"))
    assert eng.state is rz.RangeState.DEVIATING       # C>U по направлению
    assert any(e.kind == "DEVIATING" and e.detail == "close_above"
               for e in evs)
    evs = eng.on_bar(bar(21, "113", "113.5", "112.5", "113.2"))
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(22, "113.2", "113.6", "113", "113.5"))
    assert eng.state is rz.RangeState.COMPLETED
    assert any(e.kind == "COMPLETED" and e.detail == "dev_break"
               for e in evs)
    assert not any(e.kind == "RANGE_INVALIDATED" for e in evs)


# ------------------------------------------------ A07: каскад WAIT_PARENT

def _short_active():
    """SHORT-диапазон [101,115] в immediate-режиме.

    R3: история окон (5..9), левые ссылки и контакты; правые бары низа
    (idx=11, r=2) закрываются на 13 — активация там же с касанием
    верха, а не на баре 11."""
    eng = engine()
    _hist(eng, range(5, 10))
    eng.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
               "tgt1",
               (rz.AnchorEpisode(t=5, extreme_idx=4,
                                 extreme_price=D("115"), kind="fvg",
                                 fill=D("0.3")),),
               atr_prev=D("2"),
               left_low_id="L11", left_high_id="H4",
               edge_contacts=(_ec("high", "H4", 4, "115"),))
    # Бар 11: дотяжка низа 101 и касание верха 115 — правых баров нет.
    eng.on_bar(bar(11, "102", "115", "101", "103"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(12, "111", "114", "106", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(13, "110", "115", "106", "114"),
                     edge_contacts=(_ec("low", "L11", 11, "101"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "CONTACT" for e in evs)
    return eng


def test_wait_parent_break_once_snapshot_and_silence():
    """A07 (3.3): слом при живом родителе по escalate_x_plus_1 — ровно
    одно событие слома, снимок сломанной версии и WAIT_PARENT; дальше
    ожидание молчит без повторной инвалидизации."""
    eng = engine()
    to_active(eng)                                 # LONG [95,112]
    eng.note_parent(("d1", "parent-1"), lost=False)
    v = eng.version
    rid = eng.range_id
    evs = eng.on_bar(bar(20, "95", "95.5", "94", "94.5"))   # C < D
    assert eng.state is rz.RangeState.WAIT_PARENT
    inv = [e for e in evs if e.kind == "RANGE_INVALIDATED"]
    assert len(inv) == 1 and inv[0].detail == "close_below"
    assert eng.version == v + 1
    snap = eng.parent_snapshot
    assert snap is not None
    assert snap["state"] is rz.RangeState.INVALIDATED
    assert snap["range_id"] == rid
    assert snap["side"] is rz.Side.LONG
    assert snap["dr_low"] == D("95") and snap["dr_high"] == D("112")
    assert snap["version"] == v + 1 and snap["break_idx"] == 20
    # Повторные бары за краем не дают дубля слома и не меняют снимок.
    for k in range(21, 24):
        assert eng.on_bar(bar(k, "94.5", "95", "93", "93.5")) == []
    assert eng.state is rz.RangeState.WAIT_PARENT
    assert eng.parent_snapshot == snap
    assert eng.version == v + 1


def test_terminal_silent_and_wait_parent_needs_live_parent():
    """A07: без родителя/при политике flip слом даёт INVALIDATED, и
    терминальное состояние молчит — повторная инвалидизация ничего не
    доказывает."""
    # Без родителя: обычная инвалидация и молчание терминала.
    eng = engine()
    to_active(eng)
    evs = eng.on_bar(bar(20, "95", "95.5", "94", "94.5"))
    assert eng.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)
    assert eng.on_bar(bar(21, "94.5", "95", "93", "93.5")) == []
    assert eng.state is rz.RangeState.INVALIDATED
    assert eng.parent_snapshot is None
    # Политика flip не включает эскалацию.
    cfg = rz.RangeZoneConfig(tick_size=TICK, invalidation_policy="flip")
    eng2 = engine(cfg)
    to_active(eng2)
    eng2.note_parent(("d1", "p"), lost=False)
    eng2.on_bar(bar(20, "95", "95.5", "94", "94.5"))
    assert eng2.state is rz.RangeState.INVALIDATED
    assert eng2.parent_snapshot is None
    # Потерянный родитель — тоже без эскалации.
    eng3 = engine()
    to_active(eng3)
    eng3.note_parent(("d1", "p"), lost=False)
    eng3.note_parent(None, lost=True)
    eng3.on_bar(bar(20, "95", "95.5", "94", "94.5"))
    assert eng3.state is rz.RangeState.INVALIDATED
    assert eng3.parent_snapshot is None


def test_wait_parent_bos_ignored_until_new_contact():
    """A07/R1-01: в WAIT_PARENT новый BOS игнорируется (цель не
    потребляется) до закрытого контакта родителя и свежего нового
    свипа; после корректной последовательности контакт -> свип -> BOS
    даёт новый ID и только PENDING/WAIT.

    Изменение ожидания (R1-01): контакт теперь обязан иметь доказанный
    UTC (at_utc либо вывод по известному ТФ родителя) — сравнение сырых
    индексов D1/H4 запрещено (R1-01.2); восстановление требует свежий
    новый свип (3.3), поэтому BOS на соседнем баре слома отклоняется, а
    положительный переход перенесён на H4 idx=24 со свежим свипом
    extreme=22/t=23 (прежнее ожидание «BOS сразу после контакта даёт
    ID» основывалось на старом эпизоде t=15 — дефект причинности)."""
    eng = engine()
    to_active(eng)
    rid = eng.range_id
    eng.note_parent(("d1", "parent-1"), lost=False)
    eng.on_bar(bar(20, "95", "95.5", "94", "94.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    wait = bar(20, "95", "95.5", "94", "94.5").open_ts \
        + rz.TF_DURATION[rz.TF.H1]              # закрытие слома (21h)
    at = wait + timedelta(hours=1)              # 22h
    # BOS без контакта игнорируется и цель не потребляется.
    b_bos = bar(21, "91.5", "92.5", "90", "91")
    ep_old = (rz.AnchorEpisode(t=15, extreme_idx=14, extreme_price=D("93"),
                               kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(b_bos, "down", D("92"), "tgt2", ep_old, atr_prev=D("2"))
    assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
    # Неверный контакт (чужая половина D1) не открывает допуск.
    assert eng.note_parent_contact(at_utc=at, price=D("97"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    evs = eng.on_bos(b_bos, "down", D("92"), "tgt2", ep_old, atr_prev=D("2"))
    assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
    # Контакт без доказанного UTC не принимается (R1-01.2).
    assert eng.note_parent_contact(at_idx=21, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    # Закрытый свежий контакт в нижней половине D1 с доказанным UTC.
    assert eng.note_parent_contact(at_idx=21, at_utc=at, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    # BOS на соседнем баре слома отклоняется: свежего свипа в окне
    # cutoff=22h ещё нет — цель по-прежнему не потребляется.
    evs = eng.on_bos(b_bos, "down", D("92"), "tgt2", ep_old, atr_prev=D("2"))
    assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
    assert "tgt2" not in eng._consumed_targets
    # Контакт -> новый свип (extreme=22/t=23) -> BOS на последующем
    # H4 idx=24: новый ID и только PENDING/WAIT.
    ep = (rz.AnchorEpisode(t=23, extreme_idx=22, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(bar(24, "91.5", "92.5", "90", "91"), "down", D("92"),
                     "tgt2", ep, atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid                       # новый ID
    assert "tgt2" in eng._consumed_targets
    assert eng.parent_snapshot is not None           # снимок сломанной версии


def test_note_parent_contact_half_and_freshness():
    """A07/R1-01.2: контакт принимается только в нужной половине
    родителя и только с доказанным UTC (fresh_only — строго позже
    закрытия слома; active_known — прежний контакт с доказанным
    временем; без выводимого UTC — отказ в обоих режимах).

    Изменение ожидания (R1-01.2): прежние проверки свежести по сырым
    индексам (at_idx=20/19 против H4-индекса слома) заменены на
    сравнение UTC — индексы разных ТФ не сопоставимы и не являются
    доказательством свежести; при parent_tf неизвестном at_idx без
    at_utc отклоняется. Вывод UTC по ТФ родителя проверяет
    test_r101_contact_utc_requires_proven_time."""
    wait = bar(20, "95", "95.5", "94", "94.5").open_ts \
        + rz.TF_DURATION[rz.TF.H1]              # закрытие слома (21h)

    def long_waiting(cfg=None):
        eng = engine(cfg) if cfg is not None else engine()
        to_active(eng)
        eng.note_parent(("d1", "p"), lost=False)
        eng.on_bar(bar(20, "95", "95.5", "94", "94.5"))
        assert eng.state is rz.RangeState.WAIT_PARENT
        return eng

    eng = long_waiting()
    # fresh_only: контакт ровно на закрытии слома или раньше не свежий.
    assert eng.note_parent_contact(at_utc=wait, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    assert eng.note_parent_contact(at_utc=wait - timedelta(hours=1),
                                   price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    # Контакт без доказанного UTC не принимается (R1-01.2).
    assert eng.note_parent_contact(at_idx=21, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    # Полнота параметров и границы родителя.
    assert eng.note_parent_contact(at_utc=wait + timedelta(hours=1),
                                   price=None,
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    assert eng.note_parent_contact(at_utc=wait + timedelta(hours=1),
                                   price=D("89"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    # Середина половины включается (price == mid).
    assert eng.note_parent_contact(at_utc=wait + timedelta(hours=1),
                                   price=D("95"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    # active_known: прежний контакт с доказанным временем допустим.
    cfg = rz.RangeZoneConfig(tick_size=TICK, parent_contact="active_known")
    eng2 = long_waiting(cfg)
    assert eng2.note_parent_contact(at_utc=rz.utc(1970, 1, 1, 5, 0),
                                    price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is True
    # active_known тоже отклоняет контакт без доказанного UTC.
    eng2b = long_waiting(cfg)
    assert eng2b.note_parent_contact(at_idx=5, price=D("94"),
                                     parent_low=D("90"),
                                     parent_high=D("100")) is False
    # SHORT: верхняя половина.
    eng3 = _short_active()
    eng3.note_parent(("d1", "p"), lost=False)
    eng3.on_bar(bar(20, "114", "116", "113", "115.5"))
    assert eng3.state is rz.RangeState.WAIT_PARENT
    at3 = bar(20, "114", "116", "113", "115.5").open_ts \
        + rz.TF_DURATION[rz.TF.H1] + timedelta(hours=1)
    assert eng3.note_parent_contact(at_utc=at3, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is False
    assert eng3.note_parent_contact(at_utc=at3, price=D("96"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is True


def test_wait_parent_without_parent_waits_and_loss_seeks():
    """A07 (3.3): без пригодного родителя ждём; lost=True возвращает в
    SEEK."""
    eng = engine()
    to_active(eng)
    eng.note_parent(("d1", "p"), lost=False)
    eng.on_bar(bar(20, "95", "95.5", "94", "94.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    # Родителя нет, но потеря не заявлена — продолжаем ждать молча.
    eng.note_parent(None, lost=False)
    assert eng.on_bar(bar(21, "94.5", "95", "93.5", "94")) == []
    assert eng.state is rz.RangeState.WAIT_PARENT
    # Потеря родителя -> SEEK.
    eng.note_parent(None, lost=True)
    assert eng.state is rz.RangeState.SEEK


# ------------------------------------------------------- терминальные фазы

def test_invalidated_terminal_and_rearm_by_bos():
    eng = engine()
    to_active(eng)
    eng.on_bar(bar(21, "95", "95.5", "94.99", "94.99"))
    assert eng.state is rz.RangeState.INVALIDATED
    v = eng.version
    # Терминальное состояние стабильно: бары не меняют его молча в SEEK.
    eng.on_bar(bar(22, "94.99", "96", "94.5", "95"))
    assert eng.state is rz.RangeState.INVALIDATED
    # Новый BOS возвращает автомат в работу.
    evs = eng.on_bos(bar(23, "95", "102", "94.8", "101"), "up",
                     D("100"), "tgt2",
                     (rz.AnchorEpisode(t=20, extreme_idx=19,
                                       extreme_price=D("94"), kind="sweep",
                                       fill=D("0.2")),),
                     atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.version >= v


# ------------------------------------------------------------ A03: опора

def test_target_consumed_once_in_every_state():
    """A03 (3.3): подтверждённая цель потребляется один раз во всех
    состояниях — повтор tgt1 в SEEK/COMPLETED не переиспользуется."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, cycle_bos_count=2)
    eng = engine(cfg)
    b1 = bar(10, "102", "110", "101.5", "109")
    evs = eng.on_bos(b1, "up", D("108"), "tgt1", EPISODES, atr_prev=D("2"))
    # Первый BOS цикла: tgt1 подтверждена и потреблена, диапазон не создан.
    assert eng.state is rz.RangeState.SEEK
    assert "tgt1" in eng._consumed_targets
    # Повтор той же цели в SEEK: ни событий, ни засчёта цикла.
    evs2 = eng.on_bos(b1, "up", D("108"), "tgt1", EPISODES, atr_prev=D("2"))
    assert evs2 == [] and eng.state is rz.RangeState.SEEK
    # Новая цель продолжает серию: tgt2 доводит цикл до двух.
    b2 = bar(11, "109", "112", "108", "111")
    evs3 = eng.on_bos(b2, "up", D("108"), "tgt2", EPISODES, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any(e.kind == "ANCHOR" for e in evs3)
    # В COMPLETED та же цель тоже не переиспользуется.
    eng2 = engine()
    eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", EPISODES, atr_prev=D("2"))
    eng2.complete(bar(11, "109", "112", "105", "111"))
    assert eng2.state is rz.RangeState.COMPLETED
    evs4 = eng2.on_bos(bar(12, "111", "114", "110", "113"), "up", D("108"),
                       "tgt1", EPISODES, atr_prev=D("2"))
    assert evs4 == [] and eng2.state is rz.RangeState.COMPLETED


def test_anchor_return_strictly_before_bos():
    """A03 (3.3): опорный эпизод завершается строго до b — возврат t=b не
    выбирается и как любой тест до BOS включительно исключает запасную
    ветвь."""
    eng = engine()
    ep_at_b = (rz.AnchorEpisode(t=10, extreme_idx=9, extreme_price=D("95"),
                                kind="fvg", fill=D("0.5")),)
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                     "tgt1", ep_at_b, atr_prev=D("2"))
    # t == b: не опора; тест до BOS включительно блокирует first_fvg.
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Строго до b (t=9) — опора выбирается и даёт границу.
    eng2 = engine()
    ep_before = (rz.AnchorEpisode(t=9, extreme_idx=8, extreme_price=D("95"),
                                  kind="fvg", fill=D("0.5")),)
    evs2 = eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                       "tgt1", ep_before, atr_prev=D("2"))
    assert any(e.kind == "ANCHOR" for e in evs2)
    assert eng2.dr_low == D("95")


def test_extreme_selector_side_is_respected():
    """A03 (3.3): extreme выбирает самый низкий минимум LONG и самый
    высокий максимум SHORT — раньше стороны были перепутаны.

    Изменение ожидания (R3-02): одиночный тест kind="contact" больше не
    является событием опоры (sweep_or_fvg принимает только валидный
    возврат от известного FVG или снятие фрактала) — эпизоды переведены
    на fvg при той же цене/индексе, цель теста (крайние селекторы сторон)
    сохранена. Положительный контроль — те же три опоры с fvg."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector="extreme")
    eng = engine(cfg)
    eps = (
        rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("97"),
                         kind="fvg", fill=D("0.5")),
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("93"),
                         kind="fvg", fill=D("0.5")),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                         kind="fvg", fill=D("0.5")),
    )
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", eps, atr_prev=D("2"))
    assert eng.dr_low == D("93")              # самый низкий минимум LONG
    # Зеркально: SHORT берёт самый высокий максимум.
    eng2 = engine(cfg)
    eps2 = (
        rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("113"),
                         kind="fvg", fill=D("0.5")),
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("117"),
                         kind="fvg", fill=D("0.5")),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("115"),
                         kind="fvg", fill=D("0.5")),
    )
    eng2.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
                "tgt1", eps2, atr_prev=D("2"))
    assert eng2.dr_high == D("117")           # самый высокий максимум SHORT


def test_extreme_tie_and_default_selector_order():
    """A03 (3.3): равный экстремум в extreme решает extreme_tie (по
    умолчанию поздний бар), затем ID; базовое правило — самый поздний t,
    затем поздний бар экстремума, затем минимальный ID."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector="extreme")
    eps = (
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("95"),
                         kind="fvg", fill=D("0.5"), object_id="p1"),
        rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("95"),
                         kind="fvg", fill=D("0.5"), object_id="p2"),
    )
    eng = engine(cfg)                              # extreme_tie="last"
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", eps, atr_prev=D("2"))
    assert eng.dr_low == D("95") and eng.low_idx == 5   # поздний бар
    cfg_first = rz.RangeZoneConfig(tick_size=TICK, test_selector="extreme",
                                   extreme_tie="first")
    eng2 = engine(cfg_first)
    eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", eps, atr_prev=D("2"))
    assert eng2.low_idx == 3                            # ранний бар
    # Базовое правило: три опоры — поздний t побеждает низкую цену;
    # равные t и extreme_idx решает минимальный канонический ID.
    eps3 = (
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("90"),
                         kind="fvg", fill=D("0.5"), object_id="p0"),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("94"),
                         kind="fvg", fill=D("0.5"), object_id="p2"),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("93"),
                         kind="fvg", fill=D("0.5"), object_id="p1"),
    )
    eng3 = engine()
    eng3.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", eps3, atr_prev=D("2"))
    assert eng3.dr_low == D("93")                  # t=5, id "p1" < "p2"
    # Поздний бар экстремума при равном t. Итерация 3 (B2.2a):
    # t=6 (было t=5 при extreme_idx=6 — экстремум позже возврата,
    # теперь отклоняется до ранжирования); правило tie не меняется.
    eps4 = (
        rz.AnchorEpisode(t=6, extreme_idx=4, extreme_price=D("93"),
                         kind="fvg", fill=D("0.5"), object_id="p1"),
        rz.AnchorEpisode(t=6, extreme_idx=6, extreme_price=D("96"),
                         kind="fvg", fill=D("0.5"), object_id="p9"),
    )
    eng4 = engine()
    eng4.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", eps4, atr_prev=D("2"))
    assert eng4.dr_low == D("96")


def test_strongest_first_compares_strength_not_last():
    """A03 (3.3): strongest_first сравнивает движение от экстремума в
    единицах ATR, пустое окно (strength=None) пропускает, равная сила
    выбирает ранний эпизод. Раньше селектор сводился к последней опоре."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector="strongest_first")
    eng = engine(cfg)
    eps = (
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("95"),
                         kind="fvg", fill=D("0.5"), strength=D("1.5")),
        rz.AnchorEpisode(t=7, extreme_idx=6, extreme_price=D("94"),
                         kind="fvg", fill=D("0.5"), strength=D("0.4")),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("96"),
                         kind="fvg", fill=D("0.5"), strength=None),
    )
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", eps, atr_prev=D("2"))
    assert eng.dr_low == D("95")   # сильнейшая опора, хотя t=4 не поздний
    # Равная сила -> ранний эпизод, а не поздний.
    eng2 = engine(cfg)
    eps2 = (
        rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("96"),
                         kind="fvg", fill=D("0.5"), strength=D("1.0")),
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("93"),
                         kind="fvg", fill=D("0.5"), strength=D("1.0")),
    )
    eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", eps2, atr_prev=D("2"))
    assert eng2.dr_low == D("93")
    # Пустые окна не участвуют: без силы нет опоры и нет запасной ветви.
    eng3 = engine(cfg)
    eps3 = (
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("95"),
                         kind="fvg", fill=D("0.5"), strength=None),
        rz.AnchorEpisode(t=7, extreme_idx=6, extreme_price=D("94"),
                         kind="fvg", fill=D("0.5"), strength=None),
    )
    evs3 = eng3.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                       "tgt1", eps3, atr_prev=D("2"))
    assert eng3.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs3)


def test_fallback_excluded_by_any_pre_bos_test():
    """A03 (3.3): запасная опора допустима только при доказанном
    отсутствии ребаланса — отвергнутый (мелкий или сломанный) тест до BOS
    включительно исключает ветвь; пустое окно её разрешает."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg",
                             anchor_min_fill=D("0.25"))
    # Тест мельче anchor_min_fill: ветвь first_fvg его не подхватывает.
    eng = engine(cfg)
    eps = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                            kind="fvg", fill=D("0.1")),)
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                     "tgt1", eps, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Сломанная опора тоже исключает запасную ветвь.
    eng2 = engine(cfg)
    eps2 = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                             kind="fvg", fill=D("0.5"), broken=True),)
    evs2 = eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                       "tgt1", eps2, atr_prev=D("2"))
    assert any("no_anchor" in (e.detail or "") for e in evs2)
    # Пустое окно: ветвь разрешена, но брать нечего -> тоже no_anchor.
    eng3 = engine(cfg)
    evs3 = eng3.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                       "tgt1", (), atr_prev=D("2"))
    assert any("no_anchor" in (e.detail or "") for e in evs3)
    # Опора до b проходит и без запасной ветви.
    eng4 = engine(cfg)
    eps4 = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                             kind="fvg", fill=D("0.5")),)
    evs4 = eng4.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                       "tgt1", eps4, atr_prev=D("2"))
    assert any(e.kind == "ANCHOR" for e in evs4)


def test_bos_bar_fallback_real_prices_and_on_bos_only():
    """A03 (3.3): bos_bar подставляет реальные цены бара b (не нулевую) и
    допустим только при anchor_confirm=on_bos."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="bos_bar",
                             anchor_confirm="on_bos")
    eng = engine(cfg)
    b = bar(10, "102", "110", "101.5", "109")       # H=110, L=101.5
    # A2: bos_bar требует доказательство формирования FVG и отсутствия
    # возврата; основание — b, FVG сформирован раньше (k=8).
    evs = eng.on_bos(b, "up", D("108"), "tgt1", (), atr_prev=D("2"),
                     no_rebalance=_nr(8, 10, _FVG_CANDLES))
    # LONG: D=L[b], U=max(H[b..b])=H[b] — оба края по реальным ценам b.
    assert eng.dr_low == D("101.5") and eng.dr_high == D("110")
    assert eng.low_idx == 10 and eng.high_idx == 10
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any(e.kind == "ANCHOR" for e in evs)
    # Зеркально SHORT: U=H[b], D=L[b].
    eng_s = engine(cfg)
    eng_s.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
                 "tgt1", (), atr_prev=D("2"),
                 no_rebalance=_nr(8, 10, _a1_short()))
    assert eng_s.dr_high == D("108.5") and eng_s.dr_low == D("101")
    assert eng_s.high_idx == 10 and eng_s.low_idx == 10
    # При both_pivots единственный бар b недопустим -> ветвь отклонена
    # даже с полным доказательством.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK,
                              no_rebalance_fallback="bos_bar")
    eng2 = engine(cfg2)
    evs2 = eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up",
                       D("108"), "tgt1", (), atr_prev=D("2"),
                       no_rebalance=_nr(8, 10, _FVG_CANDLES))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs2)
    # fallback_exempt заменяет только проверку левого контакта основания
    # и не блокирует саму ветвь.
    cfg3 = rz.RangeZoneConfig(tick_size=TICK,
                              no_rebalance_fallback="bos_bar",
                              anchor_confirm="on_bos",
                              fallback_exempt=True)
    eng3 = engine(cfg3)
    eng3.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", (), atr_prev=D("2"),
                no_rebalance=_nr(8, 10, _FVG_CANDLES))
    assert eng3.dr_low == D("101.5")


def test_bounds_and_indices_cover_whole_segment():
    """A03 (3.3): границы и индексы восстанавливают весь участок [a..b]:
    вверх D=L[a] (экстремум опоры), U=max(H[a..b]) с индексом второго
    края; вниз зеркально."""
    eng = engine()
    ep = rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                          kind="fvg", fill=D("0.3"),
                          seg_high=D("120"), seg_high_idx=8)
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", (ep,), atr_prev=D("2"))
    assert eng.dr_low == D("95") and eng.dr_high == D("120")
    assert eng.low_idx == 4 and eng.high_idx == 8
    assert eng._missing_edge is None        # обе стороны известны сразу
    # Зеркально вниз: U=H[a], D=min(L[a..b]).
    eng2 = engine()
    ep2 = rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("115"),
                           kind="fvg", fill=D("0.3"),
                           seg_low=D("99"), seg_low_idx=7)
    eng2.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
                "tgt1", (ep2,), atr_prev=D("2"))
    assert eng2.dr_high == D("115") and eng2.dr_low == D("99")
    assert eng2.high_idx == 4 and eng2.low_idx == 7
    assert eng2._missing_edge is None


# ------------------------------------------------------------ A04: ожидание

def _wait_engine():
    """Движок в WAIT_PIVOT: b=10, need=12, крайний срок 14."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4,
                             fractal_lr=(3, 3))
    eng = engine(cfg)
    ep = (rz.AnchorEpisode(t=9, extreme_idx=9, extreme_price=D("95"),
                           kind="sweep", fill=D("0.4")),)
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                     "tgt1", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert eng.expires_idx == 14
    return eng, evs


def test_pivot_confirm_keeps_original_stretch_ttl():
    """A04 (3.3): подтверждение опоры не продлевает срок — крайний срок
    остаётся b+stretch_ttl (новые экстремумы таймер не продлевают)."""
    eng, _ = _wait_engine()
    eng.on_bar(bar(11, "109", "113", "105", "112"))         # ещё не нужно
    evs = eng.on_bar(bar(12, "112", "114", "105", "113"))   # подтверждение
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("pivot_confirmed" in (e.detail or "") for e in evs)
    # Таймер от исходного b=10: 13 и 14 без касания опорного края.
    eng.on_bar(bar(13, "113", "115", "105", "114"))
    evs = eng.on_bar(bar(14, "114", "116", "105", "115"))
    # 14 == 10+4 — последний срок не сдвинут подтверждением на баре 12.
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)


def test_wait_pivot_parent_lost_beats_confirmation():
    """A04 (3.3): потеря родителя первична — раньше подтверждения и
    контакта, в том числе на баре, который подтверждает опору."""
    eng, _ = _wait_engine()
    eng.note_parent(None, lost=True)
    # До подтверждения: отмена вместо ожидания правых баров.
    evs = eng.on_bar(bar(11, "109", "113", "105", "112"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "PARENT_LOST" for e in evs)
    assert not any("pivot_confirmed" in (e.detail or "") for e in evs)
    # На самом баре подтверждения отмена тоже первична.
    eng2, _ = _wait_engine()
    eng2.note_parent(None, lost=True)
    evs2 = eng2.on_bar(bar(12, "112", "114", "105", "113"))
    assert eng2.state is rz.RangeState.SEEK
    assert any(e.kind == "PARENT_LOST" for e in evs2)
    assert not any("pivot_confirmed" in (e.detail or "") for e in evs2)


def _pending_fixed_low(cfg=None):
    """PENDING с фиксированным нижним краем 95 и дотянутым верхом 112.

    R3: история окон (5..9), левые ссылки и контакт низа — верх
    дотягивается баром 11 (idx=11), правые бары закрываются на 13."""
    eng = engine(cfg) if cfg is not None else engine()
    _hist(eng, range(5, 9))
    # C2.1: бар 9 согласован со свежим BOS-опорой (extreme_idx=9, цена
    # 94) и контактом L9/94 (в `_pending_fixed_low` далее).
    eng.on_bar(bar(9, "102", "110", "94", "109"))
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", EPISODES, atr_prev=D("2"),
               left_low_id="L4", left_high_id="H11",
               edge_contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "100", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))   # U=112
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._fixed_edge == "low" and eng._missing_edge is None
    return eng


def test_pending_fixed_edge_violation_missing_only():
    """A04 (3.3): нарушение фиксированного края в ожидании — до контакта.
    Закрытие отменяет гипотезу; тень при missing_only тоже отменяет,
    контакт на таком баре не принимается."""
    eng = _pending_fixed_low()
    # Закрытие ниже D: отмена, а не CONTACT от совпадения диапазона.
    evs = eng.on_bar(bar(12, "100", "101", "94", "94.5"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "EDGE_CANCEL" and e.detail == "close_broke_fixed"
               for e in evs)
    assert all(e.kind != "CONTACT" for e in evs)
    # Только тень ниже D (C внутри) при missing_only — тоже отмена.
    eng2 = _pending_fixed_low()
    evs2 = eng2.on_bar(bar(12, "100", "101", "94", "96"))
    assert eng2.state is rz.RangeState.SEEK
    assert any(e.kind == "EDGE_CANCEL" and e.detail == "wick_missing_only"
               for e in evs2)


def test_wait_pivot_requires_both_sides_right_bars():
    """A04 (3.3): подтверждение опоры ждёт фактические правые бары обоих
    краёв участка: need = max(b, extreme_idx+r, seg_low_idx+r,
    seg_high_idx+r)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, fractal_lr=(2, 2),
                             stretch_ttl=8)
    eng = engine(cfg)
    # R3: история окон (5..9), левые ссылки и контакты краёв —
    # активация требует и правые бары, и контакты обоих сторон.
    # C2.1: бар 7 согласован с extreme_idx=7/ценой 95 (L7), далее бар 11
    # переносит верх 110/10 на 112/11. На BOS будущее неизвестно.
    _hist(eng, range(5, 7))
    eng.on_bar(bar(7, "102", "110", "95", "109"))
    _hist(eng, range(8, 10))
    ep = (rz.AnchorEpisode(t=8, extreme_idx=7, extreme_price=D("95"),
                           kind="fvg", fill=D("0.5"),
                           seg_high=D("110"), seg_high_idx=10),)
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                     "tgt1", ep, atr_prev=D("2"),
                     edge_contacts=(_ec("low", "L7", 7, "95"),
                                    _ec("high", "H10", 10, "110")))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert eng.expires_idx == 18                    # b + stretch_ttl
    # 11 и 12: правые бары extreme/seg_low уже есть, но seg_high_idx=11
    # требует 11+2=13 — подтверждения ещё нет.
    assert eng.on_bar(bar(11, "106", "112", "100", "105"),
                      edge_contacts=(_ec("high", "H11", 11, "112"),)) == []
    evs = eng.on_bar(bar(12, "105", "107", "101", "104"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert not any("pivot_confirmed" in (e.detail or "") for e in evs)
    # 13 == need: подтверждение, границы по опоре и второму краю участка.
    evs = eng.on_bar(bar(13, "104", "108", "100", "105"))
    assert eng.state is rz.RangeState.ACTIVE
    assert [x.detail for x in evs] == ["pivot_confirmed", "active"]
    assert eng.left_high_id == "H11"
    assert eng.dr_low == D("95") and eng.low_idx == 7
    assert eng.dr_high == D("112") and eng.high_idx == 11
    assert eng.eq == D("103.5")
    # Последующее торговое касание не публикует ACTIVE повторно.
    assert eng.on_bar(bar(14, "105", "108", "95", "100")) == []
    assert eng.state is rz.RangeState.ACTIVE


def test_pending_fixed_edge_wick_both_until_contact():
    """A04 (переписано в T0A-PATCH): при both_until_contact замена начала
    движения тенью (EDGE_RESET) требует свежего BOS за новой целью —
    старый BOS больше не активирует структуру; новый BOS с новой целью
    создаёт новую гипотезу и последующий контакт даёт ACTIVE.

    Прежнее ожидание (продолжение старой гипотезы с новым экстремумом до
    ACTIVE) заменено требованием свежего BOS по §3.1 A04 («При замене
    начала запросить свежий BOS»)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4,
                             stretch_side="both_until_contact")
    eng = _pending_fixed_low(cfg)
    old_id = eng.range_id
    evs = eng.on_bar(bar(12, "100", "101", "94", "96"))
    assert any(e.kind == "EDGE_RESET" for e in evs)
    assert eng.state is rz.RangeState.SEEK       # старый BOS исчерпан
    assert eng.dr_low == D("94")
    assert eng._fixed_edge is None
    # Без свежего BOS касания старого края не активируют.
    assert not any(e.kind == "CONTACT"
                   for e in eng.on_bar(bar(13, "97", "100", "96", "99")))
    assert not any(e.kind == "CONTACT"
                   for e in eng.on_bar(bar(14, "97", "113", "94", "110")))
    assert eng.state is rz.RangeState.SEEK
    # Независимое продолжение с бара 12. Не возвращаем часы с 14 на 13.
    eng = _pending_fixed_low(cfg)
    eng.on_bar(bar(12, "100", "101", "94", "96"))
    # Свежий BOS за новой целью создаёт новую гипотезу с новым ID.
    ep = (rz.AnchorEpisode(t=10, extreme_idx=9, extreme_price=D("94"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(bar(13, "96", "100", "95", "99"), "up", D("97"),
                     "tgt2", ep, atr_prev=D("2"),
                     left_low_id="L9", left_high_id="H14",
                     edge_contacts=(_ec("low", "L9", 9, "94"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id and eng.range_id != old_id
    # R3: бар 14 касается низа 94 и дотягивает верх 113, но правые
    # бары верха (idx=14, r=2) закрываются только на 16.
    evs = eng.on_bar(bar(14, "97", "113", "94", "110"),
                     edge_contacts=(_ec("high", "H14", 14, "113"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Оба контакта доказаны, на 16 закрывается последнее окно.
    eng.on_bar(bar(15, "100", "112", "96", "111"))
    evs = eng.on_bar(bar(16, "100", "112", "96", "111"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "CONTACT" for e in evs)
    assert eng.on_bar(bar(17, "100", "112", "94", "111")) == []
    # На дедлайне замена начала также уходит в SEEK (не ACTIVE/EXPIRED).
    eng2 = _pending_fixed_low(cfg)
    eng2.on_bar(bar(12, "109", "113", "100", "112"))
    eng2.on_bar(bar(13, "109", "113", "100", "112"))
    evs2 = eng2.on_bar(bar(14, "100", "113", "94", "111"))
    assert eng2.state is rz.RangeState.SEEK
    assert any(e.kind == "EDGE_RESET" for e in evs2)
    assert all(e.kind != "CONTACT" for e in evs2)


# ------------------------------------------------------------ A05: закрытие

def test_reclaim_window_direction_rows_deviate():
    """A05 (3.3): в reclaim_window обе направленные строки дают DEVIATING
    со старыми краями — завершения на этом же закрытии нет."""
    eng = engine(CFG_RECLAIM)
    to_active(eng)                              # [95, 112]
    v = eng.version
    # C>U у LONG — выход по направлению тоже в окно отклонения.
    evs = eng.on_bar(bar(20, "113", "114", "111", "113"))
    assert eng.state is rz.RangeState.DEVIATING
    assert eng.dr_high == D("112")              # старые края сохранены
    assert eng.version == v + 1
    assert any(e.kind == "DEVIATING" and e.detail == "close_above"
               for e in evs)
    assert all(e.kind not in ("COMPLETED", "WICK_EXPANSION") for e in evs)
    # ...и C<D у LONG.
    eng2 = engine(CFG_RECLAIM)
    to_active(eng2)
    evs2 = eng2.on_bar(bar(20, "94", "95", "93", "94"))
    assert eng2.state is rz.RangeState.DEVIATING
    assert eng2.dr_low == D("95")
    assert any(e.kind == "DEVIATING" and e.detail == "close_below"
               for e in evs2)


def test_body_classified_by_old_bounds_single_branch():
    """A05 (3.3): тело классифицируется по старым краям до любого
    расширения, применяется ровно одна ветвь; равенство не завершает."""
    # Закрытие за верхом при тени ещё выше: завершение, не расширение.
    eng = engine()
    to_active(eng)                              # [95, 112], version v
    v = eng.version
    evs = eng.on_bar(bar(20, "111", "115", "110", "113"))
    assert eng.state is rz.RangeState.COMPLETED
    assert eng.dr_high == D("112")              # край не растянут
    assert eng.version == v + 1
    assert any(e.kind == "COMPLETED" and e.detail == "close_above"
               for e in evs)
    assert all(e.kind != "WICK_EXPANSION" for e in evs)
    # Равенство C==U расширение разрешает, но не завершает.
    eng2 = engine()
    to_active(eng2)
    evs2 = eng2.on_bar(bar(20, "111", "115", "110", "112"))
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.dr_high == D("115")
    assert all(e.kind != "COMPLETED" for e in evs2)
    # Гэп: открытие снаружи, закрытие внутри — только метка гэпа,
    # ветвь тени на том же баре не применяется.
    eng3 = engine()
    to_active(eng3)
    evs3 = eng3.on_bar(bar(20, "94", "101", "93.5", "100"))
    assert eng3.state is rz.RangeState.ACTIVE
    assert any(e.kind == "GAP" and e.detail == "open_below" for e in evs3)
    assert all(e.kind != "WICK_EXPANSION" for e in evs3)
    assert eng3.dr_low == D("95")               # край по тени не съехал


# ------------------------------------- контрольная последовательность №1

def _control1_active(side="up", cfg=None):
    """ACTIVE на H4: D=100, U=110, τ=0.01 (контроль №1, адд. 3.2).

    R3: история окон (5..9, h=109.5 < 110 для SHORT), левые ссылки и
    контакты; правые бары заполняющегося края (idx=11, r=2) закрываются
    на 13 — активация там же с касанием."""
    cfg = cfg if cfg is not None else rz.RangeZoneConfig(tick_size=TICK)
    eng = engine(cfg, tf=rz.TF.H4)
    _hist(eng, range(5, 10), h="109.5", c="103", tf=rz.TF.H4)
    if side == "up":
        ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("100"),
                               kind="fvg", fill=D("0.3")),)
        eng.on_bos(bar(10, "102", "110", "99.5", "109", tf=rz.TF.H4),
                   "up", D("108"), "tgt1", ep, atr_prev=D("2"),
                   left_low_id="L4", left_high_id="H11",
                   edge_contacts=(_ec("low", "L4", 4, "100",
                                      tf=rz.TF.H4),))
        eng.on_bar(bar(11, "108", "110", "100", "109", tf=rz.TF.H4),
                   edge_contacts=(_ec("high", "H11", 11, "110",
                                      tf=rz.TF.H4),))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        eng.on_bar(bar(12, "108", "109.5", "102", "108", tf=rz.TF.H4))
        eng.on_bar(bar(13, "108", "109.5", "100", "109", tf=rz.TF.H4))
    else:
        ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("110"),
                               kind="fvg", fill=D("0.3")),)
        eng.on_bos(bar(10, "108", "110.5", "101", "102", tf=rz.TF.H4),
                   "down", D("104"), "tgt1", ep, atr_prev=D("2"),
                   left_low_id="L11", left_high_id="H4",
                   edge_contacts=(_ec("high", "H4", 4, "110",
                                      tf=rz.TF.H4),))
        eng.on_bar(bar(11, "108", "110", "100", "101", tf=rz.TF.H4),
                   edge_contacts=(_ec("low", "L11", 11, "100",
                                      tf=rz.TF.H4),))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        eng.on_bar(bar(12, "108", "109.5", "102", "108", tf=rz.TF.H4))
        eng.on_bar(bar(13, "108", "110", "102", "109", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_low == D("100") and eng.dr_high == D("110")
    return eng


def test_control1_active_close_classification():
    """Контроль №1: независимые бары на активном H4 [100,110] и молчание
    старой версии после 55 дней искусственных данных."""
    # (108,111,107,110.01) у LONG -> COMPLETED без растяжения.
    eng = _control1_active("up")
    v = eng.version
    evs = eng.on_bar(bar(100, "108", "111", "107", "110.01", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.COMPLETED
    assert eng.dr_low == D("100") and eng.dr_high == D("110")
    assert eng.version == v + 1
    assert any(e.kind == "COMPLETED" and e.detail == "close_above"
               for e in evs)
    assert all(e.kind != "WICK_EXPANSION" for e in evs)
    # Старая версия не реагирует даже после 55 дней (330 H4) данных.
    for k in range(330):
        b = bar(200 + k, "105", "115", "95", "112", tf=rz.TF.H4)
        assert eng.on_bar(b) == [], f"k={k}"
    assert eng.state is rz.RangeState.COMPLETED
    assert eng.version == v + 1
    # (108,111,107,109) -> единственное расширение U до 111, M=105.5.
    eng = _control1_active("up")
    v = eng.version
    evs = eng.on_bar(bar(100, "108", "111", "107", "109", tf=rz.TF.H4))
    wicks = [e for e in evs if e.kind == "WICK_EXPANSION"]
    assert len(wicks) == 1
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_high == D("111") and eng.eq == D("105.5")
    assert eng.version == v + 1
    # Первый бар у SHORT инвалидирует DR в immediate.
    eng = _control1_active("down")
    evs = eng.on_bar(bar(100, "108", "111", "107", "110.01", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" and e.detail == "close_above"
               for e in evs)


def test_control1_mirror_equality_wicks_and_gap():
    """Контроль №1 (продолжение): зеркальный нижний край, равенство,
    одновременный выход второй тенью и открытие снаружи."""
    # Нижний край: LONG C<D -> INVALIDATED.
    eng = _control1_active("up")
    evs = eng.on_bar(bar(100, "102", "103", "99", "99.99", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)
    # ...а SHORT C<D -> COMPLETED по направлению, без растяжения.
    eng = _control1_active("down")
    v = eng.version
    evs = eng.on_bar(bar(100, "102", "103", "99", "99.99", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.COMPLETED
    assert eng.dr_low == D("100")
    assert eng.version == v + 1
    assert any(e.kind == "COMPLETED" and e.detail == "close_below"
               for e in evs)
    # Равенство C==U у LONG: не завершает, тенью расширяет верх.
    eng = _control1_active("up")
    evs = eng.on_bar(bar(100, "108", "111", "107", "110", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_high == D("111")
    assert all(e.kind != "COMPLETED" for e in evs)
    # Равенство C==D у SHORT: не завершает, тенью расширяет низ.
    eng = _control1_active("down")
    evs = eng.on_bar(bar(100, "102", "103", "99", "100", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_low == D("99")
    assert all(e.kind != "COMPLETED" for e in evs)
    # Одновременный выход второй тенью: pause -> SEEK.
    eng = _control1_active("up")
    evs = eng.on_bar(bar(100, "108", "111", "99", "109", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "WICK_EXPANSION" for e in evs)
    # ...и expand_both: оба края на тень, без завершения и входа.
    cfg = rz.RangeZoneConfig(tick_size=TICK, both_wicks="expand_both")
    eng = _control1_active("up", cfg)
    evs = eng.on_bar(bar(100, "108", "111", "99", "109", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_high == D("111") and eng.dr_low == D("99")
    assert all(e.kind != "COMPLETED" for e in evs)
    # Открытие снаружи: только гэп, ветвь тени не применяется.
    eng = _control1_active("up")
    evs = eng.on_bar(bar(100, "111", "111", "107", "109", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "GAP" and e.detail == "open_above" for e in evs)
    assert all(e.kind != "WICK_EXPANSION" for e in evs)
    assert eng.dr_high == D("110")
    # Зеркально: открытие ниже нижней границы.
    eng = _control1_active("up")
    evs = eng.on_bar(bar(100, "99", "103", "99", "101", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "GAP" and e.detail == "open_below" for e in evs)
    assert all(e.kind != "WICK_EXPANSION" for e in evs)
    assert eng.dr_low == D("100")


def test_snapshot_is_consistent_record():
    eng = engine()
    to_active(eng)
    snap = eng.snapshot(bar(11, "109", "112", "95", "111"))
    # Снимок проходит проверки контракта как RangeSnapshot.
    # observed_idx=491002: закрытие 11:00 = open(10:00)+1h от 01.01.1970.
    full = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=10,
                observed_idx=491002,
                observed_at_utc=rz.utc(2026, 1, 5, 11),
                as_of_utc=rz.utc(2026, 1, 5, 11),
                segment_id="seg", config_hash="h",
                parent_ref=None, anchor_ref_ts=None,
                pending_since=11, expires_idx=22, transition=None,
                cause_id=eng.cause_id)
    full.update({k: v for k, v in snap.items() if k != "gap_ban"})
    rec = rz.RangeSnapshot(**full)
    assert rec.state is rz.RangeState.ACTIVE
    assert rec.eq * 2 == rec.dr_low + rec.dr_high


# ===================== A03–A07-PATCH: обязательные регрессии =================

def test_ce1_no_anchor_never_activates_and_expires():
    """§4.1.1: без опоры PENDING_STRETCH с маской both; заполнение обоих
    краёв барами не публикует ACTIVE/пустой ID, дедлайн -> EXPIRED."""
    cfg = rz.RangeZoneConfig(tick_size=TICK)           # stretch_ttl=12
    eng = engine(cfg, tf=rz.TF.H4)
    ep = (rz.AnchorEpisode(t=10, extreme_idx=9, extreme_price=D("94"),
                           kind="sweep", fill=D("0.5")),)
    evs = eng.on_bos(bar(10, "100", "106", "95", "104", tf=rz.TF.H4),
                     "up", D("103"), "target", ep, atr_prev=D("2"))
    assert any("no_anchor" in (e.detail or "") for e in evs)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id == ""
    assert eng._missing_edge == "both"
    evs = eng.on_bar(bar(11, "106", "110", "105", "107", tf=rz.TF.H4))
    evs += eng.on_bar(bar(12, "107", "110", "106", "108", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert not any(e.kind in ("CONTACT", "RANGE_DEVIATION_RECLAIM")
                   for e in evs)
    assert eng.range_id == ""
    snap = eng.snapshot(bar(12, "107", "110", "106", "108", tf=rz.TF.H4))
    assert snap["state"] is not rz.RangeState.ACTIVE
    assert snap["range_id"] == ""
    assert eng._missing_edge == "both"
    # До дедлайна b+stretch_ttl=22 маска не снимается и ACTIVE не возникает.
    for i in range(13, 22):
        eng.on_bar(bar(i, "107", "111", "105", "108", tf=rz.TF.H4))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        assert eng.range_id == ""
    evs = eng.on_bar(bar(22, "107", "111", "105", "108", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)


def test_ce1_no_anchor_short_mirror_and_after_completed_id():
    """§4.1.1: зеркальный SHORT без опоры и повтор после завершённого
    прежнего ID — прежний ID не переносится, ACTIVE не публикуется."""
    eng = engine(rz.RangeZoneConfig(tick_size=TICK), tf=rz.TF.H4)
    eng.on_bos(bar(10, "104", "105", "94", "96", tf=rz.TF.H4), "down",
               D("97"), "target", (), atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH and eng.range_id == ""
    eng.on_bar(bar(11, "96", "97", "94", "95", tf=rz.TF.H4))
    eng.on_bar(bar(12, "95", "96", "94", "95", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.PENDING_STRETCH and eng.range_id == ""
    # Повтор после завершённого прежнего ID.
    eng2 = engine()
    to_active(eng2)
    old_id = eng2.range_id
    assert old_id
    eng2.complete(bar(15, "110", "111", "108", "110"))
    assert eng2.state is rz.RangeState.COMPLETED
    evs = eng2.on_bos(bar(20, "100", "106", "95", "104"), "up", D("103"),
                      "new_target", (), atr_prev=D("2"))
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    assert eng2.range_id == ""
    assert all(e.range_id != old_id for e in evs)
    eng2.on_bar(bar(21, "106", "110", "105", "107"))
    eng2.on_bar(bar(22, "107", "110", "106", "108"))
    assert eng2.state is not rz.RangeState.ACTIVE
    assert eng2.range_id == ""


def test_a03_future_episode_does_not_change_bos_decision():
    """A03: запасная ветвь получает только доказанную историю (t<=b);
    будущий FVG t=13 не меняет решение на b и не даёт опору."""
    cfg = rz.RangeZoneConfig(tick_size=TICK)           # first_fvg
    def at_b(eps):
        eng = engine(cfg, tf=rz.TF.H4)
        evs = eng.on_bos(bar(10, "100", "106", "95", "104", tf=rz.TF.H4),
                         "up", D("103"), "target", eps, atr_prev=D("2"))
        return eng, evs
    e0, ev0 = at_b(())
    fut = (rz.AnchorEpisode(t=13, extreme_idx=9, extreme_price=D("94"),
                            kind="fvg", fill=D("0.5")),)
    e1, ev1 = at_b(fut)
    assert e1.state is rz.RangeState.PENDING_STRETCH
    assert e1.state is e0.state
    assert e1.range_id == "" and e0.range_id == ""
    assert [rz.canonical_json(e) for e in ev1] == \
        [rz.canonical_json(e) for e in ev0]
    # last_opposite также не берёт будущий эпизод.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK,
                              no_rebalance_fallback="last_opposite")
    eng = engine(cfg2, tf=rz.TF.H4)
    evs = eng.on_bos(bar(10, "100", "106", "95", "104", tf=rz.TF.H4),
                     "up", D("103"), "target", fut, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id == ""
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_a04_a05_pending_stretch_updates_edge_index():
    """A04/A05: при растяжении недостающего края индекс обновляется
    вместе с ценой; касание фиксированного края даёт ACTIVE с непустым ID.

    Изменение ожидания (R3-04): верх дотянут до 114 на баре 12 — правые
    бары окна (12, 14] закрываются только на 14, поэтому касание на
    баре 13 ещё не активирует (раньше ACTIVE был на 13). Положительный
    контроль — то же касание на 14 после закрытия окна: ACTIVE с
    непустым ID; окно низа (4, 6] и контакты обоих краёв переданы."""
    eng = engine()
    _hist(eng, range(5, 10))
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", EPISODES, atr_prev=D("2"), left_low_id="L4",
               left_high_id="H12",
               edge_contacts=(_ec("low", "L4", 4, "95"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # A03: происхождение датировано опорной свечей (extreme_idx=4), не BOS.
    assert eng.anchor_ref_ts == bar(4, "102", "110", "101.5", "109").open_ts
    assert eng.dr_low == D("95") and eng.low_idx == 4
    assert eng._missing_edge == "high"
    eng.on_bar(bar(11, "109", "112", "100", "111"))
    assert eng.dr_high == D("112") and eng.high_idx == 11
    assert eng._missing_edge is None
    eng.on_bar(bar(12, "111", "114", "104", "113"),
               edge_contacts=(_ec("high", "H12", 12, "114"),))
    assert eng.dr_high == D("114") and eng.high_idx == 12
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(13, "110", "113", "95", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH   # правых баров нет
    assert not any(e.kind == "CONTACT" for e in evs)
    evs = eng.on_bar(bar(14, "110", "113", "95", "112"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_a04_false_pivot_window_never_activates():
    """A04: окно pivot проверяется по правым барам; пробитие экстремума
    в окне отменяет опору — не ACTIVE, маска both, дедлайн -> EXPIRED."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=8,
                             fractal_lr=(2, 2))
    ep = (rz.AnchorEpisode(t=9, extreme_idx=9, extreme_price=D("95"),
                           kind="sweep", fill=D("0.4")),)
    eng = engine(cfg)
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                     "tgt1", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    evs = eng.on_bar(bar(11, "109", "113", "94.5", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._missing_edge == "both"
    assert eng.range_id == ""
    assert not any(e.kind == "CONTACT" for e in evs)
    for i in range(12, 18):
        eng.on_bar(bar(i, "110", "114", "95", "108"))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        assert eng.range_id == ""
    evs = eng.on_bar(bar(18, "108", "114", "95", "110"))
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)
    # Равный максимум справа при extreme_tie=first нарушает окно
    # второго края. Уровень H10 известен уже в момент BOS.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=8,
                              fractal_lr=(2, 2), extreme_tie="first")
    ep2 = (rz.AnchorEpisode(t=8, extreme_idx=7, extreme_price=D("95"),
                            kind="fvg", fill=D("0.5"),
                            seg_high=D("110"), seg_high_idx=10),)
    eng2 = engine(cfg2)
    eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", ep2, atr_prev=D("2"))
    assert eng2.state is rz.RangeState.WAIT_PIVOT
    assert eng2.expires_idx == 18
    eng2.on_bar(bar(11, "108", "109", "100", "108"))
    evs2 = eng2.on_bar(bar(12, "108", "110", "102", "109"))
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    assert eng2._missing_edge == "both"
    assert eng2.range_id == ""
    assert not any("pivot_confirmed" in (e.detail or "") for e in evs2)


def test_a05_wick_expansion_updates_edge_index_and_gap_ban():
    """A05: расширение тенью обновляет индекс края и версию; гэп
    сохраняет старые края, оставляет ACTIVE и явно запрещает вход до
    новой разметки (снимается расширением/новой версией)."""
    eng = engine()
    to_active(eng)                              # [95,112], low_idx=4, high_idx=11
    assert eng.low_idx == 4 and eng.high_idx == 11
    v = eng.version
    c0 = eng.cause_id
    evs = eng.on_bar(bar(20, "111", "115", "110", "112"))
    assert eng.dr_high == D("115") and eng.high_idx == 20
    assert eng.version == v + 1
    assert eng.cause_id != c0 and eng.cause_id
    c1 = eng.cause_id
    evs = eng.on_bar(bar(21, "112", "114", "93", "110"))
    assert eng.dr_low == D("93") and eng.low_idx == 21
    assert eng.version == v + 2
    assert eng.cause_id != c1 and eng.cause_id
    evs = eng.on_bar(bar(22, "92.5", "101", "92", "100"))
    assert any(e.kind == "GAP" and e.detail == "open_below" for e in evs)
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.gap_ban is True
    assert eng.snapshot(bar(22, "92.5", "101", "92", "100"))["gap_ban"] is True
    assert eng.dr_low == D("93") and eng.low_idx == 21
    assert eng.version == v + 2
    # Внутренние бары запрет не снимают.
    eng.on_bar(bar(23, "100", "102", "98", "101"))
    assert eng.gap_ban is True
    # Новая разметка (расширение тени -> новая версия) снимает запрет.
    v = eng.version
    evs = eng.on_bar(bar(24, "101", "118", "100", "110"))
    assert eng.version == v + 1
    assert eng.gap_ban is False
    assert eng.high_idx == 24


def _ce2_engine():
    """Контроль №2 (reclaim_window): [105,110], max_dev_atr=0.25, N=2.

    R3: история окон (5..9 по H4: low>105 для окна низа (4,6], high<110
    для окна верха (8,10]), левые ссылки и контакты обоих краёв —
    оба окна закрыты уже на BOS 10."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, dr_break_mode="reclaim_window",
                             max_dev_atr=D("0.25"), max_dev_bars=2)
    eng = engine(cfg, tf=rz.TF.H4)
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("105"),
                           kind="fvg", fill=D("0.3"),
                           seg_high=D("110"), seg_high_idx=8),)
    _hist(eng, range(5, 8), o="107", h="109", l="106.5", c="108",
          tf=rz.TF.H4)
    # C2.1: бар 8 согласован с seg_high=110 (idx 8) и контактом H8/110.
    eng.on_bar(bar(8, "107", "110", "106.5", "108", tf=rz.TF.H4))
    _hist(eng, range(9, 10), o="107", h="109", l="106.5", c="108",
          tf=rz.TF.H4)
    eng.on_bos(bar(10, "106", "109", "105.5", "108", tf=rz.TF.H4), "up",
               D("107"), "tgt1", ep, atr_prev=D("2"),
               left_low_id="L4", left_high_id="H8",
               edge_contacts=(_ec("low", "L4", 4, "105", tf=rz.TF.H4),
                              _ec("high", "H8", 8, "110", tf=rz.TF.H4)))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.dr_low == D("105") and eng.dr_high == D("110")
    assert eng.low_idx == 4 and eng.high_idx == 8
    # A-7: high=110 равен опорному верху 110 — при extreme_tie=last
    # индекс верха переносится на 11 и прежний контакт H8 устаревает;
    # верх 109 сохраняет опору 110/idx 8.
    eng.on_bar(bar(11, "108", "109", "105", "108", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.ACTIVE
    return eng


def test_ce2_atr_frozen_at_exit_and_crossing_isolated():
    """§4.1.2: A=2 на BOS, A=1 перед выходом, max_dev_atr=0.25. Глубина
    e=0.4 при A_exit=1 даёт предел 0.25 -> возврат запрещён; независимо
    варьируя A (2) возврат допустим; без пересечения старой границы
    бар целиком внутри возвратом не является."""
    # Вариация только A: бар 14 пересекает границу 110.
    eng = _ce2_engine()
    eng.on_bar(bar(13, "108", "110.4", "108", "110.3", tf=rz.TF.H4),
               atr_prev=D("1"))
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(14, "109", "110.2", "108", "109", tf=rz.TF.H4),
                     atr_prev=D("1"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_CANCEL" and e.detail == "too_deep"
               for e in evs)
    assert not any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)
    # Тот же бар, но A_exit=2 -> u=0.5, e=0.4 <= 0.5 -> возврат.
    eng2 = _ce2_engine()
    eng2.on_bar(bar(13, "108", "110.4", "108", "110.3", tf=rz.TF.H4),
                atr_prev=D("2"))
    evs2 = eng2.on_bar(bar(14, "109", "110.2", "108", "109", tf=rz.TF.H4),
                       atr_prev=D("2"))
    assert eng2.state is rz.RangeState.ACTIVE
    assert any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs2)
    # Вариация только пересечения: A_exit=2 (глубина допустима), но бар
    # 14 целиком внутри (high 109.5 < 110) — не возврат.
    eng3 = _ce2_engine()
    eng3.on_bar(bar(13, "108", "110.4", "108", "110.3", tf=rz.TF.H4),
                atr_prev=D("2"))
    evs3 = eng3.on_bar(bar(14, "109", "109.5", "108", "109", tf=rz.TF.H4),
                       atr_prev=D("2"))
    assert eng3.state is rz.RangeState.DEVIATING
    assert not any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs3)
    # Следующий бар с реальным пересечением возвращает в срок d+N=15.
    evs4 = eng3.on_bar(bar(15, "109", "110.2", "108", "109", tf=rz.TF.H4),
                       atr_prev=D("2"))
    assert eng3.state is rz.RangeState.ACTIVE
    assert any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs4)


def test_a06_reclaim_requires_opposite_edge_preserved_and_frozen_atr():
    """A06: возврат запрещён при утрате противоположного края (тенью
    ниже D); замороженный на d ATR не меняется последующими барами."""
    eng = _ce2_engine()
    eng.on_bar(bar(13, "108", "110.4", "108", "110.3", tf=rz.TF.H4),
               atr_prev=D("2"))
    assert eng._deviation_atr == D("2")
    # Последующий ATR=10 не переписывает замороженный A.
    eng.on_bar(bar(14, "109", "109.8", "108", "109", tf=rz.TF.H4),
               atr_prev=D("10"))
    assert eng._deviation_atr == D("2")
    assert eng.state is rz.RangeState.DEVIATING
    # Прокол противоположного края 105 в эпизоде (low=104.5) -> отмена.
    evs = eng.on_bar(bar(15, "109", "110.2", "104.5", "109", tf=rz.TF.H4),
                     atr_prev=D("10"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_CANCEL" for e in evs)
    assert not any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)


def _wait_parent_h4(cfg=None, parent_tf=None):
    """Слом H4 idx=20 (закрытие 04.01 12:00 UTC) с живым родителем.

    cfg — политика parent_contact; parent_tf — известный ТФ родителя
    для вывода UTC контакта по индексу (R1-01.2).

    R3: есть история окон (5..9 по H4), левые ссылки и контакты краёв;
    правые бары верха (idx=11, r=2) закрываются на 13, поэтому
    активация — на баре 13 (касание низа), а не на 11."""
    eng = engine(cfg if cfg is not None else CFG, tf=rz.TF.H4)
    eff_cfg = cfg if cfg is not None else CFG
    # fill учитывает порог конфига; сила нужна для входа в ACTIVE при
    # test_selector=strongest_first (R2-07: пустое окно не участвует).
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                           kind="fvg",
                           fill=max(D("0.3"), eff_cfg.anchor_min_fill),
                           strength=D("1")),)
    _hist(eng, range(5, 10), tf=rz.TF.H4)
    eng.on_bos(bar(10, "102", "110", "101.5", "109", tf=rz.TF.H4), "up",
               D("108"), "tgt1", ep, atr_prev=D("2"),
               left_low_id="L4", left_high_id="H11",
               edge_contacts=(_ec("low", "L4", 4, "95", tf=rz.TF.H4),))
    # Бар 11: касание низа и дотяжка верха 112, но правых баров ещё нет.
    eng.on_bar(bar(11, "109", "112", "95", "111", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Бар 12 чист (h < 112), бар 13 закрывает окно верха и касается низа.
    eng.on_bar(bar(12, "111", "111", "106", "111", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(13, "110", "111", "95", "111", tf=rz.TF.H4),
               edge_contacts=(_ec("high", "H11", 11, "112",
                                  tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.ACTIVE
    if parent_tf is None:
        eng.note_parent(("d1", "p"), lost=False)
    else:
        eng.note_parent(("d1", "p"), lost=False, parent_tf=parent_tf)
    eng.on_bar(bar(20, "95", "95.5", "94", "94.5", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.WAIT_PARENT
    return eng


def test_a07_parent_contact_freshness_utc_and_w1_fallback():
    """A07: свежесть контакта D1 по UTC (не по индексу чужой шкалы);
    UTC контакта сохраняется; при утрате D1 проверяется живая W1."""
    eng = _wait_parent_h4()
    wait_utc = bar(20, "95", "95.5", "94", "94.5",
                   tf=rz.TF.H4).open_ts + rz.TF_DURATION[rz.TF.H4]
    # Контакт ровно на закрытии бара слома — не свежий (fresh_only).
    assert eng.note_parent_contact(at_idx=1, at_utc=wait_utc, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    # D1-индекс 1 меньше H4-индекса 20, но по UTC контакт позже -> свежий.
    at_utc = wait_utc + timedelta(hours=1)
    assert eng.note_parent_contact(at_idx=1, at_utc=at_utc, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    assert eng.parent_contact_utc == at_utc
    # Утрата D1 при живой W1: остаёмся в WAIT_PARENT с новым родителем.
    eng2 = _wait_parent_h4()
    # Контакт до подъёма принят, но замена версии родителя (D1 -> W1)
    # сбрасывает доказательство прежней версии (R1-01.5).
    assert eng2.note_parent_contact(at_utc=wait_utc + timedelta(minutes=30),
                                    price=D("94"), parent_low=D("90"),
                                    parent_high=D("100")) is True
    eng2.note_parent(("d1", "p"), lost=True, w1_parent_ref=("w1", "w1p"))
    assert eng2.state is rz.RangeState.WAIT_PARENT
    assert eng2.parent_ref == ("w1", "w1p")
    assert eng2._parent_lost is False
    assert eng2._parent_contact_done is False
    assert eng2.parent_contact_utc is None
    at_utc2 = bar(20, "95", "95.5", "94", "94.5",
                  tf=rz.TF.H4).open_ts + rz.TF_DURATION[rz.TF.H4] \
        + timedelta(hours=1)
    assert eng2.note_parent_contact(at_idx=1, at_utc=at_utc2, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is True
    # Полная утрата без W1 -> SEEK.
    eng2.note_parent(None, lost=True)
    assert eng2.state is rz.RangeState.SEEK


def test_a07_window_dev_break_single_transition_and_bos_after_break():
    """A07/R1-01: подтверждённый пробой в reclaim_window проходит тот же
    переход слома (WAIT_PARENT + снимок при живом родителе); BOS
    допустим только после контакта с доказанным UTC и со свежим новым
    свипом (контакт -> свип -> BOS).

    Изменение ожидания (R1-01): прежнее «BOS idx=23 сразу даёт новый
    ID» использовало старый эпизод t=15 после слома idx=22 — дефект
    причинности. Теперь idx=23 по времени допустим, но свежего свипа в
    окне cutoff=24h ещё нет (отклоняется без мутации), а положительный
    переход идёт на idx=26 со свежим свипом extreme=24/t=25; BOS на
    баре слома отклоняется по UTC (открытие бара раньше закрытия
    слома) — индексы не сравниваются напрямую."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             dr_break_mode="reclaim_window")
    eng = engine(cfg)
    to_active(eng)                              # LONG [95,112], A=2
    eng.note_parent(("d1", "parent-1"), lost=False)
    rid = eng.range_id
    v = eng.version
    eng.on_bar(bar(20, "95", "95.5", "93", "94"))
    assert eng.state is rz.RangeState.DEVIATING
    eng.on_bar(bar(21, "94", "94.5", "93.5", "93.8"))
    evs = eng.on_bar(bar(22, "94", "94.5", "92", "92.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    inv = [e for e in evs if e.kind == "RANGE_INVALIDATED"]
    assert len(inv) == 1 and inv[0].detail == "dev_break"
    assert eng.parent_snapshot is not None
    assert eng.parent_snapshot["state"] is rz.RangeState.INVALIDATED
    assert eng.parent_snapshot["range_id"] == rid
    assert eng.version == v + 2                 # DEVIATING + слом
    assert eng.parent_snapshot["version"] == v + 2
    # Контакт родителя с доказанным UTC: позже закрытия слома (23h).
    break_bar = bar(22, "94", "94.5", "92", "92.5")
    wait_utc = break_bar.open_ts + rz.TF_DURATION[rz.TF.H1]
    contact_utc = wait_utc + timedelta(hours=1)     # 24h
    assert eng.note_parent_contact(at_idx=23, at_utc=contact_utc,
                                   price=D("94"), parent_low=D("90"),
                                   parent_high=D("100")) is True
    ep_old = (rz.AnchorEpisode(t=15, extreme_idx=14,
                               extreme_price=D("93"), kind="sweep",
                               fill=D("0.3")),)
    before = (eng.state, eng.version, eng.range_id, eng.cause_id,
              eng.parent_snapshot, set(eng._consumed_targets))
    # BOS на том же баре слома не создаёт ID (открытие 22h < 23h).
    evs = eng.on_bos(bar(22, "91", "92.5", "90", "91"), "down", D("92"),
                     "tgt2", ep_old, atr_prev=D("2"))
    assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
    # Следующий H4 (23) допустим по времени, но свежего свипа в окне
    # cutoff=24h нет: старый свип t=15 не восстанавливает, мутации нет.
    evs = eng.on_bos(bar(23, "91", "92.5", "90", "91"), "down", D("92"),
                     "tgt2", ep_old, atr_prev=D("2"))
    assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
    assert (eng.state, eng.version, eng.range_id, eng.cause_id,
            eng.parent_snapshot, eng._consumed_targets) == before
    # Контакт -> новый свип (extreme=24 открыт ровно на cutoff=24h,
    # t=25) -> BOS на H4 idx=26: новый ID.
    ep = (rz.AnchorEpisode(t=25, extreme_idx=24, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(bar(26, "91", "92.5", "90", "91"), "down", D("92"),
                     "tgt2", ep, atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets


# ------------------------------------------- R1-01: причинность WAIT_PARENT

def _down_bos_h4(idx):
    """BOS вниз по H4: C=91 < уровня 92 (сетка H4, closes как в ТЗ)."""
    return bar(idx, "91", "92.5", "90", "91", tf=rz.TF.H4)


def _contact(eng, at_utc, price="94", low="90", high="100"):
    return eng.note_parent_contact(at_utc=at_utc, price=D(price),
                                   parent_low=D(low), parent_high=D(high))


def _snap_state(eng):
    """Независимая глубокая копия снимков состояния (R1-01.3, R2):
    ловит и перезапись, и изменение parent_snapshot in-place."""
    return copy.deepcopy((eng.state, eng.version, eng.range_id,
                          eng.cause_id, eng.parent_snapshot,
                          set(eng._consumed_targets)))


def _assert_bos_rejected(eng, before, target="tgt2"):
    """R1-01.3: отклонённый BOS не меняет ничего и не потребляет цель."""
    state, version, rid, cause, snap, consumed = before
    assert eng.state is state
    assert eng.version == version
    assert eng.range_id == rid
    assert eng.cause_id == cause
    assert eng.parent_snapshot == snap
    assert eng._consumed_targets == consumed
    assert target not in eng._consumed_targets


# ------------------------------------- R2: глубокие снимки и эпизоды (R1-06)

def _deep_snap(eng):
    """Полная независимая глубокая копия изменяемых снимков состояния
    (R2): до/после сравнение ловит любую мутацию отклонённого BOS,
    включая изменение словаря parent_snapshot in-place."""
    return copy.deepcopy({
        "state": eng.state, "version": eng.version,
        "range_id": eng.range_id, "cause_id": eng.cause_id,
        "parent_snapshot": eng.parent_snapshot,
        "consumed": set(eng._consumed_targets),
        "events": list(eng._events),
        "contact_done": eng._parent_contact_done,
        "contact_utc": eng.parent_contact_utc,
        "wait_utc": eng._parent_wait_utc,
        "parent_ref": eng.parent_ref, "parent_tf": eng._parent_tf,
        "parent_lost": eng._parent_lost,
        "bos_idx": eng.bos_idx, "cycle_count": eng._cycle_count,
        "cycle_dir": eng._cycle_dir, "side": eng.side,
        "anchor_ref_ts": eng.anchor_ref_ts,
        "pending_since": eng.pending_since, "expires_idx": eng.expires_idx,
        "pending_anchor": eng._pending_anchor,
        # C1.1d: время решения (закрытие обрабатываемого бара) — часть
        # состояния; отклонённый и повторный BOS его не продвигают.
        "cur_close_utc": eng._cur_close_utc,
    })


def _assert_unchanged(eng, before):
    """Отклонённое восстановление не меняет ничего (R2)."""
    assert _deep_snap(eng) == before


def _sweep(t, extreme_idx, price="93", *, fill="0.3", broken=False,
           kind="sweep", strength=None):
    return rz.AnchorEpisode(t=t, extreme_idx=extreme_idx,
                            extreme_price=D(price), kind=kind,
                            fill=D(fill), broken=broken,
                            strength=strength)


def test_r101_future_contact_and_old_episode_rejected():
    """R1-01 (репро): контакт D1 доступен 05.01 00:00 UTC, а BOS H4
    idx=21 закрывается 04.01 16:00 — контакт ещё не существует к
    закрытию BOS (будущая причина), и свип t=15/extreme=14 старый.
    Отклонённый BOS не мутирует состояние и не потребляет цель."""
    eng = _wait_parent_h4()
    before = _snap_state(eng)
    contact = rz.utc(1970, 1, 5, 0, 0)        # 96h > слома 84h: принят
    assert _contact(eng, contact) is True
    assert eng.parent_contact_utc == contact
    ep = (rz.AnchorEpisode(t=15, extreme_idx=14, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    # H4 idx=21 закрывается 04.01 16:00 (88h) < контакта 96h.
    evs = eng.on_bos(_down_bos_h4(21), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)


def test_r101_old_sweep_rejected_at_valid_bos_time():
    """R1-01: контакт и время BOS допустимы, но свип старый (его бары
    открыты до cutoff) — восстановление по прежнему эпизоду запрещено."""
    eng = _wait_parent_h4()
    before = _snap_state(eng)
    contact = rz.utc(1970, 1, 4, 14, 0)       # 86h: после слома 84h
    assert _contact(eng, contact) is True
    ep_old = (rz.AnchorEpisode(t=15, extreme_idx=14,
                               extreme_price=D("93"), kind="sweep",
                               fill=D("0.3")),)
    # BOS idx=25 открыт 100h, закрыт 104h: контакт доступен (86h <= 104h),
    # бар после слома — но свип (60h) старее cutoff=86h.
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep_old,
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)


def test_r101_no_new_sweep_rejected():
    """R1-01: без эпизодов и с не-sweep эпизодом (даже свежим)    восстановления нет — нужен именно новый свип (3.3)."""
    eng = _wait_parent_h4()
    contact = rz.utc(1970, 1, 4, 14, 0)
    assert _contact(eng, contact) is True
    before = _snap_state(eng)
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", (),
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)
    # Свежий, но не свип (fvg) — тоже не восстановление.
    ep_fvg = (rz.AnchorEpisode(t=24, extreme_idx=22,
                               extreme_price=D("93"), kind="fvg",
                               fill=D("0.3")),)
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep_fvg,
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)


def test_r101_contact_then_new_sweep_then_bos_fresh_only():
    """R1-01 (положительный, fresh_only): контакт строго позже слома ->
    новый свип -> BOS на последующем H4. cutoff=86h: extreme=22 открыт
    88h, t=24 открыт 96h и закрыт 100h < закрытия BOS 104h, t < b."""
    eng = _wait_parent_h4()
    rid = eng.range_id
    contact = rz.utc(1970, 1, 4, 14, 0)
    assert _contact(eng, contact) is True
    ep = (rz.AnchorEpisode(t=24, extreme_idx=22, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid                  # новая гипотеза
    assert "tgt2" in eng._consumed_targets
    assert eng.parent_snapshot is not None


def test_r101_active_known_sweep_opening_exactly_at_cutoff():
    """R1-01 (положительный, active_known): прежний контакт с
    доказанным временем до слома допустим; cutoff=макс(слом 84h,
    контакт 80h)=84h — свеча sweep, открывшаяся ровно на cutoff
    (idx=21, 04.01 12:00), допустима (R1-01.1 п.3)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, parent_contact="active_known")
    eng = _wait_parent_h4(cfg)
    contact = rz.utc(1970, 1, 4, 8, 0)        # 80h: до слома 84h
    assert _contact(eng, contact) is True
    ep = (rz.AnchorEpisode(t=21, extreme_idx=21, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng._consumed_targets


def test_r101_extreme_before_cutoff_rejected():
    """R1-01.1 п.1: extreme_idx до cutoff при t после cutoff — отказ
    (проверяется не только t, но и бар экстремума)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, parent_contact="active_known")
    eng = _wait_parent_h4(cfg)
    assert _contact(eng, rz.utc(1970, 1, 4, 8, 0)) is True   # cutoff=84h
    before = _snap_state(eng)
    # extreme=20 открыт 80h < 84h; t=24 открыт 96h >= 84h.
    ep = (rz.AnchorEpisode(t=24, extreme_idx=20, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)


def test_r101_sweep_closing_exactly_at_cutoff_rejected():
    """R1-01.1 п.2: свеча sweep, закрывшаяся ровно на cutoff,    недопустима. На сетке закрытие ровно на cutoff означает открытие
    до cutoff — такая свеча не позже cutoff и отклоняется."""
    eng = _wait_parent_h4()
    # Контакт 88h == закрытие H4 idx=21: cutoff=88h (свежий: 88 > 84).
    contact = rz.utc(1970, 1, 4, 16, 0)
    assert _contact(eng, contact) is True
    before = _snap_state(eng)
    # t=21 закрывается ровно на 88h; extreme=21 (<= t) тоже открыт 84h
    # до cutoff — ни один свежий кандидат не проходит.
    ep = (rz.AnchorEpisode(t=21, extreme_idx=21, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)


def test_r101_short_mirror_contact_sweep_bos():
    """R1-01 (SHORT-зеркало): верхняя половина родителя, контакт ->
    новый свип -> BOS вверх; нижняя половина и старый свип
    отклоняются."""
    eng = _short_active()
    eng.note_parent(("d1", "p"), lost=False)
    eng.on_bar(bar(20, "114", "116", "113", "115.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    wait = bar(20, "114", "116", "113", "115.5").open_ts \
        + rz.TF_DURATION[rz.TF.H1]              # epoch+21h
    at = wait + timedelta(hours=1)              # epoch+22h
    # Зеркало: нижняя половина не принимается, верхняя — принимается.
    assert _contact(eng, at, price="94") is False
    assert _contact(eng, at, price="96") is True
    before = _snap_state(eng)
    b_bos = bar(24, "114", "117.5", "113.5", "117")
    ep_old = (rz.AnchorEpisode(t=15, extreme_idx=14,
                               extreme_price=D("114"), kind="sweep",
                               fill=D("0.3")),)
    evs = eng.on_bos(b_bos, "up", D("116"), "tgt2", ep_old,
                     atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)
    # Свежий свип: cutoff=22h; extreme=22 открыт ровно 22h (== cutoff),
    # t=23 открыт 23h, закрыт 24h < закрытия BOS 25h.
    ep = (rz.AnchorEpisode(t=23, extreme_idx=22, extreme_price=D("114"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(b_bos, "up", D("116"), "tgt2", ep, atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng._consumed_targets


def test_r101_parent_version_change_resets_contact_proof():
    """R1-01.5: при замене версии родителя доказательство контакта
    прежней версии сбрасывается; отклонённый BOS не потребляет цель, и
    тот же target_id используется позже после корректной
    последовательности причин (R1-01.3)."""
    eng = _wait_parent_h4()
    before = _snap_state(eng)
    contact = rz.utc(1970, 1, 4, 14, 0)
    assert _contact(eng, contact) is True
    eng.note_parent(("d1", "parent-2"), lost=False)   # замена версии
    assert eng._parent_contact_done is False
    assert eng.parent_contact_utc is None
    ep = (rz.AnchorEpisode(t=24, extreme_idx=22, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    b = _down_bos_h4(25)
    evs = eng.on_bos(b, "down", D("92"), "tgt2", ep, atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng, before)
    # Тот же target_id проходит позже: контакт заново -> BOS тем же b.
    assert _contact(eng, contact) is True
    evs = eng.on_bos(b, "down", D("92"), "tgt2", ep, atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng._consumed_targets


def test_r101_contact_utc_requires_proven_time():
    """R1-01.2: без at_utc контакт принимается только если UTC
    однозначно выводится из известного ТФ родителя и абсолютного
    индекса (закрытие слота); без выводимого UTC — отказ, включая
    active_known. Прямого сравнения индексов разных ТФ больше нет."""
    # Нет at_utc и нет известного ТФ родителя -> отказ.
    eng = _wait_parent_h4()
    assert eng.note_parent_contact(at_idx=1, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    assert eng._parent_contact_done is False
    # active_known тоже требует доказанного UTC.
    cfg = rz.RangeZoneConfig(tick_size=TICK, parent_contact="active_known")
    eng2 = _wait_parent_h4(cfg)
    assert eng2.note_parent_contact(at_idx=5, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is False
    assert eng2._parent_contact_done is False
    # Известный ТФ родителя: UTC = закрытие слота D1 по индексу.
    eng3 = _wait_parent_h4(parent_tf=rz.TF.D1)
    # D1 idx=0 закрывается 02.01 00:00 (24h) < слома 84h -> не свежий.
    assert eng3.note_parent_contact(at_idx=0, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is False
    # D1 idx=3 закрывается 05.01 00:00 (96h) > 84h -> принят; это
    # ровно контакт из репро R1-01.
    assert eng3.note_parent_contact(at_idx=3, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is True
    assert eng3.parent_contact_utc == rz.utc(1970, 1, 5, 0, 0)
    # Выведенный UTC участвует в свежести: отклонённый не закрывает доступ.
    eng4 = _wait_parent_h4(parent_tf=rz.TF.D1)
    assert eng4.note_parent_contact(at_idx=0, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is False
    before = _snap_state(eng4)
    ep = (rz.AnchorEpisode(t=24, extreme_idx=22, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng4.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                      atr_prev=D("2"))
    assert evs == []
    _assert_bos_rejected(eng4, before)


# ------------------------------------- R2: родительский контекст (R1-03..06)

def test_r103_missing_parent_blocks_contact_and_recovery():
    """R1-03 (репро): note_parent(None, lost=False) — родителя нет, и
    «корректный» контакт 05.01.1970 00:00 + свежий свип extreme=24/t=25
    на BOS H4 idx=26 не должен ни регистрироваться, ни восстанавливать
    гипотезу (новый range_id, потреблённая цель). После возвращения
    живого родителя та же последовательность проходит (target_id
    переиспользуем); обычные правила SEEK не меняются."""
    eng = _wait_parent_h4()
    rid = eng.range_id
    eng.note_parent(None, lost=False)
    assert eng.parent_ref is None
    deep = _deep_snap(eng)
    contact = rz.utc(1970, 1, 5, 0, 0)          # 96h, свежий по слому 84h
    assert _contact(eng, contact) is False       # живого родителя нет
    assert eng._parent_contact_done is False
    ep = (_sweep(25, 24),)
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert evs == []
    _assert_unchanged(eng, deep)
    assert "tgt2" not in eng._consumed_targets
    # Живой родитель возвращён: контакт -> свип -> BOS проходят.
    eng.note_parent(("d1", "p"), lost=False)
    assert _contact(eng, contact) is True
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid                   # новая гипотеза
    assert "tgt2" in eng._consumed_targets
    # active_known: без родителя контакт тоже не регистрируется.
    cfg = rz.RangeZoneConfig(tick_size=TICK, parent_contact="active_known")
    eng2 = _wait_parent_h4(cfg)
    eng2.note_parent(None, lost=False)
    assert _contact(eng2, rz.utc(1970, 1, 1, 5, 0)) is False


def test_r103_short_missing_parent_blocks_recovery():
    """R1-03 (SHORT-зеркало): без родителя контакт в верхней половине и
    восстановление на BOS вверх запрещены; с живым родителем та же
    последовательность проходит."""
    eng = _short_active()
    eng.note_parent(("d1", "p"), lost=False)
    eng.on_bar(bar(20, "114", "116", "113", "115.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    eng.note_parent(None, lost=False)
    deep = _deep_snap(eng)
    contact = rz.utc(1970, 1, 1, 22, 0)         # закрытие слома 21h + 1h
    assert _contact(eng, contact, price="96") is False
    ep = (_sweep(23, 22, price="114"),)
    b_bos = bar(24, "114", "117.5", "113.5", "117")
    evs = eng.on_bos(b_bos, "up", D("116"), "tgt2", ep, atr_prev=D("2"))
    assert evs == []
    _assert_unchanged(eng, deep)
    assert "tgt2" not in eng._consumed_targets
    # Живой родитель -> контакт (верхняя половина) -> свип -> BOS.
    eng.note_parent(("d1", "p"), lost=False)
    assert _contact(eng, contact, price="96") is True
    evs = eng.on_bos(b_bos, "up", D("116"), "tgt2", ep, atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng._consumed_targets


def test_r103_seek_rules_untouched():
    """R1-03: обычные правила SEEK вне восстановления не изменены —
    отсутствие parent_ref без lost продолжает ожидание молча, потеря
    родителя даёт SEEK с PARENT_LOST."""
    eng = _wait_parent_h4()
    eng.note_parent(None, lost=False)
    assert eng.on_bar(bar(21, "94.5", "95", "93.5", "94",
                          tf=rz.TF.H4)) == []
    assert eng.state is rz.RangeState.WAIT_PARENT
    eng.note_parent(None, lost=True)
    assert eng.state is rz.RangeState.SEEK
    assert eng.cause_id == "PARENT_LOST"


def test_r104_parent_tf_not_inherited_across_ref_change():
    """R1-04 (репро): смена parent_ref без явного parent_tf очищает
    унаследованный TF — at_idx=3 больше не считается закрытием D1
    (05.01.1970); без доказуемого UTC контакт отклоняется в обеих
    политиках. Явный TF новой ссылки даёт закрытие W1 idx=3 =
    02.02.1970; неизменная ссылка сохраняет доказанный TF и
    доказательство; явный at_utc работает и вовсе без TF."""
    eng = _wait_parent_h4(parent_tf=rz.TF.D1)
    # Контроль: D1 idx=3 -> закрытие 05.01.1970 00:00 (свежий).
    assert eng.note_parent_contact(at_idx=3, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    assert eng.parent_contact_utc == rz.utc(1970, 1, 5)
    # Смена ссылки без TF: прежний TF очищен, доказательство сброшено.
    eng.note_parent(("w1", "p2"), False)
    assert eng._parent_tf is None
    assert eng._parent_contact_done is False
    assert eng.parent_contact_utc is None
    # UTC не выводится -> отказ (fresh_only).
    assert eng.note_parent_contact(at_idx=3, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is False
    # active_known: до смены ссылки D1-вывод работает, после — отказ.
    cfg = rz.RangeZoneConfig(tick_size=TICK, parent_contact="active_known")
    eng2 = _wait_parent_h4(cfg, parent_tf=rz.TF.D1)
    assert eng2.note_parent_contact(at_idx=3, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is True
    eng2.note_parent(("w1", "p2"), False)
    assert eng2.note_parent_contact(at_idx=3, price=D("94"),
                                    parent_low=D("90"),
                                    parent_high=D("100")) is False
    # Явный TF новой ссылки: idx=3 -> закрытие W1 (02.02.1970).
    eng.note_parent(("w1", "p2"), False, parent_tf=rz.TF.W1)
    assert eng.note_parent_contact(at_idx=3, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    assert eng.parent_contact_utc == rz.utc(1970, 2, 2)
    # Неизменная ссылка без нового TF сохраняет доказанный TF и proof.
    eng.note_parent(("w1", "p2"), False)
    assert eng._parent_tf is rz.TF.W1
    assert eng._parent_contact_done is True
    assert eng.parent_contact_utc == rz.utc(1970, 2, 2)
    # Явный at_utc принимается и без TF.
    eng3 = _wait_parent_h4()
    eng3.note_parent(("w1", "p2"), False)
    assert eng3._parent_tf is None
    assert eng3.note_parent_contact(at_utc=rz.utc(1970, 1, 5, 0, 0),
                                    price=D("94"), parent_low=D("90"),
                                    parent_high=D("100")) is True


def test_r105_w1_fallback_contact_proof_idempotent():
    """R1-05 (репро): повтор в точности того же вызова W1-fallback не
    сбрасывает доказательство контакта W1 (idx=0 -> закрытие
    12.01.1970); после повтора восстановление на H4 idx=67 проходит
    (контакт 264h доступен к закрытию 272h)."""
    eng = _wait_parent_h4()
    rid = eng.range_id
    call = dict(lost=True, w1_parent_ref=("w1", "p2"),
                parent_tf=rz.TF.W1)
    eng.note_parent(None, **call)
    assert eng.parent_ref == ("w1", "p2")
    assert eng._parent_tf is rz.TF.W1
    assert eng.note_parent_contact(at_idx=0, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    w1_contact = rz.utc(1970, 1, 12)
    assert eng.parent_contact_utc == w1_contact
    # Повтор (двойной) того же живого вызова — доказательство сохраняется.
    eng.note_parent(None, **call)
    assert eng._parent_contact_done is True
    assert eng.parent_contact_utc == w1_contact
    eng.note_parent(None, **call)
    assert eng._parent_contact_done is True
    assert eng.parent_contact_utc == w1_contact
    # Восстановление после повтора: свежий свип на H4 idx=66/67.
    ep = (_sweep(66, 66),)
    evs = eng.on_bos(_down_bos_h4(67), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets


def test_r105_actual_version_tf_or_loss_resets_proof():
    """R1-05 (отрицательные): повтор неизменного D1 (с TF и без)
    сохраняет доказательство; фактическая смена версии того же
    родителя, смена TF той же ссылки и потеря родителя сбрасывают его
    (потеря — с обычным переходом в SEEK/PARENT_LOST)."""
    eng = _wait_parent_h4(parent_tf=rz.TF.D1)
    assert eng.note_parent_contact(at_idx=3, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    utc = eng.parent_contact_utc
    # Повтор неизменного D1: с явным TF и без — доказательство цело.
    eng.note_parent(("d1", "p"), False, parent_tf=rz.TF.D1)
    assert eng._parent_contact_done is True
    assert eng.parent_contact_utc == utc
    eng.note_parent(("d1", "p"), False)
    assert eng._parent_contact_done is True
    assert eng._parent_tf is rz.TF.D1
    # Смена версии того же родителя -> сброс.
    eng.note_parent(("d1", "p2"), False)
    assert eng._parent_contact_done is False
    assert eng.parent_contact_utc is None
    # Доказательство заново, затем смена TF той же ссылки -> сброс.
    assert _contact(eng, rz.utc(1970, 1, 5, 0, 0)) is True
    eng.note_parent(("d1", "p2"), False, parent_tf=rz.TF.W1)
    assert eng._parent_contact_done is False
    assert eng.parent_contact_utc is None
    # Доказательство заново (W1-вывод), затем потеря родителя -> сброс.
    assert eng.note_parent_contact(at_idx=3, price=D("94"),
                                   parent_low=D("90"),
                                   parent_high=D("100")) is True
    assert eng.parent_contact_utc == rz.utc(1970, 2, 2)
    eng.note_parent(None, lost=True)
    assert eng.state is rz.RangeState.SEEK
    assert eng.cause_id == "PARENT_LOST"
    assert eng._parent_contact_done is False
    assert eng.parent_contact_utc is None


def test_r106_broken_sweep_not_suitable_for_recovery():
    """R1-06 (репро): сломанный свип не доказывает восстановление —
    состояние, версия, range_id, cause, снимок и набор потреблённых целей
    не меняются (независимая глубокая копия), target_id остаётся
    доступным и проходит после отказа со пригодным свежим свипом."""
    eng = _wait_parent_h4()
    rid = eng.range_id
    assert _contact(eng, rz.utc(1970, 1, 5, 0, 0)) is True
    deep = _deep_snap(eng)
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (_sweep(25, 24, broken=True),), atr_prev=D("2"))
    assert evs == []
    _assert_unchanged(eng, deep)
    assert "tgt2" not in eng._consumed_targets
    # Пригодный свежий свип -> восстановление тем же target_id.
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (_sweep(25, 24),), atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets


def test_r106_broken_sweep_with_suitable_fresh_sweep():
    """R1-06: сломанный свип рядом со пригодным свежим свипом не мешает
    восстановлению — опорой становится пригодный эпизод (anchor_ref_ts
    датирован баром экстремума опоры, а не баром BOS)."""
    eng = _wait_parent_h4()
    rid = eng.range_id
    assert _contact(eng, rz.utc(1970, 1, 5, 0, 0)) is True
    ep_broken = _sweep(24, 24, broken=True)     # extreme=24 -> 96h
    ep_ok = _sweep(25, 25)                      # extreme=25 -> 100h
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (ep_broken, ep_ok), atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets
    # Опора — пригодный эпизод: открытие его бара extreme=25 (100h);
    # сломанный extreme=24 дал бы 96h — времена различимы.
    assert eng.anchor_ref_ts == rz.utc(1970, 1, 5, 4, 0)


def test_r106_anchor_min_fill_applies_to_recovery():
    """R1-06: anchor_min_fill выбранной политики опоры действует и в
    WAIT_PARENT — свип с заполнением ниже порога не доказывает
    восстановление (без мутации), ровно на пороге — доказывает."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_min_fill=D("0.5"))
    eng = _wait_parent_h4(cfg)
    rid = eng.range_id
    assert _contact(eng, rz.utc(1970, 1, 5, 0, 0)) is True
    deep = _deep_snap(eng)
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (_sweep(25, 24, fill="0.3"),), atr_prev=D("2"))
    assert evs == []
    _assert_unchanged(eng, deep)
    assert "tgt2" not in eng._consumed_targets
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (_sweep(25, 24, fill="0.5"),), atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets


def test_r106_short_broken_sweep_rejected():
    """R1-06 (SHORT-зеркало): сломанный свип в верхней половине не
    доказывает восстановление; пригодный свежим свипом — доказывает."""
    eng = _short_active()
    eng.note_parent(("d1", "p"), lost=False)
    eng.on_bar(bar(20, "114", "116", "113", "115.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    assert _contact(eng, rz.utc(1970, 1, 1, 22, 0), price="96") is True
    deep = _deep_snap(eng)
    b_bos = bar(24, "114", "117.5", "113.5", "117")
    evs = eng.on_bos(b_bos, "up", D("116"), "tgt2",
                     (_sweep(23, 22, price="114", broken=True),),
                     atr_prev=D("2"))
    assert evs == []
    _assert_unchanged(eng, deep)
    assert "tgt2" not in eng._consumed_targets
    evs = eng.on_bos(b_bos, "up", D("116"), "tgt2",
                     (_sweep(23, 22, price="114"),), atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng._consumed_targets


# --------------------------------- R2-07: сила опоры при strongest_first

CFG_STRONGEST = rz.RangeZoneConfig(tick_size=TICK,
                                   test_selector="strongest_first")


def _wait_strongest():
    """WAIT_PARENT при test_selector=strongest_first: вход в ACTIVE
    требует эпизод с известной силой (пустое окно не участвует, 3.3);
    контакт D1 — 05.01.1970 00:00 UTC."""
    eng = _wait_parent_h4(CFG_STRONGEST)
    assert _contact(eng, rz.utc(1970, 1, 5)) is True
    return eng


def test_r207_strongest_first_no_selectable_sweep_rejected():
    """R2-07 (репро Codex): при strongest_first свип без известной силы
    не выбираем — в WAIT_PARENT отказ до мутаций, включая счётчик цикла
    и потребление цели (независимая глубокая копия). Повтор той же цели
    со свипом силы 1.5 создаёт новый непустой ID, anchor_ref_ts датирован
    открытием бара экстремума опоры."""
    eng = _wait_strongest()
    rid = eng.range_id
    deep = _deep_snap(eng)
    # Свип без силы (strength=None) — не выбираем: отказ до мутаций.
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (_sweep(25, 24),), atr_prev=D("2"))
    assert evs == []
    _assert_unchanged(eng, deep)
    assert eng.state is rz.RangeState.WAIT_PARENT
    assert "tgt2" not in eng._consumed_targets
    # Та же цель со свипом силы 1.5 -> восстановление, новый непустой ID.
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     (_sweep(25, 24, strength=D("1.5")),),
                     atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid and eng.range_id != ""
    assert "tgt2" in eng._consumed_targets
    # extreme=24 -> открытие бара 96h = 05.01.1970 00:00.
    assert eng.anchor_ref_ts == rz.utc(1970, 1, 5, 0, 0)


@pytest.mark.parametrize("order", ("strong_first", "weak_first"))
def test_r207_mixture_selectable_and_no_strength_sweep(order):
    """R2-07: смесь пригодного свипа с известной силой и свипа без силы
    в обоих порядках — восстановление проходит всегда, опорой становится
    эпизод с силой (anchor_ref_ts = открытие его экстремума 96h, а не
    экстремума без силы 100h)."""
    strong = _sweep(25, 24, strength=D("1.5"))  # extreme=24 -> 96h
    weak = _sweep(25, 25)                       # extreme=25 -> 100h, без силы
    eps = (strong, weak) if order == "strong_first" else (weak, strong)
    eng = _wait_strongest()
    rid = eng.range_id
    eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
               atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid and eng.range_id != ""
    assert "tgt2" in eng._consumed_targets
    assert eng.anchor_ref_ts == rz.utc(1970, 1, 5, 0, 0)


def test_r207_zero_strength_is_selectable():
    """R2-07: нулевая сила (strength=0, не None) участвует в выборе
    strongest_first и доказывает восстановление."""
    eng = _wait_strongest()
    rid = eng.range_id
    eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
               (_sweep(25, 24, strength=D("0")),), atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid and eng.range_id != ""
    assert "tgt2" in eng._consumed_targets
    assert eng.anchor_ref_ts == rz.utc(1970, 1, 5, 0, 0)


@pytest.mark.parametrize("selector", ("last", "extreme"))
def test_r207_last_and_extreme_do_not_require_strength(selector):
    """R2-07: last (дефолт) и extreme не требуют силу — свип
    strength=None доказывает восстановление в WAIT_PARENT."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector=selector)
    eng = _wait_parent_h4(cfg)
    assert _contact(eng, rz.utc(1970, 1, 5)) is True
    rid = eng.range_id
    eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
               (_sweep(25, 24),), atr_prev=D("2"))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid and eng.range_id != ""
    assert "tgt2" in eng._consumed_targets


# ============================================ R3 · опоры и подтверждение

def _hist(eng, idxs, o="102", h="110", l="101.5", c="109", tf=rz.TF.H1):
    """Закрытые бары до BOS — история для окон правых баров (R3-04)."""
    for i in idxs:
        eng.on_bar(bar(i, o, h, l, c, tf=tf))


def _slot(idx, tf=rz.TF.H1):
    return bar(idx, "102", "110", "101.5", "109", tf=tf).open_ts


def _slot_close(idx, tf=rz.TF.H1):
    return _slot(idx, tf) + rz.TF_DURATION[tf]


def _ec(edge, obj, idx, price, tf=rz.TF.H1):
    """R3-03: контакт края — объект известен к открытию свечи
    экстремума, касание доступно к закрытию бара."""
    return rz.range_engine.EdgeContact(
        edge=edge, object_id=obj, extreme_idx=idx,
        known_utc=_slot(idx, tf), touch_utc=_slot(idx, tf),
        touch_price=D(str(price)))


def _nr(k, basis, candles=(), **kw):
    """R3-01: доказательство отсутствия ребаланса — факты FVG и свечей
    текущей ноги передаются отдельно от эпизодов; идентичность
    движка, полная история и доступность к закрытию b=10."""
    base = dict(instrument="BTC/USDT", timeframe=rz.TF.H1.value,
                segment_id="seg",
                leg_id="tgt1", history_complete=True,
                available_utc=_slot_close(10), k=k, basis_idx=basis,
                fvg_confirmed=True, candles=tuple(candles))
    base.update(kw)
    return rz.range_engine.NoRebalanceProof(**base)


# FVG на k=8, основание k-2=6 (H=100); окно (8,10]: L[9], L[10] > 100.
# Свеча 10 обязана совпадать с баром BOS (101.5 / 110) — перекрёстная
# сверка фактов с историей движка.
_FVG_CANDLES = ((6, D("97"), D("100")), (7, D("98.5"), D("101")),
                (8, D("101"), D("103")), (9, D("101.5"), D("104")),
                (10, D("101.5"), D("110")))

_B10 = bar(10, "102", "110", "101.5", "109")


def _bos(eng, *, eps=EPISODES, target="tgt1", direction="up",
         level="108", left_low=None, left_high=None, contacts=(),
         proof=None, sweep_proof=None, b=None):
    bar_b = b if b is not None else _B10
    return eng.on_bos(bar_b, direction, D(level), target, eps,
                      atr_prev=D("2"), left_low_id=left_low,
                      left_high_id=left_high,
                      edge_contacts=tuple(contacts) or None,
                      no_rebalance=proof, sweep_proof=sweep_proof)


# --------------------------------------------- R3-04 / контрпример

def test_r3_control_right_bars_block_early_active():
    """Контрпример R3: бар 11 с касанием low=95 не активирует — верх
    (idx 11, r=2) подтверждается не раньше закрытия бара 13. История,
    левые ссылки и контакты переданы — активация ровно на 13 с
    непустым ID."""
    eng = engine()
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(11, "109", "112", "95", "111"),
                     edge_contacts=(_ec("high", "H11", 11, "112"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH   # правых баров нет
    assert eng._contact_missing is None
    eng.on_bar(bar(12, "111", "111", "106", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(13, "110", "111", "106", "111"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_r3_control_violated_top_window_expires():
    """Контрпример R3 с барами из задания: бар 12 (h=113) нарушает окно
    верха 112 — прошлый верх не подтверждён, касание на баре 13 не
    активирует, на дедлайне b+stretch_ttl — EXPIRED."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    eng = engine(cfg)
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "95", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(12, "111", "113", "106", "111"))       # прокол верха
    evs = eng.on_bar(bar(13, "110", "113", "95", "112"))  # касание
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(14, "111", "113", "95", "112"))  # дедлайн + касание
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)


def test_r304_puncture_on_last_right_bar_blocks():
    """R3-04: прокол на последнем правом баре окна (j == idx+r)
    запрещает активацию, хотя правые бары формально закрыты."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    eng = engine(cfg)
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "95", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    eng.on_bar(bar(12, "111", "111", "106", "111"))
    # 13 — последний правый бар верха (11+2): h == 112 ломает окно.
    evs = eng.on_bar(bar(13, "110", "112", "95", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(14, "111", "112", "95", "112"))  # дедлайн + касание
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)


def test_r304_short_mirror_right_bars():
    """R3-04 зеркально: SHORT — верх фиксирован опорой, низ
    растягивается; правые бары низа обязательны, без них активации нет."""
    eng = engine()
    _hist(eng, range(5, 10))
    _bos(eng, direction="down", level="104",
         eps=(rz.AnchorEpisode(t=5, extreme_idx=4,
                               extreme_price=D("115"),
                               kind="fvg", fill=D("0.3")),),
         left_low="L11", left_high="H4",
         contacts=(_ec("high", "H4", 4, "115"),),
         b=bar(10, "108", "108.5", "101", "102"))
    eng.on_bar(bar(11, "108", "115", "101", "103"),
               edge_contacts=(_ec("low", "L11", 11, "101"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH   # нужен idx >= 13
    eng.on_bar(bar(12, "109", "112", "102", "110"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(13, "110", "115", "102", "111"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_r304_on_bos_has_no_right_bar_wait():
    """R3-04: anchor_confirm=on_bos не вводит ожидание правых баров —
    без истории окон касание на первом баре активирует."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    eng = engine(cfg)
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(11, "109", "112", "95", "111"),
                     edge_contacts=(_ec("high", "H11", 11, "112"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_r304_history_window_before_b_blocks():
    """R3-04: окно левого края (4,6] включает участок до b — бар 5 с
    low <= 95 запрещает активацию, хотя правые бары после b чистые."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    eng = engine(cfg)
    _hist(eng, (5,))
    eng.on_bar(bar(6, "102", "110", "101.5", "109"))
    _hist(eng, range(7, 10))
    eng.on_bar(bar(5, "102", "110", "94", "109"))         # пробой low в окне
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "95", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    eng.on_bar(bar(12, "111", "111", "106", "111"))
    evs = eng.on_bar(bar(13, "110", "111", "95", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH    # окно ложно
    evs = eng.on_bar(bar(14, "111", "112", "100", "111"))
    assert eng.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)


def test_r304_edge_transfer_recomputes_right_bar_need():
    """R3-04: перенос ещё не подтверждённого края пересчитывает срок
    правых баров для нового индекса (блокировка на 13), а дедлайн
    b+stretch_ttl остаётся прежним — активация ровно на 14."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    eng = engine(cfg)
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "100", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    evs = eng.on_bar(bar(12, "111", "114", "106", "111"),
                     edge_contacts=(_ec("high", "H11", 12, "114"),))
    assert eng.high_idx == 12                          # перенос края
    # Касание есть, но правые бары для idx=12 закрываются только на 14.
    evs = eng.on_bar(bar(13, "110", "113", "95", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Дедлайн 10+4 не сдвинут; контакт перенесённого края свежий.
    evs = eng.on_bar(bar(14, "112", "113", "95", "113"),
                     edge_contacts=(_ec("high", "H11", 12, "114"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_r304_confirmation_after_deadline_expires():
    """R3-04: перенос верха на 13 требует правых баров до 15, а дедлайн
    10+4=14 не сдвигается — подтверждение после дедлайна уже невозможно:
    на 14 (с касанием низа) EXPIRED; чистые будущие бары состояние не
    меняют."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    eng = engine(cfg)
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H13",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "100", "111"))
    eng.on_bar(bar(12, "111", "113", "106", "111"))
    evs = eng.on_bar(bar(13, "112", "115", "110", "114"),
                     edge_contacts=(_ec("high", "H13", 13, "115"),))
    assert eng.high_idx == 13 and eng.high_idx + 2 == 15 > eng.expires_idx
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Дедлайн 14: касание низа есть, но правых баров верха (до 15) нет.
    evs = eng.on_bar(bar(14, "110", "114", "95", "113"))
    assert eng.state is rz.RangeState.EXPIRED
    assert eng.expires_idx == 14
    assert any(e.kind == "EXPIRED" for e in evs)
    # Будущие чистые бары не оживляют терминальное состояние.
    evs = eng.on_bar(bar(15, "113", "114", "110", "113"))
    assert eng.state is rz.RangeState.EXPIRED
    assert not any(e.kind == "CONTACT" for e in evs)


def test_r304_fallback_windows_use_proof_facts_before_b():
    """R3-04 + R3-01: для запасного основания (first_fvg) окна обоих
    краёв включают участок до b — факты свечей доказательства дают
    окно низа (6, 8] без подачи баров до b в движок; расхождение фактов
    с историей движка отвергает основание (fail-closed)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg")
    eng = engine(cfg)
    # Бары 5..9 не подавались: факты основы [6..10] — из proof.candles.
    _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H10",
         contacts=(_ec("low", "L6", 6, "97"),
                   _ec("high", "H10", 10, "110")))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.dr_high == D("110") and eng.high_idx == 10
    # Бар 11 чист по окну верха (10, 12], касания низа нет.
    eng.on_bar(bar(11, "105", "109", "99", "108"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Бар 12 закрывает правые бары верха и касается низа -> ACTIVE
    # (окно низа (6, 8] проверено по фактам proof).
    evs = eng.on_bar(bar(12, "105", "109", "97", "108"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)
    # Контроль: история движка расходится с фактами свечей -> отказ.
    eng2 = engine(cfg)
    _hist(eng2, (7,), o="102", h="110", l="101.5", c="109")
    evs2 = _bos(eng2, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs2)


# --------------------------------------------- R3-03 · контакты краёв

def test_r303_prices_alone_never_activate():
    """R3-03: одних цен и левых ID недостаточно — без контактов
    активации нет и маска ожидания сохраняется; контакт уже известного
    края не подтверждает противоположную сторону; с контактами второго
    края — ACTIVE с непустым ID."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    eng = engine(cfg)
    _bos(eng, left_low="L4", left_high="H11")
    evs = eng.on_bar(bar(11, "109", "112", "95", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing is not None
    # Касание фиксированного (известного) низа без контакта верха.
    # A-7: бары 12–13 не повторяют равный максимум 112 (иначе при
    # extreme_tie=last high_idx уходит на последний равный бар).
    evs = eng.on_bar(bar(12, "111", "111", "95", "111"),
                     edge_contacts=(_ec("low", "L4", 4, "95"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing == "high"
    evs = eng.on_bar(bar(13, "110", "111", "95", "111"),
                     edge_contacts=(_ec("high", "H11", 11, "112"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_r303_stale_contact_after_edge_transfer():
    """R3-03: перенос экстремума не наследует прежнее доказательство —
    контакт со старым индексом непригоден; неизменный край сохраняет
    своё доказательство; свежий контакт даёт ACTIVE."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="both_pivots")
    eng = engine(cfg)
    _hist(eng, range(5, 10))
    _bos(eng, contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "100", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))     # верх 112/11
    evs = eng.on_bar(bar(12, "111", "114", "100", "113"))  # перенос на 12
    assert eng.high_idx == 12
    evs = eng.on_bar(bar(13, "110", "113", "95", "112"))   # касание низа
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing == "high"               # ссылка устарела
    evs = eng.on_bar(bar(14, "111", "113", "95", "112"),
                     edge_contacts=(_ec("high", "H11", 12, "114"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64


def test_r303_contact_timing_exact_and_late():
    """R3-03: объект должен быть известен к открытию свечи экстремума,
    касание — доступно к закрытию бара. Подтверждение ровно в срок
    принимается, позднее — нет (отсутствие доказательств ≠ проверка)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    late_known = rz.range_engine.EdgeContact(
        edge="low", object_id="L4", extreme_idx=4,
        known_utc=_slot(4) + timedelta(minutes=1),
        touch_utc=_slot(4), touch_price=D("95"))
    eng = engine(cfg)
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(late_known, _ec("high", "H11", 11, "112")))
    evs = eng.on_bar(bar(11, "109", "112", "95", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing == "low"
    # Ровно к открытию экстремума и касание ровно к закрытию бара — ок.
    exact = rz.range_engine.EdgeContact(
        edge="low", object_id="L4", extreme_idx=4,
        known_utc=_slot(4), touch_utc=_slot_close(12),
        touch_price=D("95"))
    # A-7: бар 12 не повторяет равный максимум 112 (extreme_tie=last).
    evs = eng.on_bar(bar(12, "111", "111", "95", "111"),
                     edge_contacts=(exact,))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    # Позднее касание (позже закрытия бара) не принимается.
    eng2 = engine(cfg)
    late_touch = rz.range_engine.EdgeContact(
        edge="low", object_id="L4", extreme_idx=4,
        known_utc=_slot(4),
        touch_utc=_slot_close(11) + timedelta(minutes=1),
        touch_price=D("95"))
    _bos(eng2, left_low="L4", left_high="H11",
         contacts=(late_touch, _ec("high", "H11", 11, "112")))
    evs = eng2.on_bar(bar(11, "109", "112", "95", "111"))
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    assert eng2._contact_missing == "low"


def test_r303_fallback_exempt_only_genuine_basis():
    """R3-03: fallback_exempt снимает контакт только с края-основания
    настоящего запасного основания (LONG — нижний); второй край
    обязателен; исключение не распространяется на обычные опоры, ID не
    подставляются."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                             no_rebalance_fallback="bos_bar",
                             fallback_exempt=True)
    # Второй край без контакта -> активации нет (обязателен).
    # A2: bos_bar требует доказательство FVG (k=8 < b=10) и окна без
    # возврата; основание — b=10.
    eng = engine(cfg)
    _bos(eng, eps=(), proof=_nr(8, 10, _FVG_CANDLES), left_high="H10")
    evs = eng.on_bar(bar(11, "109", "112", "101.5", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing == "high"
    # Контакт второго края -> ACTIVE; основание (низ) без контакта и ID.
    # Бар 11 не дотягивает верх (h=110), иначе край переносится на 11 и
    # прежний контакт H10 не наследуется (R3-03).
    eng2 = engine(cfg)
    _bos(eng2, eps=(), proof=_nr(8, 10, _FVG_CANDLES), left_high="H10",
         contacts=(_ec("high", "H10", 10, "110"),))
    # A-7: high=109 < 110 не переносит контакт H10 при extreme_tie=last.
    evs = eng2.on_bar(bar(11, "105", "109", "101.5", "108"))
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.range_id and len(eng2.range_id) == 64
    # Обычная опора (не запасное основание) при fallback_exempt
    # обязана иметь контакт обоих краёв.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                              fallback_exempt=True)
    eng3 = engine(cfg2)
    _bos(eng3, left_low="L4", left_high="H11",
         contacts=(_ec("high", "H11", 11, "112"),))
    evs = eng3.on_bar(bar(11, "109", "112", "95", "111"))
    assert eng3.state is rz.RangeState.PENDING_STRETCH
    assert eng3._contact_missing == "low"


def test_r303_weak_first_ids_do_not_activate():
    """R3-03: weak_first — только учёт первой H1-структуры (ID) в
    сценарии; ID без контакта не разрешает ACTIVE у незавершённой
    структуры, вторая структура не ослабляется."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    eng = engine(cfg)
    _bos(eng, left_low="L4", left_high="H11")          # только ID
    evs = eng.on_bar(bar(11, "109", "112", "95", "111"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing is not None
    # A-7: бар 12 не повторяет равный максимум 112 (extreme_tie=last).
    evs = eng.on_bar(bar(12, "111", "111", "95", "111"),
                     edge_contacts=(_ec("low", "L4", 4, "95"),
                                    _ec("high", "H11", 11, "112")))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64


def test_r303_short_contacts_required_separately():
    """R3-03 зеркально: SHORT требует контакт каждого края отдельно —
    верх (основание) и низ; ложноположительный случай с одним    контактом не активирует."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    eng = engine(cfg)
    _bos(eng, direction="down", level="104",
         eps=(rz.AnchorEpisode(t=5, extreme_idx=4,
                               extreme_price=D("115"),
                               kind="fvg", fill=D("0.3")),),
         left_low="L11", left_high="H4",
         contacts=(_ec("high", "H4", 4, "115"),),
         b=bar(10, "108", "108.5", "101", "102"))
    evs = eng.on_bar(bar(11, "108", "115", "101", "103"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng._contact_missing == "low"
    # A-7: low=102 > 101 не переносит контакт L11 при extreme_tie=last.
    evs = eng.on_bar(bar(12, "109", "115", "102", "110"),
                     edge_contacts=(_ec("low", "L11", 11, "101"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64


def test_r3_selection_is_separated_from_dr_activation():
    """Интеграция: выбор опоры (границы) отделён от активации DR —
    опора выбрана и границы есть, но активация ждёт правые бары и
    контакты; касание до правых баров не меняет состояние, результат
    до T не меняется будущими барами."""
    eng = engine()
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    assert eng.dr_low == D("95") and eng.dr_high is None
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Бар 11 дотягивает верх 112 — правых баров ещё нет, касания нет.
    eng.on_bar(bar(11, "109", "112", "96", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    before = copy.deepcopy((eng.state, eng.version, eng.range_id,
                            eng.dr_low, eng.dr_high, eng.low_idx,
                            eng.high_idx))
    # Касание низа на баре 12 не активирует: правые бары верха
    # (idx=11, r=2) закрываются только на 13; состояние не меняется.
    evs = eng.on_bar(bar(12, "109", "111", "95", "110"))
    after = (eng.state, eng.version, eng.range_id,
             eng.dr_low, eng.dr_high, eng.low_idx, eng.high_idx)
    assert after == before
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert not any(e.kind == "CONTACT" for e in evs)
    # Положительный контроль: то же касание на 13 (окна закрыты) -> ACTIVE.
    evs = eng.on_bar(bar(13, "110", "111", "95", "111"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


# --------------------------------------------- R3-01 · без ребаланса

def test_r301_no_proof_refused_proof_builds_active():
    """R3-01: пустой known без доказательств не применяет запасное
    основание; с доказательством first_fvg (основание k-2) границы
    строятся по фактическим ценам, и диапазон достигает ACTIVE с
    непустым ID."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg",
                             anchor_confirm="on_bos")
    eng = engine(cfg)
    evs = _bos(eng, eps=())
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # С доказательством: основание k-2 = 6, D = L[6] = 97,
    # U = max(H[6..10]) = 110 (idx 10).
    eng2 = engine(cfg)
    evs = _bos(eng2, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H10",
         contacts=(_ec("low", "L6", 6, "97"),
                   _ec("high", "H10", 10, "110")))
    assert eng2.dr_low == D("97") and eng2.low_idx == 6
    assert eng2.dr_high == D("110") and eng2.high_idx == 10
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.on_bar(bar(11, "105", "109", "97", "108")) == []
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.range_id and len(eng2.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)


def test_r301_identity_history_availability_gates():
    """R3-01: не тот инструмент/ТФ/сегмент/нога, неполная история и
    доступность после закрытия b отклоняют запасное основание; будущий
    FVG (k > b) не меняет решение в прошлом."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg",
                             anchor_confirm="on_bos")
    bad = [
        dict(instrument="ETH/USDT"),
        dict(timeframe="4h"),
        dict(segment_id="other"),
        dict(leg_id="tgt2"),
        dict(history_complete=False),
        dict(available_utc=_slot_close(10) + timedelta(minutes=1)),
        dict(fvg_confirmed=False),               # FVG не подтверждён
    ]
    for kw in bad:
        eng = engine(cfg)
        evs = _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES, **kw))
        assert eng.dr_low is None, kw
        assert any("no_anchor" in (e.detail or "") for e in evs), kw
    # Будущий FVG (k > b) не меняет решение в прошлом: k=11 > b=10.
    eng_fut = engine(cfg)
    evs = _bos(eng_fut, eps=(), proof=_nr(11, 9, _FVG_CANDLES))
    assert eng_fut.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Положительный контроль: корректное доказательство проходит.
    eng_ok = engine(cfg)
    _bos(eng_ok, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
    assert eng_ok.dr_low == D("97")


def test_r301_window_boundary_touch_and_return_at_b():
    """R3-01 + A1: касание ближней границы зоны FVG и возврат на b
    исключают ветвь — строгое L[j] > hi (LONG) и H[j] < lo (SHORT) для
    k < j <= b, где hi = L[k], lo = H[k] (wick), независимо от опорной
    свечи k-2.

    Исправлены неверные фикстуры первой сдачи (аудит A1): LONG сравнивал
    дальний край H[6]=100 вместо ближнего L[8]=101, ret_b расходился с
    баром b=_B10, SHORT-набор не формировал медвежий FVG (H8=113 >=
    L6=110). Теперь для каждого отказа есть положительный контроль,
    отличающийся одной причиной."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg",
                             anchor_confirm="on_bos")
    # (a) LONG: ближняя граница L[8] = 101.
    # Касание ровно на границе (L9 = 101) -> отказ.
    eng = engine(cfg)
    evs = _bos(eng, eps=(), proof=_nr(8, 6, _a1_long(l9="101")))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Положительный контроль: тот же набор с L9 = 101.5 > 101.
    eng_ok = engine(cfg)
    _bos(eng_ok, eps=(), proof=_nr(8, 6, _a1_long(l9="101.5")))
    assert eng_ok.dr_low == D("97") and eng_ok.low_idx == 6
    # (b) LONG: возврат на b (j = 10): фактический бар b согласован с
    # свечой 10 (low 101 = ближняя граница L[8]) -> отказ.
    ret_b = _a1_long(l10="101")
    b_ret = bar(10, "102", "110", "101", "109")
    eng2 = engine(cfg)
    evs = _bos(eng2, eps=(), proof=_nr(8, 6, ret_b), b=b_ret)
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Положительный контроль: тот же бар/факты с low 101.5 > 101.
    eng2_ok = engine(cfg)
    _bos(eng2_ok, eps=(), proof=_nr(8, 6, _a1_long(l10="101.5")))
    assert eng2_ok.dr_low == D("97")
    # (c) SHORT: медвежий FVG H[8]=109 < L[6]=110, ближняя H[8]=109;
    # касание ровно на границе (H9 = 109) -> отказ.
    eng3 = engine(cfg)
    evs = _bos(eng3, direction="down", level="104", eps=(),
               proof=_nr(8, 6, _a1_short(h9="109")), b=_B10_DOWN)
    assert eng3.dr_high is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Положительный контроль: H9 = 108.99 < 109.
    eng3_ok = engine(cfg)
    _bos(eng3_ok, direction="down", level="104", eps=(),
         proof=_nr(8, 6, _a1_short(h9="108.99")), b=_B10_DOWN)
    assert eng3_ok.dr_high == D("113") and eng3_ok.high_idx == 6
    # (d) SHORT: возврат на b (H10 = 109 == H[8]) -> отказ; контроль
    # H10 = 108.99 с согласованным баром b.
    eng4 = engine(cfg)
    evs = _bos(eng4, direction="down", level="104", eps=(),
               proof=_nr(8, 6, _a1_short(h10="109")),
               b=bar(10, "108", "109", "101", "102"))
    assert eng4.dr_high is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng4_ok = engine(cfg)
    _bos(eng4_ok, direction="down", level="104", eps=(),
         proof=_nr(8, 6, _a1_short(h10="108.99")),
         b=bar(10, "108", "108.99", "101", "102"))
    assert eng4_ok.dr_high == D("113") and eng4_ok.high_idx == 6


def test_r301_empty_window_at_b_and_confirmed_fvg():
    """R3-01: при k=b окно пусто, но FVG на b должен быть подтверждён;
    неподтверждённый FVG ветвь не открывает."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg",
                             anchor_confirm="on_bos")
    candles = ((8, D("101"), D("101.2")), (9, D("101.5"), D("104")),
               (10, D("101.5"), D("110")))
    eng = engine(cfg)
    _bos(eng, eps=(), proof=_nr(10, 8, candles),
         left_low="L8", left_high="H10",
         contacts=(_ec("low", "L8", 8, "101"),
                   _ec("high", "H10", 10, "110")))
    assert eng.dr_low == D("101") and eng.low_idx == 8
    assert eng.dr_high == D("110") and eng.high_idx == 10
    eng2 = engine(cfg)
    evs = _bos(eng2, eps=(), proof=_nr(10, 8, candles, fvg_confirmed=False))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_r301_modes_last_opposite_leg_base_off():
    """R3-01 + A2: last_opposite выбирает последнюю реальную встречную
    свечу перед m (C<O для LONG), leg_base — направленный край на
    участке от известного основания ноги до m; факты OHLC отдельно от
    эпизодов возврата (их время не подменяет выбор); mode=off — отказ
    даже с доказательством.

    Исправлено по аудиту A2: первая сдача выбирала последний/самый
    ранний *эпизод* из completed (и зависела от будущих эпизодов).
    Теперь основание вычисляется по фактам свечей (ohlc), episodes
    возврата (completed) на выбор не влияют."""
    ohlc = _A2_OHLC
    cfg_lo = rz.RangeZoneConfig(tick_size=TICK,
                                no_rebalance_fallback="last_opposite",
                                anchor_confirm="on_bos")
    # Встречная свеча LONG (C<O) — j=7 (O=103, C=102); m=9; эпизоды
    # возврата с другими временами/индексами (t=9, extreme=4) не влияют.
    ep_other = (
        rz.AnchorEpisode(t=9, extreme_idx=4, extreme_price=D("99"),
                         kind="sweep", fill=D("0.4"), object_id="e1"),
        rz.AnchorEpisode(t=5, extreme_idx=3, extreme_price=D("97"),
                         kind="fvg", fill=D("0.4"), object_id="e0"),
    )
    eng = engine(cfg_lo)
    _bos(eng, eps=(), proof=_nr(8, 7, (), ohlc=ohlc, m=9,
                                completed=ep_other))
    assert eng.dr_low == D("101.5") and eng.low_idx == 7
    assert eng.dr_high == D("110") and eng.high_idx == 10
    assert eng.anchor_ref_ts == _slot(7)
    # Перестановка completed не меняет выбор.
    eng_perm = engine(cfg_lo)
    _bos(eng_perm, eps=(), proof=_nr(8, 7, (), ohlc=ohlc, m=9,
                                     completed=tuple(reversed(ep_other))))
    assert eng_perm.dr_low == D("101.5") and eng_perm.low_idx == 7
    # Нет встречной свечи (все свечи до m бычьи/дожи) -> отказ;
    # положительный контроль выше — с медвежьей свечой 7.
    bull_only = tuple((i, o, h, l, c) for i, o, h, l, c in ohlc
                      if i != 7) + ((7, D("102"), D("104.5"),
                                     D("101.5"), D("103")),)
    eng_bad = engine(cfg_lo)
    evs = _bos(eng_bad, eps=(), proof=_nr(8, 7, (), ohlc=bull_only, m=9))
    assert eng_bad.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Нехватка O/C (только L/H) — отказ (направление не доказать).
    wick_only = tuple((i, l, h) for i, o, h, l, c in ohlc)
    eng_nooc = engine(cfg_lo)
    evs = _bos(eng_nooc, eps=(), proof=_nr(8, 7, wick_only, m=9))
    assert eng_nooc.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Встречный BOS (counter_bos_idx=7) отсекает свечу 7 -> отказ;
    # control: counter_bos_idx=6 оставляет её.
    eng_cb = engine(cfg_lo)
    evs = _bos(eng_cb, eps=(), proof=_nr(8, 7, (), ohlc=ohlc, m=9,
                                         counter_bos_idx=7))
    assert eng_cb.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_cb_ok = engine(cfg_lo)
    _bos(eng_cb_ok, eps=(), proof=_nr(8, 7, (), ohlc=ohlc, m=9,
                                      counter_bos_idx=6))
    assert eng_cb_ok.dr_low == D("101.5") and eng_cb_ok.low_idx == 7
    # leg_base: участок [leg_base_idx=4..m=8], направленный край LONG —
    # минимум L = 100 на idx 6; basis_idx=-1 — движок вычисляет сам.
    cfg_lb = rz.RangeZoneConfig(tick_size=TICK,
                                no_rebalance_fallback="leg_base",
                                anchor_confirm="on_bos")
    eng2 = engine(cfg_lb)
    _bos(eng2, eps=(), proof=_nr(9, -1, (), ohlc=_A2_OHLC_LB, m=8,
                                 leg_base_idx=4, completed=ep_other))
    assert eng2.dr_low == D("100") and eng2.low_idx == 6
    assert eng2.dr_high == D("110") and eng2.high_idx == 10
    assert eng2.anchor_ref_ts == _slot(6)
    # Нехватка m/leg_base_idx -> отказ.
    eng_m = engine(cfg_lb)
    evs = _bos(eng_m, eps=(), proof=_nr(9, 6, (), ohlc=_A2_OHLC_LB,
                                        leg_base_idx=4))
    assert eng_m.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # mode=off: отказ при любом доказательстве.
    cfg_off = rz.RangeZoneConfig(tick_size=TICK,
                                 no_rebalance_fallback="off",
                                 anchor_confirm="on_bos")
    eng3 = engine(cfg_off)
    evs = _bos(eng3, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
    assert eng3.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_r301_unsuitable_test_not_no_rebalance():
    """R3-01: неподходящий (мелкий/сломанный) тест до b включительно не
    превращается в «отсутствие ребаланса» — ветвь закрыта даже с
    доказательством; сломанный и по возврату на b тоже исключают."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg",
                             anchor_confirm="on_bos",
                             anchor_min_fill=D("0.25"))
    small = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                              kind="fvg", fill=D("0.1")),)
    eng = engine(cfg)
    evs = _bos(eng, eps=small, proof=_nr(8, 6, _FVG_CANDLES))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    broken = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                               kind="fvg", fill=D("0.5"), broken=True),)
    eng2 = engine(cfg)
    evs = _bos(eng2, eps=broken, proof=_nr(8, 6, _FVG_CANDLES))
    assert eng2.dr_low is None
    at_b = (rz.AnchorEpisode(t=10, extreme_idx=9, extreme_price=D("95"),
                             kind="fvg", fill=D("0.5")),)
    eng3 = engine(cfg)
    evs = _bos(eng3, eps=at_b, proof=_nr(8, 6, _FVG_CANDLES))
    assert eng3.dr_low is None


def test_r301_try_fallback_deadline_and_test_prohibition():
    """R3-01: stretch_exit=try_fallback на дедлайне повторно проверяет
    запасное основание, не продлевая срок (EXPIRED на том же баре) и не
    обходя запрет после известного теста."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             stretch_exit="try_fallback",
                             no_rebalance_fallback="first_fvg",
                             anchor_confirm="on_bos", stretch_ttl=4)
    # (a) запасное основание по доказательству: границы по фактам
    # (D=L[6]=97, верх 110), но без контактов краёв ACTIVE не будет;
    # повторная проверка на дедлайне 14 не продлевает срок -> EXPIRED.
    eng = engine(cfg)
    evs = _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.expires_idx == 14
    for i in range(11, 14):
        eng.on_bar(bar(i, "109", "113", "100", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(14, "112", "114", "97", "113"))  # дедлайн
    assert eng.state is rz.RangeState.EXPIRED
    assert eng.expires_idx == 14                          # срок не продлён
    assert eng.dr_low == D("97")                          # основание взято
    assert any(e.kind == "EXPIRED" for e in evs)
    # (b) известный (мелкий) тест до b -> повторная проверка не обходит
    # запрет: запасное основание 97 не применяется.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK,
                              stretch_exit="try_fallback",
                              no_rebalance_fallback="first_fvg",
                              anchor_confirm="on_bos", stretch_ttl=4,
                              anchor_min_fill=D("0.25"))
    eng2 = engine(cfg2)
    small = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                              kind="fvg", fill=D("0.1")),)
    evs2 = _bos(eng2, eps=small, proof=_nr(8, 6, _FVG_CANDLES))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs2)
    for i in range(11, 14):
        eng2.on_bar(bar(i, "109", "113", "100", "112"))
    evs = eng2.on_bar(bar(14, "112", "114", "104", "113"))
    assert eng2.state is rz.RangeState.EXPIRED
    assert eng2.dr_low == D("100")                        # только из баров
    assert eng2.anchor_ref_ts is None
    assert any(e.kind == "EXPIRED" for e in evs)


def test_r301_wait_parent_fallback_not_replace_fresh_sweep():
    """R3-01: запасная опора не заменяет свежий свип восстановления
    WAIT_PARENT — отказ не расходует цель и не меняет цикл."""
    eng = _wait_parent_h4()
    before = _snap_state(eng)
    contact = rz.utc(1970, 1, 4, 14, 0)
    assert _contact(eng, contact) is True
    proof = rz.range_engine.NoRebalanceProof(
        instrument="BTC/USDT", timeframe="4h", segment_id="seg",
        leg_id="tgt2", history_complete=True,
        available_utc=_slot_close(25, rz.TF.H4), k=23, basis_idx=21,
        fvg_confirmed=True,
        candles=((21, D("90"), D("93")), (22, D("91"), D("94")),
                 (23, D("94"), D("96")), (24, D("95"), D("97")),
                 (25, D("91"), D("92.5"))))
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", (),
                     atr_prev=D("2"), no_rebalance=proof)
    # Нет свежего свипа -> восстановления нет, цель не израсходована.
    assert evs == []
    _assert_bos_rejected(eng, before)
    # Положительный контроль: свежий свип по-прежнему восстанавливает.
    eng2 = _wait_parent_h4()
    assert _contact(eng2, contact) is True
    eng2.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2",
                (_sweep(24, 23),), atr_prev=D("2"))
    assert eng2.state in (rz.RangeState.PENDING_STRETCH,
                          rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng2._consumed_targets


# --------------------------------------------- R3-02 · тип события опоры

def _fvg_ep(**kw):
    # B2.1/B2.2 — исправление ложноположительной фикстуры (AUDIT B):
    # хронология завершённого FVG-эпизода confirm_idx=5 < entry_idx=6 <=
    # extreme_idx=6 <= t=6 <= b. Раньше extreme=4 и t=5 были раньше
    # входа r=6 (возврат завершён до входа) — аудит отнёс это к
    # ложноположительным. Равенство t и confirm_idx не используется: k
    # сверяется только с confirm_idx, а не с t (см.
    # test_r3b2_k_confirms_fvg_not_return_time с t=7); entry_idx —
    # независимый факт входа теста, сверяется с r доказательства.
    base = dict(t=6, extreme_idx=6, extreme_price=D("95"),
                kind="fvg", fill=D("0.5"), object_id="f1",
                confirm_idx=5, entry_idx=6)
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _sweep_ep(**kw):
    base = dict(t=8, extreme_idx=7, extreme_price=D("93"),
                kind="sweep", fill=D("0.5"), object_id="s1")
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _sp(**kw):
    base = dict(fvg_id="f1", sweep_id="s1", k=5, r=6, a0=6, t=8)
    base.update(kw)
    return rz.range_engine.SweepProof(**base)


def test_r302_paired_strict_vs_extended():
    """R3-02 (парный тест): одна история с единственным завершённым
    возвратом FVG без свипа — строгий режим отвергает опору,
    расширенный принимает при прочих выполненных условиях.

    Изменение ожидания (B2.1, исправление фикстуры): граница берётся
    с extreme_idx=6 исправленного `_fvg_ep` (раньше 4 — экстремум был
    до входа и подтверждения, ложноположительный пример AUDIT B);
    цена опоры 95 и событие ANCHOR/fvg не меняются."""
    cfg_s = rz.RangeZoneConfig(tick_size=TICK,
                               anchor_event="sweep_after_test",
                               no_rebalance_fallback="off")
    cfg_e = rz.RangeZoneConfig(tick_size=TICK,
                               anchor_event="sweep_or_fvg",
                               no_rebalance_fallback="off")
    eng_s = engine(cfg_s)
    evs = _bos(eng_s, eps=(_fvg_ep(),))
    assert eng_s.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_e = engine(cfg_e)
    evs = _bos(eng_e, eps=(_fvg_ep(),))
    assert eng_e.dr_low == D("95") and eng_e.low_idx == 6
    assert eng_e.state is rz.RangeState.PENDING_STRETCH
    assert any(e.kind == "ANCHOR" for e in evs)


def test_r302_strict_chain_cases():
    """R3-02/B2: цепочка k < r <= a0 <= t < b и a0 <= extreme_idx <= t в
    связанной последовательности FVG-тест-свип; r=a0 проходит, k=r,
    t=b, неверная связь FVG и свипа, a0 > extreme_idx отвергаются.

    Изменение ожидания (B2.1): k сверяется с явным фактом подтверждения
    FVG `confirm_idx`, а не с t эпизода (закрытие эпизода возврата).
    Базовая фикстура исправлена по AUDIT B (confirm_idx=5=k < entry=6=r
    <= extreme=6 <= t=6 <= b); разделение k и t —
    test_r3b2_k_confirms_fvg_not_return_time (t=7 при k=5); неверный k —
    `_sp(k=4)` при confirm_idx=5. Для границ k=r и t=b остальные поля
    синхронизированы (эпизод с confirm_idx=6=k при r=6; свип с t=10=b),
    чтобы отказ проверял именно нарушение границы k < r / t < b, а не
    рассогласование фактов."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             anchor_event="sweep_after_test",
                             no_rebalance_fallback="off")
    # Положительный контроль: r=a0 (граница цепочки) принимается.
    eng = engine(cfg)
    evs = _bos(eng, eps=(_fvg_ep(), _sweep_ep()), sweep_proof=_sp())
    assert eng.dr_low == D("93") and eng.low_idx == 7
    assert any(e.kind == "ANCHOR" for e in evs)
    # k=r нарушает k < r (синхронизировано: confirm_idx=6=k, entry=6=r;
    # единственное нарушение — граница k < r).
    eng2 = engine(cfg)
    evs = _bos(eng2, eps=(_fvg_ep(confirm_idx=6), _sweep_ep()),
               sweep_proof=_sp(k=6))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # t=b нарушает t < b (синхронизировано: свип с t=10=b; единственное
    # нарушение — граница t < b).
    eng3 = engine(cfg)
    evs = _bos(eng3, eps=(_fvg_ep(), _sweep_ep(t=10)),
               sweep_proof=_sp(t=10))
    assert eng3.dr_low is None
    # Неверная связь FVG и свипа: несуществующий FVG.
    eng4 = engine(cfg)
    evs = _bos(eng4, eps=(_fvg_ep(), _sweep_ep()),
               sweep_proof=_sp(fvg_id="nope"))
    assert eng4.dr_low is None
    # Неверный k при тех же ID: confirm_idx=5, передан 4.
    eng5 = engine(cfg)
    evs = _bos(eng5, eps=(_fvg_ep(), _sweep_ep()), sweep_proof=_sp(k=4))
    assert eng5.dr_low is None
    # a0 > extreme_idx свипа (7).
    eng6 = engine(cfg)
    evs = _bos(eng6, eps=(_fvg_ep(), _sweep_ep()),
               sweep_proof=_sp(a0=8, r=5))
    assert eng6.dr_low is None
    # Без доказательства строгий режим тоже отвергает свип.
    eng7 = engine(cfg)
    evs = _bos(eng7, eps=(_fvg_ep(), _sweep_ep()))
    assert eng7.dr_low is None


def test_r302_extended_rejects_lone_test_without_return():
    """R3-02: расширенный режим принимает самостоятельный валидный
    возврат от известного FVG и снятие фрактала, но одиночный тест без
    возврата (contact) не подходит как событие опоры."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             anchor_event="sweep_or_fvg",
                             no_rebalance_fallback="off")
    eng = engine(cfg)
    _bos(eng, eps=(_sweep_ep(),))            # снятие фрактала
    assert eng.dr_low == D("93")
    lone = (rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("95"),
                             kind="contact", fill=D("0.5")),)
    eng2 = engine(cfg)
    evs = _bos(eng2, eps=lone)
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_r302_a0_not_earlier_than_break_and_contact():
    """R3-02: переданное начало свипа a0 открывается не ранее
    max(break_close_utc, parent_contact_utc); более раннее a0 отклоняет
    BOS без мутации состояния и без расхода цели."""
    eng = _wait_parent_h4()
    before = _snap_state(eng)
    # Слом H4 idx=20 закрылся 04.01 12:00 (84h); контакт 04.01 16:00
    # (88h, открытие H4 idx=22) -> cutoff=88h.
    contact = rz.utc(1970, 1, 4, 16, 0)
    assert _contact(eng, contact) is True
    ep = (_sweep(24, 23),)
    # a0=21 открывается 04.01 12:00 (84h) < cutoff -> отказ без мутации.
    early = _sp(k=20, r=21, a0=21, t=24, fvg_id="", sweep_id="")
    evs = eng.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"), sweep_proof=early)
    assert evs == []
    _assert_bos_rejected(eng, before)
    # Открытие a0=22 ровно на cutoff (88h) при цепочке k<r<=a0<=t<b
    # допустимо -> восстановление проходит.
    ok = _sp(k=21, r=22, a0=22, t=24, fvg_id="", sweep_id="")
    eng2 = _wait_parent_h4()
    assert _contact(eng2, contact) is True
    eng2.on_bos(_down_bos_h4(25), "down", D("92"), "tgt2", ep,
                atr_prev=D("2"), sweep_proof=ok)
    assert eng2.state in (rz.RangeState.PENDING_STRETCH,
                          rz.RangeState.WAIT_PIVOT)
    assert "tgt2" in eng2._consumed_targets


# ------------------------------------- Повторная сдача A (аудит 24.12.2026)

_B10_DOWN = bar(10, "108", "108.5", "101", "102")

# A2: OHLC-факты ноги LONG для last_opposite: k=8 (gap L8=101 >
# H6=100.5), медиана 7 — медвежья (O=103, C=102), m=9, свеча 10 = _B10.
_A2_OHLC = (
    (5, D("104"), D("105"), D("103"), D("104.5")),
    (6, D("100"), D("100.5"), D("98"), D("100")),
    (7, D("103"), D("104.5"), D("101.5"), D("102")),
    (8, D("102.5"), D("103.5"), D("101"), D("103")),
    (9, D("103"), D("104"), D("101.6"), D("103")),
    (10, D("102"), D("110"), D("101.5"), D("109")),
)

# A2: OHLC-факты ноги LONG для leg_base: минимум L=100 на idx 6,
# k=9 (gap L9=101.2 > H7=101), m=8, leg_base_idx=4.
_A2_OHLC_LB = (
    (4, D("104"), D("105"), D("102"), D("103")),
    (5, D("103"), D("104"), D("101.2"), D("102")),
    (6, D("101"), D("101"), D("100"), D("100.5")),
    (7, D("100.8"), D("101"), D("100.5"), D("100.8")),
    (8, D("101"), D("101.5"), D("100.8"), D("101.2")),
    (9, D("101.2"), D("102"), D("101.2"), D("101.5")),
    (10, D("102"), D("110"), D("101.5"), D("109")),
)


def _a1_cfg(**kw):
    base = dict(tick_size=TICK, no_rebalance_fallback="first_fvg",
                anchor_confirm="on_bos")
    base.update(kw)
    return rz.RangeZoneConfig(**base)


def _a1_long(l9="101.5", l10="101.5", h10="110"):
    """LONG-факты (idx, L, H): k=8 (L8=101 > H6=100), ближняя 101."""
    return ((6, D("97"), D("100")), (7, D("98.5"), D("101")),
            (8, D("101"), D("103")), (9, D(l9), D("104")),
            (10, D(l10), D(h10)))


def _a1_short(h9="108.99", h10="108.5"):
    """SHORT-факты (idx, L, H): медвежий FVG H8=109 < L6=110,
    ближняя граница H8=109; свеча 10 = _B10_DOWN (101 / 108.5)."""
    return ((6, D("110"), D("113")), (7, D("109"), D("111")),
            (8, D("106"), D("109")), (9, D("105"), D(h9)),
            (10, D("101"), D(h10)))


def _a1_run(cfg, proof, *, b=None, direction="up", level="108"):
    eng = engine(cfg)
    evs = _bos(eng, eps=(), proof=proof, b=b, direction=direction,
               level=level)
    return eng, evs


def test_r3a1_first_fvg_near_edge_long_and_short():
    """A1: ближняя граница зоны первого FVG — L[k]/BL[k] (LONG) и
    H[k]/BH[k] (SHORT) по fvg_basis, независимо от опорной свечи k-2.
    LONG: все L[j] > L[8]=101 на (8,10]; SHORT: все H[j] < H[8]=109.
    Касание и частичный заход отвергаются; один тик вне зоны и чистая
    история принимаются; каждый отказ отличается от положительного
    контроля одной причиной."""
    cfg = _a1_cfg()
    # LONG: чисто (L9=101.5 > 101) — положительный контроль.
    eng, evs = _a1_run(cfg, _nr(8, 6, _a1_long()))
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.dr_high == D("110") and eng.high_idx == 10
    assert any(e.kind == "ANCHOR" for e in evs)
    # Один тик вне зоны: L9 = 101.01 > 101 — принимается.
    eng, _ = _a1_run(cfg, _nr(8, 6, _a1_long(l9="101.01")))
    assert eng.dr_low == D("97") and eng.low_idx == 6
    # Касание (L9=101), частичный заход (100.5), дальний край (100) —
    # отказ; положительный контроль выше отличается только L9.
    for bad_l9 in ("101", "100.5", "100"):
        eng, evs = _a1_run(cfg, _nr(8, 6, _a1_long(l9=bad_l9)))
        assert eng.dr_low is None, bad_l9
        assert any("no_anchor" in (e.detail or "") for e in evs), bad_l9
    # SHORT: чисто (H9=108.99 < H8=109, H10=108.5 < 109).
    engs, evss = _a1_run(cfg, _nr(8, 6, _a1_short()), b=_B10_DOWN,
                         direction="down", level="104")
    assert engs.dr_high == D("113") and engs.high_idx == 6
    assert engs.dr_low == D("101") and engs.low_idx == 10
    assert any(e.kind == "ANCHOR" for e in evss)
    # Один тик вне зоны снизу: H9 = 108.98 < 109 — принимается.
    engs, _ = _a1_run(cfg, _nr(8, 6, _a1_short(h9="108.98")),
                      b=_B10_DOWN, direction="down", level="104")
    assert engs.dr_high == D("113") and engs.high_idx == 6
    # Касание (109), частичный заход (109.5), дальний край (110) — отказ.
    for bad_h9 in ("109", "109.5", "110"):
        engs, evs = _a1_run(cfg, _nr(8, 6, _a1_short(h9=bad_h9)),
                            b=_B10_DOWN, direction="down", level="104")
        assert engs.dr_high is None, bad_h9
        assert any("no_anchor" in (e.detail or "") for e in evs), bad_h9
    # Незавершённая история (history_complete=False) -> отказ; контроль
    # выше — то же доказательство с history_complete=True.
    eng_h, evs_h = _a1_run(cfg, _nr(8, 6, _a1_long(),
                                    history_complete=False))
    assert eng_h.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_h)
    # Нехватка факта свечи окна (нет 9 в proof и в _bars) -> отказ;
    # положительный контроль — полный набор выше.
    no9 = tuple(c for c in _a1_long() if c[0] != 9)
    eng_n, evs_n = _a1_run(cfg, _nr(8, 6, no9))
    assert eng_n.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_n)


def test_r3a1_first_fvg_window_on_b_and_k_equals_b():
    """A1: заход в зону на b (фактический бар согласован с историей),
    k=b (окно пусто, но FVG сформирован и подтверждён), незавершённое
    формирование FVG и равенство границ не открывают запасную ветвь."""
    cfg = _a1_cfg()
    # b с L=101.01 (один тик вне зоны) и свеча 10=(101.01, 110): чисто.
    eng, _ = _a1_run(cfg, _nr(8, 6, _a1_long(l10="101.01")),
                     b=bar(10, "102", "110", "101.01", "109"))
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.dr_high == D("110") and eng.high_idx == 10
    # Тот же бар с L=101 (касание ближней границы) — отказ.
    eng, evs = _a1_run(cfg, _nr(8, 6, _a1_long(l10="101")),
                       b=bar(10, "102", "110", "101", "109"))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Частичный заход на b (L=100.5) — отказ.
    eng, evs = _a1_run(cfg, _nr(8, 6, _a1_long(l10="100.5")),
                       b=bar(10, "102", "110", "100.5", "109"))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # SHORT на b: контроль H10=108.99, касание/заход 109/109.5 — отказ.
    engs, _ = _a1_run(cfg, _nr(8, 6, _a1_short(h10="108.99")),
                      b=bar(10, "108", "108.99", "101", "102"),
                      direction="down", level="104")
    assert engs.dr_high == D("113") and engs.high_idx == 6
    for bad_h10 in ("109", "109.5"):
        engs, evs = _a1_run(cfg, _nr(8, 6, _a1_short(h10=bad_h10)),
                            b=bar(10, "108", bad_h10, "101", "102"),
                            direction="down", level="104")
        assert engs.dr_high is None, bad_h10
        assert any("no_anchor" in (e.detail or "") for e in evs), bad_h10
    # k=b: FVG сформирован на b (L10=101.5 > H8=100), основание 8.
    cs_kb = ((8, D("99"), D("100")), (9, D("100"), D("103")),
             (10, D("101.5"), D("110")))
    eng, evs = _a1_run(cfg, _nr(10, 8, cs_kb))
    assert eng.dr_low == D("99") and eng.low_idx == 8
    assert eng.dr_high == D("110") and eng.high_idx == 10
    assert any(e.kind == "ANCHOR" for e in evs)
    # k=b: незавершённый/неподтверждённый FVG — отказ; контроль выше.
    eng, evs = _a1_run(cfg, _nr(10, 8, cs_kb, fvg_confirmed=False))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # k=b без зазора (равенство L10=100 == H8=100) — отказ; тот же
    # набор с L10=100.01 (> 100) — положительный контроль.
    cs_eq = ((8, D("99"), D("100")), (9, D("100"), D("103")),
             (10, D("100"), D("110")))
    eng, evs = _a1_run(cfg, _nr(10, 8, cs_eq),
                       b=bar(10, "102", "110", "100", "109"))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    cs_gt = ((8, D("99"), D("100")), (9, D("100"), D("103")),
             (10, D("100.01"), D("110")))
    eng, _ = _a1_run(cfg, _nr(10, 8, cs_gt),
                     b=bar(10, "102", "110", "100.01", "109"))
    assert eng.dr_low == D("99") and eng.low_idx == 8


def test_r3a1_fvg_basis_body_and_incomplete_proof():
    """A1 + A2: fvg_basis=body — зазор по телам BL[k] > BH[k-2] и
    ближняя граница BL[k]; окно проверяет L[j] > BL[k]. Нехватка
    необходимых фактов (нет ohlc/свечей) — отказ (fail-closed)."""
    body_ohlc = (
        (6, D("100"), D("102"), D("99"), D("101")),      # BH6=101
        (7, D("103"), D("104"), D("102.5"), D("102")),
        (8, D("102.5"), D("105"), D("102"), D("104")),   # BL8=102.5
        (9, D("104"), D("106"), D("103"), D("105")),     # L9=103
        (10, D("103.5"), D("110"), D("103"), D("109")),  # L10=103
    )
    b_body = bar(10, "103.5", "110", "103", "109")
    cfg_body = _a1_cfg(fvg_basis="body")
    eng, evs = _a1_run(cfg_body, _nr(8, 6, (), ohlc=body_ohlc),
                       b=b_body)
    assert eng.dr_low == D("99") and eng.low_idx == 6
    assert eng.dr_high == D("110") and eng.high_idx == 10
    assert any(e.kind == "ANCHOR" for e in evs)
    # Тот же набор в wick-режиме: L8=102 == H6=102 (равенство) — не
    # зазор -> отказ; положительный контроль выше (fvg_basis=body).
    eng_w, evs_w = _a1_run(_a1_cfg(), _nr(8, 6, (), ohlc=body_ohlc),
                           b=b_body)
    assert eng_w.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_w)
    # Body-окно: L9=102.4 <= BL8=102.5 — частичный заход -> отказ;
    # положительный контроль body_ohlc отличается только L9.
    body_ret = tuple((i, o, h, (D("102.4") if i == 9 else l), c)
                     for i, o, h, l, c in body_ohlc)
    eng_r, evs_r = _a1_run(cfg_body, _nr(8, 6, (), ohlc=body_ret),
                           b=b_body)
    assert eng_r.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_r)
    # Нехватка фактов: убрана свеча k=8 (нет формирования FVG) -> отказ.
    no_k = tuple(c for c in _a1_long() if c[0] != 8)
    eng_m, evs_m = _a1_run(_a1_cfg(), _nr(8, 6, no_k))
    assert eng_m.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_m)
    # anchor_basis=body без ohlc (только L/H) -> отказ; с ohlc — проходит.
    cfg_ab = _a1_cfg(anchor_basis="body")
    wick_facts = tuple((i, l, h) for i, o, h, l, c in _A2_OHLC)
    eng_ab, evs_ab = _a1_run(cfg_ab, _nr(8, 6, wick_facts))
    assert eng_ab.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_ab)
    eng_ab_ok, _ = _a1_run(cfg_ab, _nr(8, 6, (), ohlc=_A2_OHLC))
    # BL[6]=100, max BH[6..10]=109 (idx 10).
    assert eng_ab_ok.dr_low == D("100") and eng_ab_ok.low_idx == 6
    assert eng_ab_ok.dr_high == D("109") and eng_ab_ok.high_idx == 10


def test_r3a2_last_opposite_prefix_future_and_candle_choice():
    """A2: last_opposite выбирает последнюю реальную встречную свечу
    (C<O для LONG) перед m, а не время эпизода; будущие эпизоды и
    свечи (idx > b) не меняют решение в прошлом; перестановка фактов и
    эпизодов результат не меняет."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="last_opposite",
                             anchor_confirm="on_bos")
    ep_old = (rz.AnchorEpisode(t=9, extreme_idx=4, extreme_price=D("99"),
                               kind="sweep", fill=D("0.4"),
                               object_id="e1"),)
    ep_fut = ep_old + (
        rz.AnchorEpisode(t=12, extreme_idx=11, extreme_price=D("98"),
                         kind="sweep", fill=D("0.4"), object_id="e2"),
    )
    ohlc_fut = _A2_OHLC + (
        (11, D("103"), D("104"), D("101.6"), D("102")),
        (12, D("103"), D("104"), D("101.6"), D("102")),
    )

    def run(ohlc, completed, basis=7):
        eng = engine(cfg)
        evs = _bos(eng, eps=(),
                   proof=_nr(8, basis, (), ohlc=ohlc, m=9,
                             completed=completed))
        return (eng.state, eng.dr_low, eng.dr_high, eng.low_idx,
                eng.high_idx, eng.anchor_ref_ts,
                [rz.canonical_json(e) for e in evs])

    base = run(_A2_OHLC, ep_old)
    assert base[0] is rz.RangeState.PENDING_STRETCH
    assert base[1] == D("101.5") and base[3] == 7    # свеча 7, не эпизод
    assert base[2] == D("110") and base[4] == 10
    # Префикс: только будущие эпизоды/свечи (> b=10) — результат тот же.
    assert run(_A2_OHLC, ep_fut) == base
    assert run(ohlc_fut, ep_fut) == base
    # Перестановка фактов и эпизодов не меняет результат.
    assert run(tuple(reversed(_A2_OHLC)), tuple(reversed(ep_old))) == base
    # basis_idx=-1: основание вычисляется движком (та же свеча 7).
    assert run(_A2_OHLC, ep_old, basis=-1) == base


def test_r3a2_leg_base_directed_edge_and_anchor_basis_tie():
    """A2: leg_base — направленный край на [leg_base_idx..m] по
    anchor_basis; extreme_tie решает равные экстремумы; нехватка фактов
    ноги — отказ."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="leg_base",
                             anchor_confirm="on_bos")
    eng = engine(cfg)
    _bos(eng, eps=(), proof=_nr(9, -1, (), ohlc=_A2_OHLC_LB, m=8,
                                leg_base_idx=4))
    assert eng.dr_low == D("100") and eng.low_idx == 6
    assert eng.dr_high == D("110") and eng.high_idx == 10
    assert eng.anchor_ref_ts == _slot(6)
    # anchor_basis=body: направленный край и границы по BL/BH.
    eng_b = engine(rz.RangeZoneConfig(
        tick_size=TICK, no_rebalance_fallback="leg_base",
        anchor_confirm="on_bos", anchor_basis="body"))
    _bos(eng_b, eps=(), proof=_nr(9, -1, (), ohlc=_A2_OHLC_LB, m=8,
                                  leg_base_idx=4))
    assert eng_b.dr_low == D("100.5") and eng_b.low_idx == 6
    assert eng_b.dr_high == D("109") and eng_b.high_idx == 10
    # Равные минимумы (100 на 6 и 7): extreme_tie=first -> 6, last -> 7.
    tie_ohlc = tuple(
        (i, o, h, (D("100") if i == 7 else l), c)
        for i, o, h, l, c in _A2_OHLC_LB)
    eng_f = engine(rz.RangeZoneConfig(
        tick_size=TICK, no_rebalance_fallback="leg_base",
        anchor_confirm="on_bos", extreme_tie="first"))
    _bos(eng_f, eps=(), proof=_nr(9, -1, (), ohlc=tie_ohlc, m=8,
                                  leg_base_idx=4))
    assert eng_f.dr_low == D("100") and eng_f.low_idx == 6
    eng_l = engine(rz.RangeZoneConfig(
        tick_size=TICK, no_rebalance_fallback="leg_base",
        anchor_confirm="on_bos", extreme_tie="last"))
    _bos(eng_l, eps=(), proof=_nr(9, -1, (), ohlc=tie_ohlc, m=8,
                                  leg_base_idx=4))
    assert eng_l.dr_low == D("100") and eng_l.low_idx == 7
    # Нехватка фактов участка ноги (нет свечи 6) — отказ.
    no6 = tuple(c for c in _A2_OHLC_LB if c[0] != 6)
    eng_m, evs_m = _a1_run(cfg, _nr(9, -1, (), ohlc=no6, m=8,
                                    leg_base_idx=4))
    assert eng_m.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs_m)


def test_r3a2_extreme_tie_bounds_first_last():
    """A2: равный максимум/минимум при расчёте обоих краёв решает
    extreme_tie (first — ранний индекс, last — поздний)."""
    # LONG: H9=H10=110 (равный максимум) — first -> 9, last -> 10.
    tie_long = ((6, D("97"), D("100")), (7, D("98.5"), D("101")),
                (8, D("101"), D("103")), (9, D("101.5"), D("110")),
                (10, D("101.5"), D("110")))
    for tie, exp_idx in (("first", 9), ("last", 10)):
        cfg = _a1_cfg(extreme_tie=tie)
        eng, _ = _a1_run(cfg, _nr(8, 6, tie_long))
        assert eng.dr_low == D("97") and eng.low_idx == 6
        assert eng.dr_high == D("110") and eng.high_idx == exp_idx, tie
    # SHORT: L9=L10=101 (равный минимум) — first -> 9, last -> 10.
    tie_short = ((6, D("110"), D("113")), (7, D("109"), D("111")),
                 (8, D("106"), D("109")), (9, D("101"), D("108.99")),
                 (10, D("101"), D("108.5")))
    for tie, exp_idx in (("first", 9), ("last", 10)):
        cfg = _a1_cfg(extreme_tie=tie)
        engs, _ = _a1_run(cfg, _nr(8, 6, tie_short), b=_B10_DOWN,
                          direction="down", level="104")
        assert engs.dr_high == D("113") and engs.high_idx == 6, tie
        assert engs.dr_low == D("101") and engs.low_idx == exp_idx, tie


def test_r3a2_bos_bar_requires_fvg_and_absence_of_return():
    """A2: bos_bar — во всех режимах требуется доказательство
    формирования FVG (k <= b, подтверждён) и отсутствия возврата;
    k не обязан равняться b, когда основание b; нехватка фактов,
    возврат в зону, будущий FVG и неверное основание — отказ."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="bos_bar",
                             anchor_confirm="on_bos")
    # k=8 < b=10: FVG сформирован раньше, основание b=10 — принято.
    eng, evs = _a1_run(cfg, _nr(8, 10, _FVG_CANDLES))
    assert eng.dr_low == D("101.5") and eng.dr_high == D("110")
    assert eng.low_idx == 10 and eng.high_idx == 10
    assert any(e.kind == "ANCHOR" for e in evs)
    # k=b=10: FVG на b (L10=101.5 > H8=100) тоже допустим.
    cs_kb = ((8, D("99"), D("100")), (9, D("100"), D("103")),
             (10, D("101.5"), D("110")))
    eng, _ = _a1_run(cfg, _nr(10, 10, cs_kb))
    assert eng.dr_low == D("101.5") and eng.low_idx == 10
    # fvg_confirmed=False (включая основание b) -> отказ.
    eng, evs = _a1_run(cfg, _nr(8, 10, _FVG_CANDLES, fvg_confirmed=False))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Нет фактов свечей (неполное доказательство) -> отказ.
    eng, evs = _a1_run(cfg, _nr(8, 10, ()))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Возврат в зону (L9=100.5 <= L8=101) -> отказ; контроль выше.
    cs_ret = ((6, D("97"), D("100")), (7, D("98.5"), D("101")),
              (8, D("101"), D("103")), (9, D("100.5"), D("104")),
              (10, D("101.5"), D("110")))
    eng, evs = _a1_run(cfg, _nr(8, 10, cs_ret))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Будущий FVG (k=11 > b=10) -> отказ; контроль k<=b выше.
    eng, evs = _a1_run(cfg, _nr(11, 10, _FVG_CANDLES))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Неверное выбранное основание (basis_idx=9 != b=10) -> отказ.
    eng, evs = _a1_run(cfg, _nr(8, 9, _FVG_CANDLES))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_r3a3_deadline_does_not_restore_old_geometry_long():
    """A3 (пример 110 -> 113 -> 114): on_bos + try_fallback + TTL=4.
    На дедлайне старые границы [97,110] и ссылка H10 не воскрешаются:
    актуальный верх 114 (idx 14), контакт H10 не наследуется -> EXPIRED
    с актуальной геометрией, без CONTACT и продления срока."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                             stretch_exit="try_fallback",
                             no_rebalance_fallback="first_fvg",
                             stretch_ttl=4)
    eng = engine(cfg)
    evs = _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
               left_low="L6", left_high="H10",
               contacts=(_ec("high", "H10", 10, "110"),))
    assert any(e.kind == "ANCHOR" for e in evs)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.dr_high == D("110") and eng.high_idx == 10
    assert eng.expires_idx == 14
    # Основание доказано после переноса. Восстановление старого
    # экстремума ошибочно разрешило бы ACTIVE по обеим ссылкам.
    for i in range(11, 14):
        eng.on_bar(bar(i, "109", "113", "100", "112"),
                   edge_contacts=(_ec("low", "L6", 6, "97"),) if i == 12 else ())
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # A-7: равный максимум 113 на 11–13 при extreme_tie=last переносит
    # индекс на последний равный бар (13).
    assert eng.dr_high == D("113") and eng.high_idx == 13
    evs = eng.on_bar(bar(14, "112", "114", "97", "113"))  # дедлайн
    assert eng.state is rz.RangeState.EXPIRED
    assert eng.expires_idx == 14
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.dr_high == D("114") and eng.high_idx == 14   # не 110/10
    assert not any(e.kind == "CONTACT" for e in evs)
    assert any(e.kind == "EXPIRED" for e in evs)


def test_r3a3_deadline_does_not_restore_old_geometry_short():
    """A3 зеркально SHORT: актуальный минимум 99 (idx 14), старое
    основание [101,113]/low_idx=10 и ссылка L10 на дедлайне не
    восстанавливаются -> EXPIRED с актуальной геометрией."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                             stretch_exit="try_fallback",
                             no_rebalance_fallback="first_fvg",
                             stretch_ttl=4)
    eng = engine(cfg)
    evs = _bos(eng, direction="down", level="104", eps=(),
               proof=_nr(8, 6, _a1_short()), b=_B10_DOWN,
               left_low="L10", left_high="H6",
               contacts=(_ec("low", "L10", 10, "101"),))
    assert any(e.kind == "ANCHOR" for e in evs)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_high == D("113") and eng.high_idx == 6
    assert eng.dr_low == D("101") and eng.low_idx == 10
    # Основание доказано после переноса. Восстановление старого
    # экстремума ошибочно разрешило бы ACTIVE по обеим ссылкам.
    for i in range(11, 14):
        eng.on_bar(bar(i, "104", "105", "100", "101"),
                   edge_contacts=(_ec("high", "H6", 6, "113"),) if i == 12 else ())
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # A-7: равный минимум 100 на 11–13 при extreme_tie=last переносит
    # индекс на последний равный бар (13).
    assert eng.dr_low == D("100") and eng.low_idx == 13
    evs = eng.on_bar(bar(14, "102", "113", "99", "100"))  # дедлайн
    assert eng.state is rz.RangeState.EXPIRED
    assert eng.expires_idx == 14
    assert eng.dr_high == D("113") and eng.high_idx == 6
    assert eng.dr_low == D("99") and eng.low_idx == 14      # не 101/10
    assert not any(e.kind == "CONTACT" for e in evs)
    assert any(e.kind == "EXPIRED" for e in evs)


def test_r3a3_try_fallback_legal_activation_and_proven_right():
    """A3: законная активация в пределах срока на чистой истории
    (положительный контроль try_fallback), успех try_fallback на
    дедлайне с актуальным контактом и отказ без доказанного права
    (нет proof / известный тест до b)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                             stretch_exit="try_fallback",
                             no_rebalance_fallback="first_fvg",
                             stretch_ttl=4)
    # (1) Законная активация в пределах срока на чистой истории:
    # бары 11-12 чистые (high < 110), касание низа на 13 (< дедлайна 14).
    eng = engine(cfg)
    _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H10",
         contacts=(_ec("low", "L6", 6, "97"),))
    eng.on_bar(bar(11, "105", "109", "102", "108"))
    eng.on_bar(bar(12, "106", "109", "102", "108"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(13, "107", "109", "97", "108"),
                     edge_contacts=(_ec("high", "H10", 10, "110"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert any(e.kind == "CONTACT" for e in evs)
    assert eng.dr_low == D("97") and eng.dr_high == D("110")
    assert eng.low_idx == 6 and eng.high_idx == 10
    # (2) Дедлайн 14: равный максимум 112 на 11–13; extreme_tie=last
    # переносит актуальный high_idx на 13. Доказательство H13 передаётся
    # с задержкой в один бар на 14. На 14 касание
    # низа и полные доказательства дают ACTIVE с актуальной геометрией
    # [97,112] на баре решения 14, срок не продлён. После A-7 обычный
    # допуск происходит на дедлайне без восстановления старых границ;
    # отдельная проверка пересчёта try_fallback —
    # test_r3a7_try_fallback_recompute_uses_current_history.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                              stretch_exit="try_fallback",
                              no_rebalance_fallback="first_fvg",
                              stretch_ttl=4, extreme_tie="last")
    eng2 = engine(cfg2)
    _bos(eng2, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H13",
         contacts=(_ec("low", "L6", 6, "97"),))
    eng2.on_bar(bar(11, "108", "112", "103", "110"))
    eng2.on_bar(bar(12, "108", "112", "103", "110"))
    assert eng2.high_idx == 12 and eng2.dr_high == D("112")
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    eng2.on_bar(bar(13, "108", "112", "104", "110"))
    assert eng2.high_idx == 13 and eng2.dr_high == D("112")
    assert eng2.state is rz.RangeState.PENDING_STRETCH
    evs = eng2.on_bar(bar(14, "108", "111", "97", "110"),
                      edge_contacts=(_ec("high", "H13", 13, "112"),))
    assert eng2.state is rz.RangeState.ACTIVE
    assert eng2.range_id and len(eng2.range_id) == 64
    assert any(e.kind == "CONTACT" and e.idx == 14 for e in evs)
    assert eng2.dr_high == D("112") and eng2.high_idx == 13
    assert eng2.dr_low == D("97") and eng2.low_idx == 6
    assert eng2.expires_idx == 14
    # (3) Отказ при недоказанном праве на fallback: известный (мелкий)
    # тест до b закрывает ветвь — try_fallback на дедлайне не срабатывает.
    cfg3 = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                              stretch_exit="try_fallback",
                              no_rebalance_fallback="first_fvg",
                              stretch_ttl=4, anchor_min_fill=D("0.25"))
    eng3 = engine(cfg3)
    small = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                              kind="fvg", fill=D("0.1")),)
    evs3 = _bos(eng3, eps=small, proof=_nr(8, 6, _FVG_CANDLES))
    assert eng3.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs3)
    assert not any(e.kind == "ANCHOR" for e in evs3)
    for i in range(11, 14):
        eng3.on_bar(bar(i, "109", "113", "100", "112"))
    evs = eng3.on_bar(bar(14, "112", "114", "97", "113"))
    assert eng3.state is rz.RangeState.EXPIRED
    assert eng3.anchor_ref_ts is None and eng3.range_id == ""
    assert not any(e.kind == "CONTACT" for e in evs)
    assert any(e.kind == "EXPIRED" for e in evs)
    # (4) Без proof запасное основание на дедлайне не применяется.
    eng4 = engine(cfg)
    evs4 = _bos(eng4, eps=())
    assert eng4.dr_low is None
    assert not any(e.kind == "ANCHOR" for e in evs4)
    for i in range(11, 14):
        eng4.on_bar(bar(i, "109", "113", "100", "112"))
    evs = eng4.on_bar(bar(14, "112", "114", "97", "113"))
    assert eng4.state is rz.RangeState.EXPIRED
    assert eng4.anchor_ref_ts is None and eng4.range_id == ""
    assert not any(e.kind == "CONTACT" for e in evs)
    assert any(e.kind == "EXPIRED" for e in evs)


# ------------------------------- R3-A, итерация 2 (аудит A 24.12.2026)

def _r3a_cfg(**kw):
    base = dict(tick_size=TICK, anchor_confirm="on_bos",
                no_rebalance_fallback="bos_bar",
                stretch_exit="try_fallback", stretch_ttl=4)
    base.update(kw)
    return rz.RangeZoneConfig(**base)


def test_r3a4_bos_bar_deadline_keeps_current_moving_edge_long():
    """A-4 (репро LONG): bos_bar + try_fallback + TTL=4. Бары 11–13
    поднимают верх до 113, бар 14 — до 114 (закрытие 113). На дедлайне
    старые границы [101.5,110]/high_idx=10 и ссылка H10 не
    восстанавливаются; активации по закрытию вне итоговых границ нет —
    EXPIRED [101.5,114] при обеих политиках срока."""
    def _run(exit_mode):
        cfg = _r3a_cfg(stretch_exit=exit_mode)
        eng = engine(cfg)
        evs = _bos(eng, eps=(), proof=_nr(8, 10, _a1_long()),
                   left_low="L10", left_high="H10",
                   contacts=(_ec("low", "L10", 10, "101.5"),))
        assert any(e.kind == "ANCHOR" for e in evs)
        assert eng.dr_low == D("101.5") and eng.dr_high == D("110")
        assert eng.low_idx == 10 and eng.high_idx == 10
        for i in range(11, 14):
            eng.on_bar(bar(i, "109", "113", "102", "112"))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        evs = eng.on_bar(bar(14, "112", "114", "101.5", "113"))
        return eng, evs

    for exit_mode in ("expire", "try_fallback"):
        eng, evs = _run(exit_mode)
        assert eng.state is rz.RangeState.EXPIRED, exit_mode
        assert eng.dr_low == D("101.5") and eng.low_idx == 10
        assert eng.dr_high == D("114") and eng.high_idx == 14
        assert not any(e.kind == "CONTACT" for e in evs), exit_mode
        assert any(e.kind == "EXPIRED" for e in evs), exit_mode


def test_r3a4_bos_bar_deadline_keeps_current_moving_edge_short():
    """A-4 (репро SHORT): зеркальный ряд аудита. На дедлайне старые
    границы [101,108.5]/low_idx=10 и ссылка L10 не восстанавливаются —
    EXPIRED [99,108.5] при обеих политиках срока."""
    def _run(exit_mode):
        cfg = _r3a_cfg(stretch_exit=exit_mode)
        eng = engine(cfg)
        evs = _bos(eng, direction="down", level="104", eps=(),
                   proof=_nr(8, 10, _a1_short()), b=_B10_DOWN,
                   left_low="L10", left_high="H10",
                   contacts=(_ec("high", "H10", 10, "108.5"),))
        assert any(e.kind == "ANCHOR" for e in evs)
        assert eng.dr_high == D("108.5") and eng.dr_low == D("101")
        for i in range(11, 14):
            eng.on_bar(bar(i, "104", "105", "100", "101"))
        assert eng.state is rz.RangeState.PENDING_STRETCH
        evs = eng.on_bar(bar(14, "102", "108.5", "99", "100"))
        return eng, evs

    for exit_mode in ("expire", "try_fallback"):
        eng, evs = _run(exit_mode)
        assert eng.state is rz.RangeState.EXPIRED, exit_mode
        assert eng.dr_high == D("108.5") and eng.high_idx == 10
        assert eng.dr_low == D("99") and eng.low_idx == 14
        assert not any(e.kind == "CONTACT" for e in evs), exit_mode
        assert any(e.kind == "EXPIRED" for e in evs), exit_mode


def test_r3a4_bos_bar_deadline_history_gap_rejected():
    """A-4: пропуск бара 12 в истории (не подан через on_bar) не
    пресекает ложный ACTIVE через try_fallback: пересчёт без полной
    истории отклоняется, старые границы не возвращаются -> EXPIRED."""
    # LONG
    eng = engine(_r3a_cfg())
    _bos(eng, eps=(), proof=_nr(8, 10, _a1_long()),
         left_low="L10", left_high="H10",
         contacts=(_ec("low", "L10", 10, "101.5"),))
    eng.on_bar(bar(11, "109", "113", "102", "112"))
    eng.on_bar(bar(13, "109", "113", "102", "112"))     # нет бара 12
    evs = eng.on_bar(bar(14, "112", "114", "101.5", "113"))
    assert eng.state is rz.RangeState.EXPIRED
    assert eng.dr_high == D("114") and eng.high_idx == 14   # не 110/10
    assert not any(e.kind == "CONTACT" for e in evs)
    assert any(e.kind == "EXPIRED" for e in evs)
    # SHORT
    engs = engine(_r3a_cfg())
    _bos(engs, direction="down", level="104", eps=(),
         proof=_nr(8, 10, _a1_short()), b=_B10_DOWN,
         left_low="L10", left_high="H10",
         contacts=(_ec("high", "H10", 10, "108.5"),))
    engs.on_bar(bar(11, "104", "105", "100", "101"))
    engs.on_bar(bar(13, "104", "105", "100", "101"))     # нет бара 12
    evs = engs.on_bar(bar(14, "102", "108.5", "99", "100"))
    assert engs.state is rz.RangeState.EXPIRED
    assert engs.dr_low == D("99") and engs.low_idx == 14    # не 101/10
    assert not any(e.kind == "CONTACT" for e in evs)


def test_r3a4_bos_bar_valid_actual_contact_activates():
    """A-4 положительный контроль: действительный контакт актуального
    экстремума (H14/L14, передан по доступности на баре 14) в пределах
    срока даёт ACTIVE с актуальными границами [101.5,114] / [99,108.5]."""
    # LONG: H14 доступен на 14-м баре
    eng = engine(_r3a_cfg())
    _bos(eng, eps=(), proof=_nr(8, 10, _a1_long()),
         left_low="L10",
         contacts=(_ec("low", "L10", 10, "101.5"),))
    for i in range(11, 14):
        eng.on_bar(bar(i, "109", "113", "102", "112"))
    evs = eng.on_bar(bar(14, "112", "114", "101.5", "113"),
                     edge_contacts=(_ec("high", "H14", 14, "114"),))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.dr_low == D("101.5") and eng.low_idx == 10
    assert eng.dr_high == D("114") and eng.high_idx == 14
    assert any(e.kind == "CONTACT" for e in evs)
    # SHORT: L14 доступен на 14-м баре
    engs = engine(_r3a_cfg())
    _bos(engs, direction="down", level="104", eps=(),
         proof=_nr(8, 10, _a1_short()), b=_B10_DOWN,
         left_high="H10",
         contacts=(_ec("high", "H10", 10, "108.5"),))
    for i in range(11, 14):
        engs.on_bar(bar(i, "104", "105", "100", "101"))
    evs = engs.on_bar(bar(14, "102", "108.5", "99", "100"),
                      edge_contacts=(_ec("low", "L14", 14, "99"),))
    assert engs.state is rz.RangeState.ACTIVE
    assert engs.range_id and len(engs.range_id) == 64
    assert engs.dr_high == D("108.5") and engs.high_idx == 10
    assert engs.dr_low == D("99") and engs.low_idx == 14
    assert any(e.kind == "CONTACT" for e in evs)


def test_r3a5_future_counter_bos_ignored_last_opposite():
    """A-5: будущий counter_bos_idx (> b) не применяется к поиску на b;
    независимые запуски при -1, b+1, b+2 дают одинаковые состояние,
    снимок, ID и события. Известный барьер сохраняется: 7 исключает
    свечу 7, 6 оставляет её; обе стороны границы проверены; то же для
    направленной свечи m."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="last_opposite",
                             anchor_confirm="on_bos")

    def run(cb, ohlc=_A2_OHLC):
        eng = engine(cfg)
        evs = _bos(eng, eps=(),
                   proof=_nr(8, 7, (), ohlc=ohlc, m=9,
                             counter_bos_idx=cb))
        snap = (eng.state, eng.dr_low, eng.dr_high, eng.low_idx,
                eng.high_idx, eng.anchor_ref_ts, eng.range_id,
                eng.cause_id, eng.expires_idx,
                [rz.canonical_json(e) for e in evs])
        return eng, evs, snap

    ohlc_m = tuple((i, o, h, l, (D("103.8") if i == 9 else c))
                   for i, o, h, l, c in _A2_OHLC)
    for ohlc in (_A2_OHLC, ohlc_m):
        base = run(-1, ohlc)[2]
        assert base[0] is rz.RangeState.PENDING_STRETCH
        assert base[1] == D("101.5") and base[3] == 7
        assert run(11, ohlc)[2] == base            # b+1 — будущий факт
        assert run(12, ohlc)[2] == base            # b+2 — будущий факт
        # Известный барьер: c=6 оставляет 7, c=7 исключает.
        assert run(6, ohlc)[2] == base
        eng7, evs7, snap7 = run(7, ohlc)
        assert eng7.dr_low is None
        assert any("no_anchor" in (e.detail or "") for e in evs7)
        assert snap7[0] is rz.RangeState.PENDING_STRETCH


def test_r3a6_fvg_triple_continuity_all_modes():
    """A-6: FVG — непрерывная тройка k-2, k-1, k для любой политики;
    отсутствие средней свечи и в фактах, и в истории — отказ; история
    движка дополняет тройку; проверены LONG/SHORT, k=b и режимы
    bos_bar, first_fvg, last_opposite, leg_base."""
    cfg_bos = _r3a_cfg()
    # (1) bos_bar LONG k=8: убрана свеча 7 (k-1) -> отказ; контроль —
    # полная тройка; дополнение бара 7 из истории -> принято.
    no7 = tuple(c for c in _a1_long() if c[0] != 7)
    eng, evs = _a1_run(cfg_bos, _nr(8, 10, no7))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_full, _ = _a1_run(cfg_bos, _nr(8, 10, _a1_long()))
    assert eng_full.dr_low == D("101.5")
    eng_hist = engine(cfg_bos)
    eng_hist.on_bar(bar(7, "99", "101", "98.5", "100"))
    _bos(eng_hist, eps=(), proof=_nr(8, 10, no7))
    assert eng_hist.dr_low == D("101.5") and eng_hist.low_idx == 10
    # (2) bos_bar SHORT k=8: та же проверка зеркально.
    no7s = tuple(c for c in _a1_short() if c[0] != 7)
    eng_s, evs_s = _a1_run(cfg_bos, _nr(8, 10, no7s), b=_B10_DOWN,
                           direction="down", level="104")
    assert eng_s.dr_high is None
    assert any("no_anchor" in (e.detail or "") for e in evs_s)
    eng_hist_s = engine(cfg_bos)
    eng_hist_s.on_bar(bar(7, "110", "111", "109", "110"))
    _bos(eng_hist_s, direction="down", level="104", eps=(),
         proof=_nr(8, 10, no7s), b=_B10_DOWN)
    assert eng_hist_s.dr_high == D("108.5")
    assert eng_hist_s.high_idx == 10
    # (3) k=b bos_bar LONG/SHORT: тройка (k-2, k-1, k) при k=10.
    cs_kb = ((8, D("99"), D("100")), (9, D("100"), D("103")),
             (10, D("101.5"), D("110")))
    no9 = tuple(c for c in cs_kb if c[0] != 9)
    eng, evs = _a1_run(cfg_bos, _nr(10, 10, no9))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_kb_hist = engine(cfg_bos)
    eng_kb_hist.on_bar(bar(9, "101", "103", "100", "102"))
    _bos(eng_kb_hist, eps=(), proof=_nr(10, 10, no9))
    assert eng_kb_hist.dr_low == D("101.5")
    cs_skb = ((8, D("110"), D("113")), (9, D("105"), D("108")),
              (10, D("101"), D("108.5")))
    no9s = tuple(c for c in cs_skb if c[0] != 9)
    eng_s, evs_s = _a1_run(cfg_bos, _nr(10, 10, no9s), b=_B10_DOWN,
                           direction="down", level="104")
    assert eng_s.dr_high is None
    assert any("no_anchor" in (e.detail or "") for e in evs_s)
    eng_skb_hist = engine(cfg_bos)
    eng_skb_hist.on_bar(bar(9, "106", "108", "105", "107"))
    _bos(eng_skb_hist, direction="down", level="104", eps=(),
         proof=_nr(10, 10, no9s), b=_B10_DOWN)
    assert eng_skb_hist.dr_high == D("108.5")
    # (4) first_fvg LONG: без средней свечи и с дополнением истории.
    cfg_ff = _a1_cfg()
    eng, evs = _a1_run(cfg_ff, _nr(8, 6, no7))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_ff_hist = engine(cfg_ff)
    eng_ff_hist.on_bar(bar(7, "99", "101", "98.5", "100"))
    _bos(eng_ff_hist, eps=(), proof=_nr(8, 6, no7))
    assert eng_ff_hist.dr_low == D("97") and eng_ff_hist.low_idx == 6
    # (5) last_opposite: k=8, встречная свеча 5, m=7; средняя тройки 7.
    lo_ohlc = (
        (5, D("101"), D("102"), D("99.5"), D("100")),
        (6, D("100"), D("100.5"), D("98"), D("100")),
        (7, D("101"), D("101.5"), D("100.2"), D("101.2")),
        (8, D("102"), D("103"), D("101.2"), D("102.5")),
        (9, D("103"), D("104"), D("101.5"), D("103")),
        (10, D("102"), D("110"), D("101.5"), D("109")),
    )
    cfg_lo = rz.RangeZoneConfig(tick_size=TICK,
                                no_rebalance_fallback="last_opposite",
                                anchor_confirm="on_bos")
    lo_no7 = tuple(c for c in lo_ohlc if c[0] != 7)
    eng, evs = _a1_run(cfg_lo, _nr(8, 5, (), ohlc=lo_no7, m=7))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_lo_ok = engine(cfg_lo)
    _bos(eng_lo_ok, eps=(), proof=_nr(8, 5, (), ohlc=lo_ohlc, m=7))
    assert eng_lo_ok.dr_low == D("99.5") and eng_lo_ok.low_idx == 5
    eng_lo_hist = engine(cfg_lo)
    eng_lo_hist.on_bar(bar(7, "101", "101.5", "100.2", "101.2"))
    _bos(eng_lo_hist, eps=(), proof=_nr(8, 5, (), ohlc=lo_no7, m=7))
    assert eng_lo_hist.dr_low == D("99.5") and eng_lo_hist.low_idx == 5
    # (6) leg_base: k=9, средняя тройки 8 (m=8); дополнение истории.
    cfg_lb = rz.RangeZoneConfig(tick_size=TICK,
                                no_rebalance_fallback="leg_base",
                                anchor_confirm="on_bos")
    lb_no8 = tuple(c for c in _A2_OHLC_LB if c[0] != 8)
    eng, evs = _a1_run(cfg_lb, _nr(9, -1, (), ohlc=lb_no8, m=8,
                                   leg_base_idx=4))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng_lb_ok = engine(cfg_lb)
    _bos(eng_lb_ok, eps=(), proof=_nr(9, -1, (), ohlc=_A2_OHLC_LB, m=8,
                                      leg_base_idx=4))
    assert eng_lb_ok.dr_low == D("100") and eng_lb_ok.low_idx == 6
    eng_lb_hist = engine(cfg_lb)
    eng_lb_hist.on_bar(bar(8, "101", "101.5", "100.8", "101.2"))
    _bos(eng_lb_hist, eps=(), proof=_nr(9, -1, (), ohlc=lb_no8, m=8,
                                        leg_base_idx=4))
    assert eng_lb_hist.dr_low == D("100") and eng_lb_hist.low_idx == 6


def test_r3a7_pending_stretch_anchor_basis_body():
    """A-7: в PENDING_STRETCH растяжение учитывает anchor_basis=body —
    выступающая тень не создаёт новый экстремум тела (LONG и SHORT)."""
    # LONG leg_base body: верх тела 108 не превысил 109 при тени 115.
    eng = engine(rz.RangeZoneConfig(
        tick_size=TICK, no_rebalance_fallback="leg_base",
        anchor_confirm="on_bos", anchor_basis="body"))
    _bos(eng, eps=(), proof=_nr(9, -1, (), ohlc=_A2_OHLC_LB, m=8,
                                leg_base_idx=4))
    assert eng.dr_low == D("100.5") and eng.low_idx == 6
    assert eng.dr_high == D("109") and eng.high_idx == 10
    eng.on_bar(bar(11, "108", "115", "104", "107"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_high == D("109") and eng.high_idx == 10
    assert eng.dr_low == D("100.5") and eng.low_idx == 6
    # SHORT bos_bar body: нижняя тень 99 не опустила низ тела (102).
    engs = engine(_r3a_cfg(anchor_basis="body"))
    _bos(engs, direction="down", level="104", eps=(),
         proof=_nr(8, 10, _a1_short()), b=_B10_DOWN)
    assert engs.dr_high == D("108") and engs.high_idx == 10
    assert engs.dr_low == D("102") and engs.low_idx == 10
    engs.on_bar(bar(11, "104", "105", "99", "103"))
    assert engs.state is rz.RangeState.PENDING_STRETCH
    assert engs.dr_low == D("102") and engs.low_idx == 10
    assert engs.dr_high == D("108") and engs.high_idx == 10


def test_r3a7_pending_stretch_extreme_tie_first_last():
    """A-7: равный экстремум в PENDING_STRETCH — first сохраняет ранний
    индекс, last переносит на последний (LONG верх, SHORT низ)."""
    bar11 = bar(11, "108", "110", "104", "107")
    for tie, exp_idx in (("first", 10), ("last", 11)):
        eng, _ = _a1_run(_a1_cfg(extreme_tie=tie), _nr(8, 6, _a1_long()))
        eng.on_bar(bar11)
        assert eng.state is rz.RangeState.PENDING_STRETCH, tie
        assert eng.dr_high == D("110") and eng.high_idx == exp_idx, tie
        assert eng.dr_low == D("97") and eng.low_idx == 6, tie
    bar11s = bar(11, "104", "108.5", "101", "103")
    for tie, exp_idx in (("first", 10), ("last", 11)):
        engs, _ = _a1_run(_a1_cfg(extreme_tie=tie), _nr(8, 6, _a1_short()),
                          b=_B10_DOWN, direction="down", level="104")
        engs.on_bar(bar11s)
        assert engs.state is rz.RangeState.PENDING_STRETCH, tie
        assert engs.dr_low == D("101") and engs.low_idx == exp_idx, tie
        assert engs.dr_high == D("113") and engs.high_idx == 6, tie


def test_r3a7_pending_stretch_actual_index_contacts_and_windows():
    """A-7 + R3-03/04: перенесённый по extreme_tie=last индекс равного
    экстремума используется для контакта и правых баров: контакт H11 с
    extreme_idx=12 и окно (12, 14] дают ACTIVE на 14 с high_idx=12."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, extreme_tie="last",
                             stretch_ttl=4)
    eng = engine(cfg)
    _hist(eng, range(5, 10))
    _bos(eng, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "100", "111"))
    assert eng.high_idx == 11 and eng.dr_high == D("112")
    eng.on_bar(bar(12, "111", "112", "104", "111"),
               edge_contacts=(_ec("high", "H11", 12, "112"),))
    assert eng.high_idx == 12 and eng.dr_high == D("112")
    eng.on_bar(bar(13, "110", "111", "106", "110"))
    assert eng.state is rz.RangeState.PENDING_STRETCH   # окно (12,14] не закрыто
    evs = eng.on_bar(bar(14, "110", "111", "95", "110"))
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.high_idx == 12 and eng.dr_high == D("112")
    assert eng.low_idx == 4 and eng.dr_low == D("95")
    assert any(e.kind == "CONTACT" for e in evs)


def test_r3a7_try_fallback_recompute_uses_current_history():
    """A-7/A-3: отдельная проверка пересчёта try_fallback — на дедлайне
    границы берутся из актуальной истории до текущего бара (равный
    максимум 112 -> high_idx=13, а не старые 110/10), срок не
    продлевается; при пропуске истории пересчёт отказывает
    (fail-closed, старые границы не подставляются)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                             stretch_exit="try_fallback",
                             no_rebalance_fallback="first_fvg",
                             stretch_ttl=4, extreme_tie="last")
    eng = engine(cfg)
    _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H13",
         contacts=(_ec("low", "L6", 6, "97"),))
    eng.on_bar(bar(11, "108", "112", "103", "110"))
    eng.on_bar(bar(12, "108", "112", "103", "110"))
    eng.on_bar(bar(13, "108", "112", "104", "110"))
    assert eng.dr_high == D("112") and eng.high_idx == 13
    # Устаревшие границы BOS (как будто растяжение их не обновило):
    # пересчёт на дедлайне восстанавливает актуальные 112/13, не 110/10.
    eng.dr_high = D("110")
    eng.high_idx = 10
    eng._try_fallback(bar(13, "108", "112", "104", "110"))
    assert eng.dr_high == D("112") and eng.high_idx == 13
    assert eng.dr_low == D("97") and eng.low_idx == 6
    assert eng.expires_idx == 14
    # Пропуск бара 12: фактов истории мало — пересчёт отказывает,
    # старые границы не подставляются.
    eng_gap = engine(cfg)
    _bos(eng_gap, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H13",
         contacts=(_ec("low", "L6", 6, "97"),))
    eng_gap.on_bar(bar(11, "108", "112", "103", "110"))
    eng_gap.on_bar(bar(13, "108", "112", "104", "110"))
    eng_gap.dr_high = D("110")
    eng_gap.high_idx = 10
    eng_gap._try_fallback(bar(13, "108", "112", "104", "110"))
    assert eng_gap.dr_high == D("110") and eng_gap.high_idx == 10
    assert eng_gap.expires_idx == 14


# ------------------------------- R3-A, итерация 3 (аудит A2, остаток A-4)

def _a4_cfg_iter3(exit_mode, **kw):
    base = dict(tick_size=TICK, anchor_confirm="on_bos",
                no_rebalance_fallback="bos_bar",
                stretch_exit=exit_mode, stretch_ttl=4)
    base.update(kw)
    return rz.RangeZoneConfig(**base)


def _a4_long_ready(exit_mode):
    """bos_bar LONG b=10: основание 101.5/10, верх 110/10; известны
    пока только L10. H10 поступает на t."""
    eng = engine(_a4_cfg_iter3(exit_mode))
    _bos(eng, eps=(), proof=_nr(8, 10, _a1_long()),
         left_low="L10", left_high="H10",
         contacts=(_ec("low", "L10", 10, "101.5"),))
    return eng


def _a4_short_ready(exit_mode):
    """bos_bar SHORT b=10: основание (верх) 108.5/10, низ 101/10."""
    eng = engine(_a4_cfg_iter3(exit_mode))
    _bos(eng, direction="down", level="104", eps=(),
         proof=_nr(8, 10, _a1_short()), b=_B10_DOWN,
         left_low="L10", left_high="H10",
         contacts=(_ec("high", "H10", 10, "108.5"),))
    return eng


def _a4_feed_long(eng, t, mode="good", stop=None):
    """Ряд 11..t: good — полная история (касание низа на t); absent —
    пропуск on_bar для 12; break — бар 12 с закрытием ниже основания
    (100 < 101.5). stop — до какого бара довести прогон."""
    evs = []
    last = t if stop is None else stop
    for i in range(11, last + 1):
        if i == 12 and mode == "absent":
            continue
        if i == 12 and mode == "break":
            candle = bar(i, "108", "109", "99", "100")
        else:
            candle = bar(i, "108", "109",
                         "101.5" if i == t else "102", "108")
        contact = (_ec("high", "H10", 10, "110"),) if i == t else ()
        evs += eng.on_bar(candle, edge_contacts=contact)
    return evs


def _a4_feed_short(eng, t, mode="good"):
    evs = []
    for i in range(11, t + 1):
        if i == 12 and mode == "absent":
            continue
        if i == 12 and mode == "break":
            candle = bar(i, "108", "110", "107", "109")
        elif i == t:
            candle = bar(i, "104", "108.5", "101.5", "103")
        else:
            candle = bar(i, "104", "106", "102", "103")
        contact = (_ec("low", "L10", 10, "101"),) if i == t else ()
        evs += eng.on_bar(candle, edge_contacts=contact)
    return evs


def test_r3a4_iter3_full_history_activation_and_fixed_edge_break():
    """A-4 (итерация 3): на полной истории оба направления и обе
    политики срока законно активируются на t=13 и t=14 после
    доставки второго доказательства; пробой фиксированного края на 12 (полная
    история) даёт SEEK/EDGE_CANCEL close_broke_fixed без активации."""
    for policy in ("expire", "try_fallback"):
        for t in (13, 14):
            eng = _a4_long_ready(policy)
            evs = _a4_feed_long(eng, t)
            assert eng.state is rz.RangeState.ACTIVE, (policy, t)
            assert eng.range_id and len(eng.range_id) == 64
            assert any(e.kind == "CONTACT" and e.idx == t for e in evs)
            assert eng.expires_idx == 14
            assert eng.dr_low == D("101.5") and eng.low_idx == 10
            assert eng.dr_high == D("110") and eng.high_idx == 10
            assert not any(e.kind == "EDGE_CANCEL" for e in evs)
            engs = _a4_short_ready(policy)
            evss = _a4_feed_short(engs, t)
            assert engs.state is rz.RangeState.ACTIVE, (policy, t)
            assert engs.range_id and len(engs.range_id) == 64
            assert any(e.kind == "CONTACT" and e.idx == t for e in evss)
            assert engs.expires_idx == 14
            assert engs.dr_high == D("108.5") and engs.high_idx == 10
            assert engs.dr_low == D("101") and engs.low_idx == 10
            assert not any(e.kind == "EDGE_CANCEL" for e in evss)
        # Пробой фиксированного края на 12 при полной истории.
        eng = _a4_long_ready(policy)
        evs = _a4_feed_long(eng, 14, mode="break")
        assert eng.state is rz.RangeState.SEEK
        assert any(e.kind == "EDGE_CANCEL"
                   and e.detail == "close_broke_fixed" and e.idx == 12
                   for e in evs)
        assert not any(e.kind == "CONTACT" for e in evs)
        assert eng.expires_idx == 14
        engs = _a4_short_ready(policy)
        evss = _a4_feed_short(engs, 14, mode="break")
        assert engs.state is rz.RangeState.SEEK
        assert any(e.kind == "EDGE_CANCEL"
                   and e.detail == "close_broke_fixed" and e.idx == 12
                   for e in evss)
        assert not any(e.kind == "CONTACT" for e in evss)
        assert engs.expires_idx == 14


def test_r3a4_iter3_missing_bar_blocks_activation_and_expires():
    """A-4 (итерация 3): пропуск закрытого бара 12 при действительных
    контактах H10/L10 (оба известны на 13/14) не даёт
    ACTIVE/событий активации: на 13 — PENDING_STRETCH, продолжение до
    14 — EXPIRED без продления срока; на t=14 — сразу EXPIRED."""
    for policy in ("expire", "try_fallback"):
        # LONG, пропуск на t=13, затем доведение до 14.
        eng = _a4_long_ready(policy)
        evs = _a4_feed_long(eng, 13, mode="absent")
        assert eng.state is rz.RangeState.PENDING_STRETCH, policy
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evs)
        assert eng.expires_idx == 14
        assert eng.dr_low == D("101.5") and eng.low_idx == 10
        assert eng.dr_high == D("110") and eng.high_idx == 10
        evs14 = eng.on_bar(bar(14, "108", "109", "101.5", "108"))
        assert eng.state is rz.RangeState.EXPIRED
        assert eng.expires_idx == 14
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evs14)
        assert any(e.kind == "EXPIRED" and e.idx == 14 for e in evs14)
        # LONG, пропуск на t=14 (дедлайн) -> сразу EXPIRED.
        eng2 = _a4_long_ready(policy)
        evs2 = _a4_feed_long(eng2, 14, mode="absent")
        assert eng2.state is rz.RangeState.EXPIRED
        assert eng2.expires_idx == 14
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evs2)
        assert any(e.kind == "EXPIRED" and e.idx == 14 for e in evs2)
        # SHORT зеркально.
        engs = _a4_short_ready(policy)
        evss = _a4_feed_short(engs, 13, mode="absent")
        assert engs.state is rz.RangeState.PENDING_STRETCH, policy
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evss)
        assert engs.expires_idx == 14
        evss14 = engs.on_bar(bar(14, "104", "108.5", "101.5", "103"))
        assert engs.state is rz.RangeState.EXPIRED
        assert engs.expires_idx == 14
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evss14)
        assert any(e.kind == "EXPIRED" and e.idx == 14 for e in evss14)
        engs2 = _a4_short_ready(policy)
        evss2 = _a4_feed_short(engs2, 14, mode="absent")
        assert engs2.state is rz.RangeState.EXPIRED
        assert engs2.expires_idx == 14
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evss2)
        assert any(e.kind == "EXPIRED" and e.idx == 14 for e in evss2)


def _a4_first_fvg_ready(policy):
    """Другое запасное основание — first_fvg: свои корректные контакты
    L6 (низ 97/6) и H10 (верх 110/10)."""
    cfg = _a1_cfg(stretch_exit=policy, stretch_ttl=4)
    eng = engine(cfg)
    _bos(eng, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
         left_low="L6", left_high="H10",
         contacts=(_ec("low", "L6", 6, "97"),))
    return eng


def _a4_feed_first_fvg(eng, t, absent=False):
    evs = []
    for i in range(11, t + 1):
        if i == 12 and absent:
            continue
        low = "97" if i == t else "102"
        contact = (_ec("high", "H10", 10, "110"),) if i == t else ()
        evs += eng.on_bar(bar(i, "105", "109", low, "108"), edge_contacts=contact)
    return evs


def test_r3a4_iter3_missing_bar_blocks_first_fvg():
    """A-4 (итерация 3): общее условие непрерывности истории с исходного
    b работает для второго запасного основания (first_fvg) с его
    контактами: полная история — законная активация на 13/14, пропуск 12
    — отказ (13: PENDING без активации, 14: EXPIRED). Пропуск баров вне
    рассматриваемого ожидания (до BOS) новую гипотезу не блокирует."""
    for policy in ("expire", "try_fallback"):
        for t in (13, 14):
            eng = _a4_first_fvg_ready(policy)
            evs = _a4_feed_first_fvg(eng, t)
            assert eng.state is rz.RangeState.ACTIVE, (policy, t)
            assert eng.range_id and len(eng.range_id) == 64
            assert any(e.kind == "CONTACT" and e.idx == t for e in evs)
            assert eng.dr_low == D("97") and eng.low_idx == 6
            assert eng.dr_high == D("110") and eng.high_idx == 10
            assert eng.expires_idx == 14
        eng = _a4_first_fvg_ready(policy)
        evs = _a4_feed_first_fvg(eng, 13, absent=True)
        assert eng.state is rz.RangeState.PENDING_STRETCH, policy
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evs)
        evs14 = eng.on_bar(bar(14, "105", "109", "97", "108"))
        assert eng.state is rz.RangeState.EXPIRED
        assert eng.expires_idx == 14
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evs14)
        assert any(e.kind == "EXPIRED" and e.idx == 14 for e in evs14)
        eng2 = _a4_first_fvg_ready(policy)
        evs2 = _a4_feed_first_fvg(eng2, 14, absent=True)
        assert eng2.state is rz.RangeState.EXPIRED
        assert eng2.expires_idx == 14
        assert not any(e.kind in ("CONTACT", "ACTIVE") for e in evs2)
        assert any(e.kind == "EXPIRED" and e.idx == 14 for e in evs2)
        # Пропуск до BOS (бары 5–6, 8–9 не подавались; 7 подан) не
        # блокирует новую гипотезу: непрерывность считается с её b=10.
        eng3 = engine(_a1_cfg(stretch_exit=policy, stretch_ttl=4))
        eng3.on_bar(bar(7, "99", "101", "98.5", "100"))
        _bos(eng3, eps=(), proof=_nr(8, 6, _FVG_CANDLES),
             left_low="L6", left_high="H10",
             contacts=(_ec("low", "L6", 6, "97"),
                       _ec("high", "H10", 10, "110")))
        _a4_feed_first_fvg(eng3, 13)
        assert eng3.state is rz.RangeState.ACTIVE
        assert eng3.range_id and len(eng3.range_id) == 64


# ------------------------------------- R3-B · B1/B2 (аудит A3 · AUDIT B)

# Контакт D1 из B1: 05.01.1970 00:00 UTC (96h от эпохи) — позже
# закрытия слома H4 idx=20 (04.01 12:00 UTC, 84h) и ровно на
# открытии H4 idx=24, т.е. граница a0=24 из исходного аудита.
_CONTACT_B1 = rz.utc(1970, 1, 5, 0, 0)


def _b1_cfg(**kw):
    """Строгая политика события опоры (sweep_after_test) для B1/B2."""
    base = dict(tick_size=TICK, anchor_event="sweep_after_test")
    base.update(kw)
    return rz.RangeZoneConfig(**base)


def _b1_fvg_f1(**kw):
    """FVG f1 из B1 — исправленная фикстура (AUDIT B): t=23 — закрытие
    эпизода возврата, extreme_idx=23, entry_idx=23 — факт входа теста,
    confirm_idx=22 — явный факт подтверждения k=22. Хронология
    22 < 23 <= 23 <= 23 <= b закрывает цепочку B2.1 при r=23; раньше
    extreme=21 и возврат 22 были до входа 23 (ложноположительный
    пример аудита). Подтверждение и вход — разделённые факты одного
    объекта (B2.1)."""
    base = dict(t=23, extreme_idx=23, extreme_price=D("104"),
                kind="fvg", fill=D("0.5"), object_id="f1",
                confirm_idx=22, entry_idx=23)
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _b1_sweep(price, extreme_idx, object_id, t=25):
    """Свип восстановления WAIT_PARENT (B1): t=25, заданные экстремум
    и цена; object_id привязывает доказательство к конкретному свипу."""
    return rz.AnchorEpisode(t=t, extreme_idx=extreme_idx,
                            extreme_price=D(price), kind="sweep",
                            fill=D("0.5"), object_id=object_id)


def _wait_parent_h4_strict(cfg=None):
    """Строгая H4-связка B1 (AUDIT B1): начальная связка _fvg_ep(),
    _sweep_ep(extreme_price=95), _sp() — история 5..9, BOS вверх 10
    (L7/H11), активация на 13, слом на 20 -> WAIT_PARENT. Как
    _wait_parent_h4, но anchor_event=sweep_after_test; при
    cycle_bos_count>1 первая цель даёт только зачёт цикла.

    Итерация 2 (AUDIT B, начальное построение H4): исправленный `_fvg_ep`
    даёт валидную хронологию начальной связки k=5 < r=6 <= a0=6 <= t=8
    < b=10; FVG confirm=5=k < entry=6=r <= extreme=6 <= t=6 <= 10;
    свип extreme=7 в [a0=6, t=8]. Раньше фикстура FVG была
    ложноположительной (t=5, extreme=4 до входа 6)."""
    cfg = cfg if cfg is not None else _b1_cfg()
    eng = engine(cfg, tf=rz.TF.H4)
    _hist(eng, range(5, 7), tf=rz.TF.H4)
    # C2.1: бар 7 согласован с опорой-свипом (extreme_idx=7, цена 95) и
    # контактом L7/95 (раньше история 5..9 имела минимум 101.5 — уровень
    # 95 не касался, C2 отвергает такой контакт).
    eng.on_bar(bar(7, "102", "110", "95", "109", tf=rz.TF.H4))
    _hist(eng, range(8, 10), tf=rz.TF.H4)
    start_eps = (_fvg_ep(), _sweep_ep(extreme_price=D("95")))
    if cfg.cycle_bos_count > 1:
        evs0 = eng.on_bos(bar(10, "102", "110", "101.5", "109",
                              tf=rz.TF.H4),
                          "up", D("108"), "tgt0", start_eps,
                          atr_prev=D("2"), sweep_proof=_sp())
        assert evs0 == [] and eng.state is rz.RangeState.SEEK
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109", tf=rz.TF.H4),
                     "up", D("108"), "tgt1", start_eps,
                     atr_prev=D("2"), sweep_proof=_sp(),
                     left_low_id="L7", left_high_id="H11",
                     edge_contacts=(_ec("low", "L7", 7, "95",
                                        tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("95") and eng.low_idx == 7
    assert eng.range_id and len(eng.range_id) == 64
    eng.on_bar(bar(11, "109", "112", "95", "111", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(12, "111", "111", "106", "111", tf=rz.TF.H4))
    eng.on_bar(bar(13, "110", "111", "95", "111", tf=rz.TF.H4),
               edge_contacts=(_ec("high", "H11", 11, "112",
                                  tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.ACTIVE
    eng.note_parent(("d1", "p"), lost=False)
    eng.on_bar(bar(20, "95", "95.5", "94", "94.5", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.WAIT_PARENT
    return eng


def _b1_recovery_eps():
    return (_b1_fvg_f1(), _b1_sweep("99", 24, "s1"))


def _b1_recovery_proof(a0=24, k=22, r=23):
    return _sp(k=k, r=r, a0=a0, t=25, fvg_id="f1", sweep_id="s1")


def test_r3b1_strict_wait_parent_recovery_uses_proven_sweep():
    """B1 (наблюдение A3): строгий H4 — после контакта D1 05.01 00:00
    UTC и BOS вниз 26 с доказательством k=22<r=23<=a0=24<=t=25<b
    восстановление выбирает доказанный свип s1 (t=25, extreme=24,
    цена 99): ANCHOR/sweep, новые границы и непустой ID, цель tgt2
    потреблена. До исправления — no_anchor, пустой ID и потраченная
    цель (FVG f1 терялся при episodes=fresh). Контроль sweep_or_fvg
    (с proof и без) даёт тот же результат; подстановка FVG вместо
    свипа и отсутствие свежего свипа не восстанавливают."""
    # Строгий режим: наблюдение A3 (до правок — no_anchor/пустой ID).
    eng = _wait_parent_h4_strict()
    rid = eng.range_id
    assert _contact(eng, _CONTACT_B1) is True
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                     _b1_recovery_eps(), atr_prev=D("2"),
                     sweep_proof=_b1_recovery_proof())
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs)
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.range_id != rid
    assert eng.dr_high == D("99") and eng.high_idx == 24
    assert eng.dr_low is None and eng._pending_anchor is None
    assert "tgt2" in eng._consumed_targets
    # Контроль расширенного режима (с proof и без) — тот же исход.
    for with_proof in (True, False):
        eng2 = _wait_parent_h4()
        rid2 = eng2.range_id
        assert _contact(eng2, _CONTACT_B1) is True
        kw = {"sweep_proof": _b1_recovery_proof()} if with_proof else {}
        evs2 = eng2.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                           _b1_recovery_eps(), atr_prev=D("2"), **kw)
        assert eng2.state is rz.RangeState.PENDING_STRETCH, with_proof
        assert any(e.kind == "ANCHOR" and e.detail == "sweep"
                   for e in evs2), with_proof
        assert eng2.range_id and eng2.range_id != rid2, with_proof
        assert eng2.dr_high == D("99") and eng2.high_idx == 24, with_proof
    # Без свежего свипа (только FVG) восстановления нет.
    eng3 = _wait_parent_h4_strict()
    assert _contact(eng3, _CONTACT_B1) is True
    before3 = _deep_snap(eng3)
    evs3 = eng3.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                       (_b1_fvg_f1(),), atr_prev=D("2"),
                       sweep_proof=_b1_recovery_proof())
    assert evs3 == []
    _assert_unchanged(eng3, before3)


def test_r3b1_short_mirror_strict_recovery_up_bos():
    """B1 (зеркало, H4): строгий короткий диапазон на H4 — слом вверх
    на 20 (закрытие 04.01 12:00 UTC, 84h), контакт D1 05.01.1970
    00:00 UTC (96h, позже слома; cutoff=96h = открытие a0=24),
    свежий свип s1 t=25/extreme=24/цена 101 и proof
    k=20<r=21<=a0=24<=t=25<b=26 -> восстановление на BOS вверх 26 даёт
    ANCHOR/sweep, LONG-границу 101/24 и новый непустой ID, цель tgt2
    потреблена. FVG f1 (confirm=20, entry=21, extreme=21, t=21)
    закрывает цепочку 20 < 21 <= 21 <= 21 <= 26. Без доказательства —
    отказ без мутаций (тот же инвариант B1.4 в зеркальном
    направлении).

    Изменения итерации 2 (AUDIT B): зеркало перенесено с H1 на H4 —
    главный B1 теперь закрыт H4 в обе стороны (вниз основным тестом,
    вверх зеркалом), контакт D1 сдвинут на закрытие 00:00 UTC; возврат
    FVG 19 раньше подтверждения 20 заменён согласованной хронологией
    entry=21 <= extreme=21 <= t=21 при confirm=20."""
    eng = engine(_b1_cfg(), tf=rz.TF.H4)
    _hist(eng, range(5, 7), tf=rz.TF.H4)
    # C2.1: бар 7 согласован с опорой-свипом (extreme_idx=7, цена 115) и
    # контактом H7/115 (раньше история 5..9 имела максимум 110).
    eng.on_bar(bar(7, "102", "115", "101.5", "109", tf=rz.TF.H4))
    _hist(eng, range(8, 10), tf=rz.TF.H4)
    evs = eng.on_bos(bar(10, "108", "108.5", "101", "102", tf=rz.TF.H4),
                     "down", D("104"), "tgt1",
                     (_fvg_ep(), _sweep_ep(extreme_price=D("115"))),
                     atr_prev=D("2"), sweep_proof=_sp(),
                     left_low_id="L11", left_high_id="H7",
                     edge_contacts=(_ec("high", "H7", 7, "115",
                                        tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_high == D("115") and eng.high_idx == 7
    eng.on_bar(bar(11, "102", "115", "101", "103", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    eng.on_bar(bar(12, "111", "114", "106", "112", tf=rz.TF.H4))
    eng.on_bar(bar(13, "110", "115", "106", "114", tf=rz.TF.H4),
               edge_contacts=(_ec("low", "L11", 11, "101",
                                  tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.ACTIVE
    eng.note_parent(("d1", "p"), lost=False)
    rid = eng.range_id
    eng.on_bar(bar(20, "114", "116", "113", "115.5", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.WAIT_PARENT
    # Контакт D1 05.01 00:00 UTC (96h) позже закрытия слома H4 idx=20
    # (04.01 12:00, 84h) и ровно на открытии слота a0=24 -> cutoff=96h.
    contact = rz.utc(1970, 1, 5, 0, 0)
    assert _contact(eng, contact, price="96") is True
    eps = (_b1_fvg_f1(t=21, extreme_idx=21, confirm_idx=20,
                      entry_idx=21),
           _b1_sweep("101", 24, "s1", t=25))
    proof = _sp(k=20, r=21, a0=24, t=25, fvg_id="f1", sweep_id="s1")
    # Отказ без доказательства в строгом режиме — без мутаций и без
    # расхода цели (в зеркале тот же инвариант, что и в основном B1).
    before = _deep_snap(eng)
    evs0 = eng.on_bos(bar(26, "114", "117.5", "113.5", "117",
                          tf=rz.TF.H4), "up",
                      D("116"), "tgt2", eps, atr_prev=D("2"))
    assert evs0 == []
    _assert_unchanged(eng, before)
    # Исправленный вызов с тем же proof: свежий свип -> опора и ID.
    evs1 = eng.on_bos(bar(26, "114", "117.5", "113.5", "117",
                          tf=rz.TF.H4), "up",
                      D("116"), "tgt2", eps, atr_prev=D("2"),
                      sweep_proof=proof)
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs1)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("101") and eng.low_idx == 24
    assert eng.dr_high is None
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets


def test_r3b1_bad_proof_rejected_then_same_target_passes():
    """B1.4: отказ по непригодному доказательству (a0 на слот раньше
    cutoff; k без факта подтверждения; строгий режим без proof) —
    пустой список событий и прежние состояние/версия/снимок/ID/причина/
    контакт родителя/цикл/набор целей. Исправленный вызов с той же
    целью tgt2 проходит и даёт новый непустой ID."""
    eng = _wait_parent_h4_strict()
    assert _contact(eng, _CONTACT_B1) is True
    before = _deep_snap(eng)
    eps = _b1_recovery_eps()
    # (1) a0=23 открывается 04.01 20:00 (92h) — на слот раньше cutoff
    # (96h = max(закрытие слома, доступность контакта родителя)).
    early = _b1_recovery_proof(a0=23)
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                     atr_prev=D("2"), sweep_proof=early)
    assert evs == []
    _assert_unchanged(eng, before)
    # (2) k=21 без факта подтверждения FVG (confirm_idx=22), ID те же.
    bad_k = _b1_recovery_proof(k=21, r=22)
    evs2 = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                      atr_prev=D("2"), sweep_proof=bad_k)
    assert evs2 == []
    _assert_unchanged(eng, before)
    # (3) строгий режим без доказательства — отказ до мутаций.
    evs3 = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                      atr_prev=D("2"))
    assert evs3 == []
    _assert_unchanged(eng, before)
    # Контакт родителя, цикл и набор целей после всех отказов сохранены.
    assert eng._parent_contact_done
    assert eng.parent_contact_utc == _CONTACT_B1
    assert eng._cycle_count == 1 and eng._cycle_dir == "up"
    assert "tgt2" not in eng._consumed_targets
    # Исправленный вызов с той же целью tgt2 проходит.
    evs5 = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                      atr_prev=D("2"), sweep_proof=_b1_recovery_proof())
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs5)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.range_id != before["range_id"]
    assert eng.dr_high == D("99") and eng.high_idx == 24
    assert "tgt2" in eng._consumed_targets


def test_r3b1_proof_bound_to_specific_sweep_pair_orders():
    """B1.3: доказательство для s1 не допускает s2 (вместо any по
    свежим): в расширенном WAIT_PARENT с парой свипов выбирается только
    доказанный s1 в обоих порядках — ID, экстремум и состояние
    проверяются, включая ветвь WAIT_PIVOT."""
    for order in (("s1", "s2"), ("s2", "s1")):
        s1 = _b1_sweep("99", 24, "s1")
        s2 = _b1_sweep("101", 25, "s2")
        eps = tuple({"s1": s1, "s2": s2}[o] for o in order)
        proof = rz.range_engine.SweepProof(fvg_id="", sweep_id="s1",
                                           k=-1, r=23, a0=24, t=25)
        eng = _wait_parent_h4()              # расширенный режим
        assert _contact(eng, _CONTACT_B1) is True
        evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                         atr_prev=D("2"), sweep_proof=proof)
        assert eng.state is rz.RangeState.PENDING_STRETCH, order
        assert eng._pending_anchor is None, order
        assert eng.dr_high == D("99") and eng.high_idx == 24, order
        assert eng.dr_low is None, order
        assert any(e.kind == "ANCHOR" and e.detail == "sweep"
                   for e in evs), order
        assert eng.range_id and len(eng.range_id) == 64, order
        # WAIT_PIVOT: доказанный свип с экстремумом 25 сам требует
        # правых баров и остаётся выбранным при паре.
        s1b = _b1_sweep("99", 25, "s1")
        s2b = _b1_sweep("101", 24, "s2")
        epsb = tuple({"s1": s1b, "s2": s2b}[o] for o in order)
        eng2 = _wait_parent_h4()
        assert _contact(eng2, _CONTACT_B1) is True
        evs2 = eng2.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                           epsb, atr_prev=D("2"), sweep_proof=proof)
        assert eng2.state is rz.RangeState.WAIT_PIVOT, order
        assert eng2._pending_anchor is not None, order
        assert eng2._pending_anchor.object_id == "s1", order
        assert eng2._pending_anchor.extreme_idx == 25, order
        assert eng2._pending_anchor.extreme_price == D("99"), order
        assert eng2.range_id and len(eng2.range_id) == 64, order
        assert eng2.dr_high is None, order


def test_r3b1_cycle_two_targets_keeps_proven_sweep_and_new_id():
    """B1.2: cycle_bos_count=2 в WAIT_PARENT — первый BOS tgt2 только
    засчитывает разную цель (без мутации ожидания и ID), второй tgt3
    подтверждает цикл, и тот же доказанный свип даёт опору и новый
    непустой ID."""
    eng = _wait_parent_h4_strict(_b1_cfg(cycle_bos_count=2))
    rid = eng.range_id
    assert _contact(eng, _CONTACT_B1) is True
    eps = _b1_recovery_eps()
    proof = _b1_recovery_proof()
    evs1 = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                      atr_prev=D("2"), sweep_proof=proof)
    assert evs1 == []
    assert eng.state is rz.RangeState.WAIT_PARENT
    assert eng.range_id == rid
    assert "tgt2" in eng._consumed_targets
    assert "tgt3" not in eng._consumed_targets
    # Вторая разная цель подтверждает цикл: тот же свип -> опора и ID.
    evs2 = eng.on_bos(_down_bos_h4(27), "down", D("92"), "tgt3", eps,
                      atr_prev=D("2"), sweep_proof=proof)
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs2)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.range_id != rid
    assert eng.dr_high == D("99") and eng.high_idx == 24
    assert "tgt2" in eng._consumed_targets
    assert "tgt3" in eng._consumed_targets


def test_r3b2_strict_requires_nonempty_matching_ids():
    """B2.2 (наблюдение A3): строгий режим требует непустых
    совпадающих fvg_id и sweep_id — пустой sweep_id больше не принимается.
    Вне WAIT_PARENT отказ сохраняет семантику обычного no_anchor:
    событие, PENDING_STRETCH, пустой ID, потреблённая цель."""
    cfg = _b1_cfg()
    # Пустой sweep_id: k=5 согласован с confirm_idx=5, чтобы до правки
    # проходила вся прочая часть цепочки и отказ был именно из-за ID.
    eng = engine(cfg)
    evs = _bos(eng, eps=(_fvg_ep(), _sweep_ep()),
               sweep_proof=_sp(sweep_id=""))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id == ""
    assert "tgt1" in eng._consumed_targets
    # Пустой fvg_id — отказ.
    eng2 = engine(cfg)
    evs2 = _bos(eng2, eps=(_fvg_ep(), _sweep_ep()),
                sweep_proof=_sp(fvg_id=""))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs2)
    # Чужой sweep_id / чужой fvg_id — отказ.
    eng3 = engine(cfg)
    _bos(eng3, eps=(_fvg_ep(), _sweep_ep()),
         sweep_proof=_sp(sweep_id="sX"))
    assert eng3.dr_low is None
    eng4 = engine(cfg)
    _bos(eng4, eps=(_fvg_ep(), _sweep_ep()),
         sweep_proof=_sp(fvg_id="nope"))
    assert eng4.dr_low is None


def test_r3b2_future_fvg_same_id_order_independent():
    """B2.3 (наблюдение A3): при b=10 выбор не зависит от порядка
    эпизодов и от будущих эпизодов того же FVG: исходный набор,
    перестановка, будущий f1 (t=12, extreme_idx=11) в начале и в конце
    и повтор одного FVG дают одинаковые события, снимок, выбор и ID.
    Доступно только будущее доказательство — отказ."""
    cfg = _b1_cfg()
    base = (_fvg_ep(), _sweep_ep())
    future = _fvg_ep(t=12, extreme_idx=11)
    runs = (
        base,
        (_sweep_ep(), _fvg_ep()),
        (future, _fvg_ep(), _sweep_ep()),
        (_fvg_ep(), _sweep_ep(), future),
        (_fvg_ep(), _fvg_ep(), _sweep_ep()),
    )
    results = []
    for eps in runs:
        eng = engine(cfg)
        evs = _bos(eng, eps=eps, sweep_proof=_sp())
        results.append((
            [(e.kind, e.idx, e.detail, e.range_id) for e in evs],
            eng.state, eng.dr_low, eng.dr_high, eng.low_idx, eng.high_idx,
            eng.range_id, eng.version, _deep_snap(eng),
        ))
    assert all(r == results[0] for r in results), results
    # Выбран свип s1 (extreme 7): LONG-граница 93/7, ID непуст.
    assert results[0][1] is rz.RangeState.PENDING_STRETCH
    assert results[0][2] == D("93") and results[0][4] == 7
    assert results[0][6] and len(results[0][6]) == 64
    # Доступно только будущее доказательство (t=12 > b=10) — отказ.
    engf = engine(cfg)
    evsf = _bos(engf, eps=(future, _sweep_ep()), sweep_proof=_sp())
    assert engf.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evsf)


def test_r3b2_k_confirms_fvg_not_return_time():
    """B2.1: k подтверждает FVG отдельным фактом confirm_idx и не
    приравнивается к t эпизода (закрытие эпизода возврата): цепочка с
    k=5 при t=7 проходит; неверный k при тех же ID — отказ. a0 не
    выводится из экстремума: a0=6 < extreme_idx=7 проходит."""
    cfg = _b1_cfg()
    fvg = _fvg_ep(t=7)              # возврат на 7, подтверждение k=5
    eng = engine(cfg)
    evs = _bos(eng, eps=(fvg, _sweep_ep()), sweep_proof=_sp())
    assert eng.dr_low == D("93") and eng.low_idx == 7
    assert any(e.kind == "ANCHOR" for e in evs)
    # Неверный k при тех же ID (confirm_idx=5, передан 4).
    eng2 = engine(cfg)
    evs2 = _bos(eng2, eps=(fvg, _sweep_ep()), sweep_proof=_sp(k=4))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs2)


def test_r3b2_strict_boundaries_and_extreme_window():
    """B2.2: r=a0 — допустимая граница цепочки; k=r, t=b и экстремум
    вне окна [a0, t] — отказ при валидной прочей цепочке (итерация 2:
    для k=r и t=b синхронизированы факты — confirm_idx=6=k, entry=6=r и
    свип с t=10=b — проверяется именно нарушение границы)."""
    cfg = _b1_cfg()
    eng = engine(cfg)
    _bos(eng, eps=(_fvg_ep(), _sweep_ep()), sweep_proof=_sp(r=6, a0=6))
    assert eng.dr_low == D("93")
    eng2 = engine(cfg)
    _bos(eng2, eps=(_fvg_ep(confirm_idx=6), _sweep_ep()), sweep_proof=_sp(k=6))
    assert eng2.dr_low is None
    eng3 = engine(cfg)
    _bos(eng3, eps=(_fvg_ep(), _sweep_ep(t=10)), sweep_proof=_sp(t=10))
    assert eng3.dr_low is None
    # Экстремум свипа раньше a0.
    eng4 = engine(cfg)
    _bos(eng4, eps=(_fvg_ep(), _sweep_ep(extreme_idx=5)),
         sweep_proof=_sp())
    assert eng4.dr_low is None
    # Экстремум свипа позже t.
    eng5 = engine(cfg)
    _bos(eng5, eps=(_fvg_ep(), _sweep_ep(extreme_idx=9)),
         sweep_proof=_sp())
    assert eng5.dr_low is None


def test_r3b2_known_unsuitable_test_still_blocks_fallback():
    """B2.3: известный неподходящий тест до b включительно продолжает
    запрещать запасную ветвь даже с валидным NoRebalanceProof; при полном
    отсутствии известных опор запасное основание работает и в строгом
    режиме (право на fallback не отключается)."""
    cfg = _b1_cfg(no_rebalance_fallback="first_fvg")
    # Положительный контроль: пустой known + proof -> first_fvg.
    engp = engine(cfg)
    _bos(engp, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
    assert engp.dr_low == D("97") and engp.low_idx == 6
    assert engp.dr_high == D("110") and engp.high_idx == 10
    # Известный неподходящий тест (contact, t=9 <= b) блокирует.
    eng = engine(cfg)
    unsuitable = (rz.AnchorEpisode(t=9, extreme_idx=8,
                                   extreme_price=D("95"), kind="contact",
                                   fill=D("0.5"), object_id="c1"),)
    evs = _bos(eng, eps=unsuitable, proof=_nr(8, 6, _FVG_CANDLES))
    assert eng.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


# --------------------- Повторная сдача B · итерация 2 (AUDIT B, B2)

def _b21_recovery_case(t_fvg, extreme, r, *, confirm=22, k=22, a0=24,
                       t=25):
    """Независимый запуск строгого H4-восстановления AUDIT B2.1.

    Свежая связка `_wait_parent_h4_strict()` (история 5..9, BOS вверх 10,
    активация 13, слом 20 -> WAIT_PARENT), контакт D1 05.01 00:00 UTC
    (96h) и BOS вниз 26 (tgt2, ATR=2); свип s1 (t=25, extreme=24, цена
    99) и FVG f1 с заданными временами; proof k/r/a0/t. Возвращает
    (anchor, evs, eng, before) — снимок `_deep_snap` снят до вызова."""
    eng = _wait_parent_h4_strict()
    assert _contact(eng, _CONTACT_B1) is True
    before = _deep_snap(eng)
    f1 = _b1_fvg_f1(t=t_fvg, extreme_idx=extreme, confirm_idx=confirm)
    eps = (f1, _b1_sweep("99", 24, "s1"))
    proof = _sp(k=k, r=r, a0=a0, t=t, fvg_id="f1", sweep_id="s1")
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                     atr_prev=D("2"), sweep_proof=proof)
    anchor = any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs)
    return anchor, evs, eng, before


def test_r3b2_iter2_strict_entry_time_table():
    """B2.1 (строгий WAIT_PARENT, таблица AUDIT B2.1): опора принимается
    только если вход теста `r` доказан конкретным завершённым
    FVG-эпизодом — цепочка `k < r <= extreme_idx_fvg <= t_fvg <= b` плюс
    совпадение подтверждения (`confirm_idx = k`) и входа (`entry_idx = r`)
    с одним эпизодом; незаданные индексы обязательных фактов
    (k = confirm = -1) не доказывают известное время.

    Изменяется ровно одно поле за запуск: только `r` (23 -> 24), только
    t/extreme FVG, только `confirm_idx` при том же proof k=22. Каждый
    отрицательный случай закрыт положительным контролем (t=23,
    extreme=23, r=23); каждый отказ — без мутаций состояния и без
    расхода цели tgt2."""
    fails = []

    def check(label, expect, t_fvg, extreme, r, **kw):
        anchor, evs, eng, before = _b21_recovery_case(
            t_fvg, extreme, r, **kw)
        got = [(e.kind, e.detail) for e in evs]
        if anchor != expect:
            fails.append(f"{label}: ожидался anchor={expect}, получен "
                         f"anchor={anchor}, events={got}")
        if not expect:
            try:
                _assert_unchanged(eng, before)
            except AssertionError:
                fails.append(f"{label}: отклонённый BOS изменил состояние")
            if "tgt2" in eng._consumed_targets:
                fails.append(f"{label}: цель tgt2 потреблена при отказе")

    # Положительный контроль аудита (допустимый случай).
    check("контроль t=23/ext=23/r=23", True, 23, 23, 23)
    # Только r: 23 -> 24 — возврат FVG завершён до входа.
    check("r=24 при extreme=23", False, 23, 23, 24)
    check("контроль после r=24", True, 23, 23, 23)
    # Возврат FVG (t=19) раньше подтверждения k=22 и входа r=23.
    check("t=19/ext=18 при r=23", False, 19, 18, 23)
    check("контроль после t=19", True, 23, 23, 23)
    # Экстремум FVG позже его возврата и позже BOS b=26.
    check("t=24/ext=29 при r=23", False, 24, 29, 23)
    check("контроль после ext=29", True, 23, 23, 23)
    # Будущий возврат FVG (t > b) — отказ и до правки (контроль).
    check("t=28/ext=27 (t > b)", False, 28, 27, 23)
    check("контроль после t=28", True, 23, 23, 23)
    # k = confirm = -1: значение по умолчанию не доказывает известное
    # время подтверждения (строка t=24/ext=23/r=23 аудита).
    check("k=confirm=-1 при t=24/ext=23/r=23", False, 24, 23, 23,
          k=-1, confirm=-1)
    check("контроль после k=-1", True, 23, 23, 23)
    # Только confirm_idx: 22 -> 21 при том же proof k=22.
    check("confirm=21 при k=22", False, 23, 23, 23, confirm=21)
    check("контроль после confirm=21", True, 23, 23, 23)
    assert not fails, "\n" + "\n".join(fails)


def _seek_fvg(**kw):
    """FVG f1 для SEEK-репро B2.1: подтверждение k=5, вход entry=6,
    t=6, extreme=6 (хронология 5 < 6 <= 6 <= 6)."""
    base = dict(t=6, extreme_idx=6, extreme_price=D("95"), kind="fvg",
                fill=D("0.5"), object_id="f1", confirm_idx=5,
                entry_idx=6)
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _seek_fvg_other(**kw):
    """Второй эпизод того же объекта f1 (другой вход): подтверждение
    k=5, вход entry=7, t=9, extreme=9 — второй тест того же FVG."""
    base = dict(t=9, extreme_idx=9, extreme_price=D("95"), kind="fvg",
                fill=D("0.5"), object_id="f1", confirm_idx=5,
                entry_idx=7)
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _seek_case(r, eps):
    """Один запуск обычного SEEK (b=10) со строгим proof k=5, a0=7, t=8."""
    eng = engine(_b1_cfg())
    evs = _bos(eng, eps=eps, sweep_proof=_sp(k=5, r=r, a0=7, t=8))
    anchor = any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs)
    no_anchor = any("no_anchor" in (e.detail or "") for e in evs)
    return anchor, no_anchor, eng.dr_low


def test_r3b2_iter2_seek_entry_binding_and_orders():
    """B2.1 (обычный SEEK, b=10): и r=6, и r=7 арифметически в окне
    (r <= a0=7), но доказательством служит только эпизод с entry=6 —
    единственный эпизод к r=7 уже завершён.

    Факты с одним эпизодом f1: r=6 проходит, r=7 отказ (no_anchor, без
    запасной ветви: known не пуст). Факты с двумя эпизодами одного
    объекта (входы 6 и 7 при одном k=5): проходит любой полностью
    подходящий эпизод, порядок подачи не важен; t_fvg=9 > a0=7
    допустим — `t_fvg <= a0` не требуется. Только эпизод с entry=7 не
    доказывает r=6 (чужой эпизод того же объекта). Будущий эпизод
    (t=12 > b) не участвует."""
    fails = []
    f1 = _seek_fvg()
    f1b = _seek_fvg_other()
    s1 = _sweep_ep()
    future = _seek_fvg(t=12, extreme_idx=11)

    def check(label, expect, r, eps):
        anchor, no_anchor, dr_low = _seek_case(r, eps)
        if anchor != expect:
            fails.append(f"{label}: anchor={anchor}, ожидался {expect}, "
                         f"dr_low={dr_low}")
        if not expect:
            if not no_anchor:
                fails.append(f"{label}: нет события no_anchor")
            if dr_low is not None:
                fails.append(f"{label}: запасная ветвь дала границу {dr_low}")

    # Один эпизод в фактах: доказуем только r=6.
    check("один эпизод, r=6", True, 6, (f1, s1))
    check("один эпизод, r=7 (только r)", False, 7, (f1, s1))
    check("перестановка (s1, f1), r=6", True, 6, (s1, f1))
    check("перестановка (s1, f1), r=7", False, 7, (s1, f1))
    # Два входа в один FVG при одном k: факты содержат оба.
    for i, eps in enumerate(((f1, f1b, s1), (s1, f1b, f1),
                             (f1b, s1, f1))):
        check(f"два входа, порядок {i}, r=6", True, 6, eps)
        check(f"два входа, порядок {i}, r=7", True, 7, eps)
    # Только эпизод с другим входом того же объекта: r=6 не доказан.
    check("только эпизод с entry=7, r=6", False, 6, (f1b, s1))
    # Будущий эпизод того же объекта не участвует.
    check("будущий эпизод, r=6", False, 6, (future, s1))
    assert not fails, "\n" + "\n".join(fails)


def test_r3b2_iter2_strict_no_proof_then_same_target():
    """B2.1: отказ без proof в WAIT_PARENT до любых мутаций (состояние,
    версия, снимок, ID, цель) и успешный повтор с той же целью tgt2."""
    eng = _wait_parent_h4_strict()
    assert _contact(eng, _CONTACT_B1) is True
    before = _deep_snap(eng)
    eps = _b1_recovery_eps()
    evs0 = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                      atr_prev=D("2"))
    assert evs0 == []
    _assert_unchanged(eng, before)
    assert "tgt2" not in eng._consumed_targets
    evs1 = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                      atr_prev=D("2"), sweep_proof=_b1_recovery_proof())
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs1)
    assert eng.range_id and eng.range_id != before["range_id"]
    assert "tgt2" in eng._consumed_targets


def _b22_fvg(**kw):
    """FVG f1 для прямого примера B2.2 (без proof): t=5, extreme=4,
    entry=4 — вход на баре экстремума; подтверждение передаётся
    явно (confirm_idx) и должно быть раньше входа."""
    base = dict(t=5, extreme_idx=4, extreme_price=D("95"), kind="fvg",
                fill=D("0.5"), object_id="f1", entry_idx=4)
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _b22_fvg2(**kw):
    """FVG f2 для прямого примера B2.2: t=8, extreme=7, entry=7,
    цена 88."""
    base = dict(t=8, extreme_idx=7, extreme_price=D("88"), kind="fvg",
                fill=D("0.5"), object_id="f2", entry_idx=7)
    base.update(kw)
    return rz.AnchorEpisode(**base)


def _b22_flow(eps, cfg=None):
    """`to_active` с явным набором эпизодов (B2.2): BOS 10 -> бары
    11..13; возвращает (eng, bos_evs). cfg — политика (по умолчанию CFG)."""
    eng = engine(cfg if cfg is not None else CFG)
    _hist(eng, range(5, 10))
    bos_evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up",
                         D("108"), "tgt1", eps, atr_prev=D("2"),
                         left_low_id="L4", left_high_id="H11",
                         edge_contacts=(_ec("low", "L4", 4, "95"),))
    eng.on_bar(bar(11, "109", "112", "95", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    eng.on_bar(bar(12, "111", "111", "106", "111"))
    eng.on_bar(bar(13, "110", "111", "95", "111"))
    return eng, bos_evs


def test_r3b2_iter2_direct_fvg_confirm_before_test():
    """B2.2 (прямой FVG в базовом режиме до ACTIVE): при явном
    `confirm_idx` объект должен быть известен до теста.

    Одиночный пример аудита: confirm_idx=14 при b=10 — подтверждение
    позже возврата (t=5) и позже BOS — опорой не становится, диапазон
    не активируется. Контроль confirm_idx=3 и старый интерфейс без
    confirm_idx дают законный ACTIVE [95, 112]. Пример повторён в обоих
    порядках с неподходящим эпизодом contact (не кандидат)."""
    fails = []
    lone = rz.AnchorEpisode(t=9, extreme_idx=8, extreme_price=D("96"),
                            kind="contact", fill=D("0.5"), object_id="c1")

    def run(label, eps, expect_anchor):
        eng, bos_evs = _b22_flow(eps)
        anchor = any(e.kind == "ANCHOR" for e in bos_evs)
        active = eng.state is rz.RangeState.ACTIVE
        if expect_anchor:
            if not (anchor and active and eng.dr_low == D("95")
                    and eng.low_idx == 4 and eng.dr_high == D("112")):
                fails.append(f"{label}: anchor={anchor}, state={eng.state}, "
                             f"low={eng.dr_low}/{eng.low_idx}, "
                             f"high={eng.dr_high}")
        else:
            if anchor:
                fails.append(f"{label}: ANCHOR при неизвестном "
                             f"подтверждении, events="
                             f"{[(e.kind, e.detail) for e in bos_evs]}")
            if active:
                fails.append(f"{label}: диапазон активировался без "
                             f"известного FVG")
            if eng.low_idx == 4:
                # Граница на экстремуме отклонённого эпизода (95/4)
                # появляется только вместе с ANCHOR; провизорная
                # граница бара 13 (low=95, idx=13) — не опора.
                fails.append(f"{label}: граница {eng.dr_low}/"
                             f"{eng.low_idx} взята из отклонённого "
                             f"FVG")

    unknown = _b22_fvg(confirm_idx=14)
    known = _b22_fvg(confirm_idx=3)
    # Одиночный пример аудита в обоих порядках с неподходящим эпизодом.
    run("confirm=14 (одиночный)", (unknown,), False)
    run("confirm=14 + contact", (unknown, lone), False)
    run("contact + confirm=14", (lone, unknown), False)
    # Положительные контроли: подтверждение до теста и старый интерфейс.
    run("confirm=3 (контроль)", (known,), True)
    run("без confirm_idx (старый интерфейс)", EPISODES, True)
    assert not fails, "\n" + "\n".join(fails)


def test_r3b2_iter2_pair_orders_pick_known_fvg():
    """B2.2 (парный пример аудита): при совместной подаче f1 (k=3, t=5,
    extreme=4, 95) и f2 (k=14, t=8, extreme=7, 88) движок в обоих
    порядках выбирает 95/4 — f2 с подтверждением после теста и после
    BOS исключается до ранжирования. Контроль: когда оба подтверждения
    известны до тестов, выбор остаётся за более поздним возвратом f2
    (88/7) — теряется только невозможный кандидат."""
    fails = []
    f1 = _b22_fvg(confirm_idx=3)
    f2 = _b22_fvg2(confirm_idx=14)
    for i, eps in enumerate(((f1, f2), (f2, f1))):
        eng, bos_evs = _b22_flow(eps)
        anchor = any(e.kind == "ANCHOR" for e in bos_evs)
        if not (anchor and eng.dr_low == D("95") and eng.low_idx == 4
                and eng.state is rz.RangeState.ACTIVE):
            fails.append(f"порядок {i}: anchor={anchor}, state={eng.state}, "
                         f"low={eng.dr_low}/{eng.low_idx}")
    eng, _ = _b22_flow((f1, _b22_fvg2(confirm_idx=6)))
    if not (eng.dr_low == D("88") and eng.low_idx == 7):
        fails.append(f"контроль (оба известны): low={eng.dr_low}/"
                     f"{eng.low_idx}")
    assert not fails, "\n" + "\n".join(fails)


# ------------- Повторная сдача B · итерация 3 (AUDIT_B_ITER2: B2.2a, B2.2b)

def test_r3b2_iter3_direct_fvg_time_table():
    """B2.2a (таблица AUDIT_B_ITER2, t=5, b=10, `_b22_flow`): хронология
    известных событий самостоятельного FVG в `sweep_or_fvg` проверяется
    независимо от наличия `confirm_idx` (до ранжирования): всегда
    0 <= extreme_idx <= t < b; при заданном `entry_idx` — 0 <= entry_idx
    <= extreme_idx; при заданном `confirm_idx` — неотрицателен и строго
    раньше входа, а без входа — раньше экстремума. None не подменяется
    выдуманным значением: старые вызовы без обоих необязательных полей
    сохранены. Непригодный известный тест не открывает fallback:
    диапазон не активируется и ID не создаётся."""
    fails = []

    def run(label, eps, expect):
        eng, bos_evs = _b22_flow(eps)
        anchor = any(e.kind == "ANCHOR" for e in bos_evs)
        active = eng.state is rz.RangeState.ACTIVE
        if expect:
            if not (anchor and active and eng.dr_low == D("95")
                    and eng.low_idx == 4 and eng.dr_high == D("112")
                    and eng.range_id):
                fails.append(f"{label}: ожидался допустимый ACTIVE "
                             f"[95, 112], anchor={anchor}, state={eng.state}, "
                             f"low={eng.dr_low}/{eng.low_idx}, "
                             f"high={eng.dr_high}")
        else:
            if anchor:
                fails.append(f"{label}: ANCHOR у отклонённого кандидата, "
                             f"events={[(e.kind, e.detail) for e in bos_evs]}")
            if eng.range_id:
                fails.append(f"{label}: создан ID {eng.range_id[:8]} "
                             f"(state={eng.state})")
            if active:
                fails.append(f"{label}: ACTIVE без допустимого FVG")
            if eng.low_idx == 4:
                fails.append(f"{label}: граница взята из отклонённого FVG")

    # Допустимые контроли (подтверждение/вход согласованы при t=5).
    run("контроль confirm=3, entry=4, extreme=4",
        (_b22_fvg(confirm_idx=3, entry_idx=4),), True)
    # Прошлый пример итерации 2 (confirm=14) остаётся отклонённым.
    run("confirm=14, entry=4, extreme=4",
        (_b22_fvg(confirm_idx=14, entry_idx=4),), False)
    # Старый вызов без обоих необязательных полей — прежнее поведение.
    run("старый вызов: confirm=None, entry=None, extreme=4",
        (_b22_fvg(confirm_idx=None, entry_idx=None),), True)
    run("confirm=None, entry=4, extreme=4 (времена согласованы)",
        (_b22_fvg(confirm_idx=None, entry_idx=4),), True)
    # B2.2a: без confirm_idx известные времена всё равно проверяются.
    run("confirm=None, entry=14, extreme=4 (AUDIT_B_ITER2)",
        (_b22_fvg(confirm_idx=None, entry_idx=14),), False)
    run("confirm=None, entry=5, extreme=4",
        (_b22_fvg(confirm_idx=None, entry_idx=5),), False)
    run("confirm=None, entry=-1, extreme=4",
        (_b22_fvg(confirm_idx=None, entry_idx=-1),), False)
    run("confirm=None, entry=None, extreme=14 (экстремум после возврата)",
        (_b22_fvg(confirm_idx=None, entry_idx=None, extreme_idx=14),), False)
    # Контроль после отрицательных строк — прежний допуск сохранён.
    run("контроль после отказов: confirm=3, entry=4",
        (_b22_fvg(confirm_idx=3, entry_idx=4),), True)
    assert not fails, "\n" + "\n".join(fails)


def test_r3b2_iter3_direct_fvg_matrix_75():
    """B2.2a (матрица 75 сочетаний AUDIT_B_ITER2, t=5, b=10):
    confirm_idx {None,-1,3,4,14} x entry_idx {None,-1,4,5,14} x
    extreme_idx {4,6,14}. Допустимо только extreme=4 (<= t=5), entry
    None или 4 (0..extreme), confirm None или 3 (< входа/экстремума):
    4 сочетания из 75 дают ANCHOR и ACTIVE [95, 112]. Остальные 71 не
    порождают ни ANCHOR, ни ID (WAIT_PIVOT/PENDING с ID), ни ACTIVE."""
    fails = []
    accepted = []
    for c in (None, -1, 3, 4, 14):
        for e in (None, -1, 4, 5, 14):
            for x in (4, 6, 14):
                valid = x == 4 and e in (None, 4) and c in (None, 3)
                eng, bos_evs = _b22_flow(
                    (_b22_fvg(confirm_idx=c, entry_idx=e, extreme_idx=x),))
                anchor = any(ev.kind == "ANCHOR" for ev in bos_evs)
                if valid:
                    accepted.append((c, e, x))
                    if not (anchor and eng.state is rz.RangeState.ACTIVE
                            and eng.dr_low == D("95") and eng.low_idx == 4
                            and eng.dr_high == D("112") and eng.range_id):
                        fails.append(
                            f"допустимое ({c},{e},{x}): anchor={anchor}, "
                            f"state={eng.state}, low={eng.dr_low}/"
                            f"{eng.low_idx}, high={eng.dr_high}")
                else:
                    bad = []
                    if anchor:
                        bad.append("ANCHOR")
                    if eng.range_id:
                        bad.append(f"ID({eng.range_id[:8]})")
                    if eng.state is rz.RangeState.ACTIVE:
                        bad.append("ACTIVE")
                    if eng.state is rz.RangeState.WAIT_PIVOT:
                        bad.append("WAIT_PIVOT")
                    if eng.low_idx == 4:
                        bad.append("граница 95/4")
                    if bad:
                        fails.append(f"недопустимое ({c},{e},{x}): "
                                     f"{', '.join(bad)}")
    assert len(accepted) == 4, accepted
    assert not fails, f"{len(fails)} нарушений:\n" + "\n".join(fails)


def test_r3b2_iter3_pair_selectors_pick_valid_fvg():
    """B2.2a (парный пример AUDIT_B_ITER2): f1 (confirm=3, t=5,
    extreme=4, цена 95, strength=1) и f2 (confirm=None, entry=14, t=8,
    extreme=7, цена 88, strength=2) — невозможный f2 (вход позже
    экстремума) исключается до ранжирования в обоих порядках для всех
    штатных селекторов (last, extreme, strongest_first): выбирается
    допустимый f1 (95/4). Контроль: при корректной хронологии f2 (entry
    не задан) более поздний кандидат сохраняется и выбирается при всех
    трёх селекторах (88/7)."""
    fails = []
    for sel in ("last", "extreme", "strongest_first"):
        cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector=sel)
        f1 = _b22_fvg(confirm_idx=3, strength=D("1"))
        bad2 = _b22_fvg2(confirm_idx=None, entry_idx=14, strength=D("2"))
        for order, eps in (("f1,f2", (f1, bad2)), ("f2,f1", (bad2, f1))):
            eng, bos_evs = _b22_flow(eps, cfg=cfg)
            anchor = any(e.kind == "ANCHOR" for e in bos_evs)
            if not (anchor and eng.dr_low == D("95") and eng.low_idx == 4
                    and eng.state is rz.RangeState.ACTIVE):
                fails.append(f"{sel}/{order}: anchor={anchor}, "
                             f"state={eng.state}, low={eng.dr_low}/"
                             f"{eng.low_idx}")
        ok2 = _b22_fvg2(confirm_idx=None, entry_idx=None, strength=D("2"))
        for order, eps in (("f1,f2", (f1, ok2)), ("f2,f1", (ok2, f1))):
            eng, _ = _b22_flow(eps, cfg=cfg)
            if not (eng.dr_low == D("88") and eng.low_idx == 7):
                fails.append(f"{sel}/{order} контроль (f2 допустим): "
                             f"low={eng.dr_low}/{eng.low_idx}")
    assert not fails, "\n" + "\n".join(fails)


def _iter3_standalone_case(proof, eps=None, *, strict=False):
    """Независимый запуск восстановления WAIT_PARENT H4 вниз (B2.2b):
    `_wait_parent_h4()` (расширенный) или `_wait_parent_h4_strict()`,
    контакт D1 05.01 00:00 UTC, BOS вниз 26 за 92 (ATR=2, цель tgt2);
    по умолчанию один самостоятельный свип s1 (t=25, extreme=24, цена
    99), эпизодов FVG нет. Возвращает (eng, evs, before)."""
    eng = _wait_parent_h4_strict() if strict else _wait_parent_h4()
    assert _contact(eng, _CONTACT_B1) is True
    before = _deep_snap(eng)
    eps = tuple(eps) if eps is not None else (_b1_sweep("99", 24, "s1"),)
    kw = {} if proof is None else {"sweep_proof": proof}
    evs = eng.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", eps,
                     atr_prev=D("2"), **kw)
    return eng, evs, before


def test_r3b2_iter3_standalone_sweep_proof_options():
    """B2.2b (таблица AUDIT_B_ITER2, H4 вниз, расширенный WAIT_PARENT):
    самостоятельный свип без связи с FVG — proof(sweep_id, a0, t) с
    незаданными k=r=-1 допустим: k < r не требуется при незаданных k и r.
    Проверки сохранены: привязка к свипу (чужой ID — отказ), время
    возврата и экстремум, cutoff по UTC (a0=23 за слот до 96h — отказ
    без мутаций, a0=24 на cutoff — допуск), пригодность свипа и штатный
    селектор (конкурирующий s2 при proof для s1 — только s1). Связь с
    FVG при заданном fvg_id проверяется полностью; строгий
    sweep_after_test по-прежнему требует всю цепочку с FVG."""
    fails = []

    def expect_reject(label, proof, eps=None, *, strict=False):
        eng, evs, before = _iter3_standalone_case(proof, eps, strict=strict)
        if evs != []:
            fails.append(f"{label}: ожидался пустой список событий, "
                         f"получено {[(e.kind, e.detail) for e in evs]}")
        try:
            _assert_unchanged(eng, before)
        except AssertionError:
            fails.append(f"{label}: отклонённый BOS изменил состояние")
        if "tgt2" in eng._consumed_targets:
            fails.append(f"{label}: цель tgt2 потреблена при отказе")

    def expect_anchor(label, proof, eps=None):
        eng, evs, before = _iter3_standalone_case(proof, eps)
        if not any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs):
            fails.append(f"{label}: нет ANCHOR/sweep, events="
                         f"{[(e.kind, e.detail) for e in evs]}")
        if not (eng.range_id and len(eng.range_id) == 64
                and eng.range_id != before["range_id"]):
            fails.append(f"{label}: нет нового ID")
        if not (eng.dr_high == D("99") and eng.high_idx == 24):
            fails.append(f"{label}: граница {eng.dr_high}/{eng.high_idx}, "
                         f"ожидалось 99/24")
        if "tgt2" not in eng._consumed_targets:
            fails.append(f"{label}: цель tgt2 не потреблена")

    SP = rz.range_engine.SweepProof
    s1 = _b1_sweep("99", 24, "s1")
    # Контроль: прежний интерфейс без proof — свип как раньше.
    expect_anchor("без proof (прежний интерфейс)", None)
    # Таблица AUDIT_B_ITER2: sweep_id + a0 + t, k=r=-1.
    expect_reject("a0=23 за слот до cutoff",
                  SP(sweep_id="s1", a0=23, t=25))
    expect_anchor("a0=24 на cutoff",
                  SP(sweep_id="s1", a0=24, t=25))
    expect_anchor("тот же proof с r=23",
                  SP(sweep_id="s1", r=23, a0=24, t=25))
    # Чужой sweep_id — привязка к конкретному свипу сохранена.
    expect_reject("чужой sweep_id", SP(sweep_id="sX", a0=24, t=25))
    # Время возврата и экстремум свипа.
    expect_reject("t=25 при свипе t=24", SP(sweep_id="s1", a0=24, t=25),
                  (_b1_sweep("99", 24, "s1", t=24),))
    expect_reject("a0=25 позже экстремума 24",
                  SP(sweep_id="s1", a0=25, t=25))
    # Пригодность свипа: сломанный свип не опора даже с proof.
    expect_reject("сломанный свип s1", SP(sweep_id="s1", a0=24, t=25),
                  (rz.AnchorEpisode(t=25, extreme_idx=24,
                                    extreme_price=D("99"), kind="sweep",
                                    fill=D("0.5"), object_id="s1",
                                    broken=True),))
    # Конкурирующий s2 при proof для s1 — только s1 (оба порядка).
    for order in (("s1", "s2"), ("s2", "s1")):
        d = {"s1": s1, "s2": _b1_sweep("101", 25, "s2")}
        eps = tuple(d[o] for o in order)
        expect_anchor(f"пара {'/'.join(order)} с proof для s1",
                      SP(sweep_id="s1", a0=24, t=25), eps)
    # Связь с FVG указана — проверяется полностью (k=22, r=23, f1).
    linked = _sp(k=22, r=23, a0=24, t=25, fvg_id="f1", sweep_id="s1")
    expect_anchor("связь с FVG f1 полная (расширенный)", linked,
                  (_b1_fvg_f1(), s1))
    expect_reject("связь с FVG f1, но FVG нет в фактах", linked)
    expect_reject("связь с FVG f1, r=-1",
                  _sp(k=22, r=-1, a0=24, t=25, fvg_id="f1", sweep_id="s1"),
                  (_b1_fvg_f1(), s1))
    # Строгий sweep_after_test: FVG связи нет — отказ до мутаций.
    expect_reject("строгий: самостоятельный свип без FVG",
                  SP(sweep_id="s1", a0=24, t=25), strict=True)
    # Повтор после отказа на том же движке с той же целью tgt2.
    eng_r = _wait_parent_h4()
    assert _contact(eng_r, _CONTACT_B1) is True
    before_r = _deep_snap(eng_r)
    evs_r = eng_r.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", (s1,),
                         atr_prev=D("2"),
                         sweep_proof=SP(sweep_id="s1", a0=23, t=25))
    assert evs_r == []
    _assert_unchanged(eng_r, before_r)
    evs_r2 = eng_r.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2", (s1,),
                          atr_prev=D("2"),
                          sweep_proof=SP(sweep_id="s1", a0=24, t=25))
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs_r2)
    assert eng_r.dr_high == D("99") and eng_r.high_idx == 24
    assert eng_r.range_id and len(eng_r.range_id) == 64
    assert eng_r.range_id != before_r["range_id"]
    assert "tgt2" in eng_r._consumed_targets
    assert not fails, "\n" + "\n".join(fails)


def _wait_parent_h4_up():
    """Зеркало `_wait_parent_h4` (расширенный режим, H4 вверх):
    SHORT-диапазон [101, 115], слом вниз 10, активация 13, слом вверх 20
    -> WAIT_PARENT; контакт D1 05.01 00:00 UTC = 96h (закрытие слома
    84h)."""
    eng = engine(CFG, tf=rz.TF.H4)
    _hist(eng, range(5, 7), tf=rz.TF.H4)
    # C2.1: бар 7 согласован с опорой-свипом (extreme_idx=7, цена 115) и
    # контактом H7/115 (раньше история 5..9 имела максимум 110).
    eng.on_bar(bar(7, "102", "115", "101.5", "109", tf=rz.TF.H4))
    _hist(eng, range(8, 10), tf=rz.TF.H4)
    eng.on_bos(bar(10, "108", "108.5", "101", "102", tf=rz.TF.H4), "down",
               D("104"), "tgt1",
               (_fvg_ep(), _sweep_ep(extreme_price=D("115"))),
               atr_prev=D("2"), sweep_proof=_sp(),
               left_low_id="L11", left_high_id="H7",
               edge_contacts=(_ec("high", "H7", 7, "115", tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_high == D("115") and eng.high_idx == 7
    eng.on_bar(bar(11, "102", "115", "101", "103", tf=rz.TF.H4))
    eng.on_bar(bar(12, "111", "114", "106", "112", tf=rz.TF.H4))
    eng.on_bar(bar(13, "110", "115", "106", "114", tf=rz.TF.H4),
               edge_contacts=(_ec("low", "L11", 11, "101", tf=rz.TF.H4),))
    assert eng.state is rz.RangeState.ACTIVE
    eng.note_parent(("d1", "p"), lost=False)
    eng.on_bar(bar(20, "114", "116", "113", "115.5", tf=rz.TF.H4))
    assert eng.state is rz.RangeState.WAIT_PARENT
    return eng


def test_r3b2_iter3_mirror_standalone_sweep_proof():
    """B2.2b (зеркало, H4 вверх): самостоятельный свип s1 (t=25,
    extreme=24, цена 101) в расширенном WAIT_PARENT короткого
    H4-диапазона — отказ за слот до cutoff (a0=23) с неизменным
    `_deep_snap` и успешный повтор с той же целью tgt2 на cutoff
    (a0=24): ANCHOR/sweep, LONG-граница 101/24, новый ID, tgt2
    потреблена. Чужой ID и конкурирующий s2 при proof для s1 (оба
    порядка) — только s1. Контроль без proof — прежний интерфейс."""
    SP = rz.range_engine.SweepProof
    up = bar(26, "114", "117.5", "113.5", "117", tf=rz.TF.H4)
    s1 = _b1_sweep("101", 24, "s1")
    eng = _wait_parent_h4_up()
    rid = eng.range_id
    assert _contact(eng, _CONTACT_B1, price="96") is True
    before = _deep_snap(eng)
    evs0 = eng.on_bos(up, "up", D("116"), "tgt2", (s1,), atr_prev=D("2"),
                      sweep_proof=SP(sweep_id="s1", a0=23, t=25))
    assert evs0 == []
    _assert_unchanged(eng, before)
    assert "tgt2" not in eng._consumed_targets
    evs1 = eng.on_bos(up, "up", D("116"), "tgt2", (s1,), atr_prev=D("2"),
                      sweep_proof=SP(sweep_id="s1", a0=24, t=25))
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs1)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("101") and eng.low_idx == 24
    assert eng.dr_high is None
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.range_id != rid
    assert "tgt2" in eng._consumed_targets
    # Чужой sweep_id — отказ без мутаций.
    eng2 = _wait_parent_h4_up()
    assert _contact(eng2, _CONTACT_B1, price="96") is True
    before2 = _deep_snap(eng2)
    evs2 = eng2.on_bos(up, "up", D("116"), "tgt2", (s1,), atr_prev=D("2"),
                       sweep_proof=SP(sweep_id="sX", a0=24, t=25))
    assert evs2 == []
    _assert_unchanged(eng2, before2)
    # Конкурирующий s2 при proof для s1 — только s1 в обоих порядках.
    for order in (("s1", "s2"), ("s2", "s1")):
        d = {"s1": s1, "s2": _b1_sweep("103", 25, "s2")}
        eps = tuple(d[o] for o in order)
        eng3 = _wait_parent_h4_up()
        assert _contact(eng3, _CONTACT_B1, price="96") is True
        evs3 = eng3.on_bos(up, "up", D("116"), "tgt2", eps,
                           atr_prev=D("2"),
                           sweep_proof=SP(sweep_id="s1", a0=24, t=25))
        assert any(e.kind == "ANCHOR" and e.detail == "sweep"
                   for e in evs3), order
        assert eng3.dr_low == D("101") and eng3.low_idx == 24, order
    # Контроль: без proof — прежний интерфейс (допуск).
    eng4 = _wait_parent_h4_up()
    assert _contact(eng4, _CONTACT_B1, price="96") is True
    evs4 = eng4.on_bos(up, "up", D("116"), "tgt2", (s1,), atr_prev=D("2"))
    assert any(e.kind == "ANCHOR" and e.detail == "sweep" for e in evs4)
    assert eng4.dr_low == D("101") and eng4.low_idx == 24


# ------------- Повторная сдача C1 (AUDIT_B_ITER3 · Вход в C1, R3-03/R3-04)

_BAR10_LONG = bar(10, "102", "110", "101.5", "109")
_BAR10_SHORT = bar(10, "108", "108.5", "101", "102")


def _c1_snap(eng, bar_obj=_BAR10_LONG):
    """Публичные поля снимка C1: состояние/переход, версия, ID, границы,
    EQ, индексы и ссылки на края."""
    s = eng.snapshot(bar_obj)
    return (s["state"], s["transition"], s["version"], s["range_id"],
            s["dr_low"], s["dr_high"], s["eq"], s["low_idx"],
            s["high_idx"], s["left_low_id"], s["left_high_id"])


def test_r3c1_sweep_extreme_index_in_seek():
    """C1 (вход, индекс опоры самостоятельного свипа): до выбора опоры
    в обычном sweep_or_fvg свип с нарушением 0 <= extreme_idx <= t < b
    исключается — невозможный эпизод не создаёт ID (WAIT_PIVOT), не даёт
    ANCHOR/границ ни в одном режиме подтверждения и не открывает
    fallback. Контроль: допустимый extreme_idx < t и граница
    extreme_idx == t принимаются как прежде; строгий режим и
    восстановление WAIT_PARENT не затронуты."""
    fails = []

    def expect_reject(cfg, ext, label, proof=None):
        eng = engine(cfg)
        evs = _bos(eng, eps=(_sweep_ep(t=5, extreme_idx=ext,
                                       extreme_price=D("95")),),
                   proof=proof)
        kinds = [(e.kind, e.detail) for e in evs]
        snap = _c1_snap(eng)
        bad = []
        if any(k in ("ANCHOR", "WAIT_PIVOT") for k, _ in kinds):
            bad.append(f"events={kinds}")
        if eng.range_id:
            bad.append(f"ID={eng.range_id[:8]}")
        if snap[0] is not rz.RangeState.PENDING_STRETCH:
            bad.append(f"state={snap[0]}")
        if (snap[4], snap[5], snap[7], snap[8]) != (None, None, None, None):
            bad.append(f"bounds/idx={snap[4:6]}/{snap[7:9]}")
        if not any(k == "INTERNAL_SWEEP" and d == "no_anchor"
                   for k, d in kinds):
            bad.append(f"нет no_anchor: {kinds}")
        if bad:
            fails.append(f"{label}: " + "; ".join(bad))

    def expect_anchor(cfg, ext, label):
        eng = engine(cfg)
        evs = _bos(eng, eps=(_sweep_ep(t=5, extreme_idx=ext,
                                       extreme_price=D("95")),))
        snap = _c1_snap(eng)
        kinds = [(e.kind, e.detail) for e in evs]
        ok = (any(k == "ANCHOR" and d == "sweep" for k, d in kinds)
              and snap[0] is rz.RangeState.PENDING_STRETCH
              and snap[4] == D("95") and snap[7] == ext
              and len(eng.range_id) == 64
              and not any(k == "WAIT_PIVOT" for k, _ in kinds))
        if not ok:
            fails.append(f"{label}: state={snap[0]}, events={kinds}, "
                         f"low={snap[4]}/{snap[7]}, id={eng.range_id[:8]}")

    CFG_PIV = rz.RangeZoneConfig(tick_size=TICK)
    CFG_BOS = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    for name, cfg in (("both_pivots", CFG_PIV), ("on_bos", CFG_BOS)):
        expect_reject(cfg, 14, f"{name}: extreme_idx=14 (после t и b)")
        expect_reject(cfg, -1, f"{name}: extreme_idx=-1")
        expect_reject(cfg, 6, f"{name}: extreme_idx=6 > t=5")
        expect_anchor(cfg, 4, f"{name}: контроль extreme_idx=4")
        expect_anchor(cfg, 5, f"{name}: контроль extreme_idx=t=5")
    # Известный неподходящий свип не открывает fallback.
    expect_reject(CFG_PIV, 14, "fallback не открыт (first_fvg)",
                  proof=_nr(8, 6, _FVG_CANDLES))
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_sweep_extreme_index_bar6_fixture():
    """C1 (вход, фикстура AUDIT_B_ITER3): бары 4–9 с OHLC
    (102,110,101.5,109), минимум 95 на баре 6, свип t=5 с
    extreme_idx=6 (экстремум после завершения свипа) — отклоняется до
    выбора опоры: на BOS нет ANCHOR, ID пуст, активации на 13 нет.
    Положительные контроли: тот же свип t=5 с минимумом и контактом на
    баре 4 (extreme_idx=4) или на баре 5 (extreme_idx == t=5) дают
    ACTIVE на 13 с верными ссылками, индексами, ценами, EQ, версией 1
    и непустым ID."""
    fails = []

    def run_fixture(ext, min_on, low_id):
        eng = engine()
        for i in range(4, 10):
            lo = "95" if i == min_on else "101.5"
            eng.on_bar(bar(i, "102", "110", lo, "109"))
        evs = eng.on_bos(_BAR10_LONG, "up", D("108"), "tgt1",
                         (_sweep_ep(t=5, extreme_idx=ext,
                                    extreme_price=D("95")),),
                         atr_prev=D("2"), left_low_id=low_id,
                         left_high_id="H11",
                         edge_contacts=(_ec("low", low_id, ext, "95"),))
        bos_evs = [(e.kind, e.detail) for e in evs]
        bos_snap = _c1_snap(eng)
        eng.on_bar(bar(11, "109", "112", "95", "111"),
                   edge_contacts=(_ec("high", "H11", 11, "112"),))
        eng.on_bar(bar(12, "111", "111", "106", "111"))
        e13 = eng.on_bar(bar(13, "110", "111", "95", "111"))
        snap13 = _c1_snap(eng, bar(13, "110", "111", "95", "111"))
        return eng, bos_evs, bos_snap, e13, snap13

    eng, bos_evs, bos_snap, e13, snap13 = run_fixture(6, 6, "L6")
    if any(k in ("ANCHOR", "WAIT_PIVOT") for k, _ in bos_evs):
        fails.append(f"ext=6: на BOS {bos_evs}")
    if bos_snap[3] != "" or bos_snap[0] is not rz.RangeState.PENDING_STRETCH:
        fails.append(f"ext=6: на BOS state={bos_snap[0]}, "
                     f"id={bos_snap[3][:8]}")
    if snap13[0] is rz.RangeState.ACTIVE or any(
            e.kind == "CONTACT" for e in e13):
        fails.append(f"ext=6: активация на 13: state={snap13[0]}, "
                     f"events={[(e.kind, e.detail) for e in e13]}")
    for ext, low_id in ((4, "L4"), (5, "L5")):
        eng, bos_evs, bos_snap, e13, snap13 = run_fixture(ext, ext, low_id)
        if not any(k == "ANCHOR" for k, _ in bos_evs):
            fails.append(f"ext={ext}: нет ANCHOR на BOS: {bos_evs}")
        exp = (rz.RangeState.ACTIVE, rz.Interaction.CONTACT, 1,
               D("95"), D("112"), D("103.5"), ext, 11, low_id, "H11")
        if not (len(eng.range_id) == 64
                and snap13[0] == exp[0] and snap13[1] == exp[1]
                and snap13[2] == exp[2] and snap13[4:11] == exp[3:]
                and any(e.kind == "CONTACT" for e in e13)):
            fails.append(f"ext={ext}: снимок 13 {snap13}, "
                         f"events={[(e.kind, e.detail) for e in e13]}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_sweep_pair_selectors_skip_impossible():
    """C1 (вход, пара свипов): s1 (t=5, extreme_idx=4, цена 95, сила 1)
    и s2 (t=8, extreme_idx=14, цена 88, сила 2) — невозможный s2
    исключается до ранжирования во всех трёх селекторах и обоих
    порядках: выбирается s1, без WAIT_PIVOT. Контроль: при валидной
    паре (s2 с extreme_idx=6) селекторы выбирают s2 по своим правилам
    (поздний t / низкая цена / большая сила)."""
    fails = []
    s1 = rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                          kind="sweep", fill=D("0.5"), strength=D("1"),
                          object_id="s1")
    s2_bad = rz.AnchorEpisode(t=8, extreme_idx=14, extreme_price=D("88"),
                              kind="sweep", fill=D("0.5"),
                              strength=D("2"), object_id="s2")
    s2_ok = rz.AnchorEpisode(t=8, extreme_idx=6, extreme_price=D("88"),
                             kind="sweep", fill=D("0.5"),
                             strength=D("2"), object_id="s2")
    for sel in ("last", "extreme", "strongest_first"):
        cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector=sel)
        for order in ((s1, s2_bad), (s2_bad, s1)):
            eng = engine(cfg)
            evs = _bos(eng, eps=order)
            snap = _c1_snap(eng)
            kinds = [(e.kind, e.detail) for e in evs]
            ok = (any(k == "ANCHOR" and d == "sweep" for k, d in kinds)
                  and snap[0] is rz.RangeState.PENDING_STRETCH
                  and snap[4] == D("95") and snap[7] == 4
                  and not any(k == "WAIT_PIVOT" for k, _ in kinds)
                  and eng._pending_anchor is None and eng.range_id)
            if not ok:
                fails.append(f"{sel}: state={snap[0]}, "
                             f"low={snap[4]}/{snap[7]}, events={kinds}")
        for order in ((s1, s2_ok), (s2_ok, s1)):
            eng = engine(cfg)
            evs = _bos(eng, eps=order)
            snap = _c1_snap(eng)
            if not (snap[0] is rz.RangeState.PENDING_STRETCH
                    and snap[4] == D("88") and snap[7] == 6):
                fails.append(f"{sel} контроль (s2 валиден): "
                             f"state={snap[0]}, low={snap[4]}/{snap[7]}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_new_extreme_contact_updates_link_long():
    """C1 (ссылки на границы, LONG): подтверждение нового экстремума
    принимается через edge_contacts в момент доступности — заранее
    называть ID будущего объекта на BOS не требуется. Старт
    left_high_id = None / прежний H9 / заранее заданный H11: после
    действительного H11 на 11 (контакт на 11) и правых баров 12–13 все
    три дают ACTIVE на 13 с верными ссылками L4/H11, индексами 4/11,
    ценами 95/112, EQ 103.5, версией 1 и непустым ID. Без контакта H11
    (или без контакта неизменной стороны L4) активации нет; одних цен и
    строк ID недостаточно; устаревший старт H9 не остаётся в снимке."""
    fails = []
    for start in (None, "H9", "H11"):
        eng = engine()
        _hist(eng, range(5, 10))
        _bos(eng, eps=EPISODES, left_low="L4", left_high=start,
             contacts=(_ec("low", "L4", 4, "95"),))
        eng.on_bar(bar(11, "109", "112", "95", "111"),
                   edge_contacts=(_ec("high", "H11", 11, "112"),))
        snap11 = _c1_snap(eng)
        eng.on_bar(bar(12, "111", "111", "106", "111"))
        e13 = eng.on_bar(bar(13, "110", "111", "95", "111"))
        s = _c1_snap(eng)
        exp = (rz.RangeState.ACTIVE, rz.Interaction.CONTACT, 1,
               D("95"), D("112"), D("103.5"), 4, 11, "L4", "H11")
        if not (s[0] == exp[0] and s[1] == exp[1] and s[2] == exp[2]
                and s[4:11] == exp[3:] and len(eng.range_id) == 64
                and any(e.kind == "CONTACT" and e.detail == "active"
                        for e in e13)):
            fails.append(f"старт {start}: снимок 13 {s}, "
                         f"events={[(e.kind, e.detail) for e in e13]}")
        if snap11[9:11] != ("L4", "H11") \
                or snap11[0] is not rz.RangeState.PENDING_STRETCH:
            fails.append(f"старт {start}: снимок 11 links={snap11[9:11]}, "
                         f"state={snap11[0]}")
    # Без контакта H11 — активации нет, ссылка None (устаревший H9/H11
    # не публикуется).
    for start in (None, "H9", "H11"):
        eng = engine()
        _hist(eng, range(5, 10))
        _bos(eng, eps=EPISODES, left_low="L4", left_high=start,
             contacts=(_ec("low", "L4", 4, "95"),))
        eng.on_bar(bar(11, "109", "112", "95", "111"))
        eng.on_bar(bar(12, "111", "111", "106", "111"))
        e13 = eng.on_bar(bar(13, "110", "111", "95", "111"))
        s = _c1_snap(eng)
        if (s[0] is not rz.RangeState.PENDING_STRETCH
                or any(e.kind == "CONTACT" for e in e13)
                or s[10] is not None):
            fails.append(f"без контакта H11 (старт {start}): "
                         f"state={s[0]}, links={s[9:11]}, "
                         f"events={[(e.kind, e.detail) for e in e13]}")
    # Неизменная сторона L4 обязательна: без её контакта не ACTIVE.
    eng = engine()
    _hist(eng, range(5, 10))
    _bos(eng, eps=EPISODES, left_low="L4", left_high="H11")
    eng.on_bar(bar(11, "109", "112", "95", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    eng.on_bar(bar(12, "111", "111", "106", "111"))
    eng.on_bar(bar(13, "110", "111", "95", "111"))
    if eng.state is not rz.RangeState.PENDING_STRETCH \
            or eng._contact_missing != "low":
        fails.append(f"без контакта L4: state={eng.state}, "
                     f"missing={eng._contact_missing}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_new_extreme_contact_updates_link_short_mirror():
    """C1 (ссылки на границы, SHORT-зеркало): верх H4 фиксирован
    (контакт на BOS), низ растягивается; старт left_low_id = None /
    прежний L9 / заранее заданный L11 — после контакта L11 на 11 и
    правых баров 12–13 все три дают ACTIVE на 13 с верными ссылками
    L11/H4, индексами 11/4, ценами 101/115, EQ 108, версией 1 и
    непустым ID. Без контакта L11 — PENDING_STRETCH, ссылка None."""
    fails = []
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("115"),
                           kind="fvg", fill=D("0.3")),)
    for start in (None, "L9", "L11"):
        eng = engine()
        _hist(eng, range(5, 10))
        _bos(eng, direction="down", level="104", eps=ep,
             left_low=start, left_high="H4",
             contacts=(_ec("high", "H4", 4, "115"),), b=_BAR10_SHORT)
        eng.on_bar(bar(11, "108", "115", "101", "103"),
                   edge_contacts=(_ec("low", "L11", 11, "101"),))
        s11 = _c1_snap(eng)
        eng.on_bar(bar(12, "109", "112", "102", "110"))
        e13 = eng.on_bar(bar(13, "110", "115", "102", "111"))
        s = _c1_snap(eng)
        exp = (rz.RangeState.ACTIVE, rz.Interaction.CONTACT, 1,
               D("101"), D("115"), D("108"), 11, 4, "L11", "H4")
        if not (s[0] == exp[0] and s[1] == exp[1] and s[2] == exp[2]
                and s[4:11] == exp[3:] and len(eng.range_id) == 64
                and any(e.kind == "CONTACT" for e in e13)):
            fails.append(f"SHORT старт {start}: снимок 13 {s}, "
                         f"events={[(e.kind, e.detail) for e in e13]}")
        if s11[9:11] != ("L11", "H4"):
            fails.append(f"SHORT старт {start}: снимок 11 "
                         f"links={s11[9:11]}")
    for start in (None, "L9", "L11"):
        eng = engine()
        _hist(eng, range(5, 10))
        _bos(eng, direction="down", level="104", eps=ep,
             left_low=start, left_high="H4",
             contacts=(_ec("high", "H4", 4, "115"),), b=_BAR10_SHORT)
        eng.on_bar(bar(11, "108", "115", "101", "103"))
        eng.on_bar(bar(12, "109", "112", "102", "110"))
        e13 = eng.on_bar(bar(13, "110", "115", "102", "111"))
        s = _c1_snap(eng)
        if (s[0] is not rz.RangeState.PENDING_STRETCH
                or any(e.kind == "CONTACT" for e in e13)
                or s[9] is not None):
            fails.append(f"SHORT без контакта L11 (старт {start}): "
                         f"state={s[0]}, links={s[9:11]}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_link_transfer_and_late_contact():
    """C1 (перенос экстремума и ссылки): при переносе верха (11 -> 12,
    h=114) прежнее доказательство H11 не наследуется и старая ссылка не
    публикуется (snapshot left_high_id=None), внутреннее подтверждение
    относится к текущему краю; устаревший контакт (старый индекс) не
    затирает подходящий; поздняя доставка действительного контакта
    текущего экстремума в пределах срока принимает активацию (ACTIVE на
    14, ссылка H12); проверки known_utc и touch_utc сохранены."""
    fails = []

    def base(start="H11"):
        eng = engine()
        _hist(eng, range(5, 10))
        _bos(eng, eps=EPISODES, left_low="L4", left_high=start,
             contacts=(_ec("low", "L4", 4, "95"),))
        return eng

    # (a) перенос на 12 без нового доказательства -> ссылка None.
    eng = base()
    eng.on_bar(bar(11, "109", "112", "95", "111"),
               edge_contacts=(_ec("high", "H11", 11, "112"),))
    if _c1_snap(eng)[9:11] != ("L4", "H11"):
        fails.append(f"до переноса: links={_c1_snap(eng)[9:11]}")
    eng.on_bar(bar(12, "111", "114", "106", "111"))
    s12 = _c1_snap(eng)
    if s12[7] != 4 or s12[8] != 12 or s12[10] is not None:
        fails.append(f"перенос на 12: snap={s12}")
    e13 = eng.on_bar(bar(13, "110", "111", "95", "111"))
    s13 = _c1_snap(eng)
    if s13[0] is not rz.RangeState.PENDING_STRETCH \
            or s13[10] is not None or eng._contact_missing != "high" \
            or any(e.kind == "CONTACT" for e in e13):
        fails.append(f"после переноса на 13: state={s13[0]}, "
                     f"links={s13[9:11]}, missing={eng._contact_missing}")
    # Поздняя доставка действительного H12 на 14 (в пределах срока):
    # правые бары 12 -> 14 и касание низа -> ACTIVE.
    e14 = eng.on_bar(bar(14, "111", "113", "95", "112"),
                     edge_contacts=(_ec("high", "H12", 12, "114"),))
    s14 = _c1_snap(eng)
    if not (s14[0] is rz.RangeState.ACTIVE
            and s14[4] == D("95") and s14[5] == D("114")
            and s14[7] == 4 and s14[8] == 12
            and s14[9:11] == ("L4", "H12")
            and any(e.kind == "CONTACT" for e in e14)):
        fails.append(f"поздний H12 на 14: снимок {s14}, "
                     f"events={[(e.kind, e.detail) for e in e14]}")
    # (b) устаревший контакт старого индекса не принимается и не затирает
    #     подходящий: после переноса на 12 H11 (idx 11) не годится.
    eng2 = base()
    eng2.on_bar(bar(11, "109", "112", "95", "111"),
                edge_contacts=(_ec("high", "H11", 11, "112"),))
    eng2.on_bar(bar(12, "111", "114", "106", "111"))
    e13b = eng2.on_bar(bar(13, "110", "111", "95", "111"),
                       edge_contacts=(_ec("high", "H11", 11, "112"),))
    s13b = _c1_snap(eng2)
    if s13b[0] is not rz.RangeState.PENDING_STRETCH \
            or s13b[10] is not None \
            or any(e.kind == "CONTACT" for e in e13b):
        fails.append(f"устаревший H11 после переноса: state={s13b[0]}, "
                     f"links={s13b[9:11]}")
    eng2.on_bar(bar(14, "111", "113", "95", "112"),
                edge_contacts=(_ec("high", "H12", 12, "114"),))
    if not (eng2.state is rz.RangeState.ACTIVE
            and _c1_snap(eng2)[9:11] == ("L4", "H12")):
        fails.append(f"устаревший H11 не затер H12: state={eng2.state}, "
                     f"links={_c1_snap(eng2)[9:11]}")
    #     Подходящий H11 в силе: устаревший H9 (чужой индекс) приходит
    #     позже и не затирает доказательство -> ACTIVE на 13.
    eng3 = base(start="H9")
    eng3.on_bar(bar(11, "109", "112", "95", "111"),
                edge_contacts=(_ec("high", "H11", 11, "112"),))
    eng3.on_bar(bar(12, "111", "111", "106", "111"),
                edge_contacts=(_ec("high", "H9", 9, "108"),))
    e13c = eng3.on_bar(bar(13, "110", "111", "95", "111"))
    s13c = _c1_snap(eng3)
    if not (s13c[0] is rz.RangeState.ACTIVE
            and s13c[9:11] == ("L4", "H11")
            and any(e.kind == "CONTACT" for e in e13c)):
        fails.append(f"устаревший H9 затер H11: state={s13c[0]}, "
                     f"links={s13c[9:11]}")
    # (c) known_utc позже открытия свечи экстремума -> отказ.
    eng4 = engine()
    _hist(eng4, range(5, 10))
    late_known = rz.range_engine.EdgeContact(
        edge="high", object_id="H11", extreme_idx=11,
        known_utc=_slot(11) + timedelta(minutes=1),
        touch_utc=_slot(11), touch_price=D("112"))
    _bos(eng4, eps=EPISODES, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng4.on_bar(bar(11, "109", "112", "95", "111"),
                edge_contacts=(late_known,))
    eng4.on_bar(bar(12, "111", "111", "106", "111"))
    eng4.on_bar(bar(13, "110", "111", "95", "111"))
    if eng4.state is not rz.RangeState.PENDING_STRETCH \
            or eng4._contact_missing != "high":
        fails.append(f"known_utc поздно: state={eng4.state}, "
                     f"missing={eng4._contact_missing}")
    # (d) touch_utc позже закрытия бара 13 -> на 13 не принимается.
    eng5 = engine()
    _hist(eng5, range(5, 10))
    late_touch = rz.range_engine.EdgeContact(
        edge="high", object_id="H11", extreme_idx=11,
        known_utc=_slot(11),
        touch_utc=_slot_close(13) + timedelta(minutes=1),
        touch_price=D("112"))
    _bos(eng5, eps=EPISODES, left_low="L4", left_high="H11",
         contacts=(_ec("low", "L4", 4, "95"),))
    eng5.on_bar(bar(11, "109", "112", "95", "111"),
                edge_contacts=(late_touch,))
    eng5.on_bar(bar(12, "111", "111", "106", "111"))
    eng5.on_bar(bar(13, "110", "111", "95", "111"))
    if eng5.state is not rz.RangeState.PENDING_STRETCH \
            or eng5._contact_missing != "high":
        fails.append(f"touch_utc поздно: state={eng5.state}, "
                     f"missing={eng5._contact_missing}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_active_expansion_updates_links():
    """C1 (ссылки при расширении принятого DR): после to_active бар
    14=(108,115,103,109) переносит верх на 14/115 — ссылка H14 при
    контакте H14 и None при его отсутствии (старая H11 не публикуется),
    WICK_EXPANSION/геометрия/версия/EQ/противоположный край сохранены;
    зеркало нижнего края (low=93); expand_both переносит оба края;
    pause сохраняет прежние правила; при возврате из DEVIATING (край
    меняется на экстремум эпизода) ссылка согласована (H15 или None)."""
    fails = []

    def fresh(cfg=None):
        e = engine(cfg) if cfg is not None else engine()
        to_active(e)
        return e

    BAR13 = bar(13, "110", "111", "95", "111")
    BAR14 = bar(14, "108", "115", "103", "109")
    BAR15L = bar(15, "108", "110", "93", "105")
    BAR15B = bar(15, "105", "115", "93", "108")

    e = fresh()
    s0 = _c1_snap(e, BAR13)
    if s0[0] is not rz.RangeState.ACTIVE or s0[9:11] != ("L4", "H11"):
        fails.append(f"to_active: snap={s0}")
    v0, c0 = e.version, e.cause_id
    evs = e.on_bar(BAR14, edge_contacts=(_ec("high", "H14", 14, "115"),))
    s = _c1_snap(e, BAR14)
    if not (s[0] is rz.RangeState.ACTIVE and s[2] == v0 + 1
            and s[4] == D("95") and s[5] == D("115")
            and s[6] == D("105") and s[7] == 4 and s[8] == 14
            and s[9:11] == ("L4", "H14") and e.cause_id != c0
            and any(ev.kind == "WICK_EXPANSION"
                    and ev.detail == "wick_high" for ev in evs)):
        fails.append(f"бар 14 с H14: snap={s}, "
                     f"events={[(x.kind, x.detail) for x in evs]}")
    e = fresh()
    evs = e.on_bar(BAR14)
    s = _c1_snap(e, BAR14)
    if not (s[0] is rz.RangeState.ACTIVE and s[2] == 2
            and s[4] == D("95") and s[5] == D("115")
            and s[6] == D("105") and s[7] == 4 and s[8] == 14
            and s[9:11] == ("L4", None)
            and any(ev.kind == "WICK_EXPANSION" for ev in evs)):
        fails.append(f"бар 14 без H14: snap={s}")
    e = fresh()
    e.on_bar(BAR14, edge_contacts=(_ec("high", "H11", 11, "112"),))
    s = _c1_snap(e, BAR14)
    if s[9:11] != ("L4", None) or s[0] is not rz.RangeState.ACTIVE:
        fails.append(f"бар 14 со старым H11: snap={s}")
    # Зеркало нижнего края.
    e = fresh()
    evs = e.on_bar(BAR15L, edge_contacts=(_ec("low", "L15", 15, "93"),))
    s = _c1_snap(e, BAR15L)
    if not (s[0] is rz.RangeState.ACTIVE and s[2] == 2
            and s[4] == D("93") and s[5] == D("112")
            and s[6] == D("102.5") and s[7] == 15 and s[8] == 11
            and s[9:11] == ("L15", "H11")
            and any(ev.kind == "WICK_EXPANSION"
                    and ev.detail == "wick_low" for ev in evs)):
        fails.append(f"низ с L15: snap={s}")
    e = fresh()
    evs = e.on_bar(BAR15L)
    s = _c1_snap(e, BAR15L)
    if s[0] is not rz.RangeState.ACTIVE or s[9:11] != (None, "H11"):
        fails.append(f"низ без L15: snap={s}")
    # expand_both.
    cfg_b = rz.RangeZoneConfig(tick_size=TICK, both_wicks="expand_both")
    e = fresh(cfg_b)
    evs = e.on_bar(BAR15B, edge_contacts=(_ec("high", "H15", 15, "115"),
                                          _ec("low", "L15", 15, "93")))
    s = _c1_snap(e, BAR15B)
    if not (s[0] is rz.RangeState.ACTIVE and s[2] == 2
            and s[4] == D("93") and s[5] == D("115")
            and s[6] == D("104") and s[7] == 15 and s[8] == 15
            and s[9:11] == ("L15", "H15")
            and any(ev.kind == "WICK_EXPANSION"
                    and ev.detail == "expand_both" for ev in evs)):
        fails.append(f"expand_both с H15/L15: snap={s}")
    e = fresh(cfg_b)
    evs = e.on_bar(BAR15B)
    s = _c1_snap(e, BAR15B)
    if not (s[0] is rz.RangeState.ACTIVE and s[2] == 2
            and s[4] == D("93") and s[5] == D("115")
            and s[6] == D("104") and s[7] == 15 and s[8] == 15
            and s[9:11] == (None, None)
            and any(ev.kind == "WICK_EXPANSION"
                    and ev.detail == "expand_both" for ev in evs)):
        fails.append(f"expand_both без контактов: snap={s}")
    # pause: прежние правила (SEEK, границы и ссылки не меняются).
    e = fresh()
    evs = e.on_bar(BAR15B)
    s = _c1_snap(e, BAR15B)
    if not (s[0] is rz.RangeState.SEEK and s[2] == 2
            and s[4] == D("95") and s[5] == D("112")
            and s[7] == 4 and s[8] == 11
            and s[9:11] == ("L4", "H11")
            and any(ev.kind == "WICK_EXPANSION"
                    and ev.detail == "both_wicks_pause" for ev in evs)):
        fails.append(f"pause: snap={s}")
    # Возврат из DEVIATING: экстремум эпизода (15) меняет верх -> ссылка
    # H15 при контакте H15 и None без него (старая H11 не остаётся).
    cfg_d = rz.RangeZoneConfig(tick_size=TICK,
                               dr_break_mode="reclaim_window",
                               max_dev_atr=D("0.25"), max_dev_bars=2)
    BAR_D14 = bar(14, "111", "112.4", "110", "112.3")
    BAR_D15 = bar(15, "111", "112.5", "110", "112.2")
    BAR_D16 = bar(16, "110", "112.3", "109", "111")
    for with_contact in (True, False):
        e = fresh(cfg_d)
        evs1 = e.on_bar(BAR_D14, atr_prev=D("2"))
        if not (e.state is rz.RangeState.DEVIATING
                and any(ev.kind == "DEVIATING"
                        and ev.detail == "close_above" for ev in evs1)):
            fails.append(f"reclaim старт ({with_contact}): "
                         f"state={e.state}, events="
                         f"{[(x.kind, x.detail) for x in evs1]}")
        kw = ({"edge_contacts": (_ec("high", "H15", 15, "112.5"),)}
              if with_contact else {})
        e.on_bar(BAR_D15, atr_prev=D("2"), **kw)
        evs3 = e.on_bar(BAR_D16, atr_prev=D("2"))
        s = _c1_snap(e, BAR_D16)
        want = "H15" if with_contact else None
        if not (s[0] is rz.RangeState.ACTIVE and s[2] == 3
                and s[4] == D("95") and s[5] == D("112.5")
                and s[6] == D("103.75") and s[7] == 4 and s[8] == 15
                and s[9:11] == ("L4", want)
                and any(ev.kind == "RANGE_DEVIATION_RECLAIM"
                        for ev in evs3)):
            fails.append(f"reclaim контакт={with_contact}: snap={s}, "
                         f"events={[(x.kind, x.detail) for x in evs3]}")
    assert not fails, "\n" + "\n".join(fails)


# -------- Повторная сдача C1 · итерация 2 (AUDIT_C1: C1.1–C1.2)

def _c11_long_flow(step_contacts):
    """C1.1 (LONG): бар 4=(102,110,95,109), история 5..9, BOS 10 с
    контактом L4 и без предварительного ID верха; бары 11..13 =
    (109,112,95,111), (111,111,106,111), (110,111,95,111). Возвращает
    (eng, snaps): по (events, публичный снимок) на каждом закрытии."""
    e = engine()
    e.on_bar(bar(4, "102", "110", "95", "109"))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, "95"),))
    snaps = []
    for idx, ohlc in ((11, ("109", "112", "95", "111")),
                      (12, ("111", "111", "106", "111")),
                      (13, ("110", "111", "95", "111"))):
        b = bar(idx, *ohlc)
        evs = e.on_bar(b, edge_contacts=step_contacts.get(idx))
        snaps.append(([(x.kind, x.detail) for x in evs], _c1_snap(e, b)))
    return e, snaps


def _c11_short_flow(step_contacts):
    """C1.1 (SHORT-зеркало): бар 4=(102,115,101.5,109), история 5..9,
    BOS вниз 10 с H4 и без предварительного ID низа; бары 11..13 =
    (108,115,101,103), (109,112,102,110), (110,115,102,111)."""
    e = engine()
    e.on_bar(bar(4, "102", "115", "101.5", "109"))
    _hist(e, range(5, 10))
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("115"),
                           kind="fvg", fill=D("0.3")),)
    _bos(e, direction="down", level="104", eps=ep, left_high="H4",
         contacts=(_ec("high", "H4", 4, "115"),), b=_BAR10_SHORT)
    snaps = []
    for idx, ohlc in ((11, ("108", "115", "101", "103")),
                      (12, ("109", "112", "102", "110")),
                      (13, ("110", "115", "102", "111"))):
        b = bar(idx, *ohlc)
        evs = e.on_bar(b, edge_contacts=step_contacts.get(idx))
        snaps.append(([(x.kind, x.detail) for x in evs], _c1_snap(e, b)))
    return e, snaps


def test_r3c1_iter2_contact_selection_table():
    """C1.1 (таблица AUDIT_C1): публикуется и вытесняет только доступный
    для решения контакт действующего экстремума (сторона, непустой ID,
    индекс, known_utc <= открытие экстремума, touch_utc <= текущее
    закрытие). Пары H11/BadKnown и H11/Future в обоих порядках, на одном
    баре и с разнесением 11/12 (включая повтор того же ID H11 с
    непригодным временем), два пригодных объекта H11/Other — выбор не
    зависит от порядка и сохраняет уже действительную привязку; пара
    разных индексов H9/H11. Проверяются состояние и публичные ссылки на
    каждом закрытии 11–13."""
    fails = []
    H11 = _ec("high", "H11", 11, "112")
    H9 = _ec("high", "H9", 9, "110")
    BAD = rz.range_engine.EdgeContact(
        edge="high", object_id="BadKnown", extreme_idx=11,
        known_utc=_slot(11) + timedelta(minutes=1),
        touch_utc=_slot(11) + timedelta(minutes=2),
        touch_price=D("112"))
    FUT = rz.range_engine.EdgeContact(
        edge="high", object_id="Future", extreme_idx=11,
        known_utc=_slot(11), touch_utc=_slot(15),
        touch_price=D("112"))
    BAD_SAME = rz.range_engine.EdgeContact(
        edge="high", object_id="H11", extreme_idx=11,
        known_utc=_slot(11) + timedelta(minutes=1),
        touch_utc=_slot(11) + timedelta(minutes=2),
        touch_price=D("112"))
    OTHER = rz.range_engine.EdgeContact(
        edge="high", object_id="Other", extreme_idx=11,
        known_utc=_slot(11), touch_utc=_slot(11), touch_price=D("112"))

    def check(label, steps, want_links, want_active):
        eng, snaps = _c11_long_flow(steps)
        state13 = snaps[2][1][0]
        links = [s[1][9:11] for s in snaps]
        ok = (links == want_links
              and (state13 is rz.RangeState.ACTIVE) == want_active
              and (any(k == "CONTACT" for k, _ in snaps[2][0])
                   == want_active))
        if ok and want_active:
            s = snaps[2][1]
            ok = (s[4] == D("95") and s[5] == D("112")
                  and s[7] == 4 and s[8] == 11)
        if not ok:
            fails.append(f"{label}: links={links}, state={state13}, "
                         f"ev13={snaps[2][0]}")

    # Таблица AUDIT_C1 (до правки BadKnown/Future публиковались и давали
    # PENDING_STRETCH на 13).
    check("H11, затем BadKnown в одном вызове", {11: (H11, BAD)},
          [("L4", "H11")] * 3, True)
    check("BadKnown, затем H11 в одном вызове", {11: (BAD, H11)},
          [("L4", "H11")] * 3, True)
    check("H11, затем Future в одном вызове", {11: (H11, FUT)},
          [("L4", "H11")] * 3, True)
    check("Future, затем H11 в одном вызове", {11: (FUT, H11)},
          [("L4", "H11")] * 3, True)
    check("BadKnown на 11, H11 на 12", {11: (BAD,), 12: (H11,)},
          [("L4", None), ("L4", "H11"), ("L4", "H11")], True)
    check("H11 на 11, BadKnown на 12 с тем же ID H11",
          {11: (H11,), 12: (BAD_SAME,)},
          [("L4", "H11")] * 3, True)
    # Два пригодных объекта: порядок не влияет, выбор детерминирован
    # (раньше known/touch, затем лексикографически минимальный ID: H11).
    check("H11, затем Other в одном вызове", {11: (H11, OTHER)},
          [("L4", "H11")] * 3, True)
    check("Other, затем H11 в одном вызове", {11: (OTHER, H11)},
          [("L4", "H11")] * 3, True)
    # Уже действительная привязка сохраняется: Other на 11, H11 на 12.
    check("Other на 11, H11 на 12 (привязка сохранена)",
          {11: (OTHER,), 12: (H11,)},
          [("L4", "Other")] * 3, True)
    check("H11 на 11, Other на 12 (привязка сохранена)",
          {11: (H11,), 12: (OTHER,)},
          [("L4", "H11")] * 3, True)
    # Пара разных индексов H9/H11 — оба порядка (валиден H11).
    check("H9, затем H11", {11: (H9, H11)}, [("L4", "H11")] * 3, True)
    check("H11, затем H9", {11: (H11, H9)}, [("L4", "H11")] * 3, True)
    # Отрицательные контроли: только недоступный контакт — ссылка None.
    check("только BadKnown", {11: (BAD,)}, [("L4", None)] * 3, False)
    check("только Future", {11: (FUT,)}, [("L4", None)] * 3, False)
    check("без контактов верха", {}, [("L4", None)] * 3, False)
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter2_contact_selection_short_mirror():
    """C1.1 (SHORT-зеркало таблицы AUDIT_C1): те же пары для низа —
    BadKnownLow/FutureLow/L11 в обоих порядках, разнесение 11/12, повтор
    того же ID L11 с непригодным временем, два пригодных объекта
    L11/OtherLow, сохранение действительной привязки; состояние и
    публичные ссылки на каждом закрытии 11–13."""
    fails = []
    L11 = _ec("low", "L11", 11, "101")
    L9 = _ec("low", "L9", 9, "101.5")
    BAD = rz.range_engine.EdgeContact(
        edge="low", object_id="BadKnownLow", extreme_idx=11,
        known_utc=_slot(11) + timedelta(minutes=1),
        touch_utc=_slot(11) + timedelta(minutes=2),
        touch_price=D("101"))
    FUT = rz.range_engine.EdgeContact(
        edge="low", object_id="FutureLow", extreme_idx=11,
        known_utc=_slot(11), touch_utc=_slot(15),
        touch_price=D("101"))
    BAD_SAME = rz.range_engine.EdgeContact(
        edge="low", object_id="L11", extreme_idx=11,
        known_utc=_slot(11) + timedelta(minutes=1),
        touch_utc=_slot(11) + timedelta(minutes=2),
        touch_price=D("101"))
    OTHER = rz.range_engine.EdgeContact(
        edge="low", object_id="OtherLow", extreme_idx=11,
        known_utc=_slot(11), touch_utc=_slot(11), touch_price=D("101"))

    def check(label, steps, want_links, want_active):
        eng, snaps = _c11_short_flow(steps)
        state13 = snaps[2][1][0]
        links = [s[1][9:11] for s in snaps]
        ok = (links == want_links
              and (state13 is rz.RangeState.ACTIVE) == want_active
              and (any(k == "CONTACT" for k, _ in snaps[2][0])
                   == want_active))
        if ok and want_active:
            s = snaps[2][1]
            ok = (s[4] == D("101") and s[5] == D("115")
                  and s[7] == 11 and s[8] == 4)
        if not ok:
            fails.append(f"SHORT {label}: links={links}, state={state13}, "
                         f"ev13={snaps[2][0]}")

    check("L11, затем BadKnownLow", {11: (L11, BAD)},
          [("L11", "H4")] * 3, True)
    check("BadKnownLow, затем L11", {11: (BAD, L11)},
          [("L11", "H4")] * 3, True)
    check("L11, затем FutureLow", {11: (L11, FUT)},
          [("L11", "H4")] * 3, True)
    check("FutureLow, затем L11", {11: (FUT, L11)},
          [("L11", "H4")] * 3, True)
    check("BadKnownLow на 11, L11 на 12", {11: (BAD,), 12: (L11,)},
          [(None, "H4"), ("L11", "H4"), ("L11", "H4")], True)
    check("L11 на 11, BadKnownLow на 12 с тем же ID L11",
          {11: (L11,), 12: (BAD_SAME,)},
          [("L11", "H4")] * 3, True)
    check("L11, затем OtherLow", {11: (L11, OTHER)},
          [("L11", "H4")] * 3, True)
    check("OtherLow, затем L11", {11: (OTHER, L11)},
          [("L11", "H4")] * 3, True)
    check("OtherLow на 11, L11 на 12 (привязка сохранена)",
          {11: (OTHER,), 12: (L11,)},
          [("OtherLow", "H4")] * 3, True)
    check("L9, затем L11", {11: (L9, L11)}, [("L11", "H4")] * 3, True)
    check("L11, затем L9", {11: (L11, L9)}, [("L11", "H4")] * 3, True)
    check("только BadKnownLow", {11: (BAD,)},
          [(None, "H4")] * 3, False)
    check("только FutureLow", {11: (FUT,)},
          [(None, "H4")] * 3, False)
    check("без контактов низа", {}, [(None, "H4")] * 3, False)
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter2_unavailable_contact_not_published():
    """C1.1 (целостность снимка): недоступный контакт (touch_utc позже
    текущего закрытия или known_utc позже открытия экстремума) не
    публикуется ни при расширении ACTIVE, ни при возврате из DEVIATING:
    ссылка None, пока контакт недоступен; доступный контакт
    публикуется; без контакта — None."""
    fails = []
    BAR14 = bar(14, "108", "115", "103", "109")
    BAR_D14 = bar(14, "111", "112.4", "110", "112.3")
    BAR_D15 = bar(15, "111", "112.5", "110", "112.2")
    BAR_D16 = bar(16, "110", "112.3", "109", "111")

    def fresh(cfg=None):
        e = engine(cfg) if cfg is not None else engine()
        to_active(e)
        return e

    # Расширение: H14 с touch_utc = закрытие 16 — на 14 недоступен.
    fut14 = rz.range_engine.EdgeContact(
        edge="high", object_id="H14", extreme_idx=14,
        known_utc=_slot(14), touch_utc=_slot_close(16),
        touch_price=D("115"))
    e = fresh()
    e.on_bar(BAR14, edge_contacts=(fut14,))
    s = _c1_snap(e, BAR14)
    if s[9:11] != ("L4", None) or s[8] != 14 or s[5] != D("115"):
        fails.append(f"расширение H14 touch=close16: snap={s}")
    late14 = rz.range_engine.EdgeContact(
        edge="high", object_id="H14", extreme_idx=14,
        known_utc=_slot(14) + timedelta(minutes=1),
        touch_utc=_slot(14), touch_price=D("115"))
    e = fresh()
    e.on_bar(BAR14, edge_contacts=(late14,))
    s = _c1_snap(e, BAR14)
    if s[9:11] != ("L4", None):
        fails.append(f"расширение H14 known=open14+1м: snap={s}")
    e = fresh()
    e.on_bar(BAR14, edge_contacts=(_ec("high", "H14", 14, "115"),))
    if _c1_snap(e, BAR14)[9:11] != ("L4", "H14"):
        fails.append(f"контроль доступного H14: snap={_c1_snap(e, BAR14)}")
    e = fresh()
    e.on_bar(BAR14)
    if _c1_snap(e, BAR14)[9:11] != ("L4", None):
        fails.append(f"без контакта: snap={_c1_snap(e, BAR14)}")
    # Возврат из DEVIATING: недоступный H15 не публикуется.
    cfg_d = rz.RangeZoneConfig(tick_size=TICK,
                               dr_break_mode="reclaim_window",
                               max_dev_atr=D("0.25"), max_dev_bars=2)
    bad15 = rz.range_engine.EdgeContact(
        edge="high", object_id="H15", extreme_idx=15,
        known_utc=_slot(15) + timedelta(minutes=1),
        touch_utc=_slot(15), touch_price=D("112.5"))
    ok15 = _ec("high", "H15", 15, "112.5")
    for label, contact, want in (("known позже", bad15, None),
                                 ("нет контакта", None, None),
                                 ("доступный H15", ok15, "H15")):
        e = fresh(cfg_d)
        e.on_bar(BAR_D14, atr_prev=D("2"))
        kw = ({"edge_contacts": (contact,)}
              if contact is not None else {})
        e.on_bar(BAR_D15, atr_prev=D("2"), **kw)
        e.on_bar(BAR_D16, atr_prev=D("2"))
        s = _c1_snap(e, BAR_D16)
        if s[9:11] != ("L4", want) or s[8] != 15:
            fails.append(f"возврат из DEVIATING ({label}): snap={s}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter2_expand_both_24_permutations():
    """C1.1 (повтор 24 перестановок expand_both): после to_active на
    баре 14=(108,115,92,109) в одном вызове передаются четыре контакта
    L4, H11, L14 (idx 14, low 92), H14 (idx 14, high 115) во всех 24
    порядках. Независимо от порядка итог один: ссылки L14/H14, границы
    [92,115], eq 103.5, версия 2, EXPAND expand_both; события, версия и
    публичный снимок совпадают."""
    import itertools
    BAR14 = bar(14, "108", "115", "92", "109")
    L4 = _ec("low", "L4", 4, "95")
    H11 = _ec("high", "H11", 11, "112")
    L14 = _ec("low", "L14", 14, "92")
    H14 = _ec("high", "H14", 14, "115")
    cfg = rz.RangeZoneConfig(tick_size=TICK, both_wicks="expand_both")
    seen = set()
    fails = []
    for perm in itertools.permutations((L4, H11, L14, H14)):
        e = engine(cfg)
        to_active(e)
        evs = e.on_bar(BAR14, edge_contacts=perm)
        s = _c1_snap(e, BAR14)
        ok = (s[0] is rz.RangeState.ACTIVE and s[2] == 2
              and s[4] == D("92") and s[5] == D("115")
              and s[6] == D("103.5") and s[7] == 14 and s[8] == 14
              and s[9:11] == ("L14", "H14")
              and any(x.kind == "WICK_EXPANSION"
                      and x.detail == "expand_both" for x in evs))
        seen.add((tuple((x.kind, x.idx, x.detail) for x in evs), s))
        if not ok:
            fails.append(f"perm={[c.object_id for c in perm]}: snap={s}")
    if len(seen) != 1:
        fails.append(f"события/снимок различаются: {len(seen)} вариантов")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter2_new_bos_after_terminal_state():
    """C1.2 (таблица AUDIT_C1): новый принятый BOS после терминального
    состояния (COMPLETED, INVALIDATED, EXPIRED — и контроль SEEK)
    сохраняет доказательства именно новой гипотезы: контакт L15 с BOS на
    20 даёт ссылку L15 уже на 20 и ACTIVE на 23 (L15/H21) без повторной
    доставки L15; повтор L15 на 21 также даёт ACTIVE. Терминальные
    on_bar 15–19 старого диапазона молчат и состояние не меняют;
    отклонённый (не подтверждённый) и повторный BOS состояние не
    меняют."""
    NEW_EP = (rz.AnchorEpisode(t=16, extreme_idx=15, extreme_price=D("95"),
                               kind="fvg", fill=D("0.3"),
                               object_id="new"),)
    L15 = _ec("low", "L15", 15, "95")
    H21 = _ec("high", "H21", 21, "112")
    B20 = bar(20, "102", "110", "101.5", "109")
    B21 = bar(21, "109", "112", "95", "111")
    B22 = bar(22, "111", "111", "106", "111")
    B23 = bar(23, "110", "111", "95", "111")
    fails = []

    def build(kind):
        cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
        e = engine(cfg)
        if kind == "SEEK":
            return e
        if kind == "COMPLETED":
            to_active(e)
            e.on_bar(bar(14, "108", "114", "107", "113"))
            assert e.state is rz.RangeState.COMPLETED
            return e
        if kind == "INVALIDATED":
            to_active(e)
            e.on_bar(bar(14, "108", "109", "93", "94"))
            assert e.state is rz.RangeState.INVALIDATED
            return e
        if kind == "EXPIRED":
            _bos(e, eps=())
            for i in (11, 12, 13, 14):
                e.on_bar(bar(i, "108", "111", "100", "107"))
            assert e.state is rz.RangeState.EXPIRED
            return e
        raise AssertionError(kind)

    for kind in ("SEEK", "COMPLETED", "INVALIDATED", "EXPIRED"):
        for repeat_l15 in (False, True):
            tag = f"{kind}/repeat={repeat_l15}"
            e = build(kind)
            snap_before = _c1_snap(e)
            state_before, v_before = e.state, e.version
            cons_before = set(e._consumed_targets)
            for i in range(15, 20):
                lo = "95" if i == 15 else "101.5"
                evs = e.on_bar(bar(i, "102", "110", lo, "109"))
                if evs != []:
                    fails.append(f"{tag}: бар {i} события "
                                 f"{[(x.kind, x.detail) for x in evs]}")
            if (_c1_snap(e) != snap_before or e.state is not state_before
                    or e.version != v_before
                    or set(e._consumed_targets) != cons_before):
                fails.append(f"{tag}: бары 15–19 изменили состояние")
            # Отклонённый BOS (не подтверждён) — состояние неизменно,
            # контакты не сохраняются.
            deep_before = _deep_snap(e)
            bad_bos = bar(20, "102", "104", "101", "103")
            evs_bad = e.on_bos(bad_bos, "up", D("108"), "tgtBad", NEW_EP,
                               atr_prev=D("2"), edge_contacts=(L15,))
            if evs_bad != [] or _deep_snap(e) != deep_before:
                fails.append(f"{tag}: отклонённый BOS изменил состояние")
            # Новый принятый BOS на 20 с контактом L15.
            evs20 = e.on_bos(B20, "up", D("108"), "tgt2", NEW_EP,
                             atr_prev=D("2"), edge_contacts=(L15,))
            s20 = _c1_snap(e, B20)
            kinds20 = [(x.kind, x.detail) for x in evs20]
            if not (any(k == "ANCHOR" and d == "fvg" for k, d in kinds20)
                    and s20[0] is rz.RangeState.PENDING_STRETCH
                    and s20[4] == D("95") and s20[7] == 15
                    and s20[9:11] == ("L15", None)
                    and len(s20[3]) == 64):
                fails.append(f"{tag}: снимок 20 {s20}, events={kinds20}")
            # Повторный BOS той же цели — без изменений.
            snap20 = _c1_snap(e, B20)
            deep20 = _deep_snap(e)
            evs_rep = e.on_bos(B20, "up", D("108"), "tgt2", NEW_EP,
                               atr_prev=D("2"), edge_contacts=(L15,))
            if evs_rep != [] or _c1_snap(e, B20) != snap20 \
                    or _deep_snap(e) != deep20:
                fails.append(f"{tag}: повторный BOS изменил состояние")
            c21 = (H21, L15) if repeat_l15 else (H21,)
            e.on_bar(B21, edge_contacts=c21)
            s21 = _c1_snap(e, B21)
            if s21[9:11] != ("L15", "H21") or s21[8] != 21:
                fails.append(f"{tag}: снимок 21 {s21}")
            e.on_bar(B22)
            evs23 = e.on_bar(B23)
            s23 = _c1_snap(e, B23)
            if not (s23[0] is rz.RangeState.ACTIVE
                    and s23[1] == rz.Interaction.CONTACT
                    and s23[2] == s20[2]
                    and s23[4] == D("95") and s23[5] == D("112")
                    and s23[6] == D("103.5")
                    and s23[7] == 15 and s23[8] == 21
                    and s23[9:11] == ("L15", "H21")
                    and any(x.kind == "CONTACT" for x in evs23)):
                fails.append(f"{tag}: снимок 23 {s23}, "
                             f"events={[(x.kind, x.detail) for x in evs23]}")
    assert not fails, "\n" + "\n".join(fails)


# -------- Повторная сдача C1 · итерация 3 (AUDIT_C1_ITER2: C1.1a–c, BOS)

def test_r3c1_iter3_contact_availability_per_message():
    """C1.1a (AUDIT_C1_ITER2): каждое сообщение проверяется на
    доступность целиком — его собственные known_utc и touch_utc не
    склеиваются с другим сообщением. Перекрёстные времена одного ID
    (F: known_utc раньше, touch_utc позже; A: оба в срок): оба порядка в
    одном вызове и разнесение 11/12, LONG и SHORT. Везде, где доступна
    A, итог как при подаче одной A; последующее недоступное F не
    вытесняет действительное подтверждение."""
    import dataclasses
    fails = []
    A = _ec("high", "A", 11, "112")
    F = dataclasses.replace(A, known_utc=_slot(10), touch_utc=_slot(15))

    def chk_long(label, snaps, want_links):
        s13 = snaps[2][1]
        links = [s[1][9:11] for s in snaps]
        ok = (links == want_links
              and s13[0] is rz.RangeState.ACTIVE
              and any(k == "CONTACT" for k, _ in snaps[2][0])
              and (s13[4], s13[5], s13[7], s13[8])
              == (D("95"), D("112"), 4, 11))
        if not ok:
            fails.append(f"LONG {label}: links={links}, state={s13[0]}, "
                         f"ev13={snaps[2][0]}")

    chk_long("{11: (F, A)}", _c11_long_flow({11: (F, A)})[1],
             [("L4", "A")] * 3)
    chk_long("{11: (A, F)}", _c11_long_flow({11: (A, F)})[1],
             [("L4", "A")] * 3)
    chk_long("{11: (F,), 12: (A,)}",
             _c11_long_flow({11: (F,), 12: (A,)})[1],
             [("L4", None), ("L4", "A"), ("L4", "A")])
    chk_long("{12: (A,)} (контроль)", _c11_long_flow({12: (A,)})[1],
             [("L4", None), ("L4", "A"), ("L4", "A")])
    chk_long("A на 11, недоступное F на 12",
             _c11_long_flow({11: (A,), 12: (F,)})[1],
             [("L4", "A")] * 3)
    # SHORT-зеркало.
    AS = _ec("low", "A", 11, "101")
    FS = dataclasses.replace(AS, known_utc=_slot(10), touch_utc=_slot(15))

    def chk_short(label, snaps, want_links):
        s13 = snaps[2][1]
        links = [s[1][9:11] for s in snaps]
        ok = (links == want_links
              and s13[0] is rz.RangeState.ACTIVE
              and any(k == "CONTACT" for k, _ in snaps[2][0])
              and (s13[4], s13[5], s13[7], s13[8])
              == (D("101"), D("115"), 11, 4))
        if not ok:
            fails.append(f"SHORT {label}: links={links}, state={s13[0]}, "
                         f"ev13={snaps[2][0]}")

    chk_short("{11: (F, A)}", _c11_short_flow({11: (FS, AS)})[1],
              [("A", "H4")] * 3)
    chk_short("{11: (A, F)}", _c11_short_flow({11: (AS, FS)})[1],
              [("A", "H4")] * 3)
    chk_short("{11: (F,), 12: (A,)}",
              _c11_short_flow({11: (FS,), 12: (AS,)})[1],
              [(None, "H4"), ("A", "H4"), ("A", "H4")])
    chk_short("{12: (A,)} (контроль)", _c11_short_flow({12: (AS,)})[1],
              [(None, "H4"), ("A", "H4"), ("A", "H4")])
    chk_short("A на 11, недоступное F на 12",
              _c11_short_flow({11: (AS,), 12: (FS,)})[1],
              [("A", "H4")] * 3)
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter3_batch_order_independent_selection():
    """C1.1b (AUDIT_C1_ITER2): набор кандидатов одного вызова
    обрабатывается без зависимости от порядка. Ранее действительная
    привязка сохраняется, только если она существовала до обработки
    набора и применима к тому же краю и индексу; если такой связи нет,
    действует объявленное правило (known_utc, touch_utc, object_id) по
    всем доступным кандидатам сразу. Проверены первая доставка на 11 и
    отдельно на 12 при уже установленном индексе 11 (LONG и SHORT),
    24 перестановки A/Z/Old/Late для каждой стороны, сохранение Z с
    прошлого закрытия, пара A/Z верхней границы 14 после WICK_EXPANSION
    на 15; контроль переноса: прежний ID другого индекса приоритета не
    имеет."""
    import dataclasses
    import itertools
    fails = []
    A = _ec("high", "A", 11, "112")
    Zb = dataclasses.replace(A, object_id="Z")
    # Первая доставка на 12 при уже установленном индексе 11.
    for order, eps in (("(A,Z)", (A, Zb)), ("(Z,A)", (Zb, A))):
        _, snaps = _c11_long_flow({12: eps})
        links = [s[1][9:11] for s in snaps]
        if not (links == [("L4", None), ("L4", "A"), ("L4", "A")]
                and snaps[2][1][0] is rz.RangeState.ACTIVE):
            fails.append(f"LONG первая доставка на 12 {order}: "
                         f"links={links}, state={snaps[2][1][0]}")
    for order, eps in (("(A,Z)", (A, Zb)), ("(Z,A)", (Zb, A))):
        _, snaps = _c11_long_flow({11: eps})
        links = [s[1][9:11] for s in snaps]
        if links != [("L4", "A")] * 3:
            fails.append(f"LONG первая доставка на 11 {order}: "
                         f"links={links}")
    # Z установлен на 11, новый A на 12 — Z сохранён.
    _, snaps = _c11_long_flow({11: (Zb,), 12: (A,)})
    links = [s[1][9:11] for s in snaps]
    if links != [("L4", "Z")] * 3:
        fails.append(f"LONG Z на 11, A на 12: links={links}")
    # 24 перестановки A, Z, Old (idx 9), Late (idx 11, slot 12): A везде.
    Old = dataclasses.replace(A, object_id="Old", extreme_idx=9,
                              known_utc=_slot(9), touch_utc=_slot(9))
    Late = dataclasses.replace(A, object_id="Late",
                               known_utc=_slot(12), touch_utc=_slot(12))
    for perm in itertools.permutations((A, Zb, Old, Late)):
        _, snaps = _c11_long_flow({12: perm})
        links = [s[1][9:11] for s in snaps]
        s13 = snaps[2][1]
        if not (links == [("L4", None), ("L4", "A"), ("L4", "A")]
                and s13[0] is rz.RangeState.ACTIVE):
            fails.append(f"LONG 24 perm {[c.object_id for c in perm]}: "
                         f"links={links}, state={s13[0]}")
    # SHORT-зеркало: 24 перестановки для низа.
    AS = _ec("low", "A", 11, "101")
    ZS = dataclasses.replace(AS, object_id="Z")
    OldS = dataclasses.replace(AS, object_id="Old", extreme_idx=9,
                               known_utc=_slot(9), touch_utc=_slot(9))
    LateS = dataclasses.replace(AS, object_id="Late",
                                known_utc=_slot(12), touch_utc=_slot(12))
    for perm in itertools.permutations((AS, ZS, OldS, LateS)):
        _, snaps = _c11_short_flow({12: perm})
        links = [s[1][9:11] for s in snaps]
        s13 = snaps[2][1]
        if not (links == [(None, "H4"), ("A", "H4"), ("A", "H4")]
                and s13[0] is rz.RangeState.ACTIVE):
            fails.append(f"SHORT 24 perm {[c.object_id for c in perm]}: "
                         f"links={links}, state={s13[0]}")
    # После to_active: бар 14 без контакта, на 15 пара A/Z по 115 idx 14.
    A14 = _ec("high", "A", 14, "115")
    Z14 = dataclasses.replace(A14, object_id="Z")
    BAR14 = bar(14, "108", "115", "103", "109")
    BAR15 = bar(15, "109", "114", "104", "110")
    for order, eps in (("(A,Z)", (A14, Z14)), ("(Z,A)", (Z14, A14))):
        e = engine()
        to_active(e)
        e.on_bar(BAR14)
        if _c1_snap(e, BAR14)[9:11] != ("L4", None):
            fails.append(f"до 15 {order}: {_c1_snap(e, BAR14)}")
        e.on_bar(BAR15, edge_contacts=eps)
        s = _c1_snap(e, BAR15)
        if s[9:11] != ("L4", "A") or s[0] is not rz.RangeState.ACTIVE:
            fails.append(f"15 пара {order}: snap={s}")
    # Контроль переноса: привязка Z для индекса 11 не имеет приоритета
    # на новом индексе 12 (оба кандидата доступны — выбирается A).
    A12 = _ec("high", "A", 12, "114")
    Z12 = dataclasses.replace(A12, object_id="Z")
    e = engine()
    e.on_bar(bar(4, "102", "110", "95", "109"))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, "95"),))
    e.on_bar(bar(11, "109", "112", "95", "111"), edge_contacts=(Zb,))
    if _c1_snap(e)[9:11] != ("L4", "Z"):
        fails.append(f"перенос: до {_c1_snap(e)[9:11]}")
    e.on_bar(bar(12, "111", "114", "106", "111"),
             edge_contacts=(Z12, A12))
    s12 = _c1_snap(e, bar(12, "111", "114", "106", "111"))
    if s12[8] != 12 or s12[9:11] != ("L4", "A"):
        fails.append(f"перенос: прежний Z другого индекса дал {s12}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter3_late_availability_after_expansion():
    """C1.1c (AUDIT_C1_ITER2): ранняя недоступная копия X (touch_utc =
    закрытие 15) не публикуется на 14 и не мешает её законному повтору
    на 15; при неизменных границах снимки 14–16 совпадают с контролем,
    где X впервые подан на 15. Новой тени не требуется, прошлые снимки
    не меняются (доставка на 14 только — доступность по времени на 15
    даёт тот же H14 без новых событий)."""
    BAR14 = bar(14, "108", "115", "103", "109")
    BAR15 = bar(15, "109", "114", "104", "110")
    BAR16 = bar(16, "109", "113", "104", "110")
    X = rz.range_engine.EdgeContact(
        edge="high", object_id="H14", extreme_idx=14,
        known_utc=_slot(14), touch_utc=_slot_close(15),
        touch_price=D("115"))

    def run(deliver_14, deliver_15):
        e = engine()
        to_active(e)
        e.on_bar(BAR14, edge_contacts=(X,) if deliver_14 else None)
        s14 = _c1_snap(e, BAR14)
        ev15 = e.on_bar(BAR15, edge_contacts=(X,) if deliver_15 else None)
        s15 = _c1_snap(e, BAR15)
        ev16 = e.on_bar(BAR16)
        s16 = _c1_snap(e, BAR16)
        return e, (s14, s15, s16), ([(x.kind, x.detail) for x in ev15],
                                     [(x.kind, x.detail) for x in ev16])

    fails = []
    e1, snaps1, ev1 = run(False, True)
    e2, snaps2, ev2 = run(True, True)
    for label, snaps in (("только 15", snaps1), ("на 14 и повторно на 15", snaps2)):
        links = [s[9:11] for s in snaps]
        if links != [("L4", None), ("L4", "H14"), ("L4", "H14")]:
            fails.append(f"{label}: links={links}")
        if any(s[0] is not rz.RangeState.ACTIVE for s in snaps):
            fails.append(f"{label}: state={[s[0] for s in snaps]}")
        if [s[2] for s in snaps] != [2, 2, 2]:
            fails.append(f"{label}: version={[s[2] for s in snaps]}")
        if [(s[4], s[5], s[7], s[8]) for s in snaps] != \
                [(D("95"), D("115"), 4, 14)] * 3:
            fails.append(f"{label}: bounds="
                         f"{[(s[4], s[5], s[7], s[8]) for s in snaps]}")
    if snaps1 != snaps2:
        fails.append("траектории различаются по снимкам 14–16")
    if ev1 != ([], []) or ev2 != ([], []):
        fails.append(f"лишние события на 15/16: {ev1}, {ev2}")
    # Доставка X только на 14 (без повтора): на 15 доступность наступает
    # по времени — тот же H14 без новых событий и без новой тени.
    _, snaps3, ev3 = run(True, False)
    if [s[9:11] for s in snaps3] != [("L4", None), ("L4", "H14"),
                                     ("L4", "H14")]:
        fails.append(f"только 14: links={[s[9:11] for s in snaps3]}")
    if ev3 != ([], []):
        fails.append(f"только 14: события 15/16 {ev3}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c1_iter3_rejected_bos_keeps_close_time():
    """C1.1d (AUDIT_C1_ITER2): отклонённый (не подтверждён или без
    валидного кандидата) и повторный (цель уже потреблена) BOS не
    продвигают _cur_close_utc; это время входит в проверку неизменности
    состояния наряду с _deep_snap. Новый принятый BOS в SEEK и в
    WAIT_PARENT, а также обычный on_bar время решения устанавливают."""
    fails = []
    # (1) Отклонённый BOS после to_active: бар 14=(102,104,101,103).
    e = engine()
    to_active(e)
    t0 = e._cur_close_utc
    deep = _deep_snap(e)
    snap0 = _c1_snap(e)
    evs = e.on_bos(bar(14, "102", "104", "101", "103"), "up", D("108"),
                   "bad", (), atr_prev=D("2"))
    if evs != []:
        fails.append(f"отклонённый BOS: events="
                     f"{[(x.kind, x.detail) for x in evs]}")
    if e._cur_close_utc != t0:
        fails.append(f"отклонённый BOS: _cur_close_utc {t0} -> "
                     f"{e._cur_close_utc}")
    if _deep_snap(e) != deep or _c1_snap(e) != snap0:
        fails.append("отклонённый BOS изменил состояние")
    # (2) Повторный BOS (цель уже потреблена) на следующем баре.
    e2 = engine()
    _hist(e2, range(5, 10))
    evs0 = _bos(e2, target="tgt1")
    if not any(x.kind == "ANCHOR" for x in evs0):
        fails.append(f"принятый BOS SEEK: {[(x.kind, x.detail) for x in evs0]}")
    if e2._cur_close_utc != _slot_close(10):
        fails.append(f"принятый BOS SEEK: {e2._cur_close_utc} != "
                     f"{_slot_close(10)}")
    t10 = e2._cur_close_utc
    deep2 = _deep_snap(e2)
    evs_rep = e2.on_bos(bar(11, "109", "112", "95", "111"), "up", D("108"),
                        "tgt1", EPISODES, atr_prev=D("2"))
    if evs_rep != []:
        fails.append(f"повторный BOS: events="
                     f"{[(x.kind, x.detail) for x in evs_rep]}")
    if e2._cur_close_utc != t10 or _deep_snap(e2) != deep2:
        fails.append("повторный BOS продвинул время/состояние")
    # (3) WAIT_PARENT: отклонённый BOS (строгий без proof) не двигает
    #     время и состояние; принятый восстановительный BOS ставит
    #     закрытие бара 26.
    e4 = _wait_parent_h4_strict()
    assert _contact(e4, _CONTACT_B1) is True
    t20 = e4._cur_close_utc
    deep4 = _deep_snap(e4)
    evs_bad = e4.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                        _b1_recovery_eps(), atr_prev=D("2"))
    if evs_bad != []:
        fails.append(f"WAIT_PARENT отклонённый BOS: {evs_bad}")
    if e4._cur_close_utc != t20 or _deep_snap(e4) != deep4:
        fails.append(f"WAIT_PARENT отклонённый BOS продвинул время: "
                     f"{t20} -> {e4._cur_close_utc}")
    evs_ok = e4.on_bos(_down_bos_h4(26), "down", D("92"), "tgt2",
                       _b1_recovery_eps(), atr_prev=D("2"),
                       sweep_proof=_b1_recovery_proof())
    if not any(x.kind == "ANCHOR" and x.detail == "sweep" for x in evs_ok):
        fails.append(f"WAIT_PARENT принятый BOS: "
                     f"{[(x.kind, x.detail) for x in evs_ok]}")
    if e4._cur_close_utc != _slot_close(26, tf=rz.TF.H4):
        fails.append(f"WAIT_PARENT принятый BOS: {e4._cur_close_utc}")
    assert not fails, "\n" + "\n".join(fails)


# ------------- Повторная сдача C2 (AUDIT_C1_ITER3: C2.1–C2.2)

def _c2_long_on_bos(l4, h11, *, cfg_kw=None, bar4=("102", "110", "95", "109"),
                    bar11=("109", "112", "95", "111"), atr="2",
                    drop_atr=False):
    """C2.1 (LONG, anchor_confirm=on_bos): бар 4, история 5..9, BOS 10 с
    контактом L4, бар 11 с контактом верха. Возвращает (eng, ev11, b11).
    drop_atr — обнулить известный ATR перед баром 11 (нет ATR для near)."""
    kw = dict(tick_size=TICK, anchor_confirm="on_bos")
    if cfg_kw:
        kw.update(cfg_kw)
    e = engine(rz.RangeZoneConfig(**kw))
    e.on_bar(bar(4, *bar4), atr_prev=D(atr) if atr is not None else None)
    _hist(e, range(5, 10))
    e.on_bos(_B10, "up", D("108"), "tgt1", EPISODES,
             atr_prev=D(atr) if atr is not None else D("2"),
             left_low_id="L4", left_high_id="H11",
             edge_contacts=(l4,) if l4 is not None else None)
    b11 = bar(11, *bar11)
    ev11 = e.on_bar(b11, atr_prev=None if drop_atr or atr is None else D(atr),
                    edge_contacts=(h11,) if h11 is not None else None)
    return e, ev11, b11


def _c2_short_on_bos(h4, l11, *, cfg_kw=None,
                     bar4=("102", "115", "101.5", "109"),
                     bar11=("108", "115", "101", "103"), atr="2"):
    """C2.1 (SHORT, anchor_confirm=on_bos): бар 4, история 5..9, BOS вниз
    10 с контактом H4, бар 11 с контактом низа."""
    kw = dict(tick_size=TICK, anchor_confirm="on_bos")
    if cfg_kw:
        kw.update(cfg_kw)
    e = engine(rz.RangeZoneConfig(**kw))
    e.on_bar(bar(4, *bar4), atr_prev=D(atr) if atr is not None else None)
    _hist(e, range(5, 10))
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("115"),
                           kind="fvg", fill=D("0.3")),)
    e.on_bos(_BAR10_SHORT, "down", D("104"), "tgt1", ep,
             atr_prev=D(atr) if atr is not None else D("2"),
             left_low_id="L11", left_high_id="H4",
             edge_contacts=(h4,) if h4 is not None else None)
    b11 = bar(11, *bar11)
    ev11 = e.on_bar(b11, atr_prev=D(atr) if atr is not None else None,
                    edge_contacts=(l11,) if l11 is not None else None)
    return e, ev11, b11


def test_r3c2_contact_time_and_price_validation():
    """C2.1 (AUDIT_C1_ITER3, первый контрпример): сообщение проверяется
    целиком до публикации и допуска ACTIVE — время
    known_utc <= открытие свечи экстремума <= touch_utc <= закрытие
    текущего бара, сторона, непустой ID, индекс и цена касания по свече
    extreme_idx (touch: L <= F <= H). H11 с ценой 999 и L4 с touch раньше
    открытия 4 (обе ошибки времени из аудита) не дают ACTIVE; корректные
    L4/H11 и касание внутри свечи (111 при H=112, L=95) — ACTIVE."""
    import dataclasses
    fails = []
    L4 = _ec("low", "L4", 4, "95")
    H11 = _ec("high", "H11", 11, "112")

    def chk(label, l4, h11, want_active, want_links):
        e, ev, b11 = _c2_long_on_bos(l4, h11)
        s = _c1_snap(e, b11)
        ok = (s[9:11] == want_links
              and (s[0] is rz.RangeState.ACTIVE) == want_active
              and (any(x.kind == "CONTACT" for x in ev) == want_active))
        if not ok:
            fails.append(f"{label}: links={s[9:11]}, state={s[0]}, "
                         f"ev={[(x.kind, x.detail) for x in ev]}")

    chk("контроль L4/H11", L4, H11, True, ("L4", "H11"))
    chk("H11 touch_price=999", L4,
        dataclasses.replace(H11, touch_price=D("999")), False, ("L4", None))
    chk("H11 touch_price=90 (ниже L=95)", L4,
        dataclasses.replace(H11, touch_price=D("90")), False, ("L4", None))
    chk("H11 без touch_price", L4,
        dataclasses.replace(H11, touch_price=None), False, ("L4", None))
    chk("L4 touch=открытие 1 (раньше открытия 4)",
        dataclasses.replace(L4, touch_utc=_slot(1)), H11, False,
        (None, "H11"))
    chk("L4 known=открытие 1, touch=открытие 2",
        dataclasses.replace(L4, known_utc=_slot(1), touch_utc=_slot(2)),
        H11, False, (None, "H11"))
    # Допустимое касание внутри свечи: уровень 111 при H=112, L=95.
    chk("касание внутри свечи (111)", L4,
        dataclasses.replace(H11, touch_price=D("111")), True, ("L4", "H11"))
    # Граница диапазона (F = L) допустима.
    chk("касание на L (95)", L4,
        dataclasses.replace(H11, touch_price=D("95")), True, ("L4", "H11"))
    # Проверка по свече extreme_idx и при поздней доставке: H11 с ценой
    # 999, доставленный на 13, тоже отвергается; с ценой 112 — принимается.
    for label, price, want_active in (("999 поздно", "999", False),
                                      ("112 поздно", "112", True)):
        e = engine(rz.RangeZoneConfig(tick_size=TICK,
                                      anchor_confirm="on_bos"))
        e.on_bar(bar(4, "102", "110", "95", "109"))
        _hist(e, range(5, 10))
        _bos(e, contacts=(L4,))
        e.on_bar(bar(11, "109", "112", "95", "111"))
        e.on_bar(bar(12, "111", "111", "106", "111"))
        b13 = bar(13, "110", "111", "95", "111")
        ev13 = e.on_bar(b13, edge_contacts=(
            dataclasses.replace(H11, touch_price=D(price)),))
        s = _c1_snap(e, b13)
        if (s[0] is rz.RangeState.ACTIVE) != want_active:
            fails.append(f"поздняя доставка H11 ({label}): state={s[0]}, "
                         f"links={s[9:11]}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c2_invalid_candidate_pairs_and_correction():
    """C2.1 (AUDIT_C1_ITER3, пары LONG и SHORT): кандидат A с неверной
    ценой (999) или неверным временем (known/touch раньше открытия
    экстремума) в одиночку не даёт ни ссылки, ни подтверждения; в паре с
    корректным Z (оба порядка) выбирается Z; исправление того же ID A
    позже даёт A; невалидный A не вытесняет прежнюю действительную связь
    Z."""
    import dataclasses
    fails = []
    for side, flow, price in (("LONG", _c11_long_flow, "112"),
                              ("SHORT", _c11_short_flow, "101")):
        Z = (_ec("high", "Z", 11, price) if side == "LONG"
             else _ec("low", "Z", 11, price))
        A_price = dataclasses.replace(Z, object_id="A",
                                      touch_price=D("999"))
        A_time = dataclasses.replace(Z, object_id="A",
                                     known_utc=_slot(1), touch_utc=_slot(2))
        want_none = ([("L4", None)] * 3 if side == "LONG"
                     else [(None, "H4")] * 3)
        want_z = ([("L4", "Z")] * 3 if side == "LONG"
                  else [("Z", "H4")] * 3)
        want_a = ([("L4", "A")] * 3 if side == "LONG"
                  else [("A", "H4")] * 3)

        def links_of(snaps):
            return [s[1][9:11] for s in snaps]

        for vname, A in (("цена", A_price), ("время", A_time)):
            _, snaps = flow({11: (A,)})
            if links_of(snaps) != want_none \
                    or snaps[2][1][0] is not rz.RangeState.PENDING_STRETCH:
                fails.append(f"{side} {vname} только A: "
                             f"links={links_of(snaps)}, "
                             f"state={snaps[2][1][0]}")
            for order, eps in (("(A,Z)", (A, Z)), ("(Z,A)", (Z, A))):
                _, snaps = flow({11: eps})
                if links_of(snaps) != want_z \
                        or snaps[2][1][0] is not rz.RangeState.ACTIVE:
                    fails.append(f"{side} {vname} {order}: "
                                 f"links={links_of(snaps)}, "
                                 f"state={snaps[2][1][0]}")
        # Исправление того же ID A позже (на 12): None -> A -> A.
        A_valid = dataclasses.replace(Z, object_id="A")
        _, snaps = flow({11: (A_price,), 12: (A_valid,)})
        want_corr = ([(want_none[0]), ("L4", "A"), ("L4", "A")]
                     if side == "LONG" else
                     [(want_none[0]), ("A", "H4"), ("A", "H4")])
        if links_of(snaps) != want_corr \
                or snaps[2][1][0] is not rz.RangeState.ACTIVE:
            fails.append(f"{side} исправление A: links={links_of(snaps)}, "
                         f"state={snaps[2][1][0]}")
        # Невалидный A позже не вытесняет действительную привязку Z.
        _, snaps = flow({11: (Z,), 12: (A_price,)})
        if links_of(snaps) != want_z \
                or snaps[2][1][0] is not rz.RangeState.ACTIVE:
            fails.append(f"{side} A после Z: links={links_of(snaps)}, "
                         f"state={snaps[2][1][0]}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c2_invalid_contact_on_transfer_expansion_reclaim():
    """C2.1: невалидный контакт (цена/время) не публикуется и не даёт
    подтверждения при переносе края, WICK_EXPANSION и возврате из
    DEVIATING; при отсутствии действительного доказательства нового
    экстремума ссылка очищается; уже активный диапазон от этого не
    отменяется."""
    import dataclasses
    fails = []
    # (1) Перенос верха в PENDING: 11 -> 12 (h=114), H12 с ценой 999.
    e = engine(rz.RangeZoneConfig(tick_size=TICK))
    e.on_bar(bar(4, "102", "110", "95", "109"))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, "95"),))
    e.on_bar(bar(11, "109", "112", "95", "111"),
             edge_contacts=(_ec("high", "H11", 11, "112"),))
    bad12 = dataclasses.replace(_ec("high", "H12", 12, "114"),
                                touch_price=D("999"))
    b12 = bar(12, "111", "114", "106", "111")
    e.on_bar(b12, edge_contacts=(bad12,))
    s12 = _c1_snap(e, b12)
    if s12[8] != 12 or s12[9:11] != ("L4", None) \
            or e.state is not rz.RangeState.PENDING_STRETCH:
        fails.append(f"перенос 12 с невалидным H12: {s12}, {e.state}")
    e.on_bar(bar(13, "110", "111", "95", "111"))
    b14 = bar(14, "111", "113", "95", "112")
    e.on_bar(b14, edge_contacts=(_ec("high", "H12", 12, "114"),))
    s14 = _c1_snap(e, b14)
    if s14[0] is not rz.RangeState.ACTIVE or s14[9:11] != ("L4", "H12"):
        fails.append(f"поздний действительный H12 на 14: {s14}")
    # (2) WICK_EXPANSION: бар 14 с невалидным H14 (цена 999) — расширение
    #     происходит, ACTIVE сохраняется, ссылка очищается (None).
    BAR14 = bar(14, "108", "115", "103", "109")
    e2 = engine()
    to_active(e2)
    bad14 = dataclasses.replace(_ec("high", "H14", 14, "115"),
                                touch_price=D("999"))
    evs = e2.on_bar(BAR14, edge_contacts=(bad14,))
    s14b = _c1_snap(e2, BAR14)
    if not (s14b[0] is rz.RangeState.ACTIVE and s14b[5] == D("115")
            and s14b[8] == 14 and s14b[9:11] == ("L4", None)
            and any(x.kind == "WICK_EXPANSION" for x in evs)):
        fails.append(f"расширение с невалидным H14: {s14b}")
    e3 = engine()
    to_active(e3)
    e3.on_bar(BAR14, edge_contacts=(_ec("high", "H14", 14, "115"),))
    if _c1_snap(e3, BAR14)[9:11] != ("L4", "H14"):
        fails.append(f"расширение с действительным H14: "
                     f"{_c1_snap(e3, BAR14)}")
    # (3) Возврат из DEVIATING: невалидный H15 (цена 999) -> ссылка None.
    cfg_d = rz.RangeZoneConfig(tick_size=TICK,
                               dr_break_mode="reclaim_window",
                               max_dev_atr=D("0.25"), max_dev_bars=2)
    e4 = engine(cfg_d)
    to_active(e4)
    e4.on_bar(bar(14, "111", "112.4", "110", "112.3"), atr_prev=D("2"))
    bad15 = dataclasses.replace(_ec("high", "H15", 15, "112.5"),
                                touch_price=D("999"))
    e4.on_bar(bar(15, "111", "112.5", "110", "112.2"), atr_prev=D("2"),
              edge_contacts=(bad15,))
    b16 = bar(16, "110", "112.3", "109", "111")
    e4.on_bar(b16, atr_prev=D("2"))
    s16 = _c1_snap(e4, b16)
    if not (s16[0] is rz.RangeState.ACTIVE and s16[8] == 15
            and s16[9:11] == ("L4", None)):
        fails.append(f"возврат из DEVIATING с невалидным H15: {s16}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c2_left_mode_checks():
    """C2.1 (ТЗ «Левая сторона», left_mode): touch — уровень в диапазоне
    свечи (L<=F<=H) или пересечение зоны; pierce_reclaim — строгий прокол
    и закрытие с нужной стороны (L<F<C снизу, H>F>C сверху);
    near — touch либо допустимый недоход 0<L-F<=tol / 0<F-H<=tol по
    известному ATR (без будущего ATR); ce — достижение середины зоны и
    закрытие не за дальним краем, для фрактала — touch. Проверены
    положительные и отрицательные случаи обоих направлений."""
    import dataclasses
    fails = []
    L4 = _ec("low", "L4", 4, "95")
    H11 = _ec("high", "H11", 11, "112")
    H4 = _ec("high", "H4", 4, "115")
    L11 = _ec("low", "L11", 11, "101")

    def chk_long(label, mode, l4, h11, want, cfg_kw=None, atr="2",
                 drop_atr=False):
        e, ev, b11 = _c2_long_on_bos(l4, h11, cfg_kw=dict(
            left_mode=mode, **(cfg_kw or {})), atr=atr, drop_atr=drop_atr)
        s = _c1_snap(e, b11)
        if (s[0] is rz.RangeState.ACTIVE) != want:
            fails.append(f"LONG {mode} {label}: state={s[0]}, "
                         f"links={s[9:11]}, "
                         f"ev={[(x.kind, x.detail) for x in ev]}")

    def chk_short(label, mode, h4, l11, want, cfg_kw=None, atr="2"):
        e, ev, b11 = _c2_short_on_bos(h4, l11, cfg_kw=dict(
            left_mode=mode, **(cfg_kw or {})), atr=atr)
        s = _c1_snap(e, b11)
        if (s[0] is rz.RangeState.ACTIVE) != want:
            fails.append(f"SHORT {mode} {label}: state={s[0]}, "
                         f"links={s[9:11]}, "
                         f"ev={[(x.kind, x.detail) for x in ev]}")

    # touch: уровень/пересечение зоны.
    chk_long("контроль 112", "touch", L4, H11, True)
    chk_long("внутри свечи 111", "touch", L4,
             dataclasses.replace(H11, touch_price=D("111")), True)
    chk_long("999", "touch", L4,
             dataclasses.replace(H11, touch_price=D("999")), False)
    chk_long("зона [100,112] пересекает свечу 11", "touch", L4,
             dataclasses.replace(H11, touch_price=D("100"),
                                 zone_lo=D("100"), zone_hi=D("112")), True)
    chk_long("зона [113,120] не пересекает свечу 11", "touch", L4,
             dataclasses.replace(H11, touch_price=D("113"),
                                 zone_lo=D("113"), zone_hi=D("120")), False)
    # pierce_reclaim: строгий прокол и закрытие с нужной стороны
    # (для неизменного края тоже: L4/96 на баре 4 — 95<96<109, H4/114 —
    # 115>114>109).
    L4_p = dataclasses.replace(L4, touch_price=D("96"))
    H4_p = dataclasses.replace(H4, touch_price=D("114"))
    chk_long("верх 111.5 (112>111.5>111)", "pierce_reclaim", L4_p,
             dataclasses.replace(H11, touch_price=D("111.5")), True)
    chk_long("верх 110.5 (закрытие 111 выше)", "pierce_reclaim", L4_p,
             dataclasses.replace(H11, touch_price=D("110.5")), False)
    chk_long("верх 112.5 (нет прокола)", "pierce_reclaim", L4_p,
             dataclasses.replace(H11, touch_price=D("112.5")), False)
    chk_long("низ 96 (95<96<109)", "pierce_reclaim",
             dataclasses.replace(L4, touch_price=D("96")),
             dataclasses.replace(H11, touch_price=D("111.5")), True)
    chk_long("низ 94 (нет прокола)", "pierce_reclaim",
             dataclasses.replace(L4, touch_price=D("94")),
             dataclasses.replace(H11, touch_price=D("111.5")), False)
    chk_long("низ 109.5 (закрытие ниже)", "pierce_reclaim",
             dataclasses.replace(L4, touch_price=D("109.5")),
             dataclasses.replace(H11, touch_price=D("111.5")), False)
    chk_short("низ 102 (101<102<103)", "pierce_reclaim", H4_p,
              dataclasses.replace(L11, touch_price=D("102")), True)
    chk_short("низ 103.5 (закрытие ниже)", "pierce_reclaim", H4_p,
              dataclasses.replace(L11, touch_price=D("103.5")), False)
    # near: touch + допустимый недоход по ATR (tol = 0.1 * 2 = 0.2).
    KW_NEAR = {"left_interaction_tol_atr": D("0.1")}
    chk_long("touch 112", "near", L4, H11, True, KW_NEAR)
    chk_long("недоход 112.1 (0.1<=0.2)", "near", L4,
             dataclasses.replace(H11, touch_price=D("112.1")), True, KW_NEAR)
    chk_long("недоход 112.5 (0.5>0.2)", "near", L4,
             dataclasses.replace(H11, touch_price=D("112.5")), False, KW_NEAR)
    chk_long("недоход без ATR", "near", L4,
             dataclasses.replace(H11, touch_price=D("112.1")), False,
             KW_NEAR, drop_atr=True)
    chk_long("touch без ATR (touch не требует ATR)", "near", L4, H11, True,
             KW_NEAR, drop_atr=True)
    chk_long("низ недоход 94.9 (0.1<=0.2)", "near",
             dataclasses.replace(L4, touch_price=D("94.9")), H11, True,
             KW_NEAR)
    chk_long("низ недоход 94.5 (0.5>0.2)", "near",
             dataclasses.replace(L4, touch_price=D("94.5")), H11, False,
             KW_NEAR)
    chk_short("низ недоход 100.9", "near", H4,
              dataclasses.replace(L11, touch_price=D("100.9")), True,
              KW_NEAR)
    chk_short("низ недоход 100.5", "near", H4,
              dataclasses.replace(L11, touch_price=D("100.5")), False,
              KW_NEAR)
    # ce: зона (достижение середины и закрытие не за дальним краем),
    # фрактал — touch.
    chk_long("зона [100,112] (h112>=106, c111<=112)", "ce", L4,
             dataclasses.replace(H11, touch_price=D("100"),
                                 zone_lo=D("100"), zone_hi=D("112")), True)
    chk_long("зона [100,110.5] (закрытие за дальним краем)", "ce", L4,
             dataclasses.replace(H11, touch_price=D("100"),
                                 zone_lo=D("100"), zone_hi=D("110.5")), False)
    chk_long("зона [100,130] (середина 115 не достигнута)", "ce", L4,
             dataclasses.replace(H11, touch_price=D("100"),
                                 zone_lo=D("100"), zone_hi=D("130")), False)
    chk_long("фрактал 111 (touch)", "ce", L4,
             dataclasses.replace(H11, touch_price=D("111")), True)
    chk_long("фрактал 999", "ce", L4,
             dataclasses.replace(H11, touch_price=D("999")), False)
    chk_short("низ зона [100,104] (l101<=102, c103>=100)", "ce", H4,
              dataclasses.replace(L11, touch_price=D("104"),
                                 zone_lo=D("100"), zone_hi=D("104")), True)
    chk_short("низ зона [103.5,105] (закрытие за дальним краем)", "ce", H4,
              dataclasses.replace(L11, touch_price=D("105"),
                                 zone_lo=D("103.5"), zone_hi=D("105")), False)
    chk_short("низ зона [100,100.5] (середина не достигнута)", "ce", H4,
              dataclasses.replace(L11, touch_price=D("100.5"),
                                 zone_lo=D("100"), zone_hi=D("100.5")), False)
    chk_short("низ фрактал 102 (touch)", "ce", H4,
              dataclasses.replace(L11, touch_price=D("102")), True)
    assert not fails, "\n" + "\n".join(fails)


def test_r3c2_incomplete_history_legacy_touch():
    """C2.1: без бара 4 эпизод сам доказывает достижение low=95.
    При наличии свечи версия эпизода и цена
    проверяется по нему: тот же L4/95 при минимуме бара 4 = 99
    отвергается."""
    fails = []
    # Без бара 4: точный минимум текущего эпизода.
    e = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos"))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, "95"),))
    b11 = bar(11, "109", "112", "95", "111")
    e.on_bar(b11, edge_contacts=(_ec("high", "H11", 11, "112"),))
    if e.state is not rz.RangeState.ACTIVE:
        fails.append(f"без бара 4 (legacy): state={e.state}")
    # С баром 4 (минимум 99 — уровня 95 не касались): отказ.
    e2 = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos"))
    e2.on_bar(bar(4, "102", "110", "99", "109"))
    _hist(e2, range(5, 10))
    _bos(e2, contacts=(_ec("low", "L4", 4, "95"),))
    e2.on_bar(b11, edge_contacts=(_ec("high", "H11", 11, "112"),))
    if e2.state is not rz.RangeState.PENDING_STRETCH:
        fails.append(f"бар 4 с минимумом 99: state={e2.state}")
    assert not fails, "\n" + "\n".join(fails)


def test_r3c2_external_basis_label_not_trusted():
    """C2.2 (AUDIT_C1_ITER3): внешний AnchorEpisode.basis не даёт признак
    запасного основания — только внутренний успешный путь _fallback_anchor.
    Обычный FVG с меткой 'first_fvg'/'other'/'bos_bar'/'leg_base'
    проходит ровно те же проверки, что без метки: fallback_exempt не
    снимает контакт основания (PENDING_STRETCH), окно both_pivots не
    обходится (WAIT_PIVOT right_bars), нарушенное окно даёт no_anchor без
    ID. Настоящий fallback с proof сохраняет освобождение основания, но
    требует противоположный край; при fallback_exempt=False нужны оба."""
    import dataclasses
    fails = []
    EPS = EPISODES[0]

    # (a) on_bos + fallback_exempt=True: только подвижный край, без
    #     контакта основания; метка не должна давать ACTIVE.
    for side in ("LONG", "SHORT"):
        def run_on_bos(basis):
            if side == "LONG":
                e = engine(rz.RangeZoneConfig(
                    tick_size=TICK, anchor_confirm="on_bos",
                    fallback_exempt=True))
                e.on_bar(bar(4, "102", "110", "95", "109"))
                _hist(e, range(5, 10))
                _bos(e, eps=(dataclasses.replace(EPS, basis=basis),))
                b11 = bar(11, "109", "112", "95", "111")
                e.on_bar(b11,
                         edge_contacts=(_ec("high", "H11", 11, "112"),))
                return e, b11
            e = engine(rz.RangeZoneConfig(
                tick_size=TICK, anchor_confirm="on_bos",
                fallback_exempt=True))
            e.on_bar(bar(4, "102", "115", "101.5", "109"))
            _hist(e, range(5, 10))
            ep = rz.AnchorEpisode(t=5, extreme_idx=4,
                                  extreme_price=D("115"), kind="fvg",
                                  fill=D("0.3"), basis=basis)
            _bos(e, direction="down", level="104", eps=(ep,),
                 b=_BAR10_SHORT)
            b11 = bar(11, "108", "115", "101", "103")
            e.on_bar(b11, edge_contacts=(_ec("low", "L11", 11, "101"),))
            return e, b11

        e_ref, b_ref = run_on_bos("")
        snap_ref = _c1_snap(e_ref, b_ref)
        if snap_ref[0] is not rz.RangeState.PENDING_STRETCH:
            fails.append(f"on_bos {side} контроль без метки: "
                         f"state={snap_ref[0]}")
        for basis in ("first_fvg", "other", "bos_bar", "leg_base"):
            e, b11 = run_on_bos(basis)
            s = _c1_snap(e, b11)
            if s != snap_ref:
                fails.append(f"on_bos {side} basis={basis!r}: {s} != "
                             f"{snap_ref}")
    # (b) both_pivots: EPISODES[0] с seg_high/seg_high_idx и меткой — то же
    #     WAIT_PIVOT right_bars, что без метки; признак основания пуст.
    for basis in ("", "first_fvg", "other"):
        e = engine(rz.RangeZoneConfig(tick_size=TICK))
        e.on_bar(bar(4, "102", "107", "95", "106"))
        _hist(e, range(5, 10), h="109")
        ep = (dataclasses.replace(EPS, seg_high=D("110"),
                                  seg_high_idx=10, basis=basis),)
        evs = _bos(e, eps=ep, contacts=(_ec("low", "L4", 4, "95"),
                                        _ec("high", "H10", 10, "110")))
        kinds = [(x.kind, x.detail) for x in evs]
        if not (e.state is rz.RangeState.WAIT_PIVOT
                and kinds == [("WAIT_PIVOT", "right_bars")]
                and e.dr_low is None and e.dr_high is None
                and e._fallback_basis_edge == ""):
            fails.append(f"seg_high basis={basis!r}: state={e.state}, "
                         f"events={kinds}, dr=({e.dr_low},{e.dr_high}), "
                         f"flag={e._fallback_basis_edge!r}")
    # (c) Нарушенное окно (бар 10 с минимумом 101.5 при extreme_price
    #     101.75): метка не должна давать ANCHOR/ID.
    for basis in ("", "first_fvg", "other"):
        e = engine(rz.RangeZoneConfig(tick_size=TICK))
        for i in range(5, 9):
            e.on_bar(bar(i, "102", "110", "101.5", "109"))
        e.on_bar(bar(9, "102", "107", "101.75", "106"))
        ep = (rz.AnchorEpisode(t=9, extreme_idx=9,
                               extreme_price=D("101.75"), kind="fvg",
                               fill=D("0.3"), basis=basis),)
        evs = _bos(e, eps=ep)
        kinds = [(x.kind, x.detail) for x in evs]
        if not (e.state is rz.RangeState.PENDING_STRETCH
                and ("INTERNAL_SWEEP", "no_anchor") in kinds
                and e.range_id == "" and e.dr_low is None):
            fails.append(f"bar9 basis={basis!r}: state={e.state}, "
                         f"events={kinds}, id={e.range_id[:8]}")
    # (d) Настоящий fallback (реальный proof) сохраняет освобождение
    #     основания; противоположный край обязателен; без освобождения
    #     нужны оба контакта.
    for fe, want_active in ((True, True), (False, False)):
        e = engine(rz.RangeZoneConfig(tick_size=TICK,
                                      anchor_confirm="on_bos",
                                      fallback_exempt=fe))
        _bos(e, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
        if not (e.dr_low == D("97") and e.low_idx == 6
                and e.dr_high == D("110") and e.high_idx == 10
                and e._fallback_basis_edge == "low"):
            fails.append(f"genuine fallback fe={fe}: границы/признак "
                         f"({e.dr_low},{e.low_idx},{e.dr_high},"
                         f"{e.high_idx},{e._fallback_basis_edge!r})")
        b11 = bar(11, "109", "112", "97", "111")
        evs = e.on_bar(b11, edge_contacts=(_ec("high", "H11", 11, "112"),))
        if (e.state is rz.RangeState.ACTIVE) != want_active:
            fails.append(f"genuine fallback fe={fe}: state={e.state}, "
                         f"ev={[(x.kind, x.detail) for x in evs]}")
    # Противоположный край обязателен и при освобождении.
    e = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                                  fallback_exempt=True))
    _bos(e, eps=(), proof=_nr(8, 6, _FVG_CANDLES))
    e.on_bar(bar(11, "109", "112", "97", "111"))
    if e.state is not rz.RangeState.PENDING_STRETCH:
        fails.append(f"genuine fallback без контакта второго края: "
                     f"state={e.state}")
    assert not fails, "\n" + "\n".join(fails)


# Astra v0.5 — CASES.md. Every accepted contact must be a single
# coherent fact about the current edge, at its own event time.
@pytest.mark.parametrize("mode", ["touch", "near", "ce"])
@pytest.mark.parametrize("price", ["94", "95", "999"])
def test_astra_c21_absent_bar_only_proves_wick_extreme(mode, price):
    e = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                                 left_mode=mode, left_interaction_tol_atr=D("0")))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, price),))
    e.on_bar(bar(11, 109, 112, 95, 111),
             edge_contacts=(_ec("high", "H11", 11, 112),))
    assert (e.state is rz.RangeState.ACTIVE) == (price == "95")
    assert e.left_low_id == ("L4" if price == "95" else None)


@pytest.mark.parametrize("actual", ["95", "99"])
def test_astra_c21_check_extreme_separately(actual):
    e, _, _ = _c2_long_on_bos(_ec("low", "L4", 4, 100),
                              _ec("high", "H11", 11, 112),
                              bar4=(102, 110, actual, 109))
    assert (e.state is rz.RangeState.ACTIVE) == (actual == "95")


@pytest.mark.parametrize("price,expected", [(999, None), (115, "X"), (110, "X")])
def test_astra_c21_prune_keeps_evidence(price, expected):
    e, _, _ = _c2_long_on_bos(_ec("low", "L4", 4, 95),
                              _ec("high", "H11", 11, 112))
    assert e.state is rz.RangeState.ACTIVE
    e.on_bar(bar(12, 108, 115, 103, 109),
             edge_contacts=(_ec("high", "X", 12, price),))
    for i in range(13, 1039):
        e.on_bar(bar(i, 109, 112, 102, 110),
                 edge_contacts=(_ec("high", f"unused{i}", i, 111),))
        assert e.left_high_id == expected, i
    assert len(e._bars) <= 1025
    assert len(e._edge_contacts["high"]) <= 1026
    if not expected:
        e.on_bar(bar(1039, 109, 112, 102, 110),
                 edge_contacts=(_ec("high", "X", 12, 114),))
        assert e.left_high_id == "X"  # correction after eviction


def _astra_near_flow(short, delivery, distance, *, zone, event_atr="wilder"):
    from dataclasses import replace

    e = engine(rz.RangeZoneConfig(tick_size=TICK, left_mode="near",
                                 left_interaction_tol_atr=D("0.10")))
    first = (102, 115, 101.5, 109) if short else (102, 110, 95, 109)
    after = ([(108, 115, 101, 103), (109, 112, 102, 110), (110, 115, 102, 111)]
             if short else
             [(109, 112, 95, 111), (111, 111, 106, 111), (110, 111, 95, 111)])
    anchor = replace(EPISODES[0], extreme_price=D(115 if short else 95))
    fixed = _ec("high" if short else "low", "fixed", 4, anchor.extreme_price)
    moving = _ec("low" if short else "high", "moving", 11,
                 D(101) - D(distance) if short else D(112) + D(distance))
    if zone:
        moving = replace(moving, zone_lo=D(99) if short else moving.touch_price,
                         zone_hi=moving.touch_price if short else D(115))
    bars = ([bar(4, *first)] + [bar(i, 102, 110, 101.5, 109) for i in range(5, 10)]
            + [_BAR10_SHORT if short else _B10]
            + [bar(i, *prices) for i, prices in enumerate(after, 11)])
    atr, prev = D("6.6"), D(102)
    result = []
    for b in bars:
        if event_atr != "wilder" and b.idx >= 11:
            atr = event_atr if b.idx == 11 else D("1.9")
        if b.idx == 10:
            e.on_bos(b, "down" if short else "up", D(104 if short else 108),
                     "tgt1", (anchor,), atr_prev=atr, edge_contacts=(fixed,))
        else:
            e.on_bar(b, atr_prev=atr,
                     edge_contacts=(moving,) if b.idx == delivery else ())
        if b.idx >= 11:
            result.append(e.left_low_id if short else e.left_high_id)
        tr = max(b.h - b.l, abs(b.h - prev), abs(b.l - prev))
        if atr is not None:
            atr = (13 * atr + tr) / 14
        prev = b.c
    return e, result


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("delivery", [11, 12])
@pytest.mark.parametrize("zone", [False, True])
@pytest.mark.parametrize("atr,distance,expected", [
    ("wilder", "0.8", False), (D("2.1"), "0.2", True),
    (D("2"), "0.2", True), (D("2"), "0.21", False),
    (D(0), "0.1", False), (None, "0.1", False), (None, "0", True),
])
def test_astra_c21_near_uses_event_atr(short, delivery, zone, atr, distance, expected):
    e, result = _astra_near_flow(short, delivery, distance, zone=zone, event_atr=atr)
    assert result == ["moving" if expected and i >= delivery else None
                      for i in range(11, 14)]
    assert (e.state is rz.RangeState.ACTIVE) == expected


@pytest.mark.parametrize("mode,price,lo,hi,want", [
    ("pierce_reclaim", "111.5", 150, 160, False),
    ("pierce_reclaim", "111.5", 113, 110, False),
    ("pierce_reclaim", "111.5", "111.5", 113, True),
    ("pierce_reclaim", 111, 111, 113, False),
    ("pierce_reclaim", 112, 112, 113, False),
    ("touch", 999, 111, 113, False), ("ce", 999, 111, 113, False),
    ("touch", 90, 90, 96, True), ("touch", 111, 111, None, False),
    ("ce", 110, 110, 112, True), ("ce", 100, 100, 110, False),
])
def test_astra_c21_zone_consistency(mode, price, lo, hi, want):
    from dataclasses import replace
    high = replace(_ec("high", "H11", 11, price), zone_lo=D(str(lo)),
                   zone_hi=D(str(hi)) if hi is not None else None)
    e, _, _ = _c2_long_on_bos(_ec("low", "L4", 4, 96), high,
                              cfg_kw=dict(left_mode=mode))
    assert (e.state is rz.RangeState.ACTIVE) == want


@pytest.mark.parametrize("short", [False, True])
def test_astra_c3_on_bos_complete_fallback(short):
    e = engine(_r3a_cfg())
    b = _B10_DOWN if short else _B10
    events = _bos(e, direction="down" if short else "up",
                  level="104" if short else "108", eps=(), b=b,
                  proof=_nr(8, 10, _a1_short() if short else _a1_long()),
                  contacts=(_ec("low", "L10", 10, b.l),
                            _ec("high", "H10", 10, b.h)))
    assert [(x.kind, x.idx) for x in events] == [("ANCHOR", 10), ("CONTACT", 10)]
    assert e.state is rz.RangeState.ACTIVE
    assert e.on_bar(b) == []


@pytest.mark.parametrize("policy", ["expire", "try_fallback"])
@pytest.mark.parametrize("deadline,active", [(14, True), (15, False)])
def test_astra_c3_last_contact_no_repeat(policy, deadline, active):
    e = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                                 stretch_ttl=4, stretch_exit=policy))
    _bos(e, contacts=(_ec("low", "L4", 4, 95),))
    for i in (11, 12, 13):
        e.on_bar(bar(i, 109, 112, 100, 111))
    b = bar(deadline, 109, 113, 95, 111)
    evs = e.on_bar(b, edge_contacts=(_ec("high", "H", deadline, 113),))
    assert e.state is (rz.RangeState.ACTIVE if active else rz.RangeState.EXPIRED)
    assert [x.kind for x in evs] == ["CONTACT" if active else "EXPIRED"]
    assert e.on_bar(b) == []


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("policy", ["expire", "try_fallback"])
@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.parametrize("opposite", [False, True])
def test_astra_c4_cancel_opposite_bos(short, policy, gap, opposite):
    e = engine(_r3a_cfg(cycle_bos_count=2, stretch_exit=policy))
    if short:
        e.on_bos(bar(5, 116, 117, 112, 113), "down", D(114), "prior", (), atr_prev=D(2))
        _bos(e, direction="down", level="104", eps=(), b=_B10_DOWN,
             proof=_nr(8, 10, _a1_short()), contacts=(_ec("high", "H10", 10, 108.5),))
        inside = (102, 104, 102, 103)
        counter, direction = bar(13, 103, 107, 102, 106), "up"
        final, hit = bar(14, 106, 108.5, 99, 100), _ec("low", "L14", 14, 99)
    else:
        e.on_bos(bar(5, 94, 98, 93, 97), "up", D(96), "prior", (), atr_prev=D(2))
        _bos(e, eps=(), proof=_nr(8, 10, _a1_long()),
             contacts=(_ec("low", "L10", 10, 101.5),))
        inside = (108, 109, 106, 108)
        counter, direction = bar(13, 108, 109, 103, 104), "down"
        final, hit = bar(14, 104, 114, 101.5, 113), _ec("high", "H14", 14, 114)
    e.on_bar(bar(11, *inside))
    if not gap:
        e.on_bar(bar(12, *inside))
    assert e.state is rz.RangeState.PENDING_STRETCH
    previous = copy.deepcopy(vars(e))
    for target, level in [("prior", D(105)), ("invalid", counter.c)]:
        assert e.on_bos(counter, direction, level, target, (), atr_prev=D(2)) == []
        assert vars(e) == previous
    if opposite:
        evs = e.on_bos(counter, direction, D(105), "opposite", (), atr_prev=D(2))
        assert [x.detail for x in evs] == ["opposite_bos"]
        assert e._bos_bar is None and e._stretch_from is None
        assert e.expires_idx is None and not e.range_id
        assert e._cycle_count == 1 and "opposite" in e._consumed_targets
    e.on_bar(counter)
    e.on_bar(final, edge_contacts=(hit,))
    if opposite:
        assert e.state is rz.RangeState.SEEK
        new = bar(15, counter.o, counter.h, counter.l, counter.c)
        assert e.on_bos(new, direction, D(105), "opposite", (), atr_prev=D(2)) == []
        assert e.on_bos(new, direction, D(105), "next", (), atr_prev=D(2))
        assert e._cycle_count == 2 and e.bos_idx == 15
    else:
        assert e.state is (rz.RangeState.EXPIRED if gap else rz.RangeState.ACTIVE)


@pytest.mark.parametrize("short", [True, False])
@pytest.mark.parametrize("body", [True, False])
@pytest.mark.parametrize("gap", [False, True])
def test_astra_c3_wait_transfer_then_confirm_or_gap(short, body, gap):
    from dataclasses import replace
    e = engine(rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4,
                                 anchor_basis="body" if body else "wick"))
    if short:
        e.on_bar(bar(4, 115, 117 if body else 115, 102, 107))
        b, moved = _B10_DOWN, bar(11, 103, 108, 98, 99)
        ep = replace(EPISODES[0], extreme_price=D(115),
                     seg_low=D(102 if body else 101), seg_low_idx=10)
        contacts = (_ec("high", "H4", 4, 115), _ec("low", "L10", 10, 101))
        direction, level = "down", "104"
        shift = _ec("low", "L11", 11, 98)
        right = (103, 109, 98 if body else 100, 102)
    else:
        e.on_bar(bar(4, 95, 108, 93 if body else 95, 106))
        b, moved = _B10, bar(11, 108, 113, 100, 112)
        ep = replace(EPISODES[0], seg_high=D(109 if body else 110), seg_high_idx=10)
        contacts = (_ec("low", "L4", 4, 95), _ec("high", "H10", 10, 110))
        direction, level = "up", "108"
        shift = _ec("high", "H11", 11, 113)
        right = (108, 114 if body else 111, 101, 109)
    _hist(e, range(5, 10), o="105", h="108", l="103", c="106")
    _bos(e, b=b, direction=direction, level=level, eps=(ep,), contacts=contacts)
    assert e.state is rz.RangeState.WAIT_PIVOT
    assert not e.on_bar(moved, edge_contacts=(shift,))
    assert e._pivot_need == 13 and e.expires_idx == 14
    if not gap:
        assert not e.on_bar(bar(12, *right))
    evs = e.on_bar(bar(13, *right))
    if gap:
        assert [ev.detail for ev in evs] == ["pivot_false"]
        e.on_bar(bar(14, *right))
        assert e.state is rz.RangeState.EXPIRED
    else:
        assert [(ev.detail, ev.idx) for ev in evs] == [
            ("pivot_confirmed", 13), ("active", 13)]
        assert e.state is rz.RangeState.ACTIVE
        assert (e.left_low_id if short else e.left_high_id) == shift.object_id
        if body:
            # Уже активный диапазон расширяется по тени независимо от basis.
            events = e.on_bar(bar(14, *right), edge_contacts=(
                _ec(shift.edge, "wick14", 14, 98 if short else 114),))
            assert [ev.kind for ev in events] == ["WICK_EXPANSION"]
            assert (e.left_low_id if short else e.left_high_id) == "wick14"


@pytest.mark.parametrize("parent_lost", [False, True])
def test_astra_c4_wait_pivot_and_parent_precedence(parent_lost):
    from dataclasses import replace
    e = engine(rz.RangeZoneConfig(tick_size=TICK, cycle_bos_count=2))
    e.on_bos(bar(5, 94, 98, 93, 97), "up", D(96), "prior", (), atr_prev=D(2))
    ep = replace(EPISODES[0], extreme_idx=9, t=9, kind="sweep")
    _bos(e, eps=(ep,), contacts=(_ec("low", "L9", 9, 95),))
    assert e.state is rz.RangeState.WAIT_PIVOT
    old_id = e.range_id
    if parent_lost:
        e.note_parent(None, lost=True)
    b = bar(11, 108, 109, 103, 104)
    events = e.on_bos(b, "down", D(105), "opposite", (), atr_prev=D(2))
    assert [ev.kind for ev in events] == ["PARENT_LOST" if parent_lost else "EDGE_CANCEL"]
    assert events[0].range_id == old_id and e._cycle_count == 1
    assert e.bos_idx is None and e._pending_anchor is None and not e.range_id
    assert e.on_bar(b, edge_contacts=(_ec("high", "H11", 11, 109),)) == []
    assert e.state is rz.RangeState.SEEK


def test_astra_c21_naive_empty_and_nonfinite_contacts_are_not_candidates():
    from dataclasses import replace
    z = _ec("high", "Z", 11, 112)
    a = replace(z, object_id="A")
    bad = [replace(a, known_utc=a.known_utc.replace(tzinfo=None)),
           replace(a, touch_utc=None), replace(a, object_id=" "),
           replace(a, touch_price=D("NaN")), replace(a, zone_hi=D("Infinity")),
           replace(a, extreme_idx=True)]
    for facts in (bad + [z], [z] + bad):
        e, _ = _c11_long_flow({11: facts})
        assert e.left_high_id == "Z" and e.state is rz.RangeState.ACTIVE


@pytest.mark.parametrize("first_atr,expected", [(2, True), (1, False), (0, False)])
def test_astra_c21_episode_atr_before_first_touch(first_atr, expected):
    from dataclasses import replace
    e = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                                 left_mode="near", left_interaction_tol_atr=D("0.1")))
    _bos(e, contacts=(_ec("low", "L4", 4, 95),))
    e.on_bar(bar(11, 109, 112, 100, 111), atr_prev=D(first_atr))
    c = replace(_ec("high", "Y", 12, "112.2"), known_utc=_slot(11),
                first_contact_idx=11)
    e.on_bar(bar(12, 109, 112, 100, 111), atr_prev=D(10), edge_contacts=(c,))
    assert (e.state is rz.RangeState.ACTIVE) == expected


def test_astra_c21_missing_wick_source_stays_valid_after_history_roll():
    e = engine(rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos"))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, 95),))
    e.on_bar(bar(11, 109, 112, 95, 111),
             edge_contacts=(_ec("high", "H11", 11, 112),))
    assert e.state is rz.RangeState.ACTIVE
    for i in range(12, 1040):
        e.on_bar(bar(i, 108, 111, 100, 110))
        assert (e.left_low_id, e.left_high_id) == ("L4", "H11")
