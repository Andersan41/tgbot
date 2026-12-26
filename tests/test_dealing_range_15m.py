"""H-001b/H-001c: тесты scripts/measure_dealing_range_15m.py (синтетические).

5 обязательных тестов H-001b:
  1. BUY исполняется на первом low <= L, gap-entry = open;
  2. SL на баре входа => мгновенный HIT_SL даже при задетом TP;
  3. TP на баре входа без SL => НЕ закрывает сделку на баре входа;
  4. не более 1 позиции на символ (assert_no_overlap);
  5. корректность t_weekly_mean и хронологического IS/OOS 60/40.

3 обязательных теста H-001c (--entry-mode market_4h_close):
  6. касание триггера баром i при удержанном DR => вход строго на open
     первого 15m-бара >= T_i (не по цене триггера L, без lookahead);
  7. нет входа, если бар i закрылся за границей DR (инвалидация) или
     open[t_0] уже за TP (сделка отработала на входе);
  8. корректная классификация close_still_in_zone vs close_past_eq.
"""
import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from strategy.dealing_range import DRState, TriggerZone  # noqa: E402

# Загрузка скрипта как модуля (scripts/ — не пакет).
_spec = importlib.util.spec_from_file_location(
    "measure_dealing_range_15m",
    os.path.join(ROOT, "scripts", "measure_dealing_range_15m.py"))
m15 = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = m15          # dataclass требует регистацию в sys.modules
_spec.loader.exec_module(m15)


# ── helpers ─────────────────────────────────────────────────────────────────

def _close_ts(n: int, start: str = "2026-01-01") -> pd.DatetimeIndex:
    """Метки ЗАКРЫТИЯ баров 15m (открытие + 15м)."""
    opens = pd.date_range(start, periods=n, freq="15min", tz="UTC")
    return opens + pd.Timedelta(minutes=15)


def _mk_trade(symbol: str, entry_at: datetime, net_r: float,
              exit_at: datetime | None = None) -> m15.Trade:
    tr = m15.Trade(symbol=symbol, direction="BUY", entry_price=100.0,
                   entry_at=entry_at, arm_at=entry_at, sl_raw=98.0,
                   tp=106.0, atr=1.0, trigger_type="FVG", zone_depth=0.2)
    tr.outcomes[m15.MAIN_KEY] = m15.Outcome(
        status="HIT_SL", exit_price=98.0,
        exit_at=exit_at or (entry_at + timedelta(hours=1)),
        gross_r=net_r, net_r=net_r)
    return tr


# ── 1. first-touch fill, gap entry = open ───────────────────────────────────

def test_buy_fill_first_touch_and_gap_entry():
    # Бар 0 не касается уровня (low 102 > 100), бар 1 касается.
    opens = [101.0, 101.0, 101.0]
    highs = [103.0, 103.0, 104.0]
    lows = [102.0, 99.0, 100.0]
    k, entry = m15.find_fill(0, 3, "bullish", 100.0, opens, highs, lows)
    assert k == 1, "должен исполниться на первом касании (бар 1)"
    assert entry == 100.0, "обычный филл: entry = min(open, L) = L"

    # Gap вниз: первый бар окна уже ниже лимитки -> entry = open.
    k2, entry2 = m15.find_fill(0, 3, "bullish", 100.0,
                               [95.0, 101.0, 101.0],
                               [96.0, 103.0, 104.0],
                               [94.0, 100.0, 100.0])
    assert k2 == 0
    assert entry2 == 95.0, "gap-entry: entry = min(open, L) = open"

    # SELL: first high >= L, entry = max(open, L).
    k3, entry3 = m15.find_fill(0, 3, "bearish", 100.0,
                               [99.0, 99.0, 99.0],
                               [99.5, 101.0, 102.0],
                               [98.0, 98.5, 98.0])
    assert k3 == 1
    assert entry3 == 100.0, "SELL: entry = max(open, L) = L"

    # Нет касания в окне -> (None, None): лимитка истекла.
    assert m15.find_fill(0, 3, "bullish", 100.0,
                         [101.0] * 3, [103.0] * 3, [100.5] * 3) == (None, None)


# ── 2. same-bar SL = instant HIT_SL even if TP touched ──────────────────────

def test_same_bar_sl_instant_even_if_tp_touched():
    cts = _close_ts(5)
    # Бар входа: low 98.5 <= SL 99 (HIT_SL) И high 106 >= TP 105 одновременно.
    o = m15.resolve_outcome(
        direction="BUY", entry_price=100.0, sl_raw=99.0, sl_dist=1.5,
        tp=105.0, variant="raw", mode=m15.MODE_SAME, fill_k=0,
        highs=[106.0] * 5, lows=[98.5] + [104.0] * 4,
        closes=[104.0] * 5, close_ts=cts, horizon=5)
    assert o.status == "HIT_SL", "SL на баре входа побеждает даже при задетом TP"
    assert o.same_bar_sl is True
    assert o.exit_price == 99.0
    assert o.exit_at == cts[0], "выход — закрытие бара входа"


# ── 3. TP on fill bar does NOT close the trade ──────────────────────────────

def test_tp_on_fill_bar_not_closed():
    cts = _close_ts(5)
    # TP касается ТОЛЬКО на баре входа, SL нигде не достигается.
    o = m15.resolve_outcome(
        direction="BUY", entry_price=100.0, sl_raw=99.0, sl_dist=1.5,
        tp=105.0, variant="raw", mode=m15.MODE_SAME, fill_k=0,
        highs=[106.0] + [101.0] * 4, lows=[99.5] + [99.8] * 4,
        closes=[104.0] + [100.5] * 4, close_ts=cts, horizon=5)
    assert o.status != "HIT_TP", "TP на баре входа не закрывает сделку"
    assert o.status == "EXPIRED", "раз TP на входе игнорируется — закрытие по горизонту"
    assert o.same_bar_sl is False
    assert o.exit_at == cts[4], "горизонт 5 баров истёк на последнем"

    # Контроль: TP на СЛЕДУЮЩЕМ баре закрывает сделку (проверка со 2-го бара).
    o2 = m15.resolve_outcome(
        direction="BUY", entry_price=100.0, sl_raw=99.0, sl_dist=1.5,
        tp=105.0, variant="raw", mode=m15.MODE_SAME, fill_k=0,
        highs=[101.0, 106.0] + [101.0] * 3, lows=[99.5] * 5,
        closes=[100.5] * 5, close_ts=cts, horizon=5)
    assert o2.status == "HIT_TP"
    assert o2.exit_at == cts[1]


# ── 4. max 1 position per symbol (no overlap) ───────────────────────────────

def test_no_position_overlap_per_symbol():
    base = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    # Сливающиеся интервалы одного символа -> AssertionError.
    t1 = _mk_trade("BTC/USDT", base, 1.0, exit_at=base + timedelta(hours=2))
    t2 = _mk_trade("BTC/USDT", base + timedelta(hours=1), -1.0,
                   exit_at=base + timedelta(hours=3))
    with pytest.raises(AssertionError, match="position overlap"):
        m15.assert_no_overlap([t1, t2])

    # Непересекающиеся интервалы + другой символ -> OK.
    t3 = _mk_trade("BTC/USDT", base + timedelta(hours=2), 1.0,
                   exit_at=base + timedelta(hours=4))
    t4 = _mk_trade("ETH/USDT", base, -1.0,
                   exit_at=base + timedelta(hours=5))
    m15.assert_no_overlap([t1, t3, t4])

    # Стакан позиций: выход ровно во время следующего входа — не пересечение.
    t5 = _mk_trade("BTC/USDT", base + timedelta(hours=4), 1.0)
    m15.assert_no_overlap([t3, t5])


# ── 5. t_weekly_mean + хронологический IS/OOS 60/40 ────────────────────────

def test_weekly_t_and_is_oos_split():
    # Две ISO-недели: 2026-01-05 (пн, неделя A) и 2026-01-12 (неделя B).
    week_a = [datetime(2026, 1, 5, d, tzinfo=timezone.utc) for d in (1, 2, 3)]
    week_b = [datetime(2026, 1, 12, d, tzinfo=timezone.utc) for d in (1, 2, 3)]
    trades = [_mk_trade("BTC/USDT", ts, v)
              for ts, v in zip(week_a, [4.0, 3.0, 2.0])]
    trades += [_mk_trade("BTC/USDT", ts, v)
               for ts, v in zip(week_b, [2.0, 1.0, 0.0])]

    w = m15.weekly_stats(trades, m15.MAIN_KEY)
    assert w["n_weeks"] == 2
    # Недельные средние [3, 1]: mean=2, sd=sqrt(2) -> t = 2/sqrt(2)*sqrt(2) = 2.
    assert w["t_weekly_mean"] == pytest.approx(2.0, abs=1e-6)
    # Недельные суммы [9, 3]: mean=6, sd=sqrt(18) -> t = 6/sqrt(18)*sqrt(2) = 2.
    assert w["t_weekly_sum"] == pytest.approx(2.0, abs=1e-6)
    assert [x["n"] for x in w["weekly"]] == [3, 3]

    # IS/OOS: 10 сделок, net_r = 1..10 в хронологическом порядке.
    seq = [datetime(2026, 2, 1, tzinfo=timezone.utc) + timedelta(days=i)
           for i in range(10)]
    trades10 = [_mk_trade("ETH/USDT", ts, float(i + 1))
                for i, ts in enumerate(seq)]
    iso = m15.is_oos_split(trades10, m15.MAIN_KEY, frac=0.6)
    assert iso["cut_index"] == 6
    assert iso["IS"]["n"] == 6
    assert iso["OOS"]["n"] == 4
    # IS = первые 6 по времени (net 1..6 -> среднее 3.5), OOS = 7..10 (8.5):
    # проверяет и порядок, и границу 60/40.
    assert iso["IS"]["net"] == pytest.approx(3.5, abs=1e-6)
    assert iso["OOS"]["net"] == pytest.approx(8.5, abs=1e-6)


# ── 6. H-001c: касание бара i + удержанный DR => вход на open t_0 ────────────

def test_h001c_market_entry_is_open_of_first_bar_ge_Ti():
    i = 10
    trig = TriggerZone("FVG", top=110.0, bottom=105.0, created_idx=5)
    state = DRState(cycle="BULLISH", dr_low=100.0, dr_high=140.0, eq=120.0)

    # Бар i каснулся L (low 109 <= 110), close удержал DR -> есть сигнал.
    got = m15.evaluate_market_signal(
        i, [trig], "bullish", close_i=118.0, low_i=109.0, high_i=119.0,
        pre_dr_low=100.0, pre_dr_high=140.0, state=state)
    assert got is trig, "касание + удержанный DR -> сигнал"

    # Триггер, созданный НА баре i (created_idx == i), -> нет (zero lookahead).
    late = TriggerZone("FVG", top=110.0, bottom=105.0, created_idx=i)
    assert m15.evaluate_market_signal(
        i, [late], "bullish", close_i=118.0, low_i=109.0, high_i=119.0,
        pre_dr_low=100.0, pre_dr_high=140.0, state=state) is None

    # Вход: первый 15m-бар с open_ts >= T_i, цена = ЕГО open (не L=110).
    idx = pd.date_range("2026-01-01", periods=6, freq="15min", tz="UTC")
    T_i = idx[3]                      # закрытие 4h-бара = open бара 3
    opens = [117.0, 117.5, 118.0, 118.5, 119.0, 119.5]
    t0, entry = m15.market_entry(idx, opens, T_i)
    assert t0 == 3, "t_0 = первый бар с open_ts >= T_i"
    assert entry == 118.5, "entry = open[t_0], а не цена триггера L"
    assert entry != 110.0

    # Невыровненный T_i (середина бара) -> следующий бар, снова его open.
    t1, entry1 = m15.market_entry(idx, opens, idx[3] + pd.Timedelta(minutes=5))
    assert t1 == 4 and entry1 == 119.0

    # Нет бара >= T_i -> None (нет входа, не берём последний известный).
    assert m15.market_entry(
        idx, opens, idx[-1] + pd.Timedelta(minutes=1)) is None

    # MODE_MKT: бар t_0 целиком после входа — SL/TP проверяются с него
    # (в отличие от limit-режимов, где TP со следующего бара).
    cts = _close_ts(5)
    o = m15.resolve_outcome(
        direction="BUY", entry_price=118.5, sl_raw=100.0, sl_dist=2.0,
        tp=140.0, variant="raw", mode=m15.MODE_MKT, fill_k=0,
        highs=[141.0] + [119.0] * 4, lows=[117.0] * 5,
        closes=[118.0] * 5, close_ts=cts, horizon=5)
    assert o.status == "HIT_TP", "TP на баре входа закрывает сделку в MODE_MKT"
    assert o.exit_at == cts[0]


# ── 7. H-001c: нет входа при инвалидации бара i или уже отработавшем TP ─────

def test_h001c_no_entry_on_invalidation_or_past_tp():
    i = 10
    trig = TriggerZone("FVG", top=110.0, bottom=105.0, created_idx=5)
    state = DRState(cycle="BULLISH", dr_low=100.0, dr_high=140.0, eq=120.0)

    # close[i] НИЖЕ нижней границы DR (инвалидация) -> сигнала нет, даже
    # если касание триггера было.
    assert m15.evaluate_market_signal(
        i, [trig], "bullish", close_i=99.0, low_i=98.0, high_i=118.0,
        pre_dr_low=100.0, pre_dr_high=140.0, state=state) is None, \
        "закрытие за нижней границей = инвалидация, входа нет"

    # close[i] ВЫШЕ верхней границы (пробой противоположной границы) ->
    # тоже нет: DR не удержан баром i (проверяется по ГРАНИЦАМ ДО бара i).
    assert m15.evaluate_market_signal(
        i, [trig], "bullish", close_i=141.0, low_i=109.0, high_i=142.0,
        pre_dr_low=100.0, pre_dr_high=140.0, state=state) is None, \
        "закрытие за верхней границей = DR не удержан, входа нет"

    # SELL-зеркало: close[i] выше dr_high -> нет.
    bear = DRState(cycle="BEARISH", dr_low=100.0, dr_high=140.0, eq=120.0)
    t_sw = TriggerZone("INTERNAL_SWEEP", top=131.0, bottom=131.0,
                       created_idx=5)
    assert m15.evaluate_market_signal(
        i, [t_sw], "bearish", close_i=141.0, low_i=129.0, high_i=142.0,
        pre_dr_low=100.0, pre_dr_high=140.0, state=bear) is None

    # open[t_0] уже >= tp (BUY) -> сделка отработала на входе, пропуск.
    assert m15.market_entry_skipped(141.0, 140.0, "bullish") is True
    assert m15.market_entry_skipped(140.0, 140.0, "bullish") is True  # == tp
    assert m15.market_entry_skipped(139.5, 140.0, "bullish") is False
    # SELL: зеркало, entry <= tp -> пропуск.
    assert m15.market_entry_skipped(99.0, 100.0, "bearish") is True
    assert m15.market_entry_skipped(100.5, 100.0, "bearish") is False


# ── 8. H-001c: классификация close_still_in_zone vs close_past_eq ────────────

def test_h001c_close_zone_class():
    eq = 120.0
    # BUY: close всё ещё в Discount (< eq) -> close_still_in_zone.
    assert m15.close_zone_class(119.9, eq, "bullish") == "close_still_in_zone"
    # BUY: close на eq и выше -> отскок уже увёл цену за середину.
    assert m15.close_zone_class(120.0, eq, "bullish") == "close_past_eq"
    assert m15.close_zone_class(130.0, eq, "bullish") == "close_past_eq"
    # SELL: зеркало — close всё ещё в Premium (> eq).
    assert m15.close_zone_class(120.1, eq, "bearish") == "close_still_in_zone"
    assert m15.close_zone_class(120.0, eq, "bearish") == "close_past_eq"
    assert m15.close_zone_class(110.0, eq, "bearish") == "close_past_eq"
