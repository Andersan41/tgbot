"""H-002: тесты scripts/measure_dealing_range_h002.py (синтетические).

6 обязательных тестов H-002:
  1. 1d zero lookahead: формирующая дневная свеча не влияет на d1_state
     до open_ts + 1d — снимок в момент T одинаков для усечённых (по T)
     и полных данных, формирующий день отброшен ресемплером;
  2. таблица истинности 1d-фильтра (no_1d / 1d_not_opposed / 1d_aligned);
  3. цепочка Mode B: касание 4h-триггера -> arm -> 1H sweep -> body-close
     BOS -> 1H FVG -> T_confirm; ноль lookahead на 3-й свече FVG и на
     1h-свингах (эквивалентность скользящему расчёту по префиксу);
  4. отмены ConfirmSetup: confirm_timeout (24x1h),
     htf_invalidated_before_confirm, tp_hit_before_confirm;
  5. исполнение на 15m + FADE: gap-филл, same_15m_sl_first, market строго
     open[t_0] с t_0 >= T_confirm, FADE-инверсия без заморозки на sl_raw;
  6. не более 1 позиции на символ в пределах ячейки (assert_no_overlap).
"""
import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from backtest.resampler import resample_ohlcv  # noqa: E402
from market_structure.structure import _find_swing_points  # noqa: E402
from strategy.dealing_range import TriggerZone  # noqa: E402

# Загрузка скрипта как модуля (scripts/ — не пакет).
_spec = importlib.util.spec_from_file_location(
    "measure_dealing_range_h002",
    os.path.join(ROOT, "scripts", "measure_dealing_range_h002.py"))
m = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = m          # dataclass требует регистацию в sys.modules
_spec.loader.exec_module(m)

UTC = timezone.utc


# ── helpers ─────────────────────────────────────────────────────────────────

def _close_ts(n: int, start: str = "2026-03-01") -> pd.DatetimeIndex:
    """Метки ЗАКРЫТИЯ баров 15m (открытие + 15м)."""
    opens = pd.date_range(start, periods=n, freq="15min", tz="UTC")
    return opens + pd.Timedelta(minutes=15)


def _mk_15m_df(days: int = 45, start: str = "2026-01-01") -> pd.DataFrame:
    """Синтетические 15m: плавный тренд + резкий скачок в «будущем» (>= 42 день)."""
    n = days * 96
    idx = pd.date_range(start, periods=n, freq="15min", tz="UTC")
    i = np.arange(n, dtype=float)
    close = 100.0 + 0.002 * i + 1.5 * np.sin(i / 40.0)
    spike = i >= 42 * 96
    close = np.where(spike, close * 1.3 + 0.05 * (i - 42 * 96), close)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 0.30
    low = np.minimum(open_, close) - 0.30
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close,
         "volume": np.full(n, 1000.0)},
        index=idx)


def _mk_1h_df() -> pd.DataFrame:
    """Синтетический 1h для цепочки Mode B (см. докстринг теста 3).

    Свинги: low@2 (подтверждён с 4), high@5 (с 7), low@8 (с 10),
    high@10 (с 12). Свип: bullish@8 (extreme 97 < level 98, возврат
    тела 99.5). BOS: close[9]=106.5 > последнего подтверждённого
    swing high 104. FVG: bullish@9 (3-я свеча закрывается на баре 9).
    """
    rows = [
        (100.0, 101.0, 99.5, 100.5),
        (100.5, 101.2, 99.8, 100.2),
        (100.2, 100.5, 98.0, 99.0),
        (99.0, 100.0, 98.5, 99.8),
        (99.8, 101.5, 99.5, 101.0),
        (101.0, 104.0, 100.5, 103.0),
        (103.0, 103.5, 102.0, 102.5),
        (102.5, 103.0, 101.8, 102.2),
        (102.0, 102.5, 97.0, 99.5),
        (104.0, 107.0, 103.5, 106.5),
        (106.5, 108.0, 105.5, 107.0),
        (107.0, 107.5, 106.0, 106.8),
        (106.8, 107.2, 106.2, 106.5),
    ] + [(106.5, 107.0, 106.0, 106.5)] * 7
    idx = pd.date_range("2026-05-01", periods=len(rows), freq="1h", tz="UTC")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"],
                      index=idx)
    df["volume"] = 1000.0
    return df


def _mk_setup(**kw) -> m.ConfirmSetup:
    base = dict(direction="BUY", side="bullish", htf_tp=110.0,
                htf_dr_low=95.0, htf_dr_high=110.0, htf_trigger_type="OB",
                htf_zone_depth=0.2, htf_l=99.0,
                arm_ts=datetime(2026, 1, 1, 5, tzinfo=UTC), arm_j=5,
                d1_zone_aligned=True)
    base.update(kw)
    return m.ConfirmSetup(**base)


def _mk_trade(entry: datetime, exit_at: datetime, symbol: str = "A/USDT",
              entry_mode: str = "limit_15m") -> m.Trade:
    tr = m.Trade(symbol=symbol, direction="BUY", entry_price=100.0,
                 entry_at=entry, arm_at=entry, confirm_at=entry,
                 sl_raw=99.0, tp=102.0, atr_4h=1.0, atr_1h=0.5,
                 htf_trigger_type="OB", ltf_confirm_type="1H_OB",
                 htf_zone_depth=0.2, d1_zone_aligned=True,
                 track="no_1d", entry_mode=entry_mode)
    tr.outcomes[tr.main_key] = m.Outcome(
        status="HIT_TP", exit_price=102.0, exit_at=exit_at,
        gross_r=1.0, net_r=0.9)
    return tr


def _sliding_last_swing(df: pd.DataFrame, k: int, side: str,
                        sw: int = m.SWING_WINDOW) -> float | None:
    """Последний подтверждённый свинг по ПРЕФИКСУ df[:k+1] (скользящий эталон).

    side=="bearish" -> swing highs (уровень BOS для BUY),
    side=="bullish" -> swing lows.
    """
    pref = df.iloc[: k + 1]
    swings = _find_swing_points(pref, lookback=len(pref), swing_window=sw)
    want = "high" if side == "bearish" else "low"
    best_c, best_p = -1, None
    for s in swings:
        if (s.type == want and s.candle_index + sw <= k
                and s.candle_index > best_c):
            best_c, best_p = s.candle_index, float(s.price)
    return best_p


# ── 1. 1d zero lookahead ────────────────────────────────────────────────────

def test_1d_zero_lookahead():
    """Формирующая дневная свеча не влияет на d1_state до open_ts + 1d."""
    df = _mk_15m_df(days=45)
    # T — середина 40-го дня: день T в данных «формируется».
    T = (pd.Timestamp("2026-01-01", tz="UTC")
         + pd.Timedelta(days=40, hours=12)).to_pydatetime()
    df_trunc = df[df.index < pd.Timestamp(T)]
    day_open = pd.Timestamp(T).normalize()

    # Ресемплер отбраковывает неполные бакеты: формирующий день отсутствует.
    d1_full = resample_ohlcv(df, "1d")
    d1_trunc = resample_ohlcv(df_trunc, "1d")
    assert d1_trunc.index.max() < day_open, \
        "формирующий 1d-бар (open = day_open) не должен попадать в таймлайн"
    assert d1_full.index.max() > day_open, "в полных данных будущее есть"

    pack_full = m.build_symbol_pack("T/USDT", df)
    pack_trunc = m.build_symbol_pack("T/USDT", df_trunc)
    assert pack_full is not None and pack_trunc is not None
    assert pack_full.n_1d_closed >= m.MIN_1D_BARS
    assert pack_trunc.n_1d_closed >= m.MIN_1D_BARS
    assert len(pack_full.d1_times) > len(pack_trunc.d1_times), \
        "полные данные должны содержать больше закрытых 1d-баров"

    # Снимок 1d в момент T одинаков при усечённых/полных данных.
    i_full = max(i for i, ts in enumerate(pack_full.d1_times) if ts <= T)
    snap_full = pack_full.d1_snaps[i_full][1]
    snap_trunc = pack_trunc.d1_snaps[-1][1]
    assert pack_full.d1_times[i_full] == pack_trunc.d1_times[-1]
    assert snap_full == snap_trunc, \
        "данные после T не должны менять d1_state в момент T"
    # Последний закрытый дневной бар усечённых данных — из дня ДО T.
    last_d1_open = pack_trunc.d1_times[-1] - pd.Timedelta(days=1)
    assert last_d1_open < day_open, "формирующий день не в таймлайне"
    assert pack_full.d1_times[-1] > T, "в полном пакете есть будущие 1d-бары"

    # То же для 4h-снимка (тот же принцип закрытого бакета).
    j_full = max(i for i, ts in enumerate(pack_full.close4_times) if ts <= T)
    j_trunc = max(i for i, ts in enumerate(pack_trunc.close4_times) if ts <= T)
    assert pack_full.close4_times[j_full] == pack_trunc.close4_times[j_trunc]
    assert pack_full.snaps4[j_full][1] == pack_trunc.snaps4[j_trunc][1], \
        "данные после T не должны менять 4h_state в момент T"


# ── 2. таблица истинности 1d-фильтра ────────────────────────────────────────

@pytest.mark.parametrize("track, cycle, direction, expected", [
    # no_1d: фильтра нет — всегда разрешено.
    ("no_1d", "BEARISH", "BUY", True),
    ("no_1d", "BULLISH", "SELL", True),
    ("no_1d", "FLAT", "BUY", True),
    ("no_1d", "FLAT", "SELL", True),
    ("no_1d", "NEUTRAL", "SELL", True),
    # 1d_not_opposed: BUY только не против BEARISH, SELL только не против BULLISH.
    ("1d_not_opposed", "BULLISH", "BUY", True),
    ("1d_not_opposed", "NEUTRAL", "BUY", True),
    ("1d_not_opposed", "FLAT", "BUY", True),
    ("1d_not_opposed", "BEARISH", "BUY", False),
    ("1d_not_opposed", "BEARISH", "SELL", True),
    ("1d_not_opposed", "NEUTRAL", "SELL", True),
    ("1d_not_opposed", "FLAT", "SELL", True),
    ("1d_not_opposed", "BULLISH", "SELL", False),
    # 1d_aligned: строгое совпадение направления.
    ("1d_aligned", "BULLISH", "BUY", True),
    ("1d_aligned", "BEARISH", "BUY", False),
    ("1d_aligned", "FLAT", "BUY", False),
    ("1d_aligned", "NEUTRAL", "BUY", False),
    ("1d_aligned", "BEARISH", "SELL", True),
    ("1d_aligned", "BULLISH", "SELL", False),
    ("1d_aligned", "FLAT", "SELL", False),
    ("1d_aligned", "NEUTRAL", "SELL", False),
])
def test_d1_filter_truth_table(track, cycle, direction, expected):
    assert m.d1_filter_allows(track, cycle, direction) is expected
    # Неизвестный трек — явная ошибка, а не тихий True/False.
    if track == m.TRACKS[0] and cycle == "FLAT":
        with pytest.raises(ValueError):
            m.d1_filter_allows("bad_track", cycle, direction)


# ── 3. цепочка Mode B (touch -> sweep -> BOS -> FVG -> T_confirm) ──────────

def test_mode_b_confirm_chain():
    df1h = _mk_1h_df()
    ctx = m.build_ltf_context(df1h)

    # ── касание 4h-триггера: приоритет OB > FVG > INTERNAL_SWEEP, затем
    #    самый глубокий в зоне; снимок 4H берётся по времени <= T1.
    T4 = datetime(2026, 1, 1, 8, tzinfo=UTC)
    T1 = datetime(2026, 1, 1, 9, tzinfo=UTC)     # 1h close >= T4
    snap4 = m.StateSnap(
        "BULLISH", 95.0, 110.0, 102.5, True,
        (TriggerZone("FVG", 101.0, 100.0, 3),
         TriggerZone("OB", 100.0, 99.0, 4),
         TriggerZone("INTERNAL_SWEEP", 99.5, 98.5, 2)))
    d1_snap = m.StateSnap("BULLISH", 90.0, 120.0, 105.0, True)
    pack = m.SymbolPack(
        symbol="T/USDT", idx15=pd.DatetimeIndex([]),
        opens=np.array([]), highs=np.array([]), lows=np.array([]),
        closes=np.array([]), close_ts15=pd.DatetimeIndex([]),
        snaps4=[(T4, snap4, 1.0, 100.0)], close4_times=[T4],
        d1_snaps=[(T1, d1_snap)], d1_times=[T1], n_1d_closed=1,
        d1_pct_flat=0.0, ltf=ctx, closes1_times=[T1],
        lows1h=np.array([100.0] * 8 + [99.4] + [105.0] * 11),
        highs1h=np.array([101.0] * 20))

    j = 8                                          # бар касания
    setup, d1_blocked = m.arm_or_none(pack, "no_1d", j, T1, None)
    assert not d1_blocked and setup is not None
    assert setup.direction == "BUY" and setup.side == "bullish"
    assert setup.htf_trigger_type == "OB", "приоритет OB над FVG/INTERNAL_SWEEP"
    assert setup.htf_l == 100.0
    assert setup.htf_tp == 110.0 and setup.htf_dr_low == 95.0
    assert setup.htf_zone_depth == pytest.approx((100.0 - 95.0) / 15.0)
    assert setup.arm_ts == T1 and setup.arm_j == j
    # d1: close 1h@j (99.5) < eq 105.0 -> BUY в Discount -> aligned.
    assert bool(setup.d1_zone_aligned) is True

    # Нет касания -> (None, False); 1d-фильтр может блокировать касание.
    pack_notouch = m.SymbolPack(
        **{**pack.__dict__, "lows1h": np.array([105.0] * 20)})
    s2, b2 = m.arm_or_none(pack_notouch, "no_1d", j, T1, None)
    assert s2 is None and not b2
    # FLAT-дневка: not_opposed пропускает, aligned блокирует.
    pack_flat = m.SymbolPack(
        **{**pack.__dict__,
           "d1_snaps": [(T1, m.StateSnap("FLAT", None, None, None, False))]})
    s3, b3 = m.arm_or_none(pack_flat, "1d_not_opposed", j, T1, None)
    assert s3 is not None and not b3
    s4, b4 = m.arm_or_none(pack_flat, "1d_aligned", j, T1, None)
    assert s4 is None and b4, "1d_aligned + FLAT-дневка блокирует"
    # BEARISH-дневка против BUY: not_opposed блокирует, aligned тоже.
    pack_bear_d1 = m.SymbolPack(
        **{**pack.__dict__,
           "d1_snaps": [(T1, m.StateSnap("BEARISH", 90.0, 120.0, 105.0,
                                         True))]})
    s5, b5 = m.arm_or_none(pack_bear_d1, "1d_not_opposed", j, T1, None)
    assert s5 is None and b5
    # BEARISH-4H (SELL) против BULLISH-дневки в aligned-треке.
    snap4_bear = m.StateSnap(
        "BEARISH", 95.0, 110.0, 102.5, True, snap4.triggers)
    pack_bear = m.SymbolPack(
        **{**pack.__dict__, "snaps4": [(T4, snap4_bear, 1.0, 100.0)]})
    s6, b6 = m.arm_or_none(pack_bear, "1d_aligned", j, T1, None)
    assert s6 is None and b6, "SELL против BULLISH-дневки блокируется"

    # ── 1H sweep -> body-close BOS -> 1H FVG (ноль lookahead).
    # Свип наблюдается только с бара 8 (idx > k недоступен).
    assert m.find_sweep_for_confirm(ctx, setup, 7) is None, \
        "свип на баре 8 не может использоваться раньше"
    sw8 = m.find_sweep_for_confirm(ctx, setup, 8)
    assert sw8 is not None and sw8.idx == 8 and sw8.extreme == 97.0
    sw9 = m.find_sweep_for_confirm(ctx, setup, 9)
    assert sw9 is not None and sw9.idx == 8

    # 3-я свеча FVG@9: зона наблюдается только с бара 9.
    assert m.find_ltf_zone(ctx, 8, 8, "bullish") is None, \
        "FVG на баре 9 не наблюдается на баре 8 (нет lookahead)"
    zone9 = m.find_ltf_zone(ctx, 8, 9, "bullish")
    assert zone9 == ("1H_FVG", 103.5, 103.0)

    # BOS: на закрытии 8 close 99.5 < 104 (нет пробоя) -> нет подтверждения.
    assert m.try_confirm(setup, 8, ctx) is None
    # На закрытии 9: свип + BOS + FVG -> полное подтверждение.
    conf = m.try_confirm(setup, 9, ctx)
    assert conf is not None
    assert conf["sweep_idx"] == 8
    assert conf["ltf_sweep_price"] == 97.0
    assert conf["ltf_confirm_type"] == "1H_FVG"
    assert conf["ltf_zone_top"] == 103.5 and conf["ltf_zone_bottom"] == 103.0
    assert conf["atr_1h"] >= 0.0
    # T_confirm = close_ts_1h[k] (как в simulate_cell): бар 9 -> +1h.
    T_confirm = df1h.index[9] + pd.Timedelta(hours=1)
    assert T_confirm.to_pydatetime() > setup.arm_ts

    # ── эквивалентность 1h-свингов: предвычисление на полном df ==
    #    скользящий расчёт по префиксу (нулевой lookahead).
    for k in range(len(df1h)):
        for side in ("bullish", "bearish"):
            got = m.last_confirmed_swing(ctx, k, side)
            want = _sliding_last_swing(df1h, k, side)
            assert got == want, f"swing mismatch at k={k} side={side}"


# ── 4. отмены ConfirmSetup ──────────────────────────────────────────────────

def test_confirm_setup_cancellations():
    setup = _mk_setup()

    # Таймаут: 24×1h ожидания (включая текущий бар) -> отмена.
    assert m.setup_cancel_reason(setup, bars_waited=23, htf_close=None,
                                 tp_touched=False) is None
    assert m.setup_cancel_reason(setup, bars_waited=24, htf_close=None,
                                 tp_touched=False) == "confirm_timeout"

    # Инвалидация 4H: close тела за границей DR до подтверждения.
    assert m.setup_cancel_reason(setup, bars_waited=5, htf_close=94.99,
                                 tp_touched=False) == \
        "htf_invalidated_before_confirm"
    assert m.setup_cancel_reason(setup, bars_waited=5, htf_close=95.0,
                                 tp_touched=False) is None, \
        "close ровно на границе DR — не инвалидация"
    sell = _mk_setup(direction="SELL", side="bearish", htf_tp=95.0)
    assert m.setup_cancel_reason(sell, bars_waited=5, htf_close=110.01,
                                 tp_touched=False) == \
        "htf_invalidated_before_confirm"
    assert m.setup_cancel_reason(sell, bars_waited=5, htf_close=110.0,
                                 tp_touched=False) is None

    # TP задет до входа -> отмена (приоритет над таймаутом/инвалидацией).
    assert m.setup_cancel_reason(setup, bars_waited=30, htf_close=94.0,
                                 tp_touched=True) == "tp_hit_before_confirm"


# ── 5. исполнение на 15m + FADE ─────────────────────────────────────────────

def test_15m_execution_and_fade():
    # (a) gap-филл: первый бар окна уже за уровнем -> entry = open.
    k, entry = m.find_fill(0, 3, "bullish", 100.0,
                           [95.0, 101.0, 101.0],
                           [96.0, 103.0, 104.0],
                           [94.0, 100.0, 100.0])
    assert (k, entry) == (0, 95.0)
    k2, entry2 = m.find_fill(0, 3, "bullish", 100.0,
                             [101.0, 101.0, 101.0],
                             [103.0, 103.0, 104.0],
                             [102.0, 99.0, 100.0])
    assert (k2, entry2) == (1, 100.0), "обычный филл: entry = L"

    cts = _close_ts(6)
    common = dict(direction="BUY", entry_price=100.0, sl_raw=98.0,
                  floor4h_dist=2.0, floor1h_dist=1.0, tp=106.0)

    # (b) same_15m_sl_first: SL на баре входа побеждает даже при задетом TP;
    #     next_15m_bar: бар входа пропускается полностью.
    highs = [101.0, 107.0, 101.0, 101.0, 101.0, 101.0]
    lows = [99.9, 100.0, 100.0, 100.0, 100.0, 100.0]
    closes = [100.5, 106.5, 100.5, 100.5, 100.5, 100.5]
    o_same = m.resolve_outcome(
        variant="raw", mode=m.MODE_SAME, fill_k=0,
        highs=highs, lows=lows, closes=closes, close_ts=cts, **common)
    assert o_same.status == "HIT_TP" and o_same.exit_price == 106.0, \
        "на баре входа SL не достигнут -> TP со следующего бара"
    o_next = m.resolve_outcome(
        variant="raw", mode=m.MODE_NEXT, fill_k=0,
        highs=highs, lows=lows, closes=closes, close_ts=cts, **common)
    assert o_next.status == "HIT_TP" and o_next.exit_at == cts[1]
    assert o_next.same_bar_sl is False

    # SL на баре входа -> мгновенный HIT_SL даже при задетом TP.
    o_sl = m.resolve_outcome(
        variant="raw", mode=m.MODE_SAME, fill_k=0,
        highs=[107.0] + [101.0] * 5, lows=[97.0] + [100.0] * 5,
        closes=[99.0] + [100.5] * 5, close_ts=cts, **common)
    assert o_sl.status == "HIT_SL" and o_sl.same_bar_sl is True
    assert o_sl.exit_price == 98.0 and o_sl.exit_at == cts[0]

    # (c) market: вход строго на open[t_0], t_0 = первый 15m с open >= T_confirm.
    idx15 = pd.date_range("2026-03-01", periods=10, freq="15min", tz="UTC")
    T_mid = (idx15[4] + pd.Timedelta(minutes=5)).to_pydatetime()
    t0 = m.first_15m_at_or_after(idx15, T_mid)
    assert idx15[t0] >= pd.Timestamp(T_mid), "t_0 >= T_confirm (без lookahead)"
    assert idx15[t0 - 1] < pd.Timestamp(T_mid), "t_0 — первый подходящий бар"
    assert m.first_15m_at_or_after(idx15, idx15[4].to_pydatetime()) == 4, \
        "ровно на открытии бара -> этот же бар"
    # market: весь бар fill_k после входа, SL и TP с fill_k (приоритет SL).
    o_mkt = m.resolve_outcome(
        variant="raw", mode=m.MODE_MKT, fill_k=0,
        highs=[107.0] + [101.0] * 5, lows=[97.0] + [100.0] * 5,
        closes=[99.0] + [100.5] * 5, close_ts=cts, **common)
    assert o_mkt.status == "HIT_SL" and o_mkt.same_bar_sl is True

    # (d) FADE: инверсия направления + SL<->TP, без заморозки на sl_raw.
    #     A: цена идёт вверх -> raw берёт TP, fade садится по original TP.
    highs_a = [101.0, 101.0, 107.0, 101.0, 101.0, 101.0]
    lows_a = [99.9, 99.9, 100.0, 100.0, 100.0, 100.0]
    closes_a = [100.5, 100.5, 106.5, 100.5, 100.5, 100.5]
    o_raw_a = m.resolve_outcome(
        variant="raw", mode=m.MODE_SAME, fill_k=1,
        highs=highs_a, lows=lows_a, closes=closes_a, close_ts=cts, **common)
    o_fade_a = m.resolve_outcome(
        variant="fade_floor4h", mode=m.MODE_SAME, fill_k=1,
        highs=highs_a, lows=lows_a, closes=closes_a, close_ts=cts, **common)
    assert o_raw_a.status == "HIT_TP" and o_raw_a.exit_price == 106.0
    assert o_fade_a.status == "HIT_SL" and o_fade_a.exit_price == 106.0, \
        "fade (SELL) садится по original TP"
    #     B: цена пробивает sl_raw вниз -> raw в SL, fade берёт TP по floor:
    #     fade не «замораживается» на sl_raw — каждый вариант закрывается
    #     независимо по своим уровням.
    highs_b = [101.0, 101.0, 101.0, 101.0, 101.0, 101.0]
    lows_b = [99.9, 99.9, 96.0, 100.0, 100.0, 100.0]
    closes_b = [100.5, 100.5, 96.5, 100.5, 100.5, 100.5]
    o_raw_b = m.resolve_outcome(
        variant="raw", mode=m.MODE_SAME, fill_k=1,
        highs=highs_b, lows=lows_b, closes=closes_b, close_ts=cts, **common)
    o_fade_b = m.resolve_outcome(
        variant="fade_floor4h", mode=m.MODE_SAME, fill_k=1,
        highs=highs_b, lows=lows_b, closes=closes_b, close_ts=cts, **common)
    assert o_raw_b.status == "HIT_SL" and o_raw_b.exit_price == 98.0
    assert o_fade_b.status == "HIT_TP" and o_fade_b.exit_price == 98.0, \
        "fade закрывается по своим уровням (floor), не заморожен на sl_raw"
    # Направление fade действительно инвертировано.
    d_fade, stop_fade, target_fade = m.stops_for(
        "BUY", 100.0, 98.0, 2.0, 106.0, "fade_floor4h")
    assert d_fade == "SELL" and stop_fade == 106.0 and target_fade == 98.0


# ── 6. не более 1 позиции на символ ─────────────────────────────────────────

def test_no_position_overlap():
    t0 = datetime(2026, 3, 1, 0, tzinfo=UTC)
    # Непересекающиеся (выход = вход следующей) -> ок.
    a = _mk_trade(t0, t0 + timedelta(hours=6))
    b = _mk_trade(t0 + timedelta(hours=6), t0 + timedelta(hours=12))
    m.assert_no_overlap([a, b])

    # Пересечение: вход до закрытия предыдущей позиции -> AssertionError.
    c = _mk_trade(t0 + timedelta(hours=5), t0 + timedelta(hours=20))
    with pytest.raises(AssertionError, match="overlap"):
        m.assert_no_overlap([a, c])

    # Разные символы не мешают друг другу.
    d = _mk_trade(t0 + timedelta(hours=1), t0 + timedelta(hours=9),
                  symbol="B/USDT")
    m.assert_no_overlap([a, d])

    # market_1h_close: main_key = market_1h_close:floor4h — тот же контроль.
    e = _mk_trade(t0, t0 + timedelta(hours=6), entry_mode="market_1h_close")
    f = _mk_trade(t0 + timedelta(hours=3), t0 + timedelta(hours=9),
                  entry_mode="market_1h_close")
    assert e.main_key == "market_1h_close:floor4h"
    with pytest.raises(AssertionError, match="overlap"):
        m.assert_no_overlap([e, f])
