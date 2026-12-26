"""H-001b: read-only stress-test Mode A on raw 15m candles.

Зачем: в H-001 лимитный вход Mode A проверялся по 4h-бару, поэтому
мгновенный стоп внутри той же 4h-свечи мог остаться незамеченным (и
наоборот — мгновенная цель у FADE). Здесь вход и исходы симулируются
на исходных 15m-барах из ohlcv_cache/.

Контракты (Hard Constraints, боевые модули не меняются):
  * Zero Lookahead: лимитка выставляется на закрытии 4h-бара i (T_i)
    после eng.on_bar(i) и живёт строго в [T_i, T_i+4h) — 16 баров 15m
    следующей 4h-свечи; решение о выставлении видит только бары <= T_i.
  * Passive Limit Fill: BUY исполняется на первом баре окна с
    low <= L (entry = min(open, L)), SELL — на первом с high >= L
    (entry = max(open, L)). Один лимиток на окно: берётся ближайший
    к цене закрытия подходящий триггер (created_idx <= i-1 и can_enter).
  * Не более 1 позиции на символ: пока основной исход (floor x
    same_15m_sl_first) не закрыт, новые лимитки по символу не
    выставляются; assert_no_overlap проверяет это явно (AssertionError).
  * same_15m_sl_first (основной, пессимистичный — решающий для
    вердикта): SL проверяется на баре входа (мгновенный HIT_SL, даже
    если задет TP); TP — только со следующего бара; далее на каждом
    баре строгий приоритет SL.
    next_15m_bar (диагностический): SL и TP со следующего бара.
  * Горизонт: OUTCOME_TTL_DAYS=7 -> 672 бара 15m (включая бар входа).
  * FADE: те же точки входа, направление инвертировано, SL <-> TP,
    то же правило same_15m_sl_first.
  * Издержки: execution/costs.py -> cost_params_from_config +
    position_costs c ExitLeg(share=1.0).

Режимы CLI (``--entry-mode``):
  * ``limit_15m`` (по умолчанию) — контракт H-001b выше, 100% прежнее
    поведение и отчёт ``H-001b_15m_stress.{md,json}``;
  * ``market_4h_close`` — H-001c: рыночный вход на открытии первого
    15m-бара ``t_0 >= T_i`` после закрытия 4h-бара ``i``, который
    коснулся активного триггера ``L`` и удержал границу DR (чистая
    функция ``evaluate_market_signal``); исходы проверяются с бара
    ``t_0`` (весь бар после входа), SL-приоритет; отчёт
    ``H-001c_market_close.{md,json}``. Контракт ``market_4h_close``:
    сигнал на закрытии бара i (zero lookahead: DR существовал до бара i,
    триггер создан ``created_idx <= i-1``, касание ``low[i] <= L`` /
    ``high[i] >= L``, бар i удержал DR — ``close[i]`` внутри ГРАНИЦ ДО
    бара i ``[pre_dr_low, pre_dr_high)`` с зеркалом для SELL; по
    границам ПОСЛЕ ``on_bar(i)`` проверка ничего не отсекала бы —
    invalidation/continuation расширяют границу за close_i); sl_raw =
    граница DR на T_i (движок уже расширяет границу фитилём бара i —
    Expansion в ``on_bar``); пропуск, если ``entry >= tp`` (BUY) /
    ``entry <= tp`` (SELL) — сделка уже отработала; не более 1 позиции
    на символ.

Только чтение: не меняет боевые модули, .env и не трогает процесс бота.
Запуск:  python scripts/measure_dealing_range_15m.py
         python scripts/measure_dealing_range_15m.py --entry-mode market_4h_close
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backtest.cache_ohlcv import OHLCV_CACHE_DIR, load_unified  # noqa: E402
from backtest.resampler import resample_ohlcv  # noqa: E402
from config.settings import config  # noqa: E402 (только скрипт, не модуль)
from execution.costs import (  # noqa: E402
    ExitLeg,
    cost_params_from_config,
    position_costs,
)
from strategy.dealing_range import (  # noqa: E402
    MAX_SL_ATR,
    DealingRangeEngine,
    exceeds_max_sl_atr,
    sl_live_floor_dist,
)

HORIZON_15M = 672          # 7 дней x 96 баров/день (OUTCOME_TTL_DAYS=7)
WINDOW_15M = 16            # 16 x 15m = 4h жизнь лимитного ордера
MAIN_CONFIG = (2, True)    # только Mode A: swing_window=2, strict=True

MODE_SAME = "same_15m_sl_first"   # основной (пессимистичный) режим исхода
MODE_NEXT = "next_15m_bar"        # диагностический режим исхода
MODES = (MODE_SAME, MODE_NEXT)
VARIANTS = ("raw", "floor", "fade_raw", "fade_floor")
MAIN_KEY = f"{MODE_SAME}:floor"   # живой стоп боевого бота, решающий режим

MODE_MKT = "market_4h_close"      # режим исхода H-001c (вход на open t_0)
KEY_MKT = f"{MODE_MKT}:floor"     # основной исход H-001c (слот позиции)
ENTRY_MODES = ("limit_15m", "market_4h_close")

MIN_15M_BARS = 500
MIN_4H_BARS = 40

REPORT_DIR = Path(__file__).resolve().parent.parent / "reports" / "dealing_range"
OUT_MD = REPORT_DIR / "H-001b_15m_stress.md"
OUT_JSON = REPORT_DIR / "H-001b_15m_stress.json"
OUT_MD_MKT = REPORT_DIR / "H-001c_market_close.md"
OUT_JSON_MKT = REPORT_DIR / "H-001c_market_close.json"

# ── Данные и исходы ─────────────────────────────────────────────────────────

@dataclass
class Outcome:
    status: str = "OPEN"
    exit_price: float | None = None
    exit_at: datetime | None = None
    gross_r: float | None = None
    net_r: float | None = None
    same_bar_sl: bool = False      # HIT_SL на самом баре входа


@dataclass
class Trade:
    symbol: str
    direction: str                 # "BUY" | "SELL"
    entry_price: float
    entry_at: datetime             # открытие бара входа (15m)
    arm_at: datetime               # T_i — момент сигнала (закрытие 4h-бара i)
    sl_raw: float
    tp: float
    atr: float                     # 4h ATR на баре i
    trigger_type: str
    zone_depth: float | None
    zone_class: str | None = None  # H-001c: close_still_in_zone / close_past_eq
    main_key: str = MAIN_KEY       # ключ основного исхода (слот позиции)
    outcomes: dict[str, Outcome] = field(default_factory=dict)
    # ключи: "<mode>:<variant>", напр. "same_15m_sl_first:floor"

    @property
    def sl_dist_raw_pct(self) -> float:
        return abs(self.entry_price - self.sl_raw) / self.entry_price * 100.0

    @property
    def sl_live_dist(self) -> float:
        """Боевой пол бота: max(структура, 1.0% цены, 1.0*ATR)."""
        return sl_live_floor_dist(self.entry_price, self.sl_raw, self.atr)

    @property
    def exceeds_max_sl_atr(self) -> bool:
        """Боевой кап: живой бот отклоняет sl_dist > 3.0*ATR."""
        return exceeds_max_sl_atr(self.sl_live_dist, self.atr, MAX_SL_ATR)

    @property
    def main_exit_at(self) -> datetime | None:
        o = self.outcomes.get(self.main_key)
        return o.exit_at if o is not None else None


def stops_for(direction: str, entry_price: float, sl_raw: float,
              sl_dist: float, tp: float, variant: str) -> tuple[str, float, float]:
    """(направление для издержек, stop, target) для варианта стопа.

    raw/floor — исходное направление; fade_* — инверсия направления
    со сменой SL <-> TP (stop = исходный tp, target = исходный стоп).
    """
    sign = -1.0 if direction == "BUY" else 1.0
    struct = entry_price + sign * abs(entry_price - sl_raw)
    floor = entry_price + sign * sl_dist
    if variant == "raw":
        return direction, struct, tp
    if variant == "floor":
        return direction, floor, tp
    fade_dir = "SELL" if direction == "BUY" else "BUY"
    if variant == "fade_raw":
        return fade_dir, tp, struct
    if variant == "fade_floor":
        return fade_dir, tp, floor
    raise ValueError(f"unknown variant {variant!r}")


def find_fill(w0: int, w1: int, side: str, level: float,
              opens, highs, lows) -> tuple[int | None, float | None]:
    """Первое касание лимитки в окне [w0, w1) баров 15m (пассивный филл).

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
                    sl_dist: float, tp: float, variant: str, mode: str,
                    fill_k: int, highs, lows, closes, close_ts,
                    horizon: int = HORIZON_15M) -> Outcome:
    """Полный исход сделки на 15m-барах (eager, нулевой lookahead).

    fill_k — бар входа; горизонт horizon баров ВКЛЮЧАЯ бар входа
    (672 x 15m = 7 дней). mode == MODE_SAME: на баре входа проверяется
    только SL (мгновенный HIT_SL даже при задетом TP), TP — со
    следующего бара. mode == MODE_NEXT: SL и TP только со следующего
    бара. mode == MODE_MKT (H-001c): вход на open бара fill_k, поэтому
    ВЕСЬ бар fill_k происходит после входа — SL и TP проверяются с
    fill_k включительно. На всех барах — строгий приоритет SL. Данные,
    кончившиеся раньше горизонта, закрываются по последнему доступному
    бару (EXPIRED).
    """
    d, stop, target = stops_for(direction, entry_price, sl_raw,
                                sl_dist, tp, variant)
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
    # TP на баре входа не проверяется в режимах same/next (оба — только
    # со следующего бара); в MODE_MKT бар входа проверяется целиком.
    start = fill_k if mode == MODE_MKT else fill_k + 1
    for k in range(start, last + 1):
        if sl_hit(k):
            o.status, o.exit_price, o.exit_at = "HIT_SL", stop, close_ts[k]
            return o
        if tp_hit(k):
            o.status, o.exit_price, o.exit_at = "HIT_TP", target, close_ts[k]
            return o
    o.status, o.exit_price = "EXPIRED", float(closes[last])
    o.exit_at = close_ts[last]
    return o


def compute_r(tr: Trade, params) -> None:
    """grossR / netR для всех закрытых (variant, mode) через execution.costs."""
    for key, o in tr.outcomes.items():
        if o.status == "OPEN" or o.exit_price is None or o.exit_at is None:
            continue
        variant = key.split(":", 1)[1]
        d, stop, _ = stops_for(tr.direction, tr.entry_price, tr.sl_raw,
                               tr.sl_live_dist, tr.tp, variant)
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

# ── Реплей одного символа (Mode A, limit on 15m) ────────────────────────────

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


def assert_no_overlap(trades: list[Trade]) -> None:
    """Не более 1 позиции на символ: интервалы основного исхода
    (floor x same_15m_sl_first) не пересекаются. Бросает AssertionError."""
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


def run_symbol(symbol: str, df15: pd.DataFrame,
               swing_window: int = MAIN_CONFIG[0],
               strict: bool = MAIN_CONFIG[1]) -> list[Trade]:
    """Mode A limit-реплей одного символа на 15m-барах (read-only).

    Лимитка выставляется на закрытии каждого 4h-бара i (T_i) после
    eng.on_bar(i), если позиция по символу не открыта; живёт в
    [T_i, T_i+4h) = 16 баров 15m; заполняется по first-touch; исходы
    всех (variant, mode) разрешаются сразу (eager). Слот символа занят,
    пока не закроется основной исход MAIN_KEY.
    """
    if len(df15) < MIN_15M_BARS:
        return []
    df4 = resample_ohlcv(df15, "4h")
    if len(df4) < MIN_4H_BARS:
        return []
    eng = DealingRangeEngine(df4, swing_window=swing_window,
                             strict_left_interaction=strict)

    idx = df15.index
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    opens = df15["open"].to_numpy(dtype=float)
    highs = df15["high"].to_numpy(dtype=float)
    lows = df15["low"].to_numpy(dtype=float)
    closes = df15["close"].to_numpy(dtype=float)
    tf = idx[1] - idx[0]
    close_ts = idx + tf                     # метки закрытия баров 15m

    trades: list[Trade] = []
    occupied_until: datetime | None = None  # выход основного исхода
    close4 = df4["close"].to_numpy(dtype=float)

    for i in range(len(df4)):
        T_i = eng.close_ts(i)               # закрытие 4h-бара i (UTC)

        # 1) позиция закрыта к T_i -> слот свободен.
        if occupied_until is not None and occupied_until <= T_i:
            occupied_until = None

        # 2) закрытие 4h-бара движком (zero lookahead: бары <= i).
        state = eng.on_bar(i)
        if occupied_until is not None or not state.active:
            continue
        if state.cycle not in ("BULLISH", "BEARISH"):
            continue
        side = "bullish" if state.cycle == "BULLISH" else "bearish"

        # 3) один лимиток на окно: ближайший к цене закрытия подходящий
        #    триггер (created на баре <= i-1, can_enter по уровню L).
        best, best_d = None, None
        for trig in state.active_triggers:
            if trig.created_idx > i - 1:
                continue
            level = trig.top if side == "bullish" else trig.bottom
            ok, _ = eng.can_enter(level, side)
            if not ok:
                continue
            dist = abs(close4[i] - level)
            if best_d is None or dist < best_d:
                best, best_d = trig, dist
        if best is None:
            continue
        level = best.top if side == "bullish" else best.bottom

        # 4) окно заполнения: 16 баров 15m с open_ts в [T_i, T_i+4h).
        t0 = pd.Timestamp(T_i)
        t1 = t0 + pd.Timedelta(hours=4)
        w0 = int(idx.searchsorted(t0, side="left"))
        w1 = int(idx.searchsorted(t1, side="left"))
        fill_k, entry = find_fill(w0, w1, side, level, opens, highs, lows)
        if fill_k is None:
            continue                          # лимитка истекла, слот свободен

        # 5) позиция открыта: фиксируем параметры и разрешаем исходы.
        direction = "BUY" if side == "bullish" else "SELL"
        sl_raw = state.dr_low if side == "bullish" else state.dr_high
        tp = state.dr_high if side == "bullish" else state.dr_low
        tr = Trade(symbol=symbol, direction=direction, entry_price=entry,
                   entry_at=idx[fill_k].to_pydatetime(), arm_at=T_i,
                   sl_raw=sl_raw, tp=tp, atr=eng.atr_at(i),
                   trigger_type=best.kind,
                   zone_depth=eng.zone_depth(entry))
        for mode in MODES:
            for v in VARIANTS:
                tr.outcomes[f"{mode}:{v}"] = resolve_outcome(
                    direction=direction, entry_price=entry, sl_raw=sl_raw,
                    sl_dist=tr.sl_live_dist, tp=tp, variant=v, mode=mode,
                    fill_k=fill_k, highs=highs, lows=lows, closes=closes,
                    close_ts=close_ts)
        trades.append(tr)
        exit_main = tr.main_exit_at
        if exit_main is not None:
            occupied_until = exit_main       # слот занят до выхода

    assert_no_overlap(trades)
    return trades


# ── H-001c: market entry на закрытии 4h-бара ───────────────────────────────

def evaluate_market_signal(i: int, pre_triggers, side: str, *,
                           close_i: float, low_i: float, high_i: float,
                           pre_dr_low: float, pre_dr_high: float,
                           state):
    """Сигнал H-001c на закрытии 4h-бара i (чистая функция, zero lookahead).

    Условия (спека H-001c):
      * ``state`` — DR на момент T_i (после on_bar(i), с Expansion
        фитилём бара i) — зона триггера и SL/TP берутся из него;
      * целостность — по ГРАНИЦАМ ДО бара i (``pre_dr_low/pre_dr_high``):
        бар i не инвалидировал DR и не пробил противоположную границу,
        BUY — ``pre_dr_low <= close_i < pre_dr_high``,
        SELL — ``pre_dr_low < close_i <= pre_dr_high``
        (иначе invalidation/continuation: после ``on_bar(i)`` граница уже
        расширена за close_i и проверка по новым границам ничего не
        отсекала бы); вызывающий код гарантирует pre.active и
        pre.cycle == state.cycle;
      * уровень L остаётся в Discount/Premium по состоянию T_i
        (зеркало ``eng.can_enter``);
      * триггер существовал ДО бара i (``created_idx <= i-1``) и каснут
        баром i: BUY — ``low_i <= L``, SELL — ``high_i >= L``.

    Возвращает первый подходящий триггер (порядок списка, как в H-001)
    или None.
    """
    if not state.active or state.cycle not in ("BULLISH", "BEARISH"):
        return None
    if side == "bullish":
        if state.cycle != "BULLISH":
            return None
        if not (pre_dr_low <= close_i < pre_dr_high):
            return None
    else:
        if state.cycle != "BEARISH":
            return None
        if not (pre_dr_low < close_i <= pre_dr_high):
            return None
    for trig in pre_triggers:
        if trig.created_idx > i - 1:
            continue
        L = trig.top if side == "bullish" else trig.bottom
        if side == "bullish":
            if not (state.dr_low <= L < state.eq):   # зона: Discount
                continue
            if low_i <= L:                           # касание баром i
                return trig
        else:
            if not (state.eq < L <= state.dr_high):  # зона: Premium
                continue
            if high_i >= L:
                return trig
    return None


def market_entry(idx: pd.DatetimeIndex, opens,
                 T_i) -> tuple[int, float] | None:
    """Вход по маркету на открытии первого 15m-бара t_0 >= T_i.

    Нулевой lookahead: решение принимается на T_i, используется только
    open бара, начинающегося не раньше T_i. (None, если данных нет.)
    """
    t0 = int(idx.searchsorted(pd.Timestamp(T_i), side="left"))
    if t0 >= len(idx):
        return None
    return t0, float(opens[t0])


def market_entry_skipped(entry_price: float, tp: float, side: str) -> bool:
    """Сделка уже отработала на входе: entry >= tp (BUY) / <= tp (SELL)."""
    return entry_price >= tp if side == "bullish" else entry_price <= tp


def close_zone_class(close_i: float, eq: float, side: str) -> str:
    """Диагностика H-001c: подтвердился ли отскок закрытием бара i.

    close_still_in_zone — закрытие ещё в Discount (BUY) / Premium (SELL);
    close_past_eq — отскок уже увёл цену за середину диапазона.
    """
    if side == "bullish":
        return "close_still_in_zone" if close_i < eq else "close_past_eq"
    return "close_still_in_zone" if close_i > eq else "close_past_eq"


def run_symbol_market(symbol: str, df15: pd.DataFrame,
                      swing_window: int = MAIN_CONFIG[0],
                      strict: bool = MAIN_CONFIG[1]) -> list[Trade]:
    """H-001c: рыночный вход на закрытии 4h-бара i (read-only).

    Сигнал: активный DR и активный триггер ДО бара i + касание триггера
    баром i + удержание DR закрытием бара i (см. evaluate_market_signal).
    Вход: open первого 15m-бара t_0 >= T_i (market_entry). SL/TP:
    границы DR на T_i (движок расширяет границу фитилём бара i —
    Expansion в on_bar), исходы MODE_MKT проверяются с бара t_0
    (весь бар после входа), горизонт 672x15m. Слот символа занят, пока
    не закроется основной исход KEY_MKT.
    """
    if len(df15) < MIN_15M_BARS:
        return []
    df4 = resample_ohlcv(df15, "4h")
    if len(df4) < MIN_4H_BARS:
        return []
    eng = DealingRangeEngine(df4, swing_window=swing_window,
                             strict_left_interaction=strict)

    idx = df15.index
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    opens15 = df15["open"].to_numpy(dtype=float)
    highs15 = df15["high"].to_numpy(dtype=float)
    lows15 = df15["low"].to_numpy(dtype=float)
    closes15 = df15["close"].to_numpy(dtype=float)
    tf = idx[1] - idx[0]
    close_ts = idx + tf                     # метки закрытия баров 15m

    h4 = df4["high"].to_numpy(dtype=float)
    l4 = df4["low"].to_numpy(dtype=float)
    c4 = df4["close"].to_numpy(dtype=float)

    trades: list[Trade] = []
    occupied_until: datetime | None = None  # выход основного исхода

    for i in range(len(df4)):
        T_i = eng.close_ts(i)               # закрытие 4h-бара i (UTC)

        # 1) позиция закрыта к T_i -> слот свободен.
        if occupied_until is not None and occupied_until <= T_i:
            occupied_until = None

        # 2) снимок состояния ДО бара i (движок мутирует self.state
        #    на месте — границы/триггеры копируем ДО on_bar(i)).
        pre = eng.state
        pre_active, pre_cycle = pre.active, pre.cycle
        pre_dr_low, pre_dr_high = pre.dr_low, pre.dr_high
        pre_triggers = list(pre.active_triggers)

        # 3) закрытие 4h-бара движком (zero lookahead: бары <= i).
        state = eng.on_bar(i)
        if occupied_until is not None:
            continue
        # DR существовал до бара i и бар i его не разрушил/не развернул.
        if not pre_active or not state.active or state.cycle != pre_cycle:
            continue
        if state.cycle not in ("BULLISH", "BEARISH"):
            continue
        side = "bullish" if state.cycle == "BULLISH" else "bearish"

        # 4) сигнал на закрытии бара i: касание триггера + удержание DR
        #    (целостность — по границам ДО бара i).
        trig = evaluate_market_signal(
            i, pre_triggers, side, close_i=float(c4[i]),
            low_i=float(l4[i]), high_i=float(h4[i]),
            pre_dr_low=float(pre_dr_low), pre_dr_high=float(pre_dr_high),
            state=state)
        if trig is None:
            continue

        # 5) вход по маркету на open первого 15m-бара >= T_i.
        ent = market_entry(idx, opens15, T_i)
        if ent is None:
            continue
        t0, entry = ent
        direction = "BUY" if side == "bullish" else "SELL"
        sl_raw = state.dr_low if side == "bullish" else state.dr_high
        tp = state.dr_high if side == "bullish" else state.dr_low
        if market_entry_skipped(entry, tp, side):
            continue                        # сделка уже отработала на входе

        tr = Trade(symbol=symbol, direction=direction, entry_price=entry,
                   entry_at=idx[t0].to_pydatetime(), arm_at=T_i,
                   sl_raw=sl_raw, tp=tp, atr=eng.atr_at(i),
                   trigger_type=trig.kind,
                   zone_depth=eng.zone_depth(entry),
                   zone_class=close_zone_class(float(c4[i]), state.eq, side),
                   main_key=KEY_MKT)
        for v in VARIANTS:
            tr.outcomes[f"{MODE_MKT}:{v}"] = resolve_outcome(
                direction=direction, entry_price=entry, sl_raw=sl_raw,
                sl_dist=tr.sl_live_dist, tp=tp, variant=v, mode=MODE_MKT,
                fill_k=t0, highs=highs15, lows=lows15, closes=closes15,
                close_ts=close_ts)
        trades.append(tr)
        exit_main = tr.main_exit_at
        if exit_main is not None:
            occupied_until = exit_main       # слот занят до выхода

    assert_no_overlap(trades)
    return trades


def _run_symbol(task: tuple[str, str, str]) -> tuple[str, list[Trade]]:
    """Воркер: один символ в отдельном процессе (entry_mode — CLI-режим)."""
    symbol, market, entry_mode = task
    df15 = load_unified(symbol, market, "15m")
    if df15 is None or len(df15) < MIN_15M_BARS:
        return symbol, []
    if entry_mode == "market_4h_close":
        return symbol, run_symbol_market(symbol, df15)
    return symbol, run_symbol(symbol, df15)

# ── Метрики ─────────────────────────────────────────────────────────────────

def _tstat(vals: list[float]) -> float:
    """Среднее / (sd / sqrt(n)) — t-статистика iid по выборке."""
    if len(vals) < 2:
        return 0.0
    sd = statistics.stdev(vals)
    if sd == 0:
        return 0.0
    return statistics.mean(vals) / sd * (len(vals) ** 0.5)


METRIC_COLS = ["n", "WR%", "netR", "t-stat", "EXPIRED%", "same_bar_SL%"]
METRIC_KEYS = ["n", "wr", "net", "t", "expired_pct", "same_bar_pct"]

# Колонки сводной таблицы H-001c (как в H-001: medRR + gross avgR).
MARKET_METRIC_COLS = ["n", "WR%", "medRR", "gross avgR", "netR", "t-stat",
                      "EXPIRED%"]
MARKET_METRIC_KEYS = ["n", "wr", "med_rr", "gross_avg", "net", "t",
                      "expired_pct"]


def _closed(trades: list[Trade], key: str) -> list[Outcome]:
    return [t.outcomes[key] for t in trades
            if key in t.outcomes and t.outcomes[key].status != "OPEN"]


def calc_metrics(trades: list[Trade], key: str) -> dict:
    """Агрегаты по одному ключу исхода (variant x mode)."""
    rows = _closed(trades, key)
    n = len(rows)
    if n == 0:
        return {"n": 0, "wr": None, "net": None, "t": None,
                "expired_pct": None, "same_bar_pct": None,
                "med_rr": None, "gross_avg": None}
    wins = sum(1 for o in rows if o.status == "HIT_TP")
    losses = sum(1 for o in rows if o.status == "HIT_SL")
    expired = sum(1 for o in rows if o.status == "EXPIRED")
    same_bar = sum(1 for o in rows if o.same_bar_sl)
    decided = wins + losses
    net = [o.net_r for o in rows if o.net_r is not None]
    gross = [o.gross_r for o in rows if o.gross_r is not None]
    # medRR: |target - entry| / |entry - stop| по варианту стопа ключа.
    rrs: list[float] = []
    variant = key.split(":", 1)[1]
    for t in trades:
        o = t.outcomes.get(key)
        if o is None or o.status == "OPEN":
            continue
        _, stop, target = stops_for(t.direction, t.entry_price, t.sl_raw,
                                    t.sl_live_dist, t.tp, variant)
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


def metric_row(m: dict, keys: list[str] | None = None) -> list[str]:
    keys = METRIC_KEYS if keys is None else keys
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


def depth_bucket(tr: Trade) -> str:
    if tr.zone_depth is None:
        return "n/a"
    if tr.direction == "BUY":
        return "deep(0-25%)" if tr.zone_depth <= 0.25 else "upper(25-50%)"
    return "deep(75-100%)" if tr.zone_depth >= 0.75 else "upper(50-75%)"


def weekly_stats(trades: list[Trade], key: str) -> dict:
    """Кластеризованный t по ISO-неделям входа (entry_at).

    t_weekly_mean — t по недельным СРЕДНИМ netR;
    t_weekly_sum  — t по недельным СУММАМ netR.
    """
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
        "weekly": [{"iso_year": k[0], "iso_week": k[1], "n": len(weeks[k]),
                    "netR_mean": round(statistics.mean(weeks[k]), 4),
                    "netR_sum": round(sum(weeks[k]), 4)} for k in order],
    }


def symbol_stats(trades: list[Trade], key: str,
                 total_symbols: int) -> dict:
    """Стабильность по символам + исключение топ-3 символов по netR_sum."""
    per: dict[str, list[float]] = {}
    for t in trades:
        o = t.outcomes.get(key)
        if o is None or o.status == "OPEN" or o.net_r is None:
            continue
        per.setdefault(t.symbol, []).append(o.net_r)
    if not per:
        return {"n_symbols_total": total_symbols, "n_symbols_traded": 0,
                "n_symbols_positive": 0, "median_symbol_netR": None,
                "median_symbol_netR_sum": None, "top3_symbols": [],
                "netR_ex_top3": None, "t_ex_top3": None,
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
        "median_symbol_netR_sum": round(
            statistics.median(list(sums.values())), 4),
        "top3_symbols": top3,
        "netR_ex_top3": round(statistics.mean(rest_net), 3) if rest_net else None,
        "t_ex_top3": round(_tstat(rest_net), 2) if rest_net else None,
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

# ── Отчёт ───────────────────────────────────────────────────────────────────

def _single_segment(levels: list[tuple[str, dict]]) -> bool:
    """Ровно один сегмент из >=2 представленных положителен (концентрация)."""
    nz = [m for _, m in levels if m["n"] > 0]
    pos = [m for m in nz if (m["net"] or 0.0) > 0]
    return len(nz) >= 2 and len(pos) == 1


def decide_verdict(compat: list[Trade], weekly: dict, syms: dict,
                   iso: dict, concentrated: bool) -> tuple[str, list[str], dict]:
    """GO_PHASE_2_SHADOW / REFINE / REJECT (см. гипотезу H-001b)."""
    same_m = calc_metrics(compat, MAIN_KEY)
    next_m = calc_metrics(compat, f"{MODE_NEXT}:floor")
    fade_m = calc_metrics(compat, f"{MODE_SAME}:fade_floor")
    is_m, oos_m = iso["IS"], iso["OOS"]

    def g(d: dict, k: str) -> float:
        v = d.get(k)
        return 0.0 if v is None else float(v)

    cond = {
        "IS netR > 0": g(is_m, "net") > 0,
        "OOS netR > 0": g(oos_m, "net") > 0,
        "t_weekly_mean >= 1.5": g(weekly, "t_weekly_mean") >= 1.5,
        "FADE netR <= 0": g(fade_m, "net") <= 0,
        "netR ex-top3 symbols > 0": g(syms, "netR_ex_top3") > 0,
    }
    if all(cond.values()):
        return "GO_PHASE_2_SHADOW", [], cond

    reasons: list[str] = []
    if g(same_m, "net") <= 0 and g(next_m, "net") > 0:
        reasons.append("same-bar SL убил edge: next_15m_bar netR > 0, "
                       "same_15m_sl_first netR <= 0")
    if g(is_m, "net") > 0 and g(oos_m, "net") <= 0:
        reasons.append("OOS отрицательный при положительном IS")
    if g(same_m, "net") > 0 and concentrated:
        reasons.append("edge сконцентрирован в одном сегменте "
                       "(только deep или только один триггер/направление)")
    if reasons:
        return "REFINE", reasons, cond
    return "REJECT", ["условия GO не выполнены (см. таблицу условий)"], cond


def build_report(trades: list[Trade],
                 n_symbols_loaded: int) -> tuple[str, dict]:
    compat = [t for t in trades if not t.exceeds_max_sl_atr]
    lines: list[str] = []
    sections: dict = {}

    def add(title, headers, rows, key=None, data=None):
        lines.append(f"\n### {title}\n")
        lines.append(fmt_table(headers, rows))
        if key is not None:
            sections[key] = data

    # 1 ── 15m parity & FADE ──────────────────────────────────────────────
    rows, data = [], {}
    for mode in MODES:
        for label, subset, key in (
            ("sl_raw", trades, f"{mode}:raw"),
            ("sl_live_floor", trades, f"{mode}:floor"),
            ("sl_live_compatible", compat, f"{mode}:floor"),
            ("FADE compat (floor stop)", compat, f"{mode}:fade_floor"),
            ("FADE compat (raw stop)", compat, f"{mode}:fade_raw"),
        ):
            m = calc_metrics(subset, key)
            rows.append([mode, label] + metric_row(m))
            data[f"{mode}/{label}"] = m
    add("15m parity: same_15m_sl_first vs next_15m_bar & FADE "
        "(Mode A, sw=2, strict=True)",
        ["outcome mode", "cohort/stop"] + METRIC_COLS, rows,
        "parity", data)
    sb_floor = calc_metrics(trades, f"{MODE_SAME}:floor")
    sb_compat = calc_metrics(compat, MAIN_KEY)
    lines.append(
        "\nДоля мгновенных стопов на баре входа (same_15m_sl_first): "
        f"sl_live_floor — {sb_floor['same_bar_pct']}%, "
        f"sl_live_compatible — {sb_compat['same_bar_pct']}% "
        "(в next_15m_bar — 0% по построению).\n")

    # 2 ── live-compatible cuts ───────────────────────────────────────────
    rows, data, levels = [], {}, {}
    cuts: list[tuple[str, list[Trade]]] = [
        ("zone depth: deep",
         [t for t in compat if depth_bucket(t).startswith("deep")]),
        ("zone depth: upper",
         [t for t in compat if depth_bucket(t).startswith("upper")]),
        ("trigger: OB", [t for t in compat if t.trigger_type == "OB"]),
        ("trigger: FVG", [t for t in compat if t.trigger_type == "FVG"]),
        ("trigger: INTERNAL_SWEEP",
         [t for t in compat if t.trigger_type == "INTERNAL_SWEEP"]),
        ("direction: BUY", [t for t in compat if t.direction == "BUY"]),
        ("direction: SELL", [t for t in compat if t.direction == "SELL"]),
    ]
    for label, subset in cuts:
        m = calc_metrics(subset, MAIN_KEY)
        rows.append([label] + metric_row(m))
        data[label] = m
    add("Live-compatible cuts (sl_live_compatible, same_15m_sl_first)",
        ["cut"] + METRIC_COLS, rows, "cuts", data)
    levels["depth"] = [(l, data[l]) for l in ("zone depth: deep",
                                              "zone depth: upper")]
    levels["trigger"] = [(l, data[l]) for l in
                         ("trigger: OB", "trigger: FVG",
                          "trigger: INTERNAL_SWEEP")]
    levels["direction"] = [(l, data[l]) for l in
                           ("direction: BUY", "direction: SELL")]
    concentrated = any(_single_segment(v) for v in levels.values())
    sections["concentrated"] = concentrated

    # 3 ── robustness ─────────────────────────────────────────────────────
    w = weekly_stats(compat, MAIN_KEY)
    rows = [["n_weeks (ISO)", str(w["n_weeks"])],
            ["t_weekly_mean (по недельным средним netR)",
             "—" if w["t_weekly_mean"] is None else str(w["t_weekly_mean"])],
            ["t_weekly_sum (по недельным суммам netR)",
             "—" if w["t_weekly_sum"] is None else str(w["t_weekly_sum"])]]
    add("Clustered t по ISO-неделям (compat, same_15m_sl_first)",
        ["stat", "value"], rows, "weekly", w)

    syms = symbol_stats(compat, MAIN_KEY, n_symbols_loaded)
    rows = [
        ["символов загружено / с сделками",
         f"{syms['n_symbols_total']} / {syms['n_symbols_traded']}"],
        ["символов с netR > 0", str(syms["n_symbols_positive"])],
        ["median netR по символу (среднее)",
         "—" if syms["median_symbol_netR"] is None
         else str(syms["median_symbol_netR"])],
        ["median netR по символу (сумма)",
         "—" if syms["median_symbol_netR_sum"] is None
         else str(syms["median_symbol_netR_sum"])],
        ["топ-3 символа (по сумме netR, исключены)",
         ", ".join(syms["top3_symbols"]) or "—"],
        ["netR без топ-3 символов",
         "—" if syms["netR_ex_top3"] is None else str(syms["netR_ex_top3"])],
        ["t_iid без топ-3 символов",
         "—" if syms["t_ex_top3"] is None else str(syms["t_ex_top3"])],
        ["t_weekly_mean без топ-3 символов",
         "—" if syms["t_weekly_mean_ex_top3"] is None
         else str(syms["t_weekly_mean_ex_top3"])],
    ]
    add("Стабильность по символам (compat, same_15m_sl_first)",
        ["stat", "value"], rows, "symbols", syms)

    iso = is_oos_split(compat, MAIN_KEY, frac=0.6)
    rows = []
    for name, label in (("IS", "IS (первые 60% по entry_at)"),
                        ("OOS", "OOS (последние 40% по entry_at)")):
        v = iso[name]
        rows.append([label, str(v["n"]),
                     "—" if v["wr"] is None else str(v["wr"]),
                     "—" if v["net"] is None else str(v["net"]),
                     "—" if v["t"] is None else str(v["t"]),
                     "—" if v["t_weekly_mean"] is None
                     else str(v["t_weekly_mean"]),
                     "—" if v["expired_pct"] is None
                     else str(v["expired_pct"])])
    add("Хронологический IS/OOS 60/40 по времени входа "
        "(compat, same_15m_sl_first)",
        ["segment", "n", "WR%", "netR", "t_iid", "t_weekly_mean",
         "EXPIRED%"], rows, "is_oos", iso)

    # 4 ── вердикт ────────────────────────────────────────────────────────
    verdict, reasons, cond = decide_verdict(compat, w, syms, iso,
                                            concentrated)
    lines.append("\n### Вердикт (H-001b)\n")
    for k, v in cond.items():
        lines.append(f"- {k}: {'да' if v else 'НЕТ'}")
    lines.append(f"- концентрация в одном сегменте: "
                 f"{'да' if concentrated else 'нет'}")
    lines.append(f"- **{verdict}**")
    for r in reasons:
        lines.append(f"  - причина: {r}")
    sections["verdict"] = {"verdict": verdict, "conditions": cond,
                           "reasons": reasons}
    return "\n".join(lines), {"sections": sections,
                              "total_trades": len(trades),
                              "compat_trades": len(compat)}


# ── Отчёт H-001c (market entry на закрытии 4H) ─────────────────────────────

def decide_verdict_market(compat: list[Trade], weekly: dict, syms: dict,
                          iso: dict) -> tuple[str, list[str], dict]:
    """Вердикт H-001c: GO_PHASE_2_SHADOW iff 5 критериев, иначе REJECT."""
    fade_m = calc_metrics(compat, f"{MODE_MKT}:fade_floor")
    is_m, oos_m = iso["IS"], iso["OOS"]

    def g(d: dict, k: str) -> float:
        v = d.get(k)
        return 0.0 if v is None else float(v)

    cond = {
        "IS netR > 0": g(is_m, "net") > 0,
        "OOS netR > 0": g(oos_m, "net") > 0,
        "t_weekly_mean >= 1.5": g(weekly, "t_weekly_mean") >= 1.5,
        "FADE netR <= 0": g(fade_m, "net") <= 0,
        "netR ex-top3 symbols > 0": g(syms, "netR_ex_top3") > 0,
    }
    if all(cond.values()):
        return "GO_PHASE_2_SHADOW", [], cond
    failed = [k for k, v in cond.items() if not v]
    return "REJECT", [f"не выполнено: {', '.join(failed)}"], cond


def build_report_market(trades: list[Trade],
                        n_symbols_loaded: int) -> tuple[str, dict]:
    """Отчёт H-001c: сводная таблица + диагностика + устойчивость + вердикт."""
    compat = [t for t in trades if not t.exceeds_max_sl_atr]
    lines: list[str] = []
    sections: dict = {}

    def add(title, headers, rows, key=None, data=None):
        lines.append(f"\n### {title}\n")
        lines.append(fmt_table(headers, rows))
        if key is not None:
            sections[key] = data

    # 1 ── сводная таблица ────────────────────────────────────────────────
    rows, data = [], {}
    for label, subset, key in (
        ("sl_raw", trades, f"{MODE_MKT}:raw"),
        ("sl_live_floor", trades, f"{MODE_MKT}:floor"),
        ("sl_live_compatible", compat, f"{MODE_MKT}:floor"),
        ("FADE compat (floor)", compat, f"{MODE_MKT}:fade_floor"),
    ):
        m = calc_metrics(subset, key)
        rows.append([label] + metric_row(m, MARKET_METRIC_KEYS))
        data[label] = m
    add("Сводная таблица: market entry на закрытии 4H "
        "(Mode A, sw=2, strict=True)",
        ["cohort/stop"] + MARKET_METRIC_COLS, rows, "summary", data)

    # 2 ── диагностические срезы (sl_live_compatible) ─────────────────────
    rows, data = [], {}
    cuts: list[tuple[str, list[Trade]]] = [
        ("zone: close_still_in_zone",
         [t for t in compat if t.zone_class == "close_still_in_zone"]),
        ("zone: close_past_eq",
         [t for t in compat if t.zone_class == "close_past_eq"]),
        ("trigger: OB", [t for t in compat if t.trigger_type == "OB"]),
        ("trigger: FVG", [t for t in compat if t.trigger_type == "FVG"]),
        ("trigger: INTERNAL_SWEEP",
         [t for t in compat if t.trigger_type == "INTERNAL_SWEEP"]),
        ("direction: BUY", [t for t in compat if t.direction == "BUY"]),
        ("direction: SELL", [t for t in compat if t.direction == "SELL"]),
    ]
    for label, subset in cuts:
        m = calc_metrics(subset, KEY_MKT)
        rows.append([label] + metric_row(m, MARKET_METRIC_KEYS))
        data[label] = m
    add("Диагностика (sl_live_compatible, market_4h_close)",
        ["cut"] + MARKET_METRIC_COLS, rows, "diagnostics", data)

    # 3 ── устойчивость (sl_live_compatible) ──────────────────────────────
    w = weekly_stats(compat, KEY_MKT)
    rows = [["n_weeks (ISO)", str(w["n_weeks"])],
            ["t_weekly_mean (по недельным средним netR)",
             "—" if w["t_weekly_mean"] is None else str(w["t_weekly_mean"])],
            ["t_weekly_sum (по недельным суммам netR)",
             "—" if w["t_weekly_sum"] is None else str(w["t_weekly_sum"])]]
    add("Clustered t по ISO-неделям (compat, market_4h_close)",
        ["stat", "value"], rows, "weekly", w)

    syms = symbol_stats(compat, KEY_MKT, n_symbols_loaded)
    rows = [
        ["символов загружено / с сделками",
         f"{syms['n_symbols_total']} / {syms['n_symbols_traded']}"],
        ["символов с netR > 0", str(syms["n_symbols_positive"])],
        ["median netR по символу (среднее)",
         "—" if syms["median_symbol_netR"] is None
         else str(syms["median_symbol_netR"])],
        ["median netR по символу (сумма)",
         "—" if syms["median_symbol_netR_sum"] is None
         else str(syms["median_symbol_netR_sum"])],
        ["топ-3 символа (по сумме netR, исключены)",
         ", ".join(syms["top3_symbols"]) or "—"],
        ["netR без топ-3 символов",
         "—" if syms["netR_ex_top3"] is None else str(syms["netR_ex_top3"])],
        ["t_iid без топ-3 символов",
         "—" if syms["t_ex_top3"] is None else str(syms["t_ex_top3"])],
        ["t_weekly_mean без топ-3 символов",
         "—" if syms["t_weekly_mean_ex_top3"] is None
         else str(syms["t_weekly_mean_ex_top3"])],
    ]
    add("Стабильность по символам (compat, market_4h_close)",
        ["stat", "value"], rows, "symbols", syms)

    iso = is_oos_split(compat, KEY_MKT, frac=0.6)
    rows = []
    for name, label in (("IS", "IS (первые 60% по entry_at)"),
                        ("OOS", "OOS (последние 40% по entry_at)")):
        v = iso[name]
        rows.append([label, str(v["n"]),
                     "—" if v["wr"] is None else str(v["wr"]),
                     "—" if v["net"] is None else str(v["net"]),
                     "—" if v["t"] is None else str(v["t"]),
                     "—" if v["t_weekly_mean"] is None
                     else str(v["t_weekly_mean"]),
                     "—" if v["expired_pct"] is None
                     else str(v["expired_pct"])])
    add("Хронологический IS/OOS 60/40 по времени входа "
        "(compat, market_4h_close)",
        ["segment", "n", "WR%", "netR", "t_iid", "t_weekly_mean",
         "EXPIRED%"], rows, "is_oos", iso)

    # 4 ── вердикт ────────────────────────────────────────────────────────
    verdict, reasons, cond = decide_verdict_market(compat, w, syms, iso)
    lines.append("\n### Вердикт (H-001c)\n")
    for k, v in cond.items():
        lines.append(f"- {k}: {'да' if v else 'НЕТ'}")
    lines.append(f"- **{verdict}**")
    for r in reasons:
        lines.append(f"  - {r}")
    sections["verdict"] = {"verdict": verdict, "conditions": cond,
                           "reasons": reasons}
    return "\n".join(lines), {"sections": sections,
                              "total_trades": len(trades),
                              "compat_trades": len(compat)}

# ── main ────────────────────────────────────────────────────────────────────

def _json_default(o):
    """numpy-типы и datetime → JSON-современные значения."""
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
        "entry_price": round(t.entry_price, 6),
        "entry_at": t.entry_at.isoformat(),
        "arm_at": t.arm_at.isoformat(),
        "sl_raw": round(t.sl_raw, 6), "tp": round(t.tp, 6),
        "atr": round(t.atr, 6),
        "sl_dist_raw_pct": round(float(t.sl_dist_raw_pct), 4),
        "sl_live_dist": round(float(t.sl_live_dist), 4),
        "exceeds_max_sl_atr": bool(t.exceeds_max_sl_atr),
        "trigger_type": t.trigger_type,
        "zone_depth": None if t.zone_depth is None
                      else round(float(t.zone_depth), 4),
        "outcomes": {
            k: {"status": o.status,
                "exit_price": None if o.exit_price is None
                              else round(o.exit_price, 6),
                "exit_at": o.exit_at.isoformat() if o.exit_at else None,
                "gross_r": None if o.gross_r is None else round(o.gross_r, 4),
                "net_r": None if o.net_r is None else round(o.net_r, 4),
                "same_bar_sl": bool(o.same_bar_sl)}
            for k, o in t.outcomes.items()},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="H-001b/H-001c Dealing Range 15m stress-test (read-only)")
    ap.add_argument("--entry-mode", choices=list(ENTRY_MODES),
                    default="limit_15m",
                    help="limit_15m = H-001b (лимитка), "
                         "market_4h_close = H-001c (маркет на закрытии 4h)")
    cli = ap.parse_args(argv)
    is_market = cli.entry_mode == "market_4h_close"

    tasks = discover_symbols()
    if not tasks:
        print("FATAL: no 15m parquet data in ohlcv_cache/")
        return 1
    print(f"Loaded symbols: {len(tasks)} (entry-mode={cli.entry_mode})")
    t0 = time.time()
    all_trades: list[Trade] = []

    if len(tasks) > 1 and os.environ.get("DR_SERIAL") != "1":
        workers = min(8, os.cpu_count() or 1)
        print(f"Running {len(tasks)} symbols on {workers} workers "
              f"(DR_SERIAL=1 to disable)")
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for n, (sym, cfg_trades) in enumerate(
                    ex.map(_run_symbol,
                           [(s, m, cli.entry_mode) for s, m in tasks],
                           chunksize=1), 1):
                print(f"  [{n}/{len(tasks)}] {sym}: {len(cfg_trades)} trades")
                all_trades.extend(cfg_trades)
    else:
        for n, (sym, market) in enumerate(tasks, 1):
            _, cfg_trades = _run_symbol((sym, market, cli.entry_mode))
            print(f"  [{n}/{len(tasks)}] {sym}: {len(cfg_trades)} trades")
            all_trades.extend(cfg_trades)

    print(f"Trades total: {len(all_trades)} ({time.time() - t0:.0f}s)")
    params = cost_params_from_config(config, funding_model="continuous")
    for t in all_trades:
        compute_r(t, params)
    assert_no_overlap(all_trades)   # контроль на всём наборе (по символам)

    if is_market:
        report_md, meta = build_report_market(all_trades, len(tasks))
    else:
        report_md, meta = build_report(all_trades, len(tasks))
    meta.update({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "entry_mode": cli.entry_mode,
        "config": {"mode": "A", "swing_window": MAIN_CONFIG[0],
                   "strict_left_interaction": MAIN_CONFIG[1]},
        "modes": list(MODES) if not is_market else [MODE_MKT],
        "variants": list(VARIANTS),
        "main_key": KEY_MKT if is_market else MAIN_KEY,
        "horizon_15m_bars": HORIZON_15M,
        "window_15m_bars": WINDOW_15M,
        "n_symbols_loaded": len(tasks),
        "cost_params": {"fee_rate": params.fee_rate,
                        "slippage_rate": params.slippage_rate,
                        "funding_rate_8h": params.funding_rate_8h,
                        "funding_model": params.funding_model},
        "symbols": sorted(s for s, _ in tasks),
    })

    if is_market:
        header = (
            "# H-001c — Dealing Range market entry on 4H close (read-only)\n\n"
            f"- generated: {meta['generated_at']}\n"
            f"- entry-mode: market_4h_close (сигнал на закрытии 4h-бара i, "
            f"вход = open первого 15m-бара >= T_i)\n"
            f"- config: Mode A only, swing_window={MAIN_CONFIG[0]}, "
            f"strict={MAIN_CONFIG[1]}\n"
            f"- symbols: {len(tasks)}, trades total: {len(all_trades)}, "
            f"compat: {meta['compat_trades']}\n"
            "- sl_raw = граница DR на T_i (с расширением фитилём бара i), "
            "tp = противоположная граница DR; 1 позиция на символ\n"
            f"- horizon: {HORIZON_15M} x 15m bars (7d); исходы с бара t_0 "
            f"включительно (SL-приоритет)\n"
            "- costs: execution/costs.py (cost_params_from_config → "
            "position_costs, funding continuous)\n"
        )
        out_md, out_json = OUT_MD_MKT, OUT_JSON_MKT
    else:
        header = (
            "# H-001b — Dealing Range 15m stress-test (read-only)\n\n"
            f"- generated: {meta['generated_at']}\n"
            f"- config: Mode A only, swing_window={MAIN_CONFIG[0]}, "
            f"strict={MAIN_CONFIG[1]}\n"
            f"- symbols: {len(tasks)}, trades total: {len(all_trades)}, "
            f"compat: {meta['compat_trades']}\n"
            "- fill: limit [T_i, T_i+4h), 16x15m, "
            "entry = min/max(open, L), 1 position per symbol\n"
            f"- horizon: {HORIZON_15M} x 15m bars (7d); modes: "
            f"{MODE_SAME} (main) / {MODE_NEXT} (diagnostic)\n"
            "- costs: execution/costs.py (cost_params_from_config → "
            "position_costs, funding continuous)\n"
        )
        out_md, out_json = OUT_MD, OUT_JSON
    full_md = header + report_md
    print()
    print(full_md)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out_md.write_text(full_md, encoding="utf-8")
    out_json.write_text(
        json.dumps({**meta, "trades": [trade_to_dict(t)
                                       for t in all_trades]},
                   ensure_ascii=False, indent=1, default=_json_default),
        encoding="utf-8")
    print(f"\nSaved: {out_md}")
    print(f"Saved: {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
