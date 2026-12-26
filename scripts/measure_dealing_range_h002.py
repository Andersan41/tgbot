"""H-002: Dealing Range Mode B (4H -> 1H Confirm) + 1D Filter (15m parity).

Read-only прогон гипотезы H-002 на исходных 15m-свечах из ohlcv_cache/.
Боевые модули и отчёты H-001* не меняются; все helper'ы локальные
(чистые функции без I/O и без глобального config в расчётной логике).

Схема Mode B (двухслойная, видео Dealing Range VMAD):
  1. Старший контекст — 4H DR (DealingRangeEngine(swing_window=2,
     strict_left_interaction=True)), опционально с фильтром 1D DR.
  2. На закрытии 4h-бара снимок активного DR и активных триггеров;
     в окне [T_{i-1}, T_i) касание 4h-триггера 1h-баром активирует
     ConfirmSetup (arm_ts = close_ts_1h касания).
  3. 1H подтверждение (локальный мини-цикл): 1H Sweep -> 1H Body-Close
     BOS -> 1H OB/FVG -> T_confirm = close_ts_1h[k].
  4. Исполнение на 15m: limit_15m (ретест ближней границы 1h-зоны,
     окно 12h) и market_1h_close (открытие первого 15m-бара
     >= T_confirm) — оба режима независимо в одном прогоне.

Zero lookahead (все ТФ): закрытый бар = open_ts + tf <= T; resampler
отбраковывает неполные бакеты. Свипы/свинги 1h предвычислены на полном
df, используются только при candle_index + swing_window <= k
(эквивалентно скользящему окну — сверяется unit-тестом).

3 независимых трека 1d-фильтра (трек x режим входа = отдельная
симуляция со своим слотом позиции):
  * no_1d          — без фильтра дневки;
  * 1d_not_opposed — BUY при d1.cycle != "BEARISH", SELL при
    d1.cycle != "BULLISH" («пока не доказано обратное»);
  * 1d_aligned     — BUY только d1.cycle == "BULLISH", SELL только
    == "BEARISH" (FLAT и контртренд блокируются).

Стопы (см. спеку H-002):
  * sl_raw = ltf_sweep_price (экстремум 1H-свипа), tp = htf_tp
    (противоположная граница 4H DR);
  * sl_live_floor_4h/compat_4h: dist = max(|e-sl_raw|, 1% e, 1.0*atr_4h),
    compat-фильтр dist <= 3.0*atr_4h (основной для вердикта);
  * sl_live_compat_1h (диагностика): dist с atr_1h, фильтр <= 3*atr_1h;
  * FADE: инверсия направления + SL<->TP, каждая вариация закрывается
    независимо (без заморозки при закрытии sl_raw).

Только чтение: не меняет боевые модули, .env, не трогает процесс бота.
Запуск:  python scripts/measure_dealing_range_h002.py
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from bisect import bisect_left, bisect_right
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backtest.cache_ohlcv import OHLCV_CACHE_DIR, load_unified  # noqa: E402
from backtest.resampler import resample_ohlcv  # noqa: E402
from config.settings import config  # noqa: E402 (только скрипт)
from execution.costs import (  # noqa: E402
    ExitLeg,
    cost_params_from_config,
    position_costs,
)
from market_structure.structure import _find_swing_points  # noqa: E402
from strategy.dealing_range import (  # noqa: E402
    MAX_SL_ATR,
    MIN_SL_ATR,
    MIN_SL_DISTANCE_PCT,
    DealingRangeEngine,
    compute_atr,
    detect_fvgs,
    detect_order_blocks,
    detect_sweeps,
)

# ── Константы спеки ──────────────────────────────────────────────────────────

TRACKS = ("no_1d", "1d_not_opposed", "1d_aligned")
ENTRY_MODES = ("limit_15m", "market_1h_close")

MODE_SAME = "same_15m_sl_first"   # решающий режим исхода для limit_15m
MODE_NEXT = "next_15m_bar"        # диагностический режим исхода
MODE_MKT = "market_1h_close"      # режим исхода для market_1h_close

# Варианты стопа (ключ исхода = "<mode>:<variant>").
VAR_RAW = "raw"
VAR_F4H = "floor4h"
VAR_F1H = "floor1h"
VAR_FADE4H = "fade_floor4h"
VAR_FADE1H = "fade_floor1h"
VARIANTS = (VAR_RAW, VAR_F4H, VAR_F1H, VAR_FADE4H, VAR_FADE1H)

SWING_WINDOW = 2                  # sw=2, strict=True — как в H-001b/c
STRICT_LEFT = True
MAX_CONFIRM_WAIT_1H_BARS = 24     # 24 часа ожидания подтверждения
SWEEP_TO_BOS_MAX_1H = 12          # causal-окно свип -> BOS (1h баров)
LIMIT_WINDOW_15M = 48             # 12h жизнь лимитки (48 x 15m)
HORIZON_15M = 672                 # 7 дней (OUTCOME_TTL_DAYS=7)

MIN_15M_BARS = 500
MIN_4H_BARS = 40
MIN_1H_BARS = 100
MIN_1D_BARS = 30

MAIN_CONFIG = (SWING_WINDOW, STRICT_LEFT)

REPORT_DIR = Path(__file__).resolve().parent.parent / "reports" / "dealing_range"
OUT_MD = REPORT_DIR / "H-002_mode_b_1d.md"
OUT_JSON = REPORT_DIR / "H-002_mode_b_1d.json"

# ── Данные ───────────────────────────────────────────────────────────────────

@dataclass
class Outcome:
    status: str = "OPEN"
    exit_price: float | None = None
    exit_at: datetime | None = None
    gross_r: float | None = None
    net_r: float | None = None
    same_bar_sl: bool = False


@dataclass
class Trade:
    symbol: str
    direction: str                 # "BUY" | "SELL"
    entry_price: float
    entry_at: datetime             # открытие 15m-бара входа
    arm_at: datetime               # момент касания 4h-триггера (1h close)
    confirm_at: datetime           # T_confirm (1h close подтверждения)
    sl_raw: float                  # ltf_sweep_price
    tp: float                      # htf_tp (граница 4H DR)
    atr_4h: float                  # на последнем закрытом 4h <= T_confirm
    atr_1h: float                  # на закрытии 1h-бара подтверждения
    htf_trigger_type: str          # OB | FVG | INTERNAL_SWEEP
    ltf_confirm_type: str          # 1H_OB | 1H_FVG
    htf_zone_depth: float | None   # fib-позиция триггера в 4H DR
    d1_zone_aligned: bool
    track: str
    entry_mode: str
    outcomes: dict = field(default_factory=dict)

    # ── стопы ────────────────────────────────────────────────────────

    @property
    def struct_dist(self) -> float:
        return abs(self.entry_price - self.sl_raw)

    @property
    def floor4h_dist(self) -> float:
        return max(self.struct_dist,
                   self.entry_price * MIN_SL_DISTANCE_PCT / 100.0,
                   MIN_SL_ATR * self.atr_4h)

    @property
    def floor1h_dist(self) -> float:
        return max(self.struct_dist,
                   self.entry_price * MIN_SL_DISTANCE_PCT / 100.0,
                   MIN_SL_ATR * self.atr_1h)

    @property
    def compat4h(self) -> bool:
        """Живой совместимый фильтр боевого 4h-контура (H-001b/c)."""
        return self.floor4h_dist <= MAX_SL_ATR * self.atr_4h

    @property
    def compat1h(self) -> bool:
        """Диагностический 1h-профиль."""
        return self.floor1h_dist <= MAX_SL_ATR * self.atr_1h

    @property
    def sl_dist_raw_pct(self) -> float:
        return self.struct_dist / self.entry_price * 100.0

    @property
    def main_key(self) -> str:
        mode = MODE_MKT if self.entry_mode == "market_1h_close" else MODE_SAME
        return f"{mode}:{VAR_F4H}"

    @property
    def main_exit_at(self) -> datetime | None:
        o = self.outcomes.get(self.main_key)
        return o.exit_at if o is not None else None


@dataclass
class ConfirmSetup:
    """Активное ожидание подтверждения Mode B (снимок 4H на касании)."""
    direction: str                 # BUY | SELL
    side: str                      # bullish | bearish
    htf_tp: float
    htf_dr_low: float
    htf_dr_high: float
    htf_trigger_type: str
    htf_zone_depth: float | None
    htf_l: float                   # уровень триггера (top для BUY / bottom)
    arm_ts: datetime
    arm_j: int                     # индекс 1h-бара касания
    d1_zone_aligned: bool
    sweep_idx: int | None = None   # заполненный 1H-sweep (до BOS)


@dataclass
class LimitOrder:
    setup: ConfirmSetup
    ltf_confirm_type: str
    ltf_zone_top: float
    ltf_zone_bottom: float
    ltf_sweep_price: float
    atr_4h: float
    atr_1h: float
    window_end: datetime           # T_confirm + 12h
    T_confirm: datetime


@dataclass(frozen=True)
class StateSnap:
    """Иммутабельный снимок DRState (движок мутирует state на месте)."""
    cycle: str
    dr_low: float | None
    dr_high: float | None
    eq: float | None
    active: bool
    triggers: tuple = ()            # tuple(TriggerZone) — frozen dataclass


def snap_of(state) -> StateSnap:
    return StateSnap(cycle=state.cycle, dr_low=state.dr_low,
                     dr_high=state.dr_high, eq=state.eq,
                     active=state.active,
                     triggers=tuple(state.active_triggers))


# ── 1D-фильтр (чистые функции) ───────────────────────────────────────────────

def d1_filter_allows(track: str, d1_cycle: str, direction: str) -> bool:
    """Разрешает ли 1d-трек направление сделки по состоянию дневки."""
    if track == "no_1d":
        return True
    if track == "1d_not_opposed":
        if direction == "BUY":
            return d1_cycle != "BEARISH"
        return d1_cycle != "BULLISH"
    if track == "1d_aligned":
        if direction == "BUY":
            return d1_cycle == "BULLISH"
        return d1_cycle == "BEARISH"
    raise ValueError(f"unknown track {track!r}")


def d1_zone_aligned(d1_snap: StateSnap | None, close_price: float,
                    direction: str) -> bool:
    """Цена в 1d Discount (< eq) для BUY / Premium (> eq) для SELL."""
    if d1_snap is None or not d1_snap.active or d1_snap.eq is None:
        return False
    if direction == "BUY":
        return close_price < d1_snap.eq
    return close_price > d1_snap.eq


# ── Стопы и исходы на 15m (чистые функции) ──────────────────────────────────

def stops_for(direction: str, entry_price: float, sl_raw: float,
              floor_dist: float, tp: float,
              variant: str) -> tuple[str, float, float]:
    """(направление для издержек, stop, target) для варианта стопа.

    raw/floor* — исходное направление; fade_* — инверсия направления
    со сменой stop <-> target (без заморозки при закрытии sl_raw:
    каждый вариант закрывается независимо по своим уровням).
    """
    sign = -1.0 if direction == "BUY" else 1.0
    struct = entry_price + sign * abs(entry_price - sl_raw)
    floor = entry_price + sign * floor_dist
    if variant == VAR_RAW:
        return direction, struct, tp
    if variant == VAR_F4H or variant == VAR_F1H:
        return direction, floor, tp
    fade_dir = "SELL" if direction == "BUY" else "BUY"
    if variant == VAR_FADE4H or variant == VAR_FADE1H:
        return fade_dir, tp, floor
    raise ValueError(f"unknown variant {variant!r}")


def floor_dist_for(tr: Trade, variant: str) -> float:
    if variant == VAR_FADE1H or variant == VAR_F1H:
        return tr.floor1h_dist
    return tr.floor4h_dist


def find_fill(w0: int, w1: int, side: str, level: float,
              opens, highs, lows) -> tuple[int | None, float | None]:
    """Пассивный филл лимитки в окне [w0, w1) баров 15m.

    BUY: первый бар с low <= level -> entry = min(open, level).
    SELL: первый бар с high >= level -> entry = max(open, level).
    """
    for k in range(w0, w1):
        if side == "bullish":
            if lows[k] <= level:
                return k, min(opens[k], level)
        else:
            if highs[k] >= level:
                return k, max(opens[k], level)
    return None, None


def resolve_outcome(*, direction: str, entry_price: float, sl_raw: float,
                    floor4h_dist: float, floor1h_dist: float, tp: float,
                    variant: str, mode: str,
                    fill_k: int, highs, lows, closes, close_ts,
                    horizon: int = HORIZON_15M) -> Outcome:
    """Исход сделки на 15m-барах (eager, нулевой lookahead).

    mode == MODE_SAME: на баре входа только SL (мгновенный HIT_SL даже
    при задетом TP), TP со следующего бара. mode == MODE_NEXT: SL и TP
    со следующего бара. mode == MODE_MKT: вход на open бара fill_k ->
    весь бар fill_k после входа, SL и TP с fill_k включительно
    (строгий приоритет SL). Данные, кончившиеся раньше горизонта,
    закрываются по последнему доступному бару (EXPIRED).
    """
    fd = floor1h_dist if variant in (VAR_F1H, VAR_FADE1H) else floor4h_dist
    d, stop, target = stops_for(direction, entry_price, sl_raw,
                                fd, tp, variant)
    buy = d == "BUY"
    last = min(fill_k + horizon, len(highs)) - 1

    def sl_hit(k: int) -> bool:
        return lows[k] <= stop if buy else highs[k] >= stop

    def tp_hit(k: int) -> bool:
        return highs[k] >= target if buy else lows[k] <= target

    o = Outcome()
    if mode == MODE_SAME and sl_hit(fill_k):
        o.status, o.exit_price, o.exit_at = "HIT_SL", stop, close_ts[fill_k]
        o.same_bar_sl = True
        return o
    start = fill_k if mode == MODE_MKT else fill_k + 1
    for k in range(start, last + 1):
        if sl_hit(k):
            o.status, o.exit_price, o.exit_at = "HIT_SL", stop, close_ts[k]
            if mode == MODE_MKT and k == fill_k:
                o.same_bar_sl = True
            return o
        if tp_hit(k):
            o.status, o.exit_price, o.exit_at = "HIT_TP", target, close_ts[k]
            return o
    o.status, o.exit_price = "EXPIRED", float(closes[last])
    o.exit_at = close_ts[last]
    return o


def compute_r(tr: Trade, params) -> None:
    """grossR / netR для всех закрытых исходов через execution/costs."""
    for key, o in tr.outcomes.items():
        if o.status == "OPEN" or o.exit_price is None or o.exit_at is None:
            continue
        variant = key.split(":", 1)[1]
        d, stop, _ = stops_for(tr.direction, tr.entry_price, tr.sl_raw,
                               floor_dist_for(tr, variant), tr.tp, variant)
        risk_pct = abs(tr.entry_price - stop) / tr.entry_price * 100.0
        if risk_pct <= 0:
            continue
        pos = position_costs(
            params, direction=d, entry_price=tr.entry_price,
            entry_at=tr.entry_at,
            legs=[ExitLeg(exit_price=o.exit_price, exit_at=o.exit_at,
                          share=1.0)],
        )
        o.gross_r = pos.gross_pct / risk_pct
        o.net_r = pos.net_pct / risk_pct


def assert_no_overlap(trades: list[Trade]) -> None:
    """Не более 1 позиции на символ в пределах одного трека x режима.

    Интервалы основного исхода (main_key) не пересекаются.
    """
    by_sym: dict[str, list[Trade]] = {}
    for t in trades:
        by_sym.setdefault(t.symbol, []).append(t)
    for sym, ts in by_sym.items():
        ts.sort(key=lambda t: (t.entry_at, t.arm_at))
        prev_exit: datetime | None = None
        prev_i = -1
        for i, t in enumerate(ts):
            if prev_exit is not None and t.entry_at < prev_exit:
                raise AssertionError(
                    f"position overlap on {sym}: entry {t.entry_at} < "
                    f"previous exit {prev_exit} (trade #{prev_i})")
            exit_at = t.main_exit_at
            if exit_at is not None:
                prev_exit, prev_i = exit_at, i


# ── 1H-контекст (свипы/свинги/FVG/OB с нулевым lookahead) ──────────────────

@dataclass(frozen=True)
class LtfContext:
    """Предвычисленные 1h-примитивы; доступ только при observed <= k."""
    df: pd.DataFrame
    closes: object                 # numpy array
    swing_window: int
    sw_highs: list                 # [(candle_index, price)] — confirmed c+sw
    sw_lows: list
    sw_high_c: list                # candle_index только (для bisect)
    sw_low_c: list
    sweeps: list                   # SweepEvent (idx = observed = candle_index)
    sweep_idx_list: list           # индексы свипов (для bisect)
    fvgs: list                     # FVGZone (observed_idx = idx)
    fvg_idx_list: list             # idx FVG (для bisect)
    obs: list                      # OBZone (observed_idx = fvg.observed_idx)
    ob_obs_list: list              # observed_idx OB (для bisect)
    atr: object                    # pd.Series (каузальный ewm)


def build_ltf_context(df1h: pd.DataFrame,
                      swing_window: int = SWING_WINDOW) -> LtfContext:
    """1h-примитивы на полном df с причинной фильтрацией на каждом шаге.

    Свинги предвычисляются один раз (lookback = len(df)) и используются
    только при ``candle_index + swing_window <= k``: окно [c-sw, c+sw]
    целиком видно на баре k, поэтому результат совпадает со скользящим
    расчётом по df[:k+1] (unit-тест в tests/test_dealing_range_h002.py).
    Срезы зон/свипов делаются bisect'ом по отсортированным индексам:
    нога BOS не длиннее SWEEP_TO_BOS_MAX_1H баров, поэтому сканируется
    O(13) элементов, а не вся история.
    """
    swings = _find_swing_points(df1h, lookback=len(df1h),
                                swing_window=swing_window)
    sw_highs = sorted(
        [(s.candle_index, float(s.price)) for s in swings if s.type == "high"],
        key=lambda t: t[0])
    sw_lows = sorted(
        [(s.candle_index, float(s.price)) for s in swings if s.type == "low"],
        key=lambda t: t[0])
    fvgs = detect_fvgs(df1h)
    obs = detect_order_blocks(df1h, fvgs)
    sweeps = detect_sweeps(df1h, swing_window)
    return LtfContext(
        df=df1h,
        closes=df1h["close"].to_numpy(dtype=float),
        swing_window=swing_window,
        sw_highs=sw_highs,
        sw_lows=sw_lows,
        sw_high_c=[c for c, _ in sw_highs],
        sw_low_c=[c for c, _ in sw_lows],
        sweeps=sweeps,
        sweep_idx_list=[sw.idx for sw in sweeps],
        fvgs=fvgs,
        fvg_idx_list=[z.idx for z in fvgs],
        obs=obs,
        ob_obs_list=[ob.observed_idx for ob in obs],
        atr=compute_atr(df1h),
    )


def last_confirmed_swing(ctx: LtfContext, k: int, side: str) -> float | None:
    """Последний подтверждённый противоположный свинг к бару k.

    Подтверждение: candle_index + swing_window <= k (правило
    ``_find_close_break``, structure.py). Для BUY — последний swing high
    (тело закрывается выше), для SELL — последний swing low.
    """
    c_list = ctx.sw_low_c if side == "bullish" else ctx.sw_high_c
    arr = ctx.sw_lows if side == "bullish" else ctx.sw_highs
    pos = bisect_right(c_list, k - ctx.swing_window) - 1
    if pos < 0:
        return None
    return arr[pos][1]


def find_sweep_for_confirm(ctx: LtfContext, setup: ConfirmSetup,
                           k: int):
    """Последний валидный 1H-sweep в причинном окне до BOS на баре k.

    Окно: индекс свипа в [max(setup.arm_j, k - SWEEP_TO_BOS_MAX_1H), k],
    направление совпадает со сделкой (BUY — свип минимума), свип
    наблюдаем (idx <= k) и не раньше касания 4h-триггера (idx >= arm_j).
    Возвращает сам SweepEvent (или None).
    """
    lo = max(setup.arm_j, k - SWEEP_TO_BOS_MAX_1H)
    want = "bullish" if setup.side == "bullish" else "bearish"
    a = bisect_left(ctx.sweep_idx_list, lo)
    b = bisect_right(ctx.sweep_idx_list, k)
    best = None
    for sw in ctx.sweeps[a:b]:
        if sw.direction != want:
            continue
        best = sw                      # берём последний (ближайший к BOS)
    return best


def find_ltf_zone(ctx: LtfContext, sweep_idx: int, k: int,
                  side: str) -> tuple[str, float, float] | None:
    """1H-триггер на импульсной ноге [sweep_idx .. k]: FVG приоритетнее OB.

    FVG: 3-я свеча наблюдается с idx (observed_idx = idx <= k) — ноль
    lookahead на 3-й свече. OB: наблюдается вместе со своим FVG
    (observed_idx = fvg.observed_idx <= k), свеча OB на ноге (idx >= sweep).
    Приоритет: самый свежий FVG, иначе самый свежий OB.
    """
    want = "bullish" if side == "bullish" else "bearish"
    a = bisect_left(ctx.fvg_idx_list, sweep_idx)
    b = bisect_right(ctx.fvg_idx_list, k)
    best_fvg = None
    for z in ctx.fvgs[a:b]:
        if z.direction == want and (best_fvg is None or z.idx > best_fvg.idx):
            best_fvg = z
    if best_fvg is not None:
        return ("1H_FVG", float(best_fvg.top), float(best_fvg.bottom))
    # OB: ob.idx >= sweep_idx => fvg.idx > sweep_idx => observed >= sweep+1.
    a = bisect_left(ctx.ob_obs_list, sweep_idx + 1)
    b = bisect_right(ctx.ob_obs_list, k)
    best_ob = None
    for ob in ctx.obs[a:b]:
        if ob.idx >= sweep_idx and ob.direction == want and (
                best_ob is None or ob.idx > best_ob.idx):
            best_ob = ob
    if best_ob is not None:
        return ("1H_OB", float(best_ob.top), float(best_ob.bottom))
    return None


def try_confirm(setup: ConfirmSetup, k: int, ctx: LtfContext) -> dict | None:
    """Проверка подтверждения на закрытии 1h-бара k (zero lookahead).

    Порядок мини-цикла: 1H Sweep -> 1H Body-Close BOS -> 1H OB/FVG.
    Возвращает dict с параметрами подтверждения или None.
    """
    sw = find_sweep_for_confirm(ctx, setup, k)
    if sw is None:
        return None
    sweep_idx = sw.idx
    # BOS телом за последним подтверждённым противоположным свингом.
    level = last_confirmed_swing(ctx, k, "bearish" if setup.side == "bullish"
                                 else "bullish")
    if level is None:
        return None
    c = ctx.closes[k]
    if setup.side == "bullish" and not c > level:
        return None
    if setup.side == "bearish" and not c < level:
        return None
    zone = find_ltf_zone(ctx, sweep_idx, k, setup.side)
    if zone is None:
        return None
    confirm_type, ztop, zbottom = zone
    atr_1h_series = ctx.atr.iloc[: k + 1].dropna()
    atr_1h = float(atr_1h_series.iloc[-1]) if len(atr_1h_series) else 0.0
    return {
        "sweep_idx": sweep_idx,
        "ltf_sweep_price": float(sw.extreme),
        "ltf_confirm_type": confirm_type,
        "ltf_zone_top": ztop,
        "ltf_zone_bottom": zbottom,
        "atr_1h": atr_1h,
    }


def setup_cancel_reason(setup: ConfirmSetup, *, bars_waited: int,
                        htf_close: float | None,
                        tp_touched: bool) -> str | None:
    """Отмена ConfirmSetup до подтверждения (чистая функция).

    tp_touched — цена дошла до htf_tp до входа (проверяется на каждом
    15m-баре); htf_close — close последнего закрытого 4h-бара (None —
    4h-бар не закрывался с момента активации); bars_waited — сколько
    1h-баров прошло с arm_j (включая текущий).
    """
    if tp_touched:
        return "tp_hit_before_confirm"
    if htf_close is not None:
        if setup.direction == "BUY" and htf_close < setup.htf_dr_low:
            return "htf_invalidated_before_confirm"
        if setup.direction == "SELL" and htf_close > setup.htf_dr_high:
            return "htf_invalidated_before_confirm"
    if bars_waited >= MAX_CONFIRM_WAIT_1H_BARS:
        return "confirm_timeout"
    return None


# ── Симуляция одного символа (трек x режим входа) ────────────────────────────

FUNNEL_KEYS = ("armed", "d1_blocked", "confirm_timeout",
               "htf_invalidated_before_confirm", "tp_hit_before_confirm",
               "confirmed", "bad_geometry", "limit_filled",
               "limit_expired_or_invalidated")

TRIGGER_RANK = {"OB": 0, "FVG": 1, "INTERNAL_SWEEP": 2}


@dataclass
class SymbolPack:
    """Предвычисленные данные символа, общие для всех 6 ячеек."""
    symbol: str
    idx15: object                  # DatetimeIndex (UTC)
    opens: object
    highs: object
    lows: object
    closes: object
    close_ts15: object             # DatetimeIndex = idx15 + 15m
    snaps4: list                   # [(close_ts, StateSnap, atr4, close4)]
    close4_times: list             # datetime, отсортированы
    d1_snaps: list                 # [(close_ts, StateSnap)]
    d1_times: list
    n_1d_closed: int
    d1_pct_flat: float | None
    ltf: LtfContext
    closes1_times: list            # datetime закрытий 1h (индекс = j)
    lows1h: object
    highs1h: object

    @property
    def n15(self) -> int:
        return len(self.idx15)


def empty_funnel() -> dict:
    return {k: 0 for k in FUNNEL_KEYS}


def build_symbol_pack(symbol: str, df15: pd.DataFrame) -> SymbolPack | None:
    """Ресемпл 1h/4h/1d + таймлайны движков (read-only, zero lookahead).

    resample_ohlcv отбраковывает неполные бакеты, поэтому закрытый бар =
    полный бакет: open_ts + tf <= T. Логирует число закрытых 1d-баров и
    долю d1_cycle == FLAT (по закрытиям 1d).
    """
    if df15 is None or len(df15) < MIN_15M_BARS:
        return None
    df1h = resample_ohlcv(df15, "1h")
    df4 = resample_ohlcv(df15, "4h")
    df1d = resample_ohlcv(df15, "1d")
    if (len(df4) < MIN_4H_BARS or len(df1h) < MIN_1H_BARS
            or len(df1h) < SWING_WINDOW * 4 + 2):
        return None

    # 4H-таймлайн: состояние ПОСЛЕ on_bar(i) + atr на баре i (каузально).
    eng4 = DealingRangeEngine(df4, swing_window=SWING_WINDOW,
                              strict_left_interaction=STRICT_LEFT)
    snaps4: list = []
    close4 = df4["close"].to_numpy(dtype=float)
    for i in range(len(df4)):
        st = eng4.on_bar(i)
        snaps4.append((eng4.close_ts(i), snap_of(st), eng4.atr_at(i),
                       float(close4[i])))
    close4_times = [s[0] for s in snaps4]

    # 1D-таймлайн для фильтра (закрытые дневные бары).
    d1_snaps: list = []
    if len(df1d) >= MIN_1D_BARS:
        eng1d = DealingRangeEngine(df1d, swing_window=SWING_WINDOW,
                                   strict_left_interaction=STRICT_LEFT)
        for m in range(len(df1d)):
            d1_snaps.append((eng1d.close_ts(m), snap_of(eng1d.on_bar(m))))
    n_1d = len(d1_snaps)
    d1_pct_flat = (sum(1 for _, s in d1_snaps if s.cycle == "FLAT") / n_1d
                   if n_1d else None)

    # 1H-примитивы (свечи/свипы/FVG/OB с причинной фильтрацией).
    ltf = build_ltf_context(df1h)
    idx1h = df1h.index
    tf1h = idx1h[1] - idx1h[0]
    closes1_times = [(ts + tf1h).to_pydatetime() for ts in idx1h]

    idx15 = df15.index
    if idx15.tz is None:
        idx15 = idx15.tz_localize("UTC")
    tf15 = idx15[1] - idx15[0]
    return SymbolPack(
        symbol=symbol,
        idx15=idx15,
        opens=df15["open"].to_numpy(dtype=float),
        highs=df15["high"].to_numpy(dtype=float),
        lows=df15["low"].to_numpy(dtype=float),
        closes=df15["close"].to_numpy(dtype=float),
        close_ts15=idx15 + tf15,
        snaps4=snaps4,
        close4_times=close4_times,
        d1_snaps=d1_snaps,
        d1_times=[s[0] for s in d1_snaps],
        n_1d_closed=n_1d,
        d1_pct_flat=d1_pct_flat,
        ltf=ltf,
        closes1_times=closes1_times,
        lows1h=ltf.df["low"].to_numpy(dtype=float),
        highs1h=ltf.df["high"].to_numpy(dtype=float),
    )


def make_trade(pack: SymbolPack, *, direction: str, entry: float,
               fill_k: int, arm_at: datetime, confirm_at: datetime,
               sl_raw: float, tp: float, atr_4h: float, atr_1h: float,
               htf_trigger_type: str, ltf_confirm_type: str,
               htf_zone_depth: float | None, d1_zone_aligned: bool,
               track: str, entry_mode: str,
               modes: tuple) -> Trade:
    """Сделка + eager-разрешение всех (mode, variant) на 15m."""
    tr = Trade(symbol=pack.symbol, direction=direction, entry_price=entry,
               entry_at=pack.idx15[fill_k].to_pydatetime(), arm_at=arm_at,
               confirm_at=confirm_at, sl_raw=sl_raw, tp=tp,
               atr_4h=atr_4h, atr_1h=atr_1h,
               htf_trigger_type=htf_trigger_type,
               ltf_confirm_type=ltf_confirm_type,
               htf_zone_depth=htf_zone_depth,
               d1_zone_aligned=d1_zone_aligned,
               track=track, entry_mode=entry_mode)
    for mode in modes:
        for v in VARIANTS:
            tr.outcomes[f"{mode}:{v}"] = resolve_outcome(
                direction=direction, entry_price=entry, sl_raw=sl_raw,
                floor4h_dist=tr.floor4h_dist, floor1h_dist=tr.floor1h_dist,
                tp=tp, variant=v, mode=mode, fill_k=fill_k,
                highs=pack.highs, lows=pack.lows, closes=pack.closes,
                close_ts=pack.close_ts15)
    return tr


def first_15m_at_or_after(idx15, T: datetime) -> int:
    """Индекс первого 15m-бара с open_ts >= T (для market_1h_close).

    Гарантия T_confirm <= open[t_0]: никакого входа «в прошлое».
    """
    return int(idx15.searchsorted(pd.Timestamp(T), side="left"))


def arm_or_none(pack: SymbolPack, track: str, j: int, T1: datetime,
                occupied_until: datetime | None
                ) -> tuple[ConfirmSetup | None, bool]:
    """Активация ConfirmSetup на закрытии 1h-бара j (zero lookahead).

    Снимок 4H — последний закрытый 4h-бар <= T1 (окно [T_{i-1}, T_i));
    1d-состояние — последняя закрытая дневка <= T1; касание — high/low
    1h-бара j по активным триггерам снимка.

    Возвращает (setup, d1_blocked): d1_blocked=True — касание было, но
    1d-фильтр трека запретил направление (setup при этом None).
    """
    if occupied_until is not None and occupied_until > T1:
        return None, False
    si = bisect_right(pack.close4_times, T1) - 1
    if si < 0:
        return None, False
    _, snap4, _atr4, _ = pack.snaps4[si]
    if not snap4.active or snap4.cycle not in ("BULLISH", "BEARISH"):
        return None, False
    side = "bullish" if snap4.cycle == "BULLISH" else "bearish"
    direction = "BUY" if side == "bullish" else "SELL"

    touched = []
    for trig in snap4.triggers:
        if side == "bullish" and pack.lows1h[j] <= trig.top:
            touched.append(trig)
        elif side == "bearish" and pack.highs1h[j] >= trig.bottom:
            touched.append(trig)
    if not touched:
        return None, False

    di = bisect_right(pack.d1_times, T1) - 1
    d1_snap = (pack.d1_snaps[di][1] if di >= 0
               else StateSnap("FLAT", None, None, None, False))
    if not d1_filter_allows(track, d1_snap.cycle, direction):
        return None, True                   # касание запрещено дневкой

    # Приоритет: OB > FVG > INTERNAL_SWEEP; внутри типа — самый глубокий
    # в зоне (BUY: ближе к dr_low; SELL: ближе к dr_high).
    if side == "bullish":
        best = min(touched, key=lambda t: (TRIGGER_RANK[t.kind], t.top))
        L = best.top
    else:
        best = min(touched, key=lambda t: (TRIGGER_RANK[t.kind], -t.bottom))
        L = best.bottom
    span = (snap4.dr_high - snap4.dr_low) if snap4.dr_high is not None else 0
    depth = (L - snap4.dr_low) / span if span > 0 else None
    return ConfirmSetup(
        direction=direction, side=side,
        htf_tp=snap4.dr_high if side == "bullish" else snap4.dr_low,
        htf_dr_low=snap4.dr_low, htf_dr_high=snap4.dr_high,
        htf_trigger_type=best.kind, htf_zone_depth=depth, htf_l=L,
        arm_ts=T1, arm_j=j,
        d1_zone_aligned=bool(
            d1_zone_aligned(d1_snap, pack.ltf.closes[j], direction)),
    ), False


def simulate_cell(pack: SymbolPack, track: str,
                  entry_mode: str) -> tuple[list[Trade], dict]:
    """Одна ячейка (трек x режим входа): полный реплей на 15m.

    Порядок на баре k (время t = закрытие бара): слот -> проверка
    tp-касания для pending -> окно/филл лимитки (интрабар) -> события
    закрытия 4h (инвалидация) -> события закрытия 1h (подтверждение /
    таймаут / отмена телом / новое касание). Филл интрабар происходит
    ДО закрытий бара t, поэтому уже заполненная лимитка не отменяется
    правилами закрытия того же бара.
    """
    trades: list[Trade] = []
    funnel = empty_funnel()
    n = pack.n15
    if n == 0 or not pack.snaps4:
        return trades, funnel

    pending: ConfirmSetup | None = None
    limit: LimitOrder | None = None
    occupied_until: datetime | None = None
    e4 = e1 = 0
    modes = (MODE_MKT,) if entry_mode == "market_1h_close" \
        else (MODE_SAME, MODE_NEXT)

    def handle_confirm(setup: ConfirmSetup, j: int, T1: datetime
                       ) -> tuple[bool, "LimitOrder | None"]:
        """Подтверждение setup на баре j -> (подтверждён, лимитка).

        market_1h_close: вход маркетом сразу внутри (None вместо
        лимитки); limit_15m: возвращается LimitOrder с окном 12h.
        """
        conf = try_confirm(setup, j, pack.ltf)
        if conf is None:
            return False, None
        funnel["confirmed"] += 1
        si = bisect_right(pack.close4_times, T1) - 1
        atr4c = pack.snaps4[si][2] if si >= 0 else 0.0
        if entry_mode == "market_1h_close":
            # Вход маркетом на open первого 15m >= T_confirm.
            t0 = first_15m_at_or_after(pack.idx15, T1)
            entry = pack.opens[t0] if t0 < n else None
            bad = entry is None or (
                (setup.direction == "BUY"
                 and (entry <= conf["ltf_sweep_price"]
                      or entry >= setup.htf_tp))
                or (setup.direction == "SELL"
                    and (entry >= conf["ltf_sweep_price"]
                         or entry <= setup.htf_tp)))
            if bad:
                funnel["bad_geometry"] += 1
            else:
                tr = make_trade(
                    pack, direction=setup.direction, entry=entry,
                    fill_k=t0, arm_at=setup.arm_ts, confirm_at=T1,
                    sl_raw=conf["ltf_sweep_price"], tp=setup.htf_tp,
                    atr_4h=atr4c, atr_1h=conf["atr_1h"],
                    htf_trigger_type=setup.htf_trigger_type,
                    ltf_confirm_type=conf["ltf_confirm_type"],
                    htf_zone_depth=setup.htf_zone_depth,
                    d1_zone_aligned=setup.d1_zone_aligned,
                    track=track, entry_mode=entry_mode, modes=modes)
                trades.append(tr)
                nonlocal occupied_until
                occupied_until = tr.main_exit_at
            return True, None
        return True, LimitOrder(
            setup=setup, ltf_confirm_type=conf["ltf_confirm_type"],
            ltf_zone_top=conf["ltf_zone_top"],
            ltf_zone_bottom=conf["ltf_zone_bottom"],
            ltf_sweep_price=conf["ltf_sweep_price"],
            atr_4h=atr4c, atr_1h=conf["atr_1h"],
            window_end=T1 + timedelta(hours=12), T_confirm=T1)

    for k in range(n):
        t_open = pack.idx15[k].to_pydatetime()
        t = pack.close_ts15[k]

        # 1) позиция закрыта до открытия бара -> слот свободен.
        if occupied_until is not None and occupied_until <= t_open:
            occupied_until = None

        # 2) pending: цена дошла до htf_tp до входа -> отмена.
        if pending is not None:
            if ((pending.direction == "BUY" and pack.highs[k] >= pending.htf_tp)
                    or (pending.direction == "SELL"
                        and pack.lows[k] <= pending.htf_tp)):
                funnel["tp_hit_before_confirm"] += 1
                pending = None

        # 3) лимитка: окно жизни / tp-касание до филла / пассивный филл.
        if limit is not None:
            s = limit.setup
            if t_open >= limit.window_end:
                funnel["limit_expired_or_invalidated"] += 1
                limit = None
            else:
                tp_touch = ((s.direction == "BUY"
                             and pack.highs[k] >= s.htf_tp)
                            or (s.direction == "SELL"
                                and pack.lows[k] <= s.htf_tp))
                if tp_touch:
                    funnel["limit_expired_or_invalidated"] += 1
                    limit = None
                else:
                    L = (limit.ltf_zone_top if s.side == "bullish"
                         else limit.ltf_zone_bottom)
                    fill_k, entry = None, None
                    if s.side == "bullish" and pack.lows[k] <= L:
                        fill_k, entry = k, min(pack.opens[k], L)
                    elif s.side == "bearish" and pack.highs[k] >= L:
                        fill_k, entry = k, max(pack.opens[k], L)
                    if fill_k is not None:
                        tr = make_trade(
                            pack, direction=s.direction, entry=entry,
                            fill_k=fill_k, arm_at=s.arm_ts,
                            confirm_at=limit.T_confirm, sl_raw=limit.ltf_sweep_price,
                            tp=s.htf_tp, atr_4h=limit.atr_4h,
                            atr_1h=limit.atr_1h,
                            htf_trigger_type=s.htf_trigger_type,
                            ltf_confirm_type=limit.ltf_confirm_type,
                            htf_zone_depth=s.htf_zone_depth,
                            d1_zone_aligned=s.d1_zone_aligned,
                            track=track, entry_mode=entry_mode,
                            modes=modes)
                        trades.append(tr)
                        funnel["limit_filled"] += 1
                        occupied_until = tr.main_exit_at
                        limit = None

        # 4) закрытия 4h-баров <= t: инвалидация DR.
        while e4 < len(pack.snaps4) and pack.snaps4[e4][0] <= t:
            _T4, _snap4, _atr4, close4v = pack.snaps4[e4]
            e4 += 1
            if pending is not None:
                reason = setup_cancel_reason(
                    pending, bars_waited=0, htf_close=close4v,
                    tp_touched=False)
                if reason:
                    funnel[reason] += 1
                    pending = None
            if limit is not None:
                s = limit.setup
                if ((s.direction == "BUY" and close4v < s.htf_dr_low)
                        or (s.direction == "SELL"
                            and close4v > s.htf_dr_high)):
                    funnel["limit_expired_or_invalidated"] += 1
                    limit = None

        # 5) закрытия 1h-баров <= t.
        while e1 < len(pack.closes1_times) and pack.closes1_times[e1] <= t:
            T1 = pack.closes1_times[e1]
            j = e1
            e1 += 1

            # 5a) подтверждение pending (или таймаут ожидания).
            if pending is not None:
                ok, new_limit = handle_confirm(pending, j, T1)
                if ok:
                    pending = None
                    if new_limit is not None:
                        limit = new_limit
                else:
                    reason = setup_cancel_reason(
                        pending, bars_waited=j - pending.arm_j,
                        htf_close=None, tp_touched=False)
                    if reason:
                        funnel[reason] += 1
                        pending = None

            # 5b) лимитка: 1h-свеча закрылась телом за ltf_sweep -> отмена
            # (только если лимитка не создана на этом же баре — тогда
            # правило закрытия применяется со следующего 1h-бара).
            if limit is not None and limit.T_confirm != T1:
                s = limit.setup
                c1 = pack.ltf.closes[j]
                if ((s.direction == "BUY"
                     and c1 < limit.ltf_sweep_price)
                        or (s.direction == "SELL"
                            and c1 > limit.ltf_sweep_price)):
                    funnel["limit_expired_or_invalidated"] += 1
                    limit = None

            # 5c) новое касание 4h-триггера (pipeline пуст, слот свободен).
            # Спека: подтверждение возможно с бара касания
            # (close_ts_1h[k] >= arm_ts) -> проверяем сразу.
            if pending is None and limit is None:
                setup, d1_blocked = arm_or_none(pack, track, j, T1,
                                                occupied_until)
                if setup is None:
                    if d1_blocked:
                        funnel["d1_blocked"] += 1
                else:
                    pending = setup
                    funnel["armed"] += 1
                    ok, new_limit = handle_confirm(pending, j, T1)
                    if ok:
                        pending = None
                        if new_limit is not None:
                            limit = new_limit

    assert_no_overlap(trades)
    return trades, funnel


# ── Метрики (адаптация H-001b/c, локально) ──────────────────────────────────

def _tstat(vals: list[float]) -> float:
    if len(vals) < 2:
        return 0.0
    sd = statistics.stdev(vals)
    if sd == 0:
        return 0.0
    return statistics.mean(vals) / sd * (len(vals) ** 0.5)


SUM_COLS = ["n", "WR%", "medRR", "gross avgR", "netR", "t-stat",
            "EXPIRED%", "same_bar_SL%"]
SUM_KEYS = ["n", "wr", "med_rr", "gross_avg", "net", "t", "expired_pct",
            "same_bar_pct"]


def _closed(trades: list[Trade], key: str) -> list[Outcome]:
    return [t.outcomes[key] for t in trades
            if key in t.outcomes and t.outcomes[key].status != "OPEN"]


def calc_metrics(trades: list[Trade], key: str) -> dict:
    """Агрегаты по одному ключу исхода (mode x variant)."""
    rows = _closed(trades, key)
    n = len(rows)
    if n == 0:
        return {"n": 0, "wr": None, "net": None, "t": None,
                "expired_pct": None, "same_bar_pct": None,
                "med_rr": None, "gross_avg": None}
    wins = sum(1 for o in rows if o.status == "HIT_TP")
    expired = sum(1 for o in rows if o.status == "EXPIRED")
    same_bar = sum(1 for o in rows if o.same_bar_sl)
    decided = wins + sum(1 for o in rows if o.status == "HIT_SL")
    net = [o.net_r for o in rows if o.net_r is not None]
    gross = [o.gross_r for o in rows if o.gross_r is not None]
    variant = key.split(":", 1)[1]
    rrs: list[float] = []
    for t in trades:
        if key not in t.outcomes or t.outcomes[key].status == "OPEN":
            continue
        fd = floor_dist_for(t, variant)
        _, stop, target = stops_for(t.direction, t.entry_price, t.sl_raw,
                                    fd, t.tp, variant)
        risk = abs(t.entry_price - stop)
        if risk > 0:
            rrs.append(abs(target - t.entry_price) / risk)
    return {
        "n": n,
        "wr": round(wins / decided * 100.0, 1) if decided else None,
        "net": round(statistics.mean(net), 3) if net else None,
        "t": round(_tstat(net), 2) if net else None,
        "expired_pct": round(expired / n * 100.0, 1),
        "same_bar_pct": round(same_bar / n * 100.0, 1),
        "med_rr": round(statistics.median(rrs), 2) if rrs else None,
        "gross_avg": round(statistics.mean(gross), 3) if gross else None,
    }


def trade_rr(t: Trade, variant: str) -> float | None:
    """RR одной сделки для варианта стопа (для medRR-бакетов)."""
    if variant in (VAR_FADE4H, VAR_FADE1H):
        return None                      # FADE-бакеты не нужны в спеке
    fd = floor_dist_for(t, variant)
    _, stop, target = stops_for(t.direction, t.entry_price, t.sl_raw,
                                fd, t.tp, variant)
    risk = abs(t.entry_price - stop)
    if risk <= 0:
        return None
    return abs(target - t.entry_price) / risk


def metric_row(m: dict, keys: list[str] | None = None) -> list[str]:
    keys = SUM_KEYS if keys is None else keys
    return ["—" if m[k] is None else str(m[k]) for k in keys]


def fmt_table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for j, cell in enumerate(row):
            widths[j] = max(widths[j], len(cell))

    def line(cells):
        return "| " + " | ".join(
            c.ljust(widths[j]) for j, c in enumerate(cells)) + " |"
    out = [line(headers),
           "|" + "|".join("-" * (w + 2) for w in widths) + "|"]
    out += [line(r) for r in rows]
    return "\n".join(out)


def main_key_for(entry_mode: str, mode: str | None = None) -> str:
    m = mode or (MODE_MKT if entry_mode == "market_1h_close" else MODE_SAME)
    return f"{m}:{VAR_F4H}"


def cell_modes(entry_mode: str) -> tuple[str, ...]:
    return (MODE_MKT,) if entry_mode == "market_1h_close" \
        else (MODE_SAME, MODE_NEXT)


def cohort_subset(trades: list[Trade], entry_mode: str, cohort: str,
                  mode: str) -> tuple[list[Trade], str]:
    """(подмножество сделок, ключ исхода) для строки когорта-отчёта."""
    if cohort == "sl_raw":
        return trades, f"{mode}:{VAR_RAW}"
    if cohort == "sl_live_floor_4h":
        return trades, f"{mode}:{VAR_F4H}"
    if cohort == "sl_live_compatible_4h":
        return [t for t in trades if t.compat4h], f"{mode}:{VAR_F4H}"
    if cohort == "sl_live_compatible_1h":
        return [t for t in trades if t.compat1h], f"{mode}:{VAR_F1H}"
    if cohort == "FADE compat_4h":
        return [t for t in trades if t.compat4h], f"{mode}:{VAR_FADE4H}"
    if cohort == "FADE compat_1h":
        return [t for t in trades if t.compat1h], f"{mode}:{VAR_FADE1H}"
    raise ValueError(f"unknown cohort {cohort!r}")


COHORTS = ("sl_raw", "sl_live_floor_4h", "sl_live_compatible_4h",
           "sl_live_compatible_1h", "FADE compat_4h", "FADE compat_1h")


def weekly_stats(trades: list[Trade], key: str) -> dict:
    """Кластеризованный t по ISO-неделям входа (entry_at)."""
    weeks: dict[tuple[int, int], list[float]] = {}
    order: list[tuple[int, int]] = []
    for t in trades:
        o = t.outcomes.get(key)
        if o is None or o.status == "OPEN" or o.net_r is None:
            continue
        wk = t.entry_at.isocalendar()
        k = (int(wk[0]), int(wk[1]))
        if k not in weeks:
            weeks[k] = []
            order.append(k)
        weeks[k].append(o.net_r)
    means = [statistics.mean(v) for v in weeks.values()]
    sums = [sum(v) for v in weeks.values()]
    return {
        "n_weeks": len(weeks),
        "t_weekly_mean": round(_tstat(means), 2) if means else None,
        "t_weekly_sum": round(_tstat(sums), 2) if sums else None,
    }


def symbol_stats(trades: list[Trade], key: str,
                 total_symbols: int) -> dict:
    """Стабильность по символам + исключение топ-3 по netR_sum."""
    per: dict[str, list[float]] = {}
    for t in trades:
        o = t.outcomes.get(key)
        if o is None or o.status == "OPEN" or o.net_r is None:
            continue
        per.setdefault(t.symbol, []).append(o.net_r)
    if not per:
        return {"n_symbols_total": total_symbols, "n_symbols_traded": 0,
                "n_symbols_positive": 0, "median_symbol_netR": None,
                "top3_symbols": [], "netR_ex_top3": None,
                "t_weekly_mean_ex_top3": None}
    sums = {s: sum(v) for s, v in per.items()}
    means = {s: statistics.mean(v) for s, v in per.items()}
    top3 = sorted(sums, key=lambda s: sums[s], reverse=True)[:3]
    top3_set = set(top3)
    rest = [t for t in trades
            if t.symbol not in top3_set
            and key in t.outcomes and t.outcomes[key].status != "OPEN"
            and t.outcomes[key].net_r is not None]
    rest_net = [t.outcomes[key].net_r for t in rest]
    rest_weekly = weekly_stats(rest, key)
    return {
        "n_symbols_total": total_symbols,
        "n_symbols_traded": len(per),
        "n_symbols_positive": sum(1 for v in sums.values() if v > 0),
        "median_symbol_netR": round(statistics.median(list(means.values())), 4),
        "top3_symbols": top3,
        "netR_ex_top3": round(statistics.mean(rest_net), 3) if rest_net else None,
        "t_weekly_mean_ex_top3": rest_weekly["t_weekly_mean"],
    }


def is_oos_split(trades: list[Trade], key: str,
                 frac: float = 0.6) -> dict:
    """Хронологический IS/OOS 60/40 по времени входа (entry_at)."""
    closed = [t for t in trades
              if key in t.outcomes and t.outcomes[key].status != "OPEN"]
    closed.sort(key=lambda t: t.entry_at)
    cut = int(len(closed) * frac)
    out: dict = {"frac": frac, "cut_index": cut}
    for name, subset in (("IS", closed[:cut]), ("OOS", closed[cut:])):
        m = calc_metrics(subset, key)
        w = weekly_stats(subset, key)
        out[name] = {"n": m["n"], "wr": m["wr"], "net": m["net"],
                     "t": m["t"], "t_weekly_mean": w["t_weekly_mean"],
                     "expired_pct": m["expired_pct"]}
    return out


def depth_bucket(t: Trade) -> str:
    """deep/upper по htf_zone_depth (0-25%/25-50% BUY, зеркало SELL)."""
    if t.htf_zone_depth is None:
        return "n/a"
    if t.direction == "BUY":
        return "deep(0-25%)" if t.htf_zone_depth <= 0.25 \
            else "upper(25-50%)"
    return "deep(75-100%)" if t.htf_zone_depth >= 0.75 \
        else "upper(50-75%)"


def rr_bucket(t: Trade) -> str:
    rr = trade_rr(t, VAR_F4H)
    if rr is None:
        return "n/a"
    if rr < 1.5:
        return "< 1.5"
    if rr < 2.0:
        return "1.5–2.0"
    return ">= 2.0"


def sl_pct_bucket(t: Trade) -> str:
    p = t.sl_dist_raw_pct
    if p < 0.6:
        return "< 0.6%"
    if p < 1.0:
        return "0.6–1.0%"
    return ">= 1.0%"


# ── Отчёт H-002 ──────────────────────────────────────────────────────────────

def cell_label(track: str, entry_mode: str) -> str:
    return f"{track} × {entry_mode}"


def compute_cell_summary(trades: list[Trade], entry_mode: str,
                         n_symbols: int) -> dict:
    """Сводка ячейки на sl_live_compatible_4h (main-режим исхода) + 1h-профиль."""
    mode = MODE_MKT if entry_mode == "market_1h_close" else MODE_SAME
    compat4 = [t for t in trades if t.compat4h]
    compat1 = [t for t in trades if t.compat1h]
    key4 = f"{mode}:{VAR_F4H}"
    key1 = f"{mode}:{VAR_F1H}"
    fade4 = f"{mode}:{VAR_FADE4H}"
    fade1 = f"{mode}:{VAR_FADE1H}"

    def pack(subset, k):
        return {"metrics": calc_metrics(subset, k),
                "weekly": weekly_stats(subset, k),
                "symbols": symbol_stats(subset, k, n_symbols),
                "iso": is_oos_split(subset, k)}

    return {
        "mode": mode,
        "compat4": pack(compat4, key4),
        "compat1": pack(compat1, key1),
        "fade4": calc_metrics(compat4, fade4),
        "fade1": calc_metrics(compat1, fade1),
        "n_total": len(trades),
        "n_compat4": len(compat4),
        "n_compat1": len(compat1),
        "pct_exceed_4h": round(
            100.0 * sum(1 for t in trades if not t.compat4h) / len(trades),
            1) if trades else None,
        "pct_exceed_1h": round(
            100.0 * sum(1 for t in trades if not t.compat1h) / len(trades),
            1) if trades else None,
    }


def build_report(cells: dict, n_symbols: int,
                 d1_stats: dict) -> tuple[str, dict]:
    """Полный отчёт H-002: воронка, стопы, разрезы, устойчивость, вердикт.

    cells: {(track, entry_mode): {"trades": [Trade], "funnel": dict}}.
    d1_stats: {"n_1d_total", "pct_flat_mean", "per_symbol": [...]}.
    """
    lines: list[str] = []
    sections: dict = {}
    order = [(tr, em) for tr in TRACKS for em in ENTRY_MODES]

    def add(title, headers, rows, key=None, data=None):
        lines.append(f"\n### {title}\n")
        lines.append(fmt_table(headers, rows))
        if key is not None:
            sections[key] = data

    # 1 ── воронка сигналов ──────────────────────────────────────────────
    headers = ["stage"] + [cell_label(tr, em) for tr, em in order]
    rows = []
    for stage in FUNNEL_KEYS:
        rows.append([stage] + [str(cells[(tr, em)]["funnel"][stage])
                               for tr, em in order])
    summaries = {c: compute_cell_summary(cells[c]["trades"], c[1], n_symbols)
                 for c in order}
    rows.append(["% > 3.0×ATR_4h (среди входов)"] +
                ["—" if summaries[c]["pct_exceed_4h"] is None
                 else str(summaries[c]["pct_exceed_4h"]) for c in order])
    rows.append(["% > 3.0×ATR_1h (среди входов)"] +
                ["—" if summaries[c]["pct_exceed_1h"] is None
                 else str(summaries[c]["pct_exceed_1h"]) for c in order])
    add("Воронка сигналов (трек × режим входа)",
        headers, rows, "funnel",
        {cell_label(*c): cells[c]["funnel"] for c in order})

    # 1b ── 1d-статистика ────────────────────────────────────────────────
    rows = [
        ["закрытых 1d-баров (сумма по символам)",
         str(d1_stats["n_1d_total"])],
        ["доля d1_cycle == FLAT (средняя по символам)",
         "—" if d1_stats["pct_flat_mean"] is None
         else f"{d1_stats['pct_flat_mean']:.3f}"],
        ["символов с данными 1d",
         str(sum(1 for s in d1_stats["per_symbol"]
                 if s["n_1d_closed"] > 0))],
    ]
    add("1d-таймлайн (zero lookahead: open_ts + 1d <= T)",
        ["stat", "value"], rows, "d1_stats", d1_stats)

    # 2 ── сводная таблица: 3 трека × 2 режима × когорты стопов ──────────
    rows, data = [], {}
    for tr_, em in order:
        trades = cells[(tr_, em)]["trades"]
        for mode in cell_modes(em):
            for cohort in COHORTS:
                subset, key = cohort_subset(trades, em, cohort, mode)
                m = calc_metrics(subset, key)
                rows.append([cell_label(tr_, em), mode, cohort]
                            + metric_row(m))
                data[f"{cell_label(tr_, em)}/{mode}/{cohort}"] = m
    add("Сводная таблица: стопы × когорты (Mode B, sw=2, strict=True)",
        ["ячейка (трек × режим)", "outcome mode", "cohort/stop"] + SUM_COLS,
        rows, "summary", data)

    # 3 ── диагностические разрезы ───────────────────────────────────────
    rows, data = [], {}
    for tr_, em in order:
        mode = MODE_MKT if em == "market_1h_close" else MODE_SAME
        compat = [t for t in cells[(tr_, em)]["trades"] if t.compat4h]
        key = f"{mode}:{VAR_F4H}"
        cuts: list[tuple[str, list[Trade]]] = [
            ("htf_trigger: OB", [t for t in compat
                                 if t.htf_trigger_type == "OB"]),
            ("htf_trigger: FVG", [t for t in compat
                                  if t.htf_trigger_type == "FVG"]),
            ("htf_trigger: INTERNAL_SWEEP",
             [t for t in compat
              if t.htf_trigger_type == "INTERNAL_SWEEP"]),
            ("ltf_confirm: 1H_OB", [t for t in compat
                                    if t.ltf_confirm_type == "1H_OB"]),
            ("ltf_confirm: 1H_FVG", [t for t in compat
                                     if t.ltf_confirm_type == "1H_FVG"]),
            ("htf_zone: deep", [t for t in compat
                                if depth_bucket(t).startswith("deep")]),
            ("htf_zone: upper", [t for t in compat
                                 if depth_bucket(t).startswith("upper")]),
            ("direction: BUY", [t for t in compat
                                if t.direction == "BUY"]),
            ("direction: SELL", [t for t in compat
                                 if t.direction == "SELL"]),
            ("medRR: < 1.5", [t for t in compat if rr_bucket(t) == "< 1.5"]),
            ("medRR: 1.5–2.0", [t for t in compat
                                if rr_bucket(t) == "1.5–2.0"]),
            ("medRR: >= 2.0", [t for t in compat
                               if rr_bucket(t) == ">= 2.0"]),
            ("sl_raw%: < 0.6%", [t for t in compat
                                 if sl_pct_bucket(t) == "< 0.6%"]),
            ("sl_raw%: 0.6–1.0%", [t for t in compat
                                   if sl_pct_bucket(t) == "0.6–1.0%"]),
            ("sl_raw%: >= 1.0%", [t for t in compat
                                  if sl_pct_bucket(t) == ">= 1.0%"]),
        ]
        if tr_ != "no_1d":
            cuts += [
                ("d1_zone_aligned: True",
                 [t for t in compat if t.d1_zone_aligned]),
                ("d1_zone_aligned: False",
                 [t for t in compat if not t.d1_zone_aligned]),
            ]
        for label, subset in cuts:
            m = calc_metrics(subset, key)
            rows.append([cell_label(tr_, em), label] + metric_row(m))
            data[f"{cell_label(tr_, em)}/{label}"] = m
    add("Диагностика (sl_live_compatible_4h + main-режим исхода)",
        ["ячейка", "cut"] + SUM_COLS, rows, "diagnostics", data)

    # 4 ── устойчивость (6 ячеек на sl_live_compatible_4h) ───────────────
    rows = []
    for c in order:
        s = summaries[c]["compat4"]
        w = s["weekly"]
        rows.append([cell_label(*c), str(w["n_weeks"]),
                     "—" if w["t_weekly_mean"] is None
                     else str(w["t_weekly_mean"]),
                     "—" if w["t_weekly_sum"] is None
                     else str(w["t_weekly_sum"])])
    add("Clustered t по ISO-неделям (compat_4h, main-режим)",
        ["ячейка", "n_weeks", "t_weekly_mean", "t_weekly_sum"],
        rows, "weekly", {cell_label(*c): summaries[c]["compat4"]["weekly"]
                         for c in order})

    rows = []
    for c in order:
        sy = summaries[c]["compat4"]["symbols"]
        rows.append([
            cell_label(*c),
            f"{sy['n_symbols_positive']}/{sy['n_symbols_traded']}",
            "—" if sy["median_symbol_netR"] is None
            else str(sy["median_symbol_netR"]),
            ", ".join(sy["top3_symbols"]) or "—",
            "—" if sy["netR_ex_top3"] is None
            else str(sy["netR_ex_top3"]),
            "—" if sy["t_weekly_mean_ex_top3"] is None
            else str(sy["t_weekly_mean_ex_top3"]),
        ])
    add("Стабильность по символам (compat_4h, main-режим)",
        ["ячейка", "симв. >0", "median netR", "топ-3 (исключены)",
         "netR ex-top3", "t_weekly_mean ex-top3"],
        rows, "symbols", {cell_label(*c): summaries[c]["compat4"]["symbols"]
                          for c in order})

    rows = []
    for c in order:
        iso = summaries[c]["compat4"]["iso"]
        for name, label in (("IS", "IS 60%"), ("OOS", "OOS 40%")):
            v = iso[name]
            rows.append([
                cell_label(*c), label, str(v["n"]),
                "—" if v["wr"] is None else str(v["wr"]),
                "—" if v["net"] is None else str(v["net"]),
                "—" if v["t"] is None else str(v["t"]),
                "—" if v["t_weekly_mean"] is None
                else str(v["t_weekly_mean"]),
                "—" if v["expired_pct"] is None
                else str(v["expired_pct"]),
            ])
    add("Хронологический IS/OOS 60/40 (compat_4h, main-режим)",
        ["ячейка", "segment", "n", "WR%", "netR", "t_iid",
         "t_weekly_mean", "EXPIRED%"], rows, "is_oos",
        {cell_label(*c): summaries[c]["compat4"]["iso"] for c in order})

    # 5 ── расхождение 4h-пол vs 1h-профиль ──────────────────────────────
    verdict4, reasons4, per_cell4 = decide_verdict(summaries, order,
                                                   "compat4")
    verdict1, reasons1, per_cell1 = decide_verdict(summaries, order,
                                                   "compat1")
    disc_cells = []
    for c in order:
        p4 = profile_pass(summaries[c]["compat4"], summaries[c]["fade4"],
                          summaries[c]["n_compat4"])
        p1 = profile_pass(summaries[c]["compat1"], summaries[c]["fade1"],
                          summaries[c]["n_compat1"])
        if p4 != p1:
            disc_cells.append(f"{cell_label(*c)}: 4h={'GO' if p4 else 'no'},"
                              f" 1h={'GO' if p1 else 'no'}")
    if verdict4 != verdict1:
        disc_text = (f"ЕСТЬ — итоговый вердикт на compat_4h = {verdict4}, "
                     f"на compat_1h = {verdict1}"
                     + (("; по ячейкам: " + "; ".join(disc_cells))
                        if disc_cells else ""))
    elif disc_cells:
        disc_text = (f"частичное (итоговый вердикт совпадает: {verdict4}) — "
                     + "; ".join(disc_cells))
    else:
        disc_text = ("нет — оба профиля дают одинаковый результат во всех "
                     f"ячейках (вердикт {verdict4})")
    sections["compat_discrepancy"] = {"exists": bool(disc_cells)
                                      or verdict4 != verdict1,
                                      "cells": disc_cells,
                                      "verdict_compat4": verdict4,
                                      "verdict_compat1": verdict1,
                                      "text": disc_text}
    rows = [["compat_4h vs compat_1h", disc_text]]
    add("Расхождение слотов стопа (compat_4h vs compat_1h)",
        ["проверка", "результат"], rows, None, None)

    # 6 ── вердикт ───────────────────────────────────────────────────────
    verdict, reasons, per_cell = verdict4, reasons4, per_cell4
    lines.append("\n### Условия GO по ячейкам (compat_4h, main-режим)\n")
    cond_rows = []
    for c in order:
        d = per_cell[c]
        cond_rows.append(
            [cell_label(*c),
             str(d["n"]), "да" if d["n >= 300"] else "НЕТ",
             "да" if d["IS netR > 0"] else "НЕТ",
             "да" if d["OOS netR > 0"] else "НЕТ",
             "да" if d["t_weekly_mean >= 1.5"] else "НЕТ",
             "да" if d["FADE netR <= 0"] else "НЕТ",
             "да" if d["netR ex-top3 > 0"] else "НЕТ"])
    lines.append(fmt_table(
        ["ячейка", "n", "n>=300", "IS>0", "OOS>0", "t_weekly>=1.5",
         "FADE<=0", "ex-top3>0"], cond_rows))
    lines.append(f"\n### Вердикт (H-002)\n\n- **{verdict}**")
    for r in reasons:
        lines.append(f"- {r}")
    lines.append(f"- расхождение compat_4h vs compat_1h: "
                 f"{sections['compat_discrepancy']['text']}")
    sections["verdict"] = {"verdict": verdict, "reasons": reasons,
                           "verdict_compat1": verdict1,
                           "reasons_compat1": reasons1,
                           "per_cell": {cell_label(*c): per_cell[c]
                                        for c in order}}
    return "\n".join(lines), {"sections": sections,
                              "cell_summaries": {
                                  cell_label(*c): summaries[c]
                                  for c in order},
                              "n_symbols_loaded": n_symbols}


# ── Вердикт ──────────────────────────────────────────────────────────────────

def _g(d: dict, k: str) -> float:
    v = d.get(k)
    return 0.0 if v is None else float(v)


def profile_pass(prof: dict, fade_m: dict, n: int) -> bool:
    """Полный набор GO-критериев для одного профиля стопа (одна ячейка).

    n>=300 + IS/OOS/t_weekly/FADE/ex-top3 — те же условия, что в
    decide_verdict; профиль compat4 или compat1, FADE — соответствующий
    fade-ключ того же профиля.
    """
    iso = prof["iso"]
    return (n >= 300
            and _g(iso["IS"], "net") > 0
            and _g(iso["OOS"], "net") > 0
            and _g(prof["weekly"], "t_weekly_mean") >= 1.5
            and _g(fade_m, "net") <= 0
            and _g(prof["symbols"], "netR_ex_top3") > 0)


def decide_verdict(summaries: dict, order,
                   profile: str = "compat4") -> tuple[str, list[str], dict]:
    """GO_PHASE_2_SHADOW / MORE_DATA / REJECT по 6 ячейкам (спека H-002).

    profile: "compat4" (основной, слот 4h-пола) или "compat1"
    (диагностика, родной 1h-слот) — от него зависят метрики и fade-ключ.

    GO — если ХОТЯ БЫ ОДНА ячейка на выбранном профиле проходит все
    критерии: n>=300, IS>0, OOS>0, t_weekly>=1.5, FADE<=0, ex-top3>0.
    MORE_DATA — все метрики положительны и t_weekly>=1.5, но n<300.
    REJECT — во всех остальных случаях. Поправка на множественное
    тестирование (6 ячеек) фиксируется, если проходит только одна.
    """
    fade_key = "fade4" if profile == "compat4" else "fade1"
    per_cell: dict = {}
    go_cells, md_cells = [], []
    for c in order:
        s = summaries[c]
        m = s[profile]["metrics"]
        w = s[profile]["weekly"]
        sy = s[profile]["symbols"]
        iso = s[profile]["iso"]
        cond = {
            "n >= 300": m["n"] >= 300,
            "IS netR > 0": _g(iso["IS"], "net") > 0,
            "OOS netR > 0": _g(iso["OOS"], "net") > 0,
            "t_weekly_mean >= 1.5": _g(w, "t_weekly_mean") >= 1.5,
            "FADE netR <= 0": _g(s[fade_key], "net") <= 0,
            "netR ex-top3 > 0": _g(sy, "netR_ex_top3") > 0,
        }
        rec = {"n": m["n"], **cond,
               "t_weekly_mean": w["t_weekly_mean"],
               "netR": m["net"]}
        per_cell[c] = rec
        if all(cond.values()):
            go_cells.append(c)
        elif (cond["IS netR > 0"] and cond["OOS netR > 0"]
              and cond["t_weekly_mean >= 1.5"] and cond["FADE netR <= 0"]
              and cond["netR ex-top3 > 0"] and not cond["n >= 300"]):
            md_cells.append(c)

    if go_cells:
        reasons = [f"ячейка {cell_label(*c)} проходит все критерии "
                   f"(n={per_cell[c]['n']}, t_weekly="
                   f"{per_cell[c]['t_weekly_mean']})" for c in go_cells]
        if len(go_cells) == 1:
            reasons.append(
                "поправка на множественное тестирование: проходит ТОЛЬКО "
                "1 ячейка из 6")
            tw = per_cell[go_cells[0]]["t_weekly_mean"] or 0.0
            if tw < 1.8:
                reasons.append(
                    f"пограничный результат: t_weekly={tw} в диапазоне "
                    f"1.5–1.8 — устойчивость под вопросом")
        return "GO_PHASE_2_SHADOW", reasons, per_cell
    if md_cells:
        reasons = [
            f"ячейка {cell_label(*c)}: все метрики положительные, "
            f"t_weekly={per_cell[c]['t_weekly_mean']}, но "
            f"n={per_cell[c]['n']} < 300" for c in md_cells]
        return "MORE_DATA", reasons, per_cell

    # Лучшая ячейка — по числу выполненных условий (для диагностики REJECT).
    best = max(order, key=lambda c: sum(
        1 for k, v in per_cell[c].items()
        if isinstance(v, bool) and v))
    failed = [k for k, v in per_cell[best].items()
              if isinstance(v, bool) and not v]
    return "REJECT", [
        f"ни одна из 6 ячеек не проходит критерии; лучшая "
        f"{cell_label(*best)}: не выполнено — {', '.join(failed)}",
    ], per_cell


# ── Прогон одного символа ────────────────────────────────────────────────────

def discover_symbols() -> list[tuple[str, str]]:
    """[(symbol, market)] для всех 15m parquet из ohlcv_cache/."""
    out: list[tuple[str, str]] = []
    for path in sorted(OHLCV_CACHE_DIR.glob("*_15m.parquet")):
        try:
            safe_symbol, market, _tf = path.stem.rsplit("_", 2)
        except ValueError:
            continue
        out.append((safe_symbol.replace("_", "/"), market))
    return out


def run_symbol_cells(symbol: str, df15: pd.DataFrame) -> tuple:
    """Все 6 ячеек (3 трека × 2 режима) одного символа (read-only)."""
    empty = {(tr, em): ([], empty_funnel())
             for tr in TRACKS for em in ENTRY_MODES}
    pack = build_symbol_pack(symbol, df15)
    if pack is None:
        return symbol, empty, {"symbol": symbol, "n_1d_closed": 0,
                               "d1_pct_flat": None}
    out = {}
    for tr in TRACKS:
        for em in ENTRY_MODES:
            out[(tr, em)] = simulate_cell(pack, tr, em)
    d1_stat = {"symbol": symbol, "n_1d_closed": pack.n_1d_closed,
               "d1_pct_flat": pack.d1_pct_flat}
    return symbol, out, d1_stat


def _run_symbol(task: tuple[str, str]) -> tuple:
    symbol, market = task
    df15 = load_unified(symbol, market, "15m")
    if df15 is None:
        return symbol, None, None
    return run_symbol_cells(symbol, df15)


# ── JSON ─────────────────────────────────────────────────────────────────────

def _json_default(o):
    import numpy as np
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def trade_to_dict(t: Trade) -> dict:
    return {
        "symbol": t.symbol, "direction": t.direction,
        "track": t.track, "entry_mode": t.entry_mode,
        "entry_price": round(t.entry_price, 6),
        "entry_at": t.entry_at.isoformat(),
        "arm_at": t.arm_at.isoformat(),
        "confirm_at": t.confirm_at.isoformat(),
        "sl_raw": round(t.sl_raw, 6), "tp": round(t.tp, 6),
        "atr_4h": round(t.atr_4h, 6), "atr_1h": round(t.atr_1h, 6),
        "sl_dist_raw_pct": round(float(t.sl_dist_raw_pct), 4),
        "floor4h_dist": round(float(t.floor4h_dist), 4),
        "floor1h_dist": round(float(t.floor1h_dist), 4),
        "compat4h": bool(t.compat4h), "compat1h": bool(t.compat1h),
        "htf_trigger_type": t.htf_trigger_type,
        "ltf_confirm_type": t.ltf_confirm_type,
        "htf_zone_depth": None if t.htf_zone_depth is None
                          else round(float(t.htf_zone_depth), 4),
        "d1_zone_aligned": bool(t.d1_zone_aligned),
        "outcomes": {
            k: {"status": o.status,
                "exit_price": None if o.exit_price is None
                              else round(o.exit_price, 6),
                "exit_at": o.exit_at.isoformat() if o.exit_at else None,
                "gross_r": None if o.gross_r is None
                           else round(o.gross_r, 4),
                "net_r": None if o.net_r is None else round(o.net_r, 4),
                "same_bar_sl": bool(o.same_bar_sl)}
            for k, o in t.outcomes.items()},
    }


# ── main ─────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="H-002: Dealing Range Mode B (4H -> 1H Confirm) "
                    "+ 1D filter, 15m parity (read-only)")
    ap.add_argument("--serial", action="store_true",
                    help="запуск без ProcessPoolExecutor")
    cli = ap.parse_args(argv)

    tasks = discover_symbols()
    if not tasks:
        print("FATAL: no 15m parquet data in ohlcv_cache/")
        return 1
    print(f"Loaded symbols: {len(tasks)} "
          f"(tracks={','.join(TRACKS)}; entry-modes="
          f"{','.join(ENTRY_MODES)})")
    t0 = time.time()

    cells: dict = {(tr, em): {"trades": [], "funnel": empty_funnel()}
                   for tr in TRACKS for em in ENTRY_MODES}
    d1_per_symbol: list = []
    n_loaded = 0

    def consume(symbol, cell_out, d1_stat) -> None:
        nonlocal n_loaded
        if cell_out is None:
            print(f"  [skip] {symbol}: no 15m data")
            return
        n_loaded += 1
        for c, (trades, funnel) in cell_out.items():
            cells[c]["trades"].extend(trades)
            for k, v in funnel.items():
                cells[c]["funnel"][k] += v
        d1_per_symbol.append(d1_stat)

    use_pool = (len(tasks) > 1 and not cli.serial
                and os.environ.get("DR_SERIAL") != "1")
    if use_pool:
        workers = min(8, os.cpu_count() or 1)
        print(f"Running {len(tasks)} symbols on {workers} workers "
              f"(DR_SERIAL=1 to disable)")
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for n, (symbol, cell_out, d1_stat) in enumerate(
                    ex.map(_run_symbol, tasks, chunksize=1), 1):
                consume(symbol, cell_out, d1_stat)
                if cell_out is not None:
                    n_tr = sum(len(v[0]) for v in cell_out.values())
                    flat = d1_stat.get("d1_pct_flat")
                    print(f"  [{n}/{len(tasks)}] {symbol}: {n_tr} trades | "
                          f"1d_bars={d1_stat['n_1d_closed']} "
                          f"flat={'' if flat is None else round(flat, 3)}")
    else:
        for n, task in enumerate(tasks, 1):
            symbol, cell_out, d1_stat = _run_symbol(task)
            consume(symbol, cell_out, d1_stat)
            if cell_out is not None:
                n_tr = sum(len(v[0]) for v in cell_out.values())
                flat = d1_stat.get("d1_pct_flat")
                print(f"  [{n}/{len(tasks)}] {symbol}: {n_tr} trades | "
                      f"1d_bars={d1_stat['n_1d_closed']} "
                      f"flat={'' if flat is None else round(flat, 3)}")

    total_trades = sum(len(c["trades"]) for c in cells.values())
    print(f"Trades total: {total_trades} across 6 cells "
          f"({time.time() - t0:.0f}s)")

    # Издержки — строго через execution/costs (как в H-001b/c).
    params = cost_params_from_config(config, funding_model="continuous")
    for c in cells.values():
        for t in c["trades"]:
            compute_r(t, params)
    for c in cells.values():
        assert_no_overlap(c["trades"])   # контроль per ячейка (по символам)

    flat_vals = [s["d1_pct_flat"] for s in d1_per_symbol
                 if s["d1_pct_flat"] is not None]
    d1_stats = {
        "n_1d_total": sum(s["n_1d_closed"] for s in d1_per_symbol),
        "pct_flat_mean": (round(statistics.mean(flat_vals), 4)
                          if flat_vals else None),
        "per_symbol": d1_per_symbol,
    }

    report_md, meta = build_report(cells, n_loaded, d1_stats)
    meta.update({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "config": {"mode": "B", "swing_window": SWING_WINDOW,
                   "strict_left_interaction": STRICT_LEFT,
                   "max_confirm_wait_1h_bars": MAX_CONFIRM_WAIT_1H_BARS,
                   "limit_window_15m": LIMIT_WINDOW_15M,
                   "sweep_to_bos_max_1h": SWEEP_TO_BOS_MAX_1H},
        "tracks": list(TRACKS),
        "entry_modes": list(ENTRY_MODES),
        "variants": list(VARIANTS),
        "horizon_15m_bars": HORIZON_15M,
        "n_symbols_loaded": n_loaded,
        "cost_params": {"fee_rate": params.fee_rate,
                        "slippage_rate": params.slippage_rate,
                        "funding_rate_8h": params.funding_rate_8h,
                        "funding_model": params.funding_model},
        "funnels": {cell_label(*c): cells[c]["funnel"] for c in cells},
        "d1_stats": d1_stats,
        "symbols": sorted(s for s, _ in tasks),
    })

    header = (
        "# H-002 — Dealing Range Mode B (4H → 1H Confirm) + 1D Filter "
        "(read-only)\n\n"
        f"- generated: {meta['generated_at']}\n"
        "- схема: 4H DR триггер (касание) → 1H confirm (Sweep → Body-Close "
        "BOS → OB/FVG) → исполнение на 15m\n"
        f"- config: Mode B, swing_window={SWING_WINDOW}, strict="
        f"{STRICT_LEFT}; confirm: <= {MAX_CONFIRM_WAIT_1H_BARS}×1h ожидание, "
        f"свип→BOS окно <= {SWEEP_TO_BOS_MAX_1H}×1h, лимитка 12h "
        f"({LIMIT_WINDOW_15M}×15m)\n"
        f"- tracks: {', '.join(TRACKS)} × entry-modes: "
        f"{', '.join(ENTRY_MODES)} (6 независимых симуляций, слот на символ "
        "в каждой)\n"
        f"- symbols: {n_loaded}, trades total: {total_trades}\n"
        f"- sl_raw = экстремум 1H-свипа, tp = противоположная граница 4H DR; "
        f"издержки: execution/costs.py (funding continuous)\n"
        f"- horizon: {HORIZON_15M} × 15m (7d); zero lookahead на 1d/4h/1h\n"
    )
    full_md = header + report_md
    print()
    print(full_md)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text(full_md, encoding="utf-8")
    out_json = {
        **meta,
        "trades": [trade_to_dict(t)
                   for c in cells.values() for t in c["trades"]],
    }
    OUT_JSON.write_text(
        json.dumps(out_json, ensure_ascii=False, indent=1,
                   default=_json_default),
        encoding="utf-8")
    print(f"\nSaved: {OUT_MD}")
    print(f"Saved: {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())







