"""T0A · test_rz_candle_volume: раздел 3.5 (X-2) — контроль равенства при
V[p]=100/base=80/vol_mult=1.5, климакс, трёхзначные таблицы all3/any3,
режимы engulf, close_in_third на границе, off/UNKNOWN/wait_one."""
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
CFG = rz.RangeZoneConfig(tick_size=TICK)          # vol_mult=1.5, spike=2,
# small_body=0.25, long_wick=0.6, min_body_ratio=0.5, close_third=False,
# engulf_mode=body_close, volume_mode=previous.
CFG_SMA = rz.RangeZoneConfig(tick_size=TICK, volume_mode="sma")
CFG_BOTH = rz.RangeZoneConfig(tick_size=TICK, volume_mode="both")
CFG_OFF = rz.RangeZoneConfig(tick_size=TICK, volume_mode="off")
CFG_THIRD = rz.RangeZoneConfig(tick_size=TICK, close_third=True)
# Подтверждённый тип объёма (A10): положительные сравнения — только с
# явно заданным подтверждённым источником trades/ticks.
CFG_VOL = rz.RangeZoneConfig(tick_size=TICK, volume_kind="trades")
CFG_SMA_VOL = rz.RangeZoneConfig(tick_size=TICK, volume_mode="sma",
                                 volume_kind="trades")
CFG_BOTH_VOL = rz.RangeZoneConfig(tick_size=TICK, volume_mode="both",
                                  volume_kind="trades")
CFG_OFF_VOL = rz.RangeZoneConfig(tick_size=TICK, volume_mode="off",
                                 volume_kind="trades")
BASE = rz.utc(1970, 1, 1, 0, 0)      # эпоха UTC для индексов слотов


def bar(idx, o, h, l, c, v="10"):
    return rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=idx,
                  open_ts=BASE + timedelta(hours=int(idx)),
                  o=D(str(o)), h=D(str(h)), l=D(str(l)), c=D(str(c)),
                  v=D(str(v)) if v is not None else None, present_15m=4)


def ev(cfg=CFG):
    return rz.CandleVolumeEvaluator(cfg)


# ------------------------------------- контроль равенства (строка 1010 TZ)

def test_control_equality_v150_previous_vs_sma():
    """V[p]=100, base=80, vol_mult=1.5: V[k]=150 даёт ровно 1.5 и 1.875 —
    previous отклоняет (строгий >), sma принимает."""
    e = ev()
    vs_prev = e.volume_vs_prev(D("150"), D("100"))
    vs_sma = e.volume_vs_sma(D("150"), D("80"))
    assert vs_prev == D("1.5") and vs_sma == D("1.875")
    assert e.volume_rule("previous", vs_prev, None) is False
    assert ev(CFG_SMA).volume_rule("sma", None, vs_sma) is True
    # Тот же результат из evaluate: пары (p, k) достаточно.
    feats = ev(CFG_SMA_VOL).evaluate(bar(1, 101, 104, 98, 99, v="100"),
                                     bar(2, 99, 103, 98, 102, v="150"),
                                     rz.Side.LONG,
                                     vol_base_prev=D("100"),
                                     vol_base_sma=D("80"))
    assert feats["vol_vs_prev"] == D("1.5")
    assert feats["vol_vs_sma"] == D("1.875")
    assert feats["volume_engulf_confirm"] is True


def test_control_strict_boundary_v120():
    """V[k]=120: 120/80 = 1.5 ровно на пороге -> False (строгий знак)."""
    e = ev(CFG_SMA)
    assert e.volume_vs_sma(D("120"), D("80")) == D("1.5")
    assert e.volume_rule("sma", None, D("1.5")) is False
    # И previous: 120/100 = 1.2 < 1.5.
    assert e.volume_vs_prev(D("120"), D("100")) == D("1.2")
    assert ev().volume_rule("previous", D("1.2"), None) is False
    # На один тик выше порога — проходит.
    assert ev().volume_rule("previous", D("1.51"), None) is True


def test_control_climax_v170_body02():
    """V[k]=170, base=80, spike_mult=2, small_body=0.25: признак
    истощения истинен; без повышенного объёма — ложен."""
    e = ev()
    vs_sma = e.volume_vs_sma(D("170"), D("80"))
    assert vs_sma == D("2.125") and vs_sma > D("2")
    assert e.exhaustion(vs_sma, D("0.2"), D("0.1")) is True
    # Повышенный объём обязателен: 1.9 < 2 при малом теле -> False.
    assert e.exhaustion(D("1.9"), D("0.2"), D("0.1")) is False
    # Ветвь тени: тело большое, но доля тени >= long_wick.
    assert e.exhaustion(vs_sma, D("0.5"), D("0.7")) is True
    # Ровно на пороге spike_mult (строгий >) -> False.
    assert e.exhaustion(D("2"), D("0.2"), D("0.1")) is False
    # Неизвестный объём -> None (неизвестное сохраняется).
    assert e.exhaustion(None, D("0.2"), D("0.1")) is None


def test_volume_rule_off_returns_none():
    """volume_mode=off: множитель не применяется -> None и в confirm,
    и в climax; геометрия при этом сохраняется независимо."""
    e = ev(CFG_OFF)
    assert e.volume_rule("off", D("9"), D("9")) is None
    # Ложная геометрия достаточна для отказа даже при None-объёме.
    assert e.confirm(shape=False, body_ratio=D("0.9"),
                     close_in_third=True, volume_ok=None) is False
    # Истинная геометрия при None-объёме -> None (отложено).
    assert e.confirm(shape=True, body_ratio=D("0.9"),
                     close_in_third=True, volume_ok=None) is None
    # Климакс отключён полностью.
    assert e.exhaustion(D("9"), D("0.2"), D("0.1")) is None
    # Медвежья предыдущая (O=101>C=99), бычья текущая (O=99<C=102).
    feats = e.evaluate(bar(1, 101, 104, 98, 99),
                       bar(2, 99, 103, 98, 102), rz.Side.LONG,
                       vol_base_prev=D("100"), vol_base_sma=D("80"))
    assert feats["volume_engulf_confirm"] is None
    assert feats["climax"] is None
    # Геометрические компоненты при off остаются вычисленными.
    assert feats["polarity"] is True
    assert feats["body_engulf"] is True


def test_unknown_base_gives_none():
    """Отсутствующая/нулевая база -> UNKNOWN, не ноль."""
    e = ev()
    assert e.volume_vs_prev(D("150"), None) is None
    assert e.volume_vs_prev(D("150"), D("0")) is None
    assert e.volume_vs_prev(None, D("100")) is None
    assert e.volume_vs_sma(D("150"), None) is None
    assert e.volume_vs_sma(D("150"), D("0")) is None
    # Правило при неизвестной базе -> None (никогда не False/True).
    assert e.volume_rule("previous", None, None) is None
    assert e.volume_rule("sma", None, None) is None
    assert e.volume_rule("both", None, D("2")) is None
    assert e.volume_rule("both", D("2"), None) is None
    # Обе базы неизвестны в evaluate -> подтверждение отложено.
    feats = ev(CFG_VOL).evaluate(bar(1, 101, 104, 98, 99),
                                 bar(2, 99, 103, 98, 102), rz.Side.LONG)
    assert feats["vol_vs_prev"] is None
    assert feats["volume_engulf_confirm"] is None


def test_sma_base_missing_history():
    """N=8: нужны все 8 предшествующих свечей; пропуск/нулевой элемент
    внутри окна/не-Decimal/нулевой итог -> None (UNKNOWN); смена типа
    объёма или единицы внутри окна разрывает базу (A10)."""
    full = [D("80")] * 8
    assert rz.CandleVolumeEvaluator.sma_base(full, 8) == D("80")
    assert rz.CandleVolumeEvaluator.sma_base(full[:7], 8) is None
    assert rz.CandleVolumeEvaluator.sma_base(None, 8) is None
    assert rz.CandleVolumeEvaluator.sma_base([D("70")] * 7 + [None],
                                             8) is None
    assert rz.CandleVolumeEvaluator.sma_base([D("0")] * 8, 8) is None
    # Нулевой компонент ВНУТРИ окна тоже даёт UNKNOWN (не среднее).
    assert rz.CandleVolumeEvaluator.sma_base(
        [D("80")] * 7 + [D("0")], 8) is None
    # Смена типа внутри окна запрещает сравнение.
    assert rz.CandleVolumeEvaluator.sma_base([80] * 8, 8) is None
    # Окно возвращает среднее по последним N элементам.
    hist = [D("60")] * 4 + [D("100")] * 4
    assert rz.CandleVolumeEvaluator.sma_base(hist, 8) == D("80")
    # Подтверждённый однотипный источник и единица на всём окне.
    assert rz.CandleVolumeEvaluator.sma_base(
        full, 8, kinds=["trades"] * 8) == D("80")
    assert rz.CandleVolumeEvaluator.sma_base(
        full, 8, kinds=["trades"] * 7 + ["ticks"]) is None
    assert rz.CandleVolumeEvaluator.sma_base(
        full, 8, kinds=["trades"] * 7 + ["unavailable"]) is None
    assert rz.CandleVolumeEvaluator.sma_base(
        full, 8, units=["base"] * 8) == D("80")
    assert rz.CandleVolumeEvaluator.sma_base(
        full, 8, units=["base"] * 7 + ["quote"]) is None


# --------------------------------------------- трёхзначные таблицы all3/any3

def _ref_and(a, b, c):
    if a is False or b is False or c is False:
        return False
    if a is None or b is None or c is None:
        return None
    return True


def _ref_or(a, b, c):
    if a is True or b is True or c is True:
        return True
    if a is None or b is None or c is None:
        return None
    return False


_VALS = (True, False, None)


@pytest.mark.parametrize("a", _VALS)
@pytest.mark.parametrize("b", _VALS)
@pytest.mark.parametrize("c", _VALS)
def test_tri_and_full_table(a, b, c):
    assert rz.tri_and(a, b, c) is _ref_and(a, b, c)


@pytest.mark.parametrize("a", _VALS)
@pytest.mark.parametrize("b", _VALS)
@pytest.mark.parametrize("c", _VALS)
def test_tri_or_full_table(a, b, c):
    assert rz.tri_or(a, b, c) is _ref_or(a, b, c)


def test_tri_three_valued_semantics():
    # Ложь достаточна для отказа в конъюнкции даже с неизвестным.
    assert rz.tri_and(False, None, None) is False
    # Истина достаточна для принятия в дизъюнкции даже с неизвестным.
    assert rz.tri_or(True, None, None) is True
    # Неизвестное сохраняется, если исход не определён.
    assert rz.tri_and(True, None, True) is None
    assert rz.tri_or(False, None, False) is None
    # Двухоперандный свёрнутый вызов: нейтральный элемент не портит ответ.
    assert rz.tri_or(False, None, False) is None   # any3(a, b, False)
    assert rz.tri_and(True, None, True) is None    # all3(a, b, True)


# ------------------------------------------------- режимы engulf и компоненты

def test_shape_components_long():
    prev = bar(1, 100, 101, 97, 98)      # медвежья: C[p]=98 < O[p]=100
    cur = bar(2, 99, 103, 96, 102)       # бычья: C[k]=102 > O[k]=99
    e = ev()
    comps = e.shape_evidence(prev, cur, rz.Side.LONG)
    p_ok, engulf, cover, wick, rng = comps
    assert p_ok is True
    assert engulf is True                # C[k]=102 > O[p]=100
    assert cover is False                # O[k]=99 > C[p]=98 (не покрыло)
    assert wick is True                  # C[k]=102 > H[p]=101
    assert rng is True                   # L[k]=96 <= L[p]=97
    # Каждый режим берёт своё поле, компоненты сохраняются все.
    assert e.evidence_by_mode("body_close", comps) is True
    assert e.evidence_by_mode("body_cover", comps) is False
    assert e.evidence_by_mode("wick_close", comps) is True
    assert e.evidence_by_mode("range_cover", comps) is True
    with pytest.raises(ValueError) as ei:
        e.evidence_by_mode("bad_mode", comps)
    assert ei.value.args[0] == "RZ_BAD_ENGULF_MODE"


def test_shape_components_short_mirror():
    prev = bar(1, 98, 103, 97, 101)      # бычья: C[p]=101 > O[p]=98
    cur = bar(2, 100, 102, 95, 96)       # медвежья: C[k]=96 < O[k]=100
    e = ev()
    p_ok, engulf, cover, wick, rng = e.shape_evidence(prev, cur, rz.Side.SHORT)
    assert p_ok is True
    assert engulf is True                # C[k]=96 < O[p]=98
    assert cover is False                # O[k]=100 < C[p]=101 (не покрыло)
    assert wick is True                  # C[k]=96 < L[p]=97
    assert rng is False                  # H[k]=102 < H[p]=103
    assert e.evidence_by_mode("body_close",
                              (p_ok, engulf, cover, wick, rng)) is True


def test_doji_polarity_is_false_not_none():
    """Доджи даёт False (не None); ложная полярность гасит все производные."""
    prev = bar(1, 100, 101, 99, 100)     # доджи: O==C
    cur = bar(2, 99, 103, 98, 102)
    e = ev()
    assert e.polarity(prev, cur, rz.Side.LONG) is False
    p_ok, engulf, cover, wick, rng = e.shape_evidence(prev, cur,
                                                      rz.Side.LONG)
    assert engulf is False and wick is False
    assert cover is False and rng is False
    # Зеркально для SHORT: доджи на месте C[p].
    assert e.polarity(cur, prev, rz.Side.SHORT) is False


def test_three_valued_propagation_in_components():
    """None-полярность -> None в производных; False -> False."""
    prev = bar(1, 100, 101, 97, 98)
    cur = bar(2, 99, 103, 96, 102)
    # Прямые вызовы: p_ok=None -> None (неизвестное сохраняется).
    assert rz.CandleVolumeEvaluator.body_engulf(prev, cur, rz.Side.LONG,
                                                None) is None
    assert rz.CandleVolumeEvaluator.wick_close(prev, cur, rz.Side.LONG,
                                               None) is None
    assert rz.CandleVolumeEvaluator.body_cover(prev, cur, rz.Side.LONG,
                                               None) is None
    assert rz.CandleVolumeEvaluator.range_cover(prev, cur, rz.Side.LONG,
                                                None) is None
    # p_ok=False -> False (ложь достаточна для отказа).
    assert rz.CandleVolumeEvaluator.body_engulf(prev, cur, rz.Side.LONG,
                                                False) is False
    assert rz.CandleVolumeEvaluator.wick_close(prev, cur, rz.Side.LONG,
                                               False) is False
    # range_cover при wick=False -> False.
    assert rz.CandleVolumeEvaluator.range_cover(prev, cur, rz.Side.LONG,
                                                False) is False


# --------------------------------------------- close_in_third на границе

def test_close_in_third_long_boundary():
    """LONG: 3(C-L) >= 2R. Ровно 2R -> True, на тик меньше -> False."""
    # R=3 (H=103, L=100): 3(C-100)=6 при C=102 -> граница.
    exact = bar(2, 101, 103, 100, 102)
    assert rz.CandleVolumeEvaluator.close_in_third(exact, rz.Side.LONG) is True
    just_below = bar(3, 101, 103, 100, "101.99")
    assert rz.CandleVolumeEvaluator.close_in_third(just_below,
                                                   rz.Side.LONG) is False
    just_above = bar(4, 101, 103, 100, "102.01")
    assert rz.CandleVolumeEvaluator.close_in_third(just_above,
                                                   rz.Side.LONG) is True


def test_close_in_third_short_boundary():
    """SHORT: 3(C-L) <= R. Ровно R -> True, на тик больше -> False."""
    exact = bar(2, 100.5, 103, 100, 101)     # 3*(101-100)=3 == R=3
    assert rz.CandleVolumeEvaluator.close_in_third(exact, rz.Side.SHORT) is True
    just_above = bar(3, 100.5, 103, 100, "101.01")   # 3.03 > 3
    assert rz.CandleVolumeEvaluator.close_in_third(just_above,
                                                   rz.Side.SHORT) is False
    close_high = bar(4, 100.5, 103, 100, 103)        # 9 > 3
    assert rz.CandleVolumeEvaluator.close_in_third(close_high,
                                                   rz.Side.SHORT) is False
    deep = bar(5, 100.5, 103, 100, 100.5)    # 1.5 <= 3
    assert rz.CandleVolumeEvaluator.close_in_third(deep, rz.Side.SHORT) is True


def test_zero_range_gives_none():
    """Нулевой диапазон: отношения неизвестны -> None (не False)."""
    flat = bar(2, 100, 100, 100, 100)
    assert rz.CandleVolumeEvaluator.body_ratio(flat) is None
    assert rz.CandleVolumeEvaluator.wick_ratio(flat) is None
    assert rz.CandleVolumeEvaluator.close_in_third(flat, rz.Side.LONG) is None
    assert rz.CandleVolumeEvaluator.close_in_third(flat, rz.Side.SHORT) is None


def test_ratios_values():
    # R=8: тело 4 -> 0.5, самая длинная тень 2 -> 0.25.
    b = bar(2, 98, 104, 96, 102)
    assert rz.CandleVolumeEvaluator.body_ratio(b) == D("0.5")
    assert rz.CandleVolumeEvaluator.wick_ratio(b) == D("0.25")
    # Тело 2 -> 0.25, нижняя тень 4 -> 0.5.
    b2 = bar(3, 100, 104, 96, 102)
    assert rz.CandleVolumeEvaluator.body_ratio(b2) == D("0.25")
    assert rz.CandleVolumeEvaluator.wick_ratio(b2) == D("0.5")


# --------------------------------------------- confirm / close_third / off

def test_confirm_geometry_and_volume_conjunction():
    e = ev()
    # Истинная геометрия + ложный объём -> False (ложь достаточна).
    assert e.confirm(shape=True, body_ratio=D("0.9"),
                     close_in_third=True, volume_ok=False) is False
    # Ложная геометрия + None-объём -> False.
    assert e.confirm(shape=False, body_ratio=D("0.9"),
                     close_in_third=True, volume_ok=None) is False
    # body_ratio ровно на min_body_ratio -> True (>=).
    assert e.confirm(shape=True, body_ratio=D("0.5"),
                     close_in_third=True, volume_ok=True) is True
    assert e.confirm(shape=True, body_ratio=D("0.49"),
                     close_in_third=True, volume_ok=True) is False
    # Неизвестное тело сохраняется.
    assert e.confirm(shape=True, body_ratio=None,
                     close_in_third=True, volume_ok=True) is None
    # close_third включён: ложный признак тела гасит подтверждение.
    assert ev(CFG_THIRD).confirm(shape=True, body_ratio=D("0.9"),
                                 close_in_third=False,
                                 volume_ok=True) is False
    # close_third выключен: close_in_third игнорируется.
    assert e.confirm(shape=True, body_ratio=D("0.9"),
                     close_in_third=False, volume_ok=True) is True


def test_volume_rule_bad_mode():
    with pytest.raises(ValueError) as ei:
        ev().volume_rule("sometimes", None, None)
    assert ei.value.args[0] == "RZ_BAD_VOLUME_MODE"


def test_both_mode_requires_both_strict_exceedances():
    """both: оба строгих превышения; эквивалентно V[k] > mult*max(p, base)."""
    e = ev(CFG_BOTH)
    # vs_prev=1.6 > 1.5, vs_sma=1.4 <= 1.5 -> False.
    assert e.volume_rule("both", D("1.6"), D("1.4")) is False
    # Оба проходят -> True.
    assert e.volume_rule("both", D("1.6"), D("1.6")) is True
    # Ровно на пороге хотя бы в одном -> False.
    assert e.volume_rule("both", D("1.5"), D("2")) is False
    # Эквивалентность max(V[p], base) на контрольном примере.
    v_cur, v_p, base = D("170"), D("100"), D("80")
    expected = v_cur > D("1.5") * max(v_p, base)
    got = e.volume_rule("both", v_cur / v_p, v_cur / base)
    assert got is expected


# ------------------------------------------------------- wait_one и оценка

def test_wait_one_known_feature_returns_as_is():
    """wait_one: известное значение возвращается как есть; отсутствующий
    ключ — None (отложено, не False)."""
    e = ev(CFG_OFF_VOL)
    feats = e.evaluate(bar(1, 101, 104, 98, 99),
                       bar(2, 99, 103, 98, 102), rz.Side.LONG)
    assert feats["volume_engulf_confirm"] is None
    assert e.wait_one(feats, "polarity") is True
    assert e.wait_one(feats, "no_such_key") is None


def test_wait_one_k_plus_1_geometry_volume_structure():
    """A10 (обновлено в T0A-PATCH): перенос разрешён при spike_policy=
    wait_one и доказанном climax (features["climax"] is True); проверяются
    закрытие за H[k]/L[k], направленное тело и min_body_ratio, объём k+1,
    структура, срок, k+1 и запрет ICT. Прежние ожидания False/True при
    политике off заменены: off не включает ожидание (см.
    test_a10_wait_one_requires_proven_climax_and_policy и
    test_a10_wait_one_known_value_checked_after_conditions)."""
    e = ev(CFG_WAIT)                     # previous, mult=1.5, mbr=0
    prev = bar(1, 101, 102, 98, 99, v="170")
    cur = bar(2, 101.2, 106, 98, 101.5, v="170")   # H[k]=106, L[k]=98
    feats = e.evaluate(prev, cur, rz.Side.LONG,
                       vol_base_prev=None, vol_base_sma=D("60"))
    assert feats["volume_engulf_confirm"] is None
    assert feats["climax"] is True
    # Успех k+1: C=106.5 > H[k]=106; тело направлено; V 300/170 > 1.5.
    nxt = bar(3, 101.5, 107, 101.4, 106.5, v="300")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=True, deadline_ok=True) is True
    # Отказ по закрытию: C[k+1] == H[k] — равенство не проходит.
    eq_close = bar(3, 101.5, 107, 101.4, 106, v="300")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=eq_close, side=rz.Side.LONG,
                      structure_ok=True) is False
    # Отказ по телу: малое направленное тело при min_body_ratio=0.5.
    eh = ev(CFG_WAIT_HALF)
    fh = {"volume_engulf_confirm": None, "climax": True}
    small_body = bar(3, 106.1, 107, 106, 106.5, v="300")
    assert eh.wait_one(fh, "volume_engulf_confirm", cur_bar=cur,
                       next_bar=small_body, side=rz.Side.LONG,
                       structure_ok=True) is False
    # Отказ по объёму: V=200 -> 200/170 < 1.5.
    low_vol = bar(3, 101.5, 107, 101.4, 106.5, v="200")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=low_vol, side=rz.Side.LONG,
                      structure_ok=True) is False
    # Отказ структуры и просрочки (срок не продлевается).
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=False) is False
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=True, deadline_ok=False) is False
    # Неизвестный компонент (структура или объём) -> UNKNOWN.
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=None) is None
    no_vol = bar(3, 101.5, 107, 101.4, 106.5, v=None)
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=no_vol, side=rz.Side.LONG,
                      structure_ok=True) is None
    # Не тот бар (не k+1) -> перенос недействителен (None).
    far = bar(4, 101.5, 107, 101.4, 106.5, v="300")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=far, side=rz.Side.LONG,
                      structure_ok=True) is None
    # Исходный ICT не переносится даже при идеальном k+1.
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=True, is_ict=True) is None
    # SHORT-зеркало: C[k+1] < L[k] и доказанный climax на k.
    prev_s = bar(1, 99, 102, 98, 101, v="170")        # бычья
    cur_s = bar(2, 98.8, 102, 94, 98.5, v="170")      # медвежья, L[k]=94
    feats_s = e.evaluate(prev_s, cur_s, rz.Side.SHORT,
                         vol_base_prev=None, vol_base_sma=D("60"))
    assert feats_s["volume_engulf_confirm"] is None
    assert feats_s["climax"] is True
    nxt_s = bar(3, 94.1, 94.5, 93.5, 93.8, v="300")   # C=93.8 < L[k]=94
    assert e.wait_one(feats_s, "volume_engulf_confirm", cur_bar=cur_s,
                      next_bar=nxt_s, side=rz.Side.SHORT,
                      structure_ok=True) is True


def test_wait_one_off_uses_geometry_only():
    """A10 (переписано в T0A-PATCH): volume_mode=off отключает правило
    кульминации, а политика off не включает ожидание — wait_one не
    переносит (известное значение как есть, None остаётся None).
    Положительный контроль геометрии k+1 без объёма — в сценарии
    CFG_WAIT: test_wait_one_k_plus_1_geometry_volume_structure."""
    e = ev(CFG_OFF_VOL)
    prev = bar(1, 101, 104, 98, 99, v="100")
    cur = bar(2, 99, 103, 98, 102, v="100")
    feats = e.evaluate(prev, cur, rz.Side.LONG, vol_base_prev=D("100"),
                       vol_base_sma=D("80"))
    assert feats["volume_engulf_confirm"] is None
    assert feats["climax"] is None
    nxt = bar(3, 102.5, 105, 102, 104.5, v=None)
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=True) is None


def test_unavailable_and_kind_change_give_unknown():
    """A10: при volume_kind=unavailable числа объёма не используются
    (UNKNOWN); смена типа объёма против конфигурации — тоже UNKNOWN."""
    prev = bar(1, 101, 104, 98, 99, v="100")
    cur = bar(2, 99, 103, 98, 102, v="170")
    # Базовый CFG: volume_kind="unavailable", числа переданы — не берём.
    feats = ev(CFG).evaluate(prev, cur, rz.Side.LONG,
                             vol_base_prev=D("100"),
                             vol_base_sma=D("80"))
    assert feats["vol_vs_prev"] is None
    assert feats["vol_vs_sma"] is None
    assert feats["volume_engulf_confirm"] is None
    # Кульминация: пик объёма неизвестен, но форма False -> False.
    assert feats["climax"] is False
    # С неизвестной формой (доджи-диапазон) climax остаётся UNKNOWN.
    flat = ev(CFG).evaluate(prev, bar(2, 100, 100, 100, 100),
                            rz.Side.LONG)
    assert flat["climax"] is None
    # Геометрия независимо сохранена.
    assert feats["polarity"] is True and feats["body_engulf"] is True
    # Смена типа объёма (ticks вместо trades из конфигурации) -> UNKNOWN.
    feats2 = ev(CFG_VOL).evaluate(prev, cur, rz.Side.LONG,
                                  vol_base_prev=D("100"),
                                  vol_base_sma=D("80"), vol_kind="ticks")
    assert feats2["vol_vs_prev"] is None
    assert feats2["vol_vs_sma"] is None
    assert feats2["volume_engulf_confirm"] is None
    # Совпавший подтверждённый тип — числа используются.
    feats3 = ev(CFG_VOL).evaluate(prev, cur, rz.Side.LONG,
                                  vol_base_prev=D("100"),
                                  vol_base_sma=D("80"), vol_kind="trades")
    assert feats3["vol_vs_prev"] == D("1.7")
    assert feats3["volume_engulf_confirm"] is True


def test_both_false_and_unknown_is_false():
    """A10: в both ложь одного условия достаточна для отказа даже при
    неизвестном втором (False AND UNKNOWN = False)."""
    e = ev(CFG_BOTH_VOL)
    # previous ложь (1.4 <= 1.5), sma неизвестна -> False (не None).
    assert e.volume_rule("both", D("1.4"), None) is False
    assert e.volume_rule("both", None, D("1.4")) is False
    # Известная истина при неизвестном втором -> None (отложено).
    assert e.volume_rule("both", D("1.6"), None) is None
    assert e.volume_rule("both", None, D("1.6")) is None
    # Оба истинны -> True.
    assert e.volume_rule("both", D("1.6"), D("1.6")) is True


def test_evaluate_is_pairwise_and_deterministic():
    """Признаки считаются только по паре (p, k): повторный вызов с теми же
    входами даёт тот же словарь; будущая свеча в API не передаётся."""
    e = ev(CFG_VOL)
    prev = bar(1, 101, 104, 98, 99, v="100")    # медвежья
    cur = bar(2, 99, 103, 98, 102, v="170")     # бычья
    f1 = e.evaluate(prev, cur, rz.Side.LONG, vol_base_prev=D("100"),
                    vol_base_sma=D("80"))
    f2 = e.evaluate(prev, cur, rz.Side.LONG, vol_base_prev=D("100"),
                    vol_base_sma=D("80"))
    assert f1 == f2
    # Контроль V[k]=170: оба объёмных правила проходят.
    assert f1["vol_vs_prev"] == D("1.7")
    assert f1["vol_vs_sma"] == D("2.125")
    # Геометрия: P True, body_engulf True, тело 0.6 >= 0.5 -> подтверждение.
    assert f1["polarity"] is True and f1["body_engulf"] is True
    assert f1["volume_engulf_confirm"] is True
    # Климакс: 2.125 > 2 есть, но тело 0.6 > 0.25 и тень 0.2 < 0.6 -> False.
    assert f1["body_ratio"] == D("0.6")
    assert f1["wick_ratio"] == D("0.2")
    assert f1["climax"] is False
    # Независимые компоненты сохраняются все.
    for key in ("polarity", "body_engulf", "body_cover", "wick_close",
                "range_cover", "close_in_third", "body_ratio", "wick_ratio",
                "vol_vs_prev", "vol_vs_sma", "volume_engulf_confirm",
                "climax"):
        assert key in f1


# ------------------------------------------- A10-PATCH: wait_one и climax

CFG_WAIT = rz.RangeZoneConfig(tick_size=TICK, volume_kind="trades",
                              spike_policy="wait_one",
                              min_body_ratio=D("0"), small_body=D("0.25"),
                              long_wick=D("0.6"), spike_mult=D("2"),
                              vol_mult=D("1.5"), volume_mode="previous")
CFG_WAIT_HALF = rz.RangeZoneConfig(tick_size=TICK, volume_kind="trades",
                                   spike_policy="wait_one",
                                   min_body_ratio=D("0.5"),
                                   small_body=D("0.25"), long_wick=D("0.6"),
                                   spike_mult=D("2"), vol_mult=D("1.5"),
                                   volume_mode="previous")


def _wait_pair():
    """Пара (p, k): доказанный climax=True и неизвестный главный признак."""
    prev = bar(1, 101, 102, 98, 99, v="170")       # медвежья
    cur = bar(2, 101.2, 106, 98, 101.5, v="170")   # бычья, малое тело
    e = ev(CFG_WAIT)
    feats = e.evaluate(prev, cur, rz.Side.LONG,
                       vol_base_prev=None, vol_base_sma=D("60"))
    assert feats["volume_engulf_confirm"] is None
    assert feats["climax"] is True
    return e, prev, cur, feats


def _wait_next_long():
    """k+1 для LONG: C>H[k]=106, направленное тело, V=300>1.5*170."""
    return bar(3, 101.5, 107, 101.4, 106.5, v="300")


def test_a10_wait_one_requires_proven_climax_and_policy():
    """A10: перенос только при spike_policy=wait_one и доказанном
    climax=True; в off/veto и при неизвестном/ложном climax значение
    возвращается как есть (без ожидания)."""
    e, _, cur, feats = _wait_pair()
    nxt = _wait_next_long()
    # Позитивный контроль: политика wait_one + proven climax + k+1 ок.
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=True) is True
    # spike_policy=off: ожидания нет, известное None возвращается как есть.
    for cfg in (rz.RangeZoneConfig(tick_size=TICK, volume_kind="trades",
                                   min_body_ratio=D("0")),
                rz.RangeZoneConfig(tick_size=TICK, volume_kind="trades",
                                   min_body_ratio=D("0"),
                                   spike_policy="veto")):
        e2 = ev(cfg)
        assert e2.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                           next_bar=nxt, side=rz.Side.LONG,
                           structure_ok=True) is None
    # climax=False / None (не доказан) -> без ожидания.
    for climax_val in (False, None):
        f = {**feats, "climax": climax_val}
        assert e.wait_one(f, "volume_engulf_confirm", cur_bar=cur,
                          next_bar=nxt, side=rz.Side.LONG,
                          structure_ok=True) is None
    # volume_mode=off отключает правило кульминации и ожидание.
    cfg_off = rz.RangeZoneConfig(tick_size=TICK, volume_kind="trades",
                                 spike_policy="wait_one",
                                 volume_mode="off", min_body_ratio=D("0"))
    assert ev(cfg_off).wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                                next_bar=nxt, side=rz.Side.LONG,
                                structure_ok=True) is None


def test_a10_wait_one_known_value_checked_after_conditions():
    """A10: известное True не возвращается до проверки условий k+1;
    провал k+1 снимает намерение (False); известный False не спасается
    переносом; произвольный неизвестный ключ перенос не инициирует."""
    e, _, cur, feats = _wait_pair()
    known_true = {"volume_engulf_confirm": True, "climax": True}
    # k+1 не продолжает (C==H[k]): известное True не проходит без условий.
    eq_next = bar(3, 101.5, 107, 101.4, 106, v="300")
    assert e.wait_one(known_true, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=eq_next, side=rz.Side.LONG,
                      structure_ok=True) is False
    # Условия k+1 выполнены -> True подтверждается.
    assert e.wait_one(known_true, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=_wait_next_long(), side=rz.Side.LONG,
                      structure_ok=True) is True
    # Известный False: проваленный фильтр перенос не отменяет.
    known_false = {"volume_engulf_confirm": False, "climax": True}
    assert e.wait_one(known_false, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=_wait_next_long(), side=rz.Side.LONG,
                      structure_ok=True) is False
    # Произвольный неизвестный ключ не инициирует перенос даже при
    # идеальном k+1; отсутствующий ключ -> None.
    assert e.wait_one(feats, "no_such_key", cur_bar=cur,
                      next_bar=_wait_next_long(), side=rz.Side.LONG,
                      structure_ok=True) is None
    assert e.wait_one({**feats, "no_such_key": None}, "no_such_key",
                      cur_bar=cur, next_bar=_wait_next_long(),
                      side=rz.Side.LONG, structure_ok=True) is None
    assert e.wait_one(feats, "no_such_key") is None
    # Отсутствующий в словаре ключ -> None.
    assert e.wait_one({"climax": True}, "volume_engulf_confirm",
                      cur_bar=cur, next_bar=_wait_next_long(),
                      side=rz.Side.LONG, structure_ok=True) is None


def test_a10_wait_one_identity_conditions_and_external_true():
    """A10: k+1 того же инструмента, ТФ и сегмента; внешний structure_ok
    не единственное доказательство; ICT не переносится."""
    e, _, cur, feats = _wait_pair()
    nxt = _wait_next_long()
    # Чужой инструмент (тот же idx и ТФ) -> перенос недействителен.
    other = bar(3, 101.5, 107, 101.4, 106.5, v="300")
    from dataclasses import replace as _dc_replace
    other = _dc_replace(other, symbol="ETH/USDT")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=other, side=rz.Side.LONG,
                      structure_ok=True) is None
    # Чужой сегмент -> None; совпавший сегмент -> True.
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG, structure_ok=True,
                      cur_segment="seg", next_segment="other") is None
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG, structure_ok=True,
                      cur_segment="seg", next_segment="seg") is True
    # Внешний structure_ok=True не спасает проваленную геометрию/объём.
    short_close = bar(3, 101.5, 107, 101.4, 105.9, v="300")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=short_close, side=rz.Side.LONG,
                      structure_ok=True) is False
    low_vol = bar(3, 101.5, 107, 101.4, 106.5, v="200")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=low_vol, side=rz.Side.LONG,
                      structure_ok=True) is False
    # Неизвестная структура -> None; False -> False; дедлайн -> False.
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=None) is None
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG,
                      structure_ok=False) is False
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG, structure_ok=True,
                      deadline_ok=False) is False
    # Исходный ICT не переносится даже при идеальном k+1.
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.LONG, structure_ok=True,
                      is_ict=True) is None
    # Направленное тело и доля тела min_body_ratio на k+1.
    eh = ev(CFG_WAIT_HALF)
    fh = {"volume_engulf_confirm": None, "climax": True}
    ok_half = bar(3, 102, 107.5, 101.5, 107, v="300")   # тело 5/6 >= 0.5
    assert eh.wait_one(fh, "volume_engulf_confirm", cur_bar=cur,
                       next_bar=ok_half, side=rz.Side.LONG,
                       structure_ok=True) is True
    # Против направления: C>H[k], но тело медвежье.
    wrong_dir = bar(3, 106.5, 107, 106, 106.2, v="300")
    assert eh.wait_one(fh, "volume_engulf_confirm", cur_bar=cur,
                       next_bar=wrong_dir, side=rz.Side.LONG,
                       structure_ok=True) is False
    small_body = bar(3, 106.1, 107, 106, 106.5, v="300")  # 0.4/1.0 < 0.5
    assert eh.wait_one(fh, "volume_engulf_confirm", cur_bar=cur,
                       next_bar=small_body, side=rz.Side.LONG,
                       structure_ok=True) is False


def test_a10_wait_one_short_mirror_and_far_bar():
    """A10: зеркало SHORT (C[k+1]<L[k]) и недействительный далёкий бар."""
    e = ev(CFG_WAIT)
    prev = bar(1, 99, 102, 98, 101, v="170")       # бычья
    cur = bar(2, 98.8, 102, 94, 98.5, v="170")     # медвежья, малое тело
    # H[k]=102, L[k]=94; близкое закрытие < 94 при малом теле.
    feats = e.evaluate(prev, cur, rz.Side.SHORT,
                       vol_base_prev=None, vol_base_sma=D("60"))
    assert feats["volume_engulf_confirm"] is None
    assert feats["climax"] is True
    nxt = bar(3, 94.1, 94.5, 93.5, 93.8, v="300")   # C=93.8 < 94
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=nxt, side=rz.Side.SHORT,
                      structure_ok=True) is True
    eq_next = bar(3, 94.1, 94.5, 93.8, 94, v="300")  # C==L[k] -> отказ
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=eq_next, side=rz.Side.SHORT,
                      structure_ok=True) is False
    # Не k+1 (далёкий бар) -> None.
    far = bar(4, 94.1, 94.5, 93.5, 93.8, v="300")
    assert e.wait_one(feats, "volume_engulf_confirm", cur_bar=cur,
                      next_bar=far, side=rz.Side.SHORT,
                      structure_ok=True) is None
    # Без доказанного climax ожидания нет даже при идеальном k+1.
    assert e.wait_one({**feats, "climax": False}, "volume_engulf_confirm",
                      cur_bar=cur, next_bar=nxt, side=rz.Side.SHORT,
                      structure_ok=True) is None
