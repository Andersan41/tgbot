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
BASE = rz.utc(2026, 1, 5, 0, 0)


def bar(idx, o, h, l, c, tf=rz.TF.H1):
    return rz.Bar(symbol="BTC/USDT", tf=tf, idx=idx,
                  open_ts=BASE + timedelta(hours=int(idx)),
                  o=D(str(o)), h=D(str(h)), l=D(str(l)), c=D(str(c)),
                  v=D("10"), present_15m=4 if tf is rz.TF.H1 else 1)


def engine(cfg=CFG):
    return rz.RangeEngine(cfg, symbol="BTC/USDT", tf=rz.TF.H1,
                          segment_id="seg", config_hash="h")


EPISODES = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                             kind="fvg", fill=D("0.3")),)


def to_active(eng, bos_idx=10):
    """SEEK -> PENDING_STRETCH -> ACTIVE (левая граница 95, правая
    дотягивается баром bos_idx+1)."""
    b = bar(bos_idx, "102", "110", "101.5", "109")
    evs = eng.on_bos(b, "up", D("108"), "tgt1", EPISODES, atr_prev=D("2"))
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
    опорного края активирует диапазон."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, stretch_ttl=4)
    eng = engine(cfg)
    ep = (rz.AnchorEpisode(t=10, extreme_idx=10, extreme_price=D("95"),
                           kind="sweep", fill=D("0.4")),)
    eng.on_bos(bar(10, "102", "110", "101.5", "109"), "up", D("108"),
               "tgt1", ep, atr_prev=D("2"))
    assert eng.state is rz.RangeState.WAIT_PIVOT
    assert eng.expires_idx == 14
    # Бар 11: правых баров ещё нет (нужен idx >= 10+2).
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
    ACTIVE; возврат позже d+max_dev_bars -> SEEK; продолжение пробоя
    позже срока -> INVALIDATED."""
    cfg = CFG_RECLAIM                           # max_dev_bars=2
    eng = engine(cfg)
    to_active(eng)                              # dr_low=95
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
    eng.on_bar(bar(30, "99", "99.5", "93", "94"))          # start=30
    assert eng.state is rz.RangeState.DEVIATING
    eng.on_bar(bar(31, "94", "94.5", "93.5", "93.8"))
    eng.on_bar(bar(32, "94", "94.5", "93.5", "93.8"))      # ==30+2, терпимо
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(33, "94", "100", "93.9", "99"))   # поздний возврат
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_EXPIRED" for e in evs)


def test_deviating_break_after_deadline_invalidates():
    cfg = CFG_RECLAIM
    eng = engine(cfg)
    to_active(eng)
    eng.on_bar(bar(20, "95", "95.5", "93", "94"))          # start=20
    assert eng.state is rz.RangeState.DEVIATING
    eng.on_bar(bar(21, "94", "94.5", "93.5", "93.8"))
    # Бар 23 (>20+2) с закрытием ниже — подтверждённый пробой.
    evs = eng.on_bar(bar(23, "93.8", "94", "92", "92.5"))
    assert eng.state is rz.RangeState.INVALIDATED
    assert any(e.kind == "RANGE_INVALIDATED" for e in evs)


def test_deviation_short_mirror():
    cfg = CFG_RECLAIM
    eng = engine(cfg)
    # SHORT-диапазон: [101, 115].
    eng.on_bos(bar(10, "108", "108.5", "101", "102"), "down", D("104"),
               "tgt1",
               (rz.AnchorEpisode(t=5, extreme_idx=4,
                                 extreme_price=D("115"), kind="fvg",
                                 fill=D("0.3")),),
               atr_prev=D("2"))
    eng.on_bar(bar(11, "102", "115", "101", "103"))
    assert eng.state is rz.RangeState.ACTIVE
    # Закрытие выше dr_high -> DEVIATING.
    eng.on_bar(bar(20, "115", "117", "114", "116"))
    assert eng.state is rz.RangeState.DEVIATING
    # Возврат в срок -> ACTIVE.
    evs = eng.on_bar(bar(21, "116", "116.5", "112", "113"))
    assert eng.state is rz.RangeState.ACTIVE
    assert any(e.kind == "RANGE_DEVIATION_RECLAIM" for e in evs)
    # Поздний возврат -> SEEK.
    eng.on_bar(bar(30, "113", "117", "112", "116"))
    assert eng.state is rz.RangeState.DEVIATING
    for i in (31, 32):
        eng.on_bar(bar(i, "116", "117", "115.5", "116.5"))
    assert eng.state is rz.RangeState.DEVIATING
    evs = eng.on_bar(bar(33, "116", "116.5", "112", "113"))
    assert eng.state is rz.RangeState.SEEK
    assert any(e.kind == "DEV_EXPIRED" for e in evs)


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


def test_snapshot_is_consistent_record():
    eng = engine()
    to_active(eng)
    snap = eng.snapshot(bar(11, "109", "112", "95", "111"))
    # Снимок проходит проверки контракта как RangeSnapshot.
    full = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=10,
                observed_idx=11,
                observed_at_utc=rz.utc(2026, 1, 5, 11),
                as_of_utc=rz.utc(2026, 1, 5, 11),
                segment_id="seg", config_hash="h",
                parent_ref=None, anchor_ref_ts=None,
                pending_since=11, expires_idx=22, transition=None,
                cause_id=eng.cause_id)
    full.update(snap)
    rec = rz.RangeSnapshot(**full)
    assert rec.state is rz.RangeState.ACTIVE
    assert rec.eq * 2 == rec.dr_low + rec.dr_high
