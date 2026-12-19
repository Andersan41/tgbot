"""H-001: тесты strategy/dealing_range.py (синтетические свечи, без I/O)."""
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from strategy.dealing_range import (  # noqa: E402
    DealingRangeEngine,
    compute_atr,
    detect_fvgs,
    detect_order_blocks,
    detect_sweeps,
    exceeds_max_sl_atr,
    sl_live_floor_dist,
)

# ── Синтетические данные ────────────────────────────────────────────────────
# Бычий fallback-сценарий (4h, swing_window=2, strict=True):
#   * диапазон 100–105.5 с двойным дном на 100 (idx4) и вершиной 105.5 (idx2);
#   * пуллбек к дну на idx10 (100.0) → импульс, FVG на idx12;
#   * без ребаланса → fallback: dr_low = минимум начала импульса (100.0);
#   * close[idx13] > подтверждённый свинг-хай (103.4) → тело ломает вверх.
# Индексы баров: 0..16 (плюс 17 для invalidation).
FALLBACK_BULL = [
    (101.0, 102.0, 100.8, 101.5),   # 0
    (101.5, 103.5, 101.2, 103.2),   # 1
    (103.2, 105.5, 102.9, 105.0),   # 2  swing high 105.5 (набл. 4)
    (105.0, 105.2, 103.0, 103.4),   # 3
    (103.4, 103.8, 100.0, 100.6),   # 4  swing low 100.0 (набл. 6)
    (100.6, 102.0, 100.3, 101.6),   # 5
    (101.6, 103.0, 101.2, 102.6),   # 6
    (102.6, 103.4, 102.2, 103.0),   # 7  swing high 103.4 (набл. 9)
    (103.0, 103.2, 101.8, 102.2),   # 8
    (102.2, 103.2, 101.5, 101.8),   # 9
    (101.8, 102.4, 100.0, 101.2),   # 10 swing low 100.0 (набл. 12) — старт импульса
    (101.2, 103.0, 101.0, 104.0),   # 11
    (102.8, 104.5, 102.6, 104.2),   # 12 FVG: low 102.6 > high[10] 102.4
    (104.2, 104.9, 102.8, 104.6),   # 13 close 104.6 > 103.4 → build (fallback)
    (104.6, 105.6, 104.2, 105.4),   # 14 continuation BOS
    (105.4, 106.0, 104.6, 105.8),   # 15 continuation BOS → dr_high = 106.0
    (105.8, 106.5, 99.2, 100.8),    # 16 Expansion: low 99.2 < 100.0, close внутри
    (100.8, 101.5, 97.5, 98.0),     # 17 Invalidation: close 98.0 < 99.2
]

# Рейндж без перебития телом → всегда FLAT.
FLAT_RANGE = [
    (100.0, 101.0, 99.6, 100.6),
    (100.6, 102.0, 100.3, 101.7),
    (101.7, 103.0, 101.5, 102.6),   # 2  swing high 103.0 (набл. 4)
    (102.6, 102.8, 101.0, 101.4),
    (101.4, 101.9, 100.4, 100.8),
    (100.8, 101.2, 99.8, 100.1),
    (100.1, 100.5, 99.0, 99.4),     # 6  swing low 99.0 (набл. 8)
    (99.4, 100.6, 99.2, 100.2),
    (100.2, 101.4, 100.0, 101.0),   # 8  подтверждение дна
    (101.0, 102.0, 100.7, 101.6),
    (101.6, 102.5, 101.3, 102.1),   # 10 swing high 102.5 (набл. 12)
    (102.1, 102.3, 101.4, 101.8),
    (101.8, 102.0, 101.0, 101.3),   # 12 close внутри всех подтверждённых свингов
    (101.3, 101.9, 100.9, 101.5),
    (101.5, 102.2, 101.2, 101.9),
]


def make_df(rows, freq="4h"):
    idx = pd.date_range("2024-01-01", periods=len(rows), freq=freq, tz="UTC")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)
    df["volume"] = 100.0
    return df


def mirror_rows(rows, mid=210.0):
    """Зеркальный рынок: бычий сценарий → медвежий (x' = mid - x)."""
    return [(mid - o, mid - l, mid - h, mid - c) for (o, h, l, c) in rows]


def run_engine(rows, upto=None, **kw):
    df = make_df(rows)
    eng = DealingRangeEngine(df, **kw)
    last = len(df) - 1 if upto is None else upto
    for i in range(last + 1):
        eng.on_bar(i)
    return eng


def snapshot(state):
    return (
        state.cycle, state.dr_low, state.dr_high, state.eq,
        tuple((t.kind, t.top, t.bottom, t.created_idx)
              for t in state.active_triggers),
    )


# ── 1. FLAT: нет перебития телом → сигналов нет ────────────────────────────

def test_flat_no_signals():
    eng = run_engine(FLAT_RANGE)
    st = eng.state
    assert st.cycle == "FLAT"
    assert not st.active
    assert st.dr_low is None and st.dr_high is None and st.eq is None
    assert st.active_triggers == []
    ok, reason = eng.can_enter(100.5, "bullish")
    assert not ok and reason == "no_active_dr"


# ── 2. Expansion: фитиль расширяет, тело внутри ────────────────────────────

def test_expansion_wick_extends_range():
    eng = run_engine(FALLBACK_BULL, upto=16)
    st = eng.state
    assert st.active and st.cycle == "BULLISH"
    assert st.dr_low == pytest.approx(99.2)          # low бара 16
    assert st.dr_high == pytest.approx(106.0)
    assert st.eq == pytest.approx((99.2 + 106.0) / 2.0)


# ── 3. Invalidation: тело ломает границу ────────────────────────────────────

def test_invalidation_body_break():
    eng = run_engine(FALLBACK_BULL, upto=17)
    st = eng.state
    assert st.cycle == "BEARISH"
    assert not st.active
    assert st.dr_low is None and st.dr_high is None and st.eq is None
    assert st.created_ts is None and st.active_triggers == []
    ok, reason = eng.can_enter(100.0, "bearish")
    assert not ok and reason == "no_active_dr"


# ── 4. Fallback без ребаланса → dr_low = начало импульса/FVG ───────────────

def test_fallback_dr_low_at_impulse_start():
    df = make_df(FALLBACK_BULL)
    # На баре 13: свежий FVG (idx12), ребаланса нет → fallback.
    eng = DealingRangeEngine(df, strict_left_interaction=True)
    for i in range(14):          # бары 0..13 включительно
        eng.on_bar(i)
    st = eng.state
    assert st.active and st.cycle == "BULLISH"
    assert st.bos_bar_idx == 13
    assert st.dr_low == pytest.approx(100.0)         # min low[10..13]
    assert st.dr_high == pytest.approx(104.9)        # max high[10..13]
    # Строгий режим: взаимодействие слева найдено (дно 100.0 idx4, вершина 105.5).
    # Без строгого режима сборка происходит раньше (бар 12) — тот же якорь.
    eng_loose = DealingRangeEngine(df, strict_left_interaction=False)
    for i in range(14):
        eng_loose.on_bar(i)
    assert eng_loose.state.active
    assert eng_loose.state.dr_low == pytest.approx(100.0)


# ── 5. Зоны входа: eq запрещён, неверная зона запрещена ─────────────────────

def test_entry_zone_gates():
    eng = run_engine(FALLBACK_BULL, upto=15)
    st = eng.state
    assert st.active and st.eq == pytest.approx(103.0)   # (100 + 106) / 2

    assert eng.can_enter(101.5, "bullish") == (True, "ok")
    assert eng.can_enter(103.0, "bullish") == (False, "at_or_above_eq")
    assert eng.can_enter(104.5, "bullish") == (False, "in_premium")
    # Продажа в Discount (при бычьем цикле) — не то направление/зона.
    assert eng.can_enter(101.5, "bearish") == (False, "wrong_cycle")
    # Выход за границу диапазона.
    assert eng.can_enter(99.5, "bullish") == (False, "outside_range")
    # Глубина зоны: fib-позиция 0 — dr_low, 1 — dr_high.
    assert eng.zone_depth(101.5) == pytest.approx(0.25)
    assert eng.zone_depth(104.0) == pytest.approx(0.6667, abs=1e-3)


# ── 6. Отсутствие lookahead: срез df[:k+1] == полный df на T_k ─────────────

@pytest.mark.parametrize("k", [5, 11, 12, 13, 15, 16])
def test_no_lookahead_slice_invariance(k):
    df = make_df(FALLBACK_BULL)
    full = DealingRangeEngine(df, strict_left_interaction=True)
    for i in range(len(df)):
        full.on_bar(i)
        if i == k:
            expected = snapshot(full.state)

    sliced = DealingRangeEngine(df.iloc[:k + 1], strict_left_interaction=True)
    for i in range(k + 1):
        sliced.on_bar(i)
    assert snapshot(sliced.state) == expected

    # Примитивы на срезе идентичны отфильтрованным примитивам полного df.
    assert detect_fvgs(df.iloc[:k + 1]) == [
        z for z in detect_fvgs(df) if z.observed_idx <= k]
    atr_full = compute_atr(df).iloc[k]
    atr_slice = compute_atr(df.iloc[: k + 1]).iloc[k]
    if pd.notna(atr_full):
        assert atr_slice == pytest.approx(atr_full)
    else:
        assert pd.isna(atr_slice)
    for full_list, slice_list in (
        (detect_sweeps(df, 2), detect_sweeps(df.iloc[: k + 1], 2)),
    ):
        assert slice_list == [s for s in full_list if s.observed_idx <= k]


# ── 7. sl_live_floor, ATR-кап и интеграция с execution.costs ───────────────

def test_sl_live_floor_and_atr_cap():
    # Структурный стоп уже проходит пол → остаётся как есть.
    assert sl_live_floor_dist(100.0, 98.5, atr=1.0) == pytest.approx(1.5)
    # Микро-стоп поднимается до max(1% цены, 1.0*ATR).
    assert sl_live_floor_dist(100.0, 99.8, atr=1.0) == pytest.approx(1.0)
    assert sl_live_floor_dist(100.0, 99.8, atr=0.5) == pytest.approx(1.0)
    # ATR-кап бота: 3.5 > 3.0*1.0 → отклоняется; 2.9 → проходит.
    assert exceeds_max_sl_atr(3.5, 1.0) is True
    assert exceeds_max_sl_atr(3.0, 1.0) is False
    assert exceeds_max_sl_atr(2.9, 1.0) is False


def test_costs_integration_net_r():
    from config.settings import config
    from execution.costs import ExitLeg, cost_params_from_config, position_costs

    params = cost_params_from_config(config, funding_model="continuous")
    entry_at = datetime(2024, 1, 1, tzinfo=timezone.utc)
    exit_at = entry_at + timedelta(days=3)
    pos = position_costs(
        params, direction="BUY", entry_price=100.0, entry_at=entry_at,
        legs=[ExitLeg(exit_price=105.0, exit_at=exit_at, share=1.0)],
    )
    risk_pct = abs(100.0 - 99.0) / 100.0 * 100.0     # sl_live_floor dist = 1.0
    gross_r = pos.gross_pct / risk_pct
    net_r = pos.net_pct / risk_pct
    assert gross_r == pytest.approx(5.0)             # 100 → 105 = 5.0%
    assert net_r < gross_r                           # комиссии + funding
    assert pos.fee_pct > 0


# ── Дополнительно: зеркальный медвежий сценарий ────────────────────────────

def test_bearish_mirror_build_and_gates():
    eng = run_engine(mirror_rows(FALLBACK_BULL), upto=13)
    st = eng.state
    assert st.active and st.cycle == "BEARISH"
    assert st.dr_high == pytest.approx(110.0)        # зеркало дна 100.0 (210-100)
    assert st.dr_low == pytest.approx(105.1)         # зеркало 104.9
    assert st.eq == pytest.approx(107.55)
    assert eng.can_enter(108.0, "bearish")[0] is True
    assert eng.can_enter(108.0, "bullish") == (False, "wrong_cycle")
    assert eng.can_enter(104.0, "bearish") == (False, "in_discount")


# ── Дополнительно: модуль не читает глобальный config ──────────────────────

def test_module_does_not_import_config():
    import strategy.dealing_range as mod
    src = open(mod.__file__, encoding="utf-8").read()
    assert "from config" not in src
    assert "import config" not in src
