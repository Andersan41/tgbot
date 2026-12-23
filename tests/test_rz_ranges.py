"""T0A · test_rz_ranges: раздел 3.3 — автомат диапазонов. Каждый переход
в обе стороны, равенство и отклонение на один тик, последний допустимый и
первый недопустимый бары."""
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
    дотягивается баром bos_idx+1). atr_prev замораживает A версии."""
    b = bar(bos_idx, "102", "110", "101.5", "109")
    evs = eng.on_bos(b, "up", D("108"), "tgt1", EPISODES,
                     atr_prev=atr_prev)
    assert eng.state is rz.RangeState.PENDING_STRETCH
    b2 = bar(bos_idx + 1, "109", "112", "95", "111")
    evs += eng.on_bar(b2)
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
    snap = eng.snapshot(bar(11, "109", "112", "95", "111"))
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
    """Растяжение: на баре b+stretch_ttl касание опорного края ещё
    активирует диапазон (последний допустимый), отсутствие касания ->
    EXPIRED (первый недопустимый)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    # Случай A: касание ровно на дедлайне -> ACTIVE.
    eng = engine(cfg)
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", EPISODES, atr_prev=D("2"))
    # Бары 11..13 без касания опорного края (low выше 95).
    for i in range(11, 14):
        eng.on_bar(bar(i, "109", "113", "100", "112"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # Дедлайн = 10 + 4 = 14: касание low=95 -> ACTIVE.
    evs = eng.on_bar(bar(14, "112", "114", "95", "113"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "CONTACT" for e in evs)
    # Случай B: тот же дедлайн без касания -> EXPIRED.
    eng2 = engine(cfg)
    eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", EPISODES, atr_prev=D("2"))
    for i in range(11, 14):
        eng2.on_bar(bar(i, "109", "113", "100", "112"))
    evs = eng2.on_bar(bar(14, "112", "114", "100", "113"))
    assert eng2.state is rz.RangeState.EXPIRED
    assert any(e.kind == "EXPIRED" for e in evs)
    # Случай C: касание после дедлайна (первый недопустимый бар).
    eng3 = engine(cfg)
    eng3.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", EPISODES, atr_prev=D("2"))
    for i in range(11, 14):
        eng3.on_bar(bar(i, "109", "113", "100", "112"))
    eng3.on_bar(bar(14, "112", "114", "100", "113"))   # дедлайн без касания
    assert eng3.state is rz.RangeState.EXPIRED
    # Касание после дедлайна не оживляет терминальное состояние.
    evs = eng3.on_bar(bar(15, "114", "116", "95", "115"))
    assert eng3.state is rz.RangeState.EXPIRED
    assert evs == [] or all(e.kind != "CONTACT" for e in evs)


def test_wait_pivot_confirms_on_right_bars():
    """WAIT_PIVOT: до fractal_lr правых баров состояние сохраняется;
    подтверждение опоры переводит в PENDING_STRETCH, затем касание
    опорного края активирует диапазон. Опора завершается строго до b."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4,
                             fractal_lr=(3, 3))
    eng = engine(cfg)
    ep = (rz.AnchorEpisode(t=9, extreme_idx=9, extreme_price=D("95"),
                           kind="sweep", fill=D("0.4")),)
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert eng.expires_idx == 14
    # Бар 11: правых баров ещё нет (нужен idx >= 9+3).
    evs = eng.on_bar(bar(11, "109", "113", "105", "112"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert evs == []
    # Бар 12: опора подтверждена -> PENDING_STRETCH, край дотянут.
    evs = eng.on_bar(bar(12, "112", "114", "105", "113"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("95")
    assert eng.dr_high == D("114")
    assert any("pivot_confirmed" in (e.detail or "") for e in evs)
    # Касание опорного края -> ACTIVE.
    evs = eng.on_bar(bar(13, "113", "115", "95", "114"))
    assert eng.state is rz.RangeState.ACTIVE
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
    eng2 = engine()
    b = bar(10, "108", "108.5", "101", "102")
    eng2.on_bos(b, "down", D("104"), "tgt1",
                (rz.AnchorEpisode(t=5, extreme_idx=4,
                                  extreme_price=D("115"), kind="fvg",
                                  fill=D("0.3")),),
                atr_prev=D("2"))
    eng2.on_bar(bar(11, "102", "115", "101", "103"))   # касание + дотяжка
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
    eng.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
               "tgt1",
               (rz.AnchorEpisode(t=5, extreme_idx=4,
                                 extreme_price=D("115"), kind="fvg",
                                 fill=D("0.3")),),
               atr_prev=D("4"))
    eng.on_bar(bar(11, "102", "115", "101", "103"))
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
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("106"),
                           kind="fvg", fill=D("0.3")),)
    eng.on_bos(bar(10, "106", "106.5", "103.5", "104"), "down", D("105"),
               "tgt1", ep, atr_prev=D("1.2"))
    eng.on_bar(bar(11, "105", "106", "104", "105.5"))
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
    """SHORT-диапазон [101,115] в immediate-режиме."""
    eng = engine()
    eng.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
               "tgt1",
               (rz.AnchorEpisode(t=5, extreme_idx=4,
                                 extreme_price=D("115"), kind="fvg",
                                 fill=D("0.3")),),
               atr_prev=D("2"))
    eng.on_bar(bar(11, "102", "115", "101", "103"))
    assert eng.state is rz.RangeState.ACTIVE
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
    высокий максимум SHORT — раньше стороны были перепутаны."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, test_selector="extreme")
    eng = engine(cfg)
    eps = (
        rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("97"),
                         kind="contact", fill=D("0.5")),
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("93"),
                         kind="contact", fill=D("0.5")),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                         kind="contact", fill=D("0.5")),
    )
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", eps, atr_prev=D("2"))
    assert eng.dr_low == D("93")              # самый низкий минимум LONG
    # Зеркально: SHORT берёт самый высокий максимум.
    eng2 = engine(cfg)
    eps2 = (
        rz.AnchorEpisode(t=6, extreme_idx=5, extreme_price=D("113"),
                         kind="contact", fill=D("0.5")),
        rz.AnchorEpisode(t=4, extreme_idx=3, extreme_price=D("117"),
                         kind="contact", fill=D("0.5")),
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("115"),
                         kind="contact", fill=D("0.5")),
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
    # Поздний бар экстремума при равном t.
    eps4 = (
        rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("93"),
                         kind="fvg", fill=D("0.5"), object_id="p1"),
        rz.AnchorEpisode(t=5, extreme_idx=6, extreme_price=D("96"),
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
    evs = eng.on_bos(b, "up", D("108"), "tgt1", (), atr_prev=D("2"))
    # LONG: D=L[b], U=max(H[b..b])=H[b] — оба края по реальным ценам b.
    assert eng.dr_low == D("101.5") and eng.dr_high == D("110")
    assert eng.low_idx == 10 and eng.high_idx == 10
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any(e.kind == "ANCHOR" for e in evs)
    # Зеркально SHORT: U=H[b], D=L[b].
    eng_s = engine(cfg)
    eng_s.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
                 "tgt1", (), atr_prev=D("2"))
    assert eng_s.dr_high == D("108.5") and eng_s.dr_low == D("101")
    # При both_pivots единственный бар b недопустим -> ветвь отклонена.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK,
                              no_rebalance_fallback="bos_bar")
    eng2 = engine(cfg2)
    evs2 = eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up",
                       D("108"), "tgt1", (), atr_prev=D("2"))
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
                "tgt1", (), atr_prev=D("2"))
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
    """PENDING с фиксированным нижним краем 95 и дотянутым верхом 112."""
    eng = engine(cfg) if cfg is not None else engine()
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", EPISODES, atr_prev=D("2"))
    eng.on_bar(bar(11, "109", "112", "100", "111"))   # U=112, маска чиста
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
    ep = (rz.AnchorEpisode(t=8, extreme_idx=7, extreme_price=D("95"),
                           kind="fvg", fill=D("0.5"),
                           seg_high=D("112"), seg_high_idx=11,
                           seg_low=D("90"), seg_low_idx=9),)
    evs = eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                     "tgt1", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert eng.expires_idx == 18                    # b + stretch_ttl
    # 11 и 12: правые бары extreme/seg_low уже есть, но seg_high_idx=11
    # требует 11+2=13 — подтверждения ещё нет.
    assert eng.on_bar(bar(11, "106", "108", "100", "105")) == []
    evs = eng.on_bar(bar(12, "105", "107", "101", "104"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert not any("pivot_confirmed" in (e.detail or "") for e in evs)
    # 13 == need: подтверждение, границы по опоре и второму краю участка.
    evs = eng.on_bar(bar(13, "104", "108", "100", "105"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("pivot_confirmed" in (e.detail or "") for e in evs)
    assert eng.dr_low == D("95") and eng.low_idx == 7
    assert eng.dr_high == D("112") and eng.high_idx == 11
    assert eng.eq == D("103.5")
    # Контакт на последующем баре активирует диапазон.
    evs = eng.on_bar(bar(14, "105", "108", "95", "100"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "CONTACT" for e in evs)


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
    # Свежий BOS за новой целью создаёт новую гипотезу с новым ID.
    ep = (rz.AnchorEpisode(t=10, extreme_idx=9, extreme_price=D("94"),
                           kind="sweep", fill=D("0.3")),)
    evs = eng.on_bos(bar(13, "96", "100", "95", "99"), "up", D("97"),
                     "tgt2", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.range_id and eng.range_id != old_id
    evs = eng.on_bar(bar(14, "97", "113", "94", "110"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "CONTACT" for e in evs)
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
    """ACTIVE на H4: D=100, U=110, τ=0.01 (контроль №1, адд. 3.2)."""
    cfg = cfg if cfg is not None else rz.RangeZoneConfig(tick_size=TICK)
    eng = engine(cfg, tf=rz.TF.H4)
    if side == "up":
        ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("100"),
                               kind="fvg", fill=D("0.3")),)
        eng.on_bos(bar(10, "102", "110", "99.5", "109", tf=rz.TF.H4),
                   "up", D("108"), "tgt1", ep, atr_prev=D("2"))
        eng.on_bar(bar(11, "108", "110", "100", "109", tf=rz.TF.H4))
    else:
        ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("110"),
                               kind="fvg", fill=D("0.3")),)
        eng.on_bos(bar(10, "108", "110.5", "101", "102", tf=rz.TF.H4),
                   "down", D("104"), "tgt1", ep, atr_prev=D("2"))
        eng.on_bar(bar(11, "108", "110", "100", "101", tf=rz.TF.H4))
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
    вместе с ценой; касание фиксированного края даёт ACTIVE с непустым ID."""
    eng = engine()
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", EPISODES, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    # A03: происхождение датировано опорной свечей (extreme_idx=4), не BOS.
    assert eng.anchor_ref_ts == bar(4, "102", "110", "101.5", "109").open_ts
    assert eng.dr_low == D("95") and eng.low_idx == 4
    assert eng._missing_edge == "high"
    eng.on_bar(bar(11, "109", "112", "100", "111"))
    assert eng.dr_high == D("112") and eng.high_idx == 11
    assert eng._missing_edge is None
    eng.on_bar(bar(12, "111", "114", "104", "113"))
    assert eng.dr_high == D("114") and eng.high_idx == 12
    assert eng.state is rz.RangeState.PENDING_STRETCH
    evs = eng.on_bar(bar(13, "110", "113", "95", "112"))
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
    # Ложное окно второго края участка (seg_high) до подтверждения.
    cfg2 = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=8,
                              fractal_lr=(2, 2))
    ep2 = (rz.AnchorEpisode(t=8, extreme_idx=7, extreme_price=D("95"),
                            kind="fvg", fill=D("0.5"),
                            seg_high=D("112"), seg_high_idx=11),)
    eng2 = engine(cfg2)
    eng2.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
                "tgt1", ep2, atr_prev=D("2"))
    assert eng2.state is rz.RangeState.WAIT_PIVOT
    assert eng2.expires_idx == 18
    eng2.on_bar(bar(11, "108", "111", "100", "110"))
    evs2 = eng2.on_bar(bar(12, "110", "113", "102", "111"))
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
    """Контроль №2 (reclaim_window): [105,110], max_dev_atr=0.25, N=2."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, dr_break_mode="reclaim_window",
                             max_dev_atr=D("0.25"), max_dev_bars=2)
    eng = engine(cfg, tf=rz.TF.H4)
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("105"),
                           kind="fvg", fill=D("0.3"),
                           seg_high=D("110"), seg_high_idx=8),)
    eng.on_bos(bar(10, "106", "109", "104", "108", tf=rz.TF.H4), "up",
               D("107"), "tgt1", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert eng.dr_low == D("105") and eng.dr_high == D("110")
    assert eng.low_idx == 4 and eng.high_idx == 8
    eng.on_bar(bar(11, "108", "110", "105", "109", tf=rz.TF.H4))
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
    для вывода UTC контакта по индексу (R1-01.2)."""
    eng = engine(cfg if cfg is not None else CFG, tf=rz.TF.H4)
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                           kind="fvg", fill=D("0.3")),)
    eng.on_bos(bar(10, "102", "110", "101.5", "109", tf=rz.TF.H4), "up",
               D("108"), "tgt1", ep, atr_prev=D("2"))
    eng.on_bar(bar(11, "109", "112", "95", "111", tf=rz.TF.H4))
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
    return (eng.state, eng.version, eng.range_id, eng.cause_id,
            eng.parent_snapshot, set(eng._consumed_targets))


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
