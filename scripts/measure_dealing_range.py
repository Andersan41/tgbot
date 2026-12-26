"""H-001: read-only replay Dealing Range (neon str v3, Phase 1).

Жёсткие стандарты симуляции:
  * Zero Lookahead: на шаге T_i видны только закрытые бары <= T_i;
  * No Off-By-One: бар входа исключён из проверки first-touch;
  * Outcome: 7 дней (168 баров 1h), HIT_TP / HIT_SL / EXPIRED,
    при одновременном касании в одном баре — приоритет SL;
  * Издержки: execution/costs.py (cost_params_from_config + position_costs).

Только чтение: не меняет боевые модули, .env и не трогает процесс бота.
Запуск:  python scripts/measure_dealing_range.py
"""
from __future__ import annotations

import json
import math
import os
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backtest.cache_ohlcv import OHLCV_CACHE_DIR, load_unified  # noqa: E402
from backtest.resampler import resample_ohlcv  # noqa: E402
from config.settings import config  # noqa: E402  (только скрипт, не модуль)
from execution.costs import (  # noqa: E402
    ExitLeg,
    cost_params_from_config,
    position_costs,
)
from strategy.dealing_range import (  # noqa: E402
    DealingRangeEngine,
    MAX_SL_ATR,
    SweepEvent,
    TriggerZone,
    compute_atr,
    detect_fvgs,
    detect_sweeps,
    exceeds_max_sl_atr,
    sl_live_floor_dist,
)

HORIZON_1H = 168          # 7 дней (OUTCOME_TTL_DAYS=7)
LTF_TIMEOUT_BARS = 48     # таймауты Mode B в барах 1h
REPORT_DIR = Path(__file__).resolve().parent.parent / "reports" / "dealing_range"

# Конфиги прогонов: (swing_window, strict_left_interaction).
RUN_CONFIGS = [(2, True), (5, True), (2, False)]
MAIN_CONFIG = (2, True)


# ── Данные ───────────────────────────────────────────────────────────────────

def load_symbols() -> dict[str, dict[str, pd.DataFrame]]:
    """Все 15m parquet из ohlcv_cache/ → {symbol: {"4h": df, "1h": df}}."""
    out: dict[str, dict[str, pd.DataFrame]] = {}
    for path in sorted(OHLCV_CACHE_DIR.glob("*_15m.parquet")):
        stem = path.stem  # BTC_USDT_swap_15m
        try:
            safe_symbol, market, _tf = stem.rsplit("_", 2)
        except ValueError:
            continue
        symbol = safe_symbol.replace("_", "/")
        df15 = load_unified(symbol, market, "15m")
        if df15 is None or len(df15) < 500:
            continue
        out[symbol] = {
            "4h": resample_ohlcv(df15, "4h"),
            "1h": resample_ohlcv(df15, "1h"),
        }
    return out


# ── Сделки и исходы ──────────────────────────────────────────────────────────

@dataclass
class Outcome:
    status: str = "OPEN"
    exit_price: float | None = None
    exit_at: datetime | None = None
    gross_r: float | None = None
    net_r: float | None = None
    next_k: int = 0                 # следующий необработанный индекс 1h бара


@dataclass
class Trade:
    symbol: str
    mode: str                      # "A" | "B"
    swing_window: int
    strict: bool
    direction: str                 # "BUY" | "SELL"
    entry_price: float
    entry_at: datetime
    sl_raw: float
    tp: float
    atr: float
    trigger_type: str
    zone_depth: float | None
    outcomes: dict[str, Outcome] = field(default_factory=dict)
    # варианты стопа: raw, floor, fade_raw, fade_floor

    @property
    def sl_dist_raw_pct(self) -> float:
        return abs(self.entry_price - self.sl_raw) / self.entry_price * 100.0

    @property
    def sl_live_dist(self) -> float:
        return sl_live_floor_dist(self.entry_price, self.sl_raw, self.atr)

    @property
    def exceeds_max_sl_atr(self) -> bool:
        return exceeds_max_sl_atr(self.sl_live_dist, self.atr, MAX_SL_ATR)


def sl_price_for(trade: Trade, variant: str) -> float:
    """Цена стопа для варианта raw/floor; fade — TP на месте стопа."""
    sign = -1.0 if trade.direction == "BUY" else 1.0
    if variant in ("raw", "fade_raw"):
        base = trade.sl_raw
    else:
        base = trade.entry_price + sign * trade.sl_live_dist
    if variant.startswith("fade"):
        return trade.tp          # SL и TP поменяны местами
    return trade.entry_price + sign * abs(trade.entry_price - base)


def tp_price_for(trade: Trade, variant: str) -> float:
    if variant.startswith("fade"):
        # fade: бывший стоп становится целью; для floor-варианта — tp остаётся
        # исходным tp, меняемся местами с соответствующим стопом.
        sign = -1.0 if trade.direction == "BUY" else 1.0
        if variant == "fade_raw":
            return trade.sl_raw
        return trade.entry_price + sign * trade.sl_live_dist
    return trade.tp


@dataclass
class ReplayCtx:
    """Предвычисленные данные 1h для симуляции исходов (numpy + индекс)."""
    close_index: pd.DatetimeIndex  # метки закрытия баров (растущие)
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray


def simulate_outcome(trade: Trade, ctx: ReplayCtx, now_ts: datetime) -> bool:
    """Продвигает исходы всех вариантов стопов до now_ts (T_i).

    Zero lookahead: обрабатываются только бары с close_ts <= now_ts и
    close_ts > entry_at; бар входа исключён. Горизонт — HORIZON_1H баров
    от входа. Каждый вариант ведёт собственный курсор (next_k), поэтому
    floor/fade не «замораживаются», когда raw уже закрыт.
    True = ни один вариант больше не OPEN.
    """
    if not trade.outcomes:
        trade.outcomes = {v: Outcome() for v in
                          ("raw", "floor", "fade_raw", "fade_floor")}
    opens = [v for v, o in trade.outcomes.items() if o.status == "OPEN"]
    if not opens:
        return True

    entry_ts = pd.Timestamp(trade.entry_at)
    now_ts = pd.Timestamp(now_ts)
    idx = ctx.close_index
    # первая барa с close_ts > entry_at и первая барa с close_ts > now_ts
    start = int(idx.searchsorted(entry_ts, side="right"))
    end = min(int(idx.searchsorted(now_ts, side="right")),
              start + HORIZON_1H)
    horizon_end = start + HORIZON_1H

    for v in opens:
        o = trade.outcomes[v]
        if o.status != "OPEN":
            continue
        k = max(o.next_k, start)
        while k < end:
            sl = sl_price_for(trade, v)
            tp = tp_price_for(trade, v)
            # FADE — зеркальное направление: стоп/цель поменяны местами,
            # поэтому оцениваем сделку как противоположную сторону.
            fade = v.startswith("fade")
            buy = (trade.direction == "BUY") != fade
            hi, lo = ctx.highs[k], ctx.lows[k]
            sl_hit = lo <= sl if buy else hi >= sl
            tp_hit = hi >= tp if buy else lo <= tp
            o.next_k = k + 1
            if sl_hit:                      # строгий приоритет SL
                o.status, o.exit_price = "HIT_SL", sl
                o.exit_at = idx[k]
                break
            if tp_hit:
                o.status, o.exit_price = "HIT_TP", tp
                o.exit_at = idx[k]
                break
            if o.next_k >= horizon_end:     # 168-й бар — горизонт истёк
                o.status = "EXPIRED"
                o.exit_price = float(ctx.closes[k])
                o.exit_at = idx[k]
                break
            k += 1
        else:
            # Бары кончились (данные ещё не дошли до горизонта).
            # Если при этом прошло > 7 дней — закрываем по последнему бару.
            last = end - 1
            if last >= start and \
                    idx[last] > entry_ts + timedelta(days=7):
                o.status = "EXPIRED"
                o.exit_price = float(ctx.closes[last])
                o.exit_at = idx[last]
    return all(o.status != "OPEN" for o in trade.outcomes.values())


def compute_r(trade: Trade, params) -> None:
    """grossR / netR для закрытых вариантов через execution.costs.position_costs."""
    for v, o in trade.outcomes.items():
        if o.status == "OPEN" or o.exit_price is None or o.exit_at is None:
            continue
        risk_pct = abs(trade.entry_price - sl_price_for(trade, v)) \
            / trade.entry_price * 100.0
        if risk_pct <= 0:
            continue
        # FADE — противоположное направление (см. simulate_outcome).
        direction = trade.direction
        if v.startswith("fade"):
            direction = "SELL" if direction == "BUY" else "BUY"
        pos = position_costs(
            params, direction=direction, entry_price=trade.entry_price,
            entry_at=trade.entry_at,
            legs=[ExitLeg(exit_price=o.exit_price, exit_at=o.exit_at,
                          share=1.0)],
        )
        o.gross_r = pos.gross_pct / risk_pct
        o.net_r = pos.net_pct / risk_pct


# ── Mode B: 1h confirm machine ──────────────────────────────────────────────

class LTFConfirm:
    """1H Sweep + 1H Body-Close BOS + ретест 1H OB/FVG (спека 2.4).

    IDLE → WAIT_SWEEP → WAIT_BOS → WAIT_RETEST → FILLED(=IDLE после открытия).
    Примитивы 1h предвычисляются; запросы ограничены индексом бара m
    (zero lookahead: на шаге T_i машина видит только бары с close_ts <= T_i).
    """

    def __init__(self, df_1h: pd.DataFrame, swing_window: int = 2):
        from market_structure.structure import _find_swing_points
        self.df = df_1h
        self.swing_window = swing_window
        self.sweeps = detect_sweeps(df_1h, swing_window)
        self.fvgs = detect_fvgs(df_1h)
        self.swings = _find_swing_points(df_1h, lookback=len(df_1h),
                                         swing_window=swing_window)
        self._highs = df_1h["high"].to_numpy(dtype=float)
        self._lows = df_1h["low"].to_numpy(dtype=float)
        self._closes = df_1h["close"].to_numpy(dtype=float)
        self.state = "IDLE"
        self.pending: dict | None = None
        self.sweep: SweepEvent | None = None
        self.zone: tuple[float, float] | None = None
        self.zone_kind = "FVG"

    def arm(self, m: int, side: str, dr: dict, trigger: TriggerZone) -> None:
        if self.state != "IDLE":
            return
        self.state = "WAIT_SWEEP"
        self.pending = {"side": side, "dr": dr, "trigger": trigger,
                        "arm_idx": m, "sweep_idx": None, "bos_idx": None}
        self.sweep = None
        self.zone = None

    def cancel(self) -> None:
        self.state = "IDLE"
        self.pending = None
        self.sweep = None
        self.zone = None

    def _level_before(self, m: int, side: str, before: int) -> float | None:
        """Последний подтверждённый (набл. <= m) свинг противоположной стороны
        до бара before."""
        best, best_c = None, -1
        for sw in self.swings:
            if sw.candle_index + self.swing_window > m:
                continue
            if sw.candle_index >= before:
                continue
            want = "high" if side == "bullish" else "low"
            if sw.type == want and sw.candle_index > best_c:
                best, best_c = sw.price, sw.candle_index
        return best

    def on_1h_bar(self, m: int) -> dict | None:
        """Обработать закрытый 1h бар m. Вернуть dict входа при FILLED."""
        if self.state == "IDLE" or self.pending is None:
            return None
        p = self.pending
        side = p["side"]

        if self.state == "WAIT_SWEEP":
            if m - p["arm_idx"] > LTF_TIMEOUT_BARS:
                self.cancel()
                return None
            want = "bullish" if side == "bullish" else "bearish"
            for sw in self.sweeps:
                if sw.observed_idx == m and sw.direction == want:
                    self.sweep = sw
                    p["sweep_idx"] = m
                    self.state = "WAIT_BOS"
                    break
            return None

        if self.state == "WAIT_BOS":
            if m - p["arm_idx"] > LTF_TIMEOUT_BARS:
                self.cancel()
                return None
            level = self._level_before(m, side, self.sweep.swing_idx)
            broke = level is not None and (
                self._closes[m] > level if side == "bullish"
                else self._closes[m] < level)
            if not broke:
                return None
            zone, kind = None, "FVG"
            for z in self.fvgs:
                if self.sweep.idx < z.idx <= m and z.direction == side:
                    zone, kind = (z.top, z.bottom), "FVG"
                    break
            if zone is None:  # fallback: последняя противоположная свеча импульса
                for j in range(m, max(self.sweep.idx, m - 6) - 1, -1):
                    o, c = float(self.df["open"].iloc[j]), self._closes[j]
                    if (side == "bullish" and c < o) or \
                            (side == "bearish" and c > o):
                        zone = (float(self._highs[j]), float(self._lows[j]))
                        kind = "OB"
                        break
            if zone is None:
                return None
            self.zone, self.zone_kind = zone, kind
            p["bos_idx"] = m
            self.state = "WAIT_RETEST"
            return None

        if self.state == "WAIT_RETEST":
            if m - p["bos_idx"] > LTF_TIMEOUT_BARS:
                self.cancel()
                return None
            top, bottom = self.zone
            entry = top if side == "bullish" else bottom
            if not (self._lows[m] <= entry <= self._highs[m]):
                return None
            dr = p["dr"]
            ok = (dr["dr_low"] <= entry < dr["eq"]) if side == "bullish" \
                else (dr["eq"] < entry <= dr["dr_high"])
            if not ok:
                self.cancel()
                return None
            out = {"entry": entry, "sl_raw": self.sweep.extreme,
                   "kind": self.zone_kind, "idx": m, "side": side,
                   "dr": dict(dr)}
            self.cancel()
            return out
        return None


# ── Реплей одного конфига ───────────────────────────────────────────────────

def _finalize_open(trades: list[Trade], df_1h: pd.DataFrame) -> None:
    """Сделки, не закрытые к концу данных, — EXPIRED по последнему бару."""
    if len(df_1h) < 2:
        return
    tf = df_1h.index[1] - df_1h.index[0]
    last_close = df_1h.index[-1] + tf
    last_price = float(df_1h["close"].iloc[-1])
    for tr in trades:
        if not tr.outcomes:
            tr.outcomes = {v: Outcome() for v in
                           ("raw", "floor", "fade_raw", "fade_floor")}
        for v, o in tr.outcomes.items():
            if o.status == "OPEN" and last_close > tr.entry_at:
                o.status, o.exit_price, o.exit_at = \
                    "EXPIRED", last_price, last_close


def run_config(data: dict, swing_window: int, strict: bool) -> list[Trade]:
    trades: list[Trade] = []
    for symbol, tfs in sorted(data.items()):
        df4, df1h = tfs["4h"], tfs["1h"]
        if len(df4) < 40 or len(df1h) < 400:
            continue
        eng = DealingRangeEngine(df4, swing_window=swing_window,
                                 strict_left_interaction=strict)
        ltf = LTFConfirm(df1h, swing_window=2)
        tf1 = df1h.index[1] - df1h.index[0]
        close1 = df1h.index + tf1
        ctx = ReplayCtx(
            close_index=close1,
            highs=df1h["high"].to_numpy(dtype=float),
            lows=df1h["low"].to_numpy(dtype=float),
            closes=df1h["close"].to_numpy(dtype=float),
        )
        m1 = 0
        open_a: Trade | None = None
        open_b: Trade | None = None
        b_fill: dict | None = None
        # Сделки, у которых ещё есть хотя бы один OPEN-вариант стопа.
        # Слоты open_a/open_b освобождаются по raw, но floor/fade
        # симулируются до своего собственного закрытия.
        pending: list[Trade] = []

        for i in range(len(df4)):
            T_i = eng.close_ts(i)

            # 1) Новые закрытые 1h бары (close_ts <= T_i) → машина Mode B.
            while m1 < len(df1h) and close1[m1] <= T_i:
                fill = ltf.on_1h_bar(m1)
                if fill is not None and open_b is None and b_fill is None:
                    b_fill = fill
                m1 += 1

            # 2) Исходы открытых сделок (все варианты стопов) до T_i.
            #    Слоты open_a/open_b освобождаются по raw, но pending
            #    держит сделку, пока не закроются floor/fade варианты.
            still: list[Trade] = []
            for tr in pending:
                if not simulate_outcome(tr, ctx, T_i):
                    still.append(tr)
            pending = still
            if open_a is not None and open_a.outcomes.get("raw") and \
                    open_a.outcomes["raw"].status != "OPEN":
                open_a = None
            if open_b is not None and open_b.outcomes.get("raw") and \
                    open_b.outcomes["raw"].status != "OPEN":
                open_b = None

            # 3) Закрытие 4h бара движком (zero lookahead: бары <= i).
            state = eng.on_bar(i)

            # 4) Отмена pending Mode B при разрушении/смене DR.
            if ltf.state != "IDLE" and (
                    not state.active
                    or state.cycle.lower() != ltf.pending["side"]):
                ltf.cancel()
            if b_fill is not None and (
                    not state.active
                    or state.cycle.lower() != b_fill["side"]):
                b_fill = None

            # 5) Mode B: вход на ретесте 1h OB/FVG. tp — противоположная
            #    граница 4h DR, зафиксированная на момент арма (zero
            #    lookahead: state после on_bar(i) мог ещё не существовать
            #    на момент входа close1[idx]).
            if b_fill is not None and open_b is None and state.active:
                side = b_fill["side"]
                entry = b_fill["entry"]
                direction = "BUY" if side == "bullish" else "SELL"
                dr = b_fill["dr"]
                tp = dr["dr_high"] if side == "bullish" else dr["dr_low"]
                span = dr["dr_high"] - dr["dr_low"]
                # zone_depth: 0 = dr_low, 1 = dr_high (конвенция модуля).
                depth = (entry - dr["dr_low"]) / span
                tr = Trade(symbol, "B", swing_window, strict, direction,
                           entry, close1[b_fill["idx"]], b_fill["sl_raw"], tp,
                           eng.atr_at(i), b_fill["kind"], depth)
                trades.append(tr)
                pending.append(tr)
                open_b = tr
            if b_fill is not None:
                b_fill = None

            # 6) Mode A (limit) и арм Mode B по триггерам 4h бара i.
            if state.active and (open_a is None
                                 or (open_b is None and ltf.state == "IDLE")):
                side = "bullish" if state.cycle == "BULLISH" else "bearish"
                direction = "BUY" if side == "bullish" else "SELL"
                lo4 = float(df4["low"].iloc[i])
                hi4 = float(df4["high"].iloc[i])
                for trig in state.active_triggers:
                    if trig.created_idx > i - 1:
                        continue  # триггер создан на этом же баре — не тест
                    entry = trig.top if side == "bullish" else trig.bottom
                    if not (lo4 <= entry <= hi4):
                        continue
                    ok, _ = eng.can_enter(entry, side)
                    if not ok:
                        continue
                    did = False
                    if open_a is None:
                        sl_raw = state.dr_low if side == "bullish" \
                            else state.dr_high
                        tp = state.dr_high if side == "bullish" \
                            else state.dr_low
                        tr = Trade(symbol, "A", swing_window, strict,
                                   direction, entry, T_i, sl_raw, tp,
                                   eng.atr_at(i), trig.kind,
                                   eng.zone_depth(entry))
                        trades.append(tr)
                        pending.append(tr)
                        open_a = tr
                        did = True
                    if open_b is None and ltf.state == "IDLE":
                        ltf.arm(m1 - 1, side,
                                {"dr_low": state.dr_low,
                                 "dr_high": state.dr_high, "eq": state.eq},
                                trig)
                        did = True
                    if did:
                        break

        _finalize_open([t for t in trades
                        if t.symbol == symbol and t.mode in ("A", "B")],
                       df1h)
    return trades


# ── Метрики и отчёт ─────────────────────────────────────────────────────────

def _rr(tr: Trade, variant: str) -> float:
    sl = sl_price_for(tr, variant)
    tp = tp_price_for(tr, variant)
    risk = abs(tr.entry_price - sl)
    return abs(tp - tr.entry_price) / risk if risk > 0 else float("nan")


def calc_metrics(trades: list[Trade], variant: str) -> dict:
    rows = [t.outcomes[variant] for t in trades
            if variant in t.outcomes and t.outcomes[variant].status != "OPEN"]
    n = len(rows)
    if n == 0:
        return {"n": 0, "wr": None, "med_rr": None, "gross_avg": None,
                "net": None, "t": None, "expired_pct": None}
    wins = sum(1 for o in rows if o.status == "HIT_TP")
    losses = sum(1 for o in rows if o.status == "HIT_SL")
    expired = sum(1 for o in rows if o.status == "EXPIRED")
    decided = wins + losses
    gross = [o.gross_r for o in rows if o.gross_r is not None]
    net = [o.net_r for o in rows if o.net_r is not None]
    rrs = [_rr(t, variant) for t in trades
           if variant in t.outcomes and t.outcomes[variant].status != "OPEN"]
    rrs = [r for r in rrs if not math.isnan(r)]
    return {
        "n": n,
        "wr": round(wins / decided * 100.0, 1) if decided else None,
        "med_rr": round(statistics.median(rrs), 2) if rrs else None,
        "gross_avg": round(statistics.mean(gross), 3) if gross else None,
        "net": round(statistics.mean(net), 3) if net else None,
        "t": round(_tstat(net), 2) if net else None,
        "expired_pct": round(expired / n * 100.0, 1),
    }


def _tstat(vals: list[float]) -> float:
    if len(vals) < 2:
        return 0.0
    sd = statistics.stdev(vals)
    if sd == 0:
        return 0.0
    return statistics.mean(vals) / sd * math.sqrt(len(vals))


METRIC_COLS = ["n", "WR%", "medRR", "gross avgR", "netR", "t-stat", "EXPIRED%"]
METRIC_KEYS = ["n", "wr", "med_rr", "gross_avg", "net", "t", "expired_pct"]


def metric_row(m: dict) -> list[str]:
    return ["—" if m[k] is None else str(m[k]) for k in METRIC_KEYS]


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


def sl_bucket(tr: Trade) -> str:
    p = tr.sl_dist_raw_pct
    return "<0.6%" if p < 0.6 else ("0.6-1.0%" if p < 1.0 else ">=1.0%")


def depth_bucket(tr: Trade) -> str:
    if tr.zone_depth is None:
        return "n/a"
    if tr.direction == "BUY":
        return "deep(0-25%)" if tr.zone_depth <= 0.25 else "upper(25-50%)"
    return "deep(75-100%)" if tr.zone_depth >= 0.75 else "upper(50-75%)"


def is_main(tr: Trade) -> bool:
    return (tr.swing_window, tr.strict) == MAIN_CONFIG


def group_metrics(trades, key_fn, variant="raw") -> list[tuple[str, dict]]:
    groups: dict[str, list[Trade]] = {}
    for t in trades:
        groups.setdefault(key_fn(t), []).append(t)
    return sorted((k, calc_metrics(v, variant)) for k, v in groups.items())


def build_report(all_trades: list[Trade]) -> tuple[str, dict]:
    main = [t for t in all_trades if is_main(t)]
    lines: list[str] = []
    sections: dict = {}
    ok = True

    def add(title, headers, rows, key=None, data=None):
        nonlocal ok
        lines.append(f"\n### {title}\n")
        lines.append(fmt_table(headers, rows))
        if key is not None:
            sections[key] = data

    # 1. Mode A vs Mode B (main, raw).
    rows, data = [], {}
    for mode in ("A", "B"):
        m = calc_metrics([t for t in main if t.mode == mode], "raw")
        rows.append([mode] + metric_row(m))
        data[mode] = m
    add("Mode A (4H Limit) vs Mode B (1H Confirm) — main config, sl_raw",
        ["mode"] + METRIC_COLS, rows, "modes", data)

    # 2. Стопы и ATR-кап (main).
    rows, data = [], {}
    compat = [t for t in main if not t.exceeds_max_sl_atr]
    for title, subset, var in (
        ("sl_raw", main, "raw"),
        ("sl_live_floor", main, "floor"),
        ("sl_live_compatible (floor, <=3.0*ATR)", compat, "floor"),
    ):
        m = calc_metrics(subset, var)
        rows.append([title] + metric_row(m))
        data[title] = m
    rejected = [t for t in main if t.exceeds_max_sl_atr]
    rej_pct = round(len(rejected) / len(main) * 100.0, 1) if main else 0.0
    add("Стопы (main config)",
        ["variant"] + METRIC_COLS, rows, "stops",
        {**data, "rejected_over_3atr": {"n": len(rejected),
                                        "pct": rej_pct}})
    lines.append(f"\nОтбраковано боевым капом > 3.0*ATR: "
                 f"{len(rejected)} / {len(main)} ({rej_pct}%)\n")

    # 3. Бакеты sl% (на sl_raw, main).
    rows, data = [], {}
    for b in ("<0.6%", "0.6-1.0%", ">=1.0%"):
        subset = [t for t in main if sl_bucket(t) == b]
        m = calc_metrics(subset, "raw")
        rows.append([b] + metric_row(m))
        data[b] = m
    add("Бакеты стопа на sl_raw (main)", ["sl% bucket"] + METRIC_COLS,
        rows, "sl_buckets", data)

    # 4. Окно свингов (strict=True).
    rows, data = [], {}
    for sw in (2, 5):
        subset = [t for t in all_trades
                  if t.swing_window == sw and t.strict]
        m = calc_metrics(subset, "raw")
        rows.append([f"swing_window={sw}"] + metric_row(m))
        data[str(sw)] = m
    add("Окно свингов (strict=True, sl_raw)",
        ["config"] + METRIC_COLS, rows, "swing_window", data)

    # 5. Типы триггеров (main).
    rows, data = [], {}
    for kind in ("OB", "FVG", "INTERNAL_SWEEP"):
        subset = [t for t in main if t.trigger_type == kind]
        m = calc_metrics(subset, "raw")
        rows.append([kind] + metric_row(m))
        data[kind] = m
    add("Типы триггеров (main, sl_raw)",
        ["trigger"] + METRIC_COLS, rows, "triggers", data)

    # 6. Глубина зоны (main).
    rows, data = [], {}
    for b in ("deep(0-25%)", "upper(25-50%)", "deep(75-100%)",
              "upper(50-75%)"):
        subset = [t for t in main if depth_bucket(t) == b]
        m = calc_metrics(subset, "raw")
        rows.append([b] + metric_row(m))
        data[b] = m
    add("Глубина зоны (main, sl_raw)", ["bucket"] + METRIC_COLS,
        rows, "zone_depth", data)

    # 7. strict_left_interaction (swing_window=2).
    rows, data = [], {}
    for strict in (True, False):
        subset = [t for t in all_trades
                  if t.swing_window == 2 and t.strict == strict]
        m = calc_metrics(subset, "raw")
        rows.append([f"strict={strict}"] + metric_row(m))
        data[str(strict)] = m
    add("strict_left_interaction (swing_window=2, sl_raw)",
        ["config"] + METRIC_COLS, rows, "strict", data)

    # 8. FADE control (main): TP и SL поменяны местами.
    rows, data = [], {}
    for title, var in (
        ("FADE raw", "fade_raw"),
        ("FADE floor", "fade_floor"),
        ("control raw", "raw"),
        ("control floor", "floor"),
    ):
        m = calc_metrics(main, var)
        rows.append([title] + metric_row(m))
        data[title] = m
    add("Mirror Control (FADE) — main", ["cohort"] + METRIC_COLS,
        rows, "fade", data)

    # Вердикт по каждому режиму (main, sl_raw + sl_live_compatible).
    verdicts = {}
    lines.append("\n### Вердикт\n")
    for mode in ("A", "B", "ALL"):
        subset = main if mode == "ALL" else [t for t in main
                                             if t.mode == mode]
        m_raw = calc_metrics(subset, "raw")
        compat_m = calc_metrics([t for t in subset
                                 if not t.exceeds_max_sl_atr], "floor")
        promote = (
            m_raw["n"] is not None and m_raw["n"] >= 30
            and (m_raw["net"] or 0) > 0 and (m_raw["t"] or 0) >= 1.5
            and (compat_m["net"] or 0) > 0
        )
        verdicts[mode] = {
            "raw": m_raw, "sl_live_compatible": compat_m,
            "verdict": "PROMOTE_TO_SHADOW" if promote else
                       ("MORE_DATA" if (m_raw["n"] or 0) < 30 else "REJECT"),
        }
        lines.append(
            f"- Mode {mode}: n={m_raw['n']}, netR={m_raw['net']}, "
            f"t={m_raw['t']}, compat netR={compat_m['net']} → "
            f"**{verdicts[mode]['verdict']}**")
        ok = ok and promote
    sections["verdicts"] = verdicts
    return "\n".join(lines), {"sections": sections,
                              "total_trades": len(all_trades),
                              "main_trades": len(main)}


# ── main ────────────────────────────────────────────────────────────────────

def _json_default(o):
    """numpy-типы (bool_/float64) и datetime → JSON-современные значения."""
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
        "symbol": t.symbol, "mode": t.mode, "swing_window": t.swing_window,
        "strict": t.strict, "direction": t.direction,
        "entry_price": round(t.entry_price, 6),
        "entry_at": t.entry_at.isoformat(),
        "sl_raw": round(t.sl_raw, 6), "tp": round(t.tp, 6),
        "atr": round(t.atr, 6),
        "sl_dist_raw_pct": round(float(t.sl_dist_raw_pct), 4),
        "sl_live_dist": round(float(t.sl_live_dist), 4),
        "exceeds_max_sl_atr": bool(t.exceeds_max_sl_atr),
        "trigger_type": t.trigger_type,
        "zone_depth": None if t.zone_depth is None
                      else round(float(t.zone_depth), 4),
        "outcomes": {
            v: {"status": o.status,
                "exit_price": None if o.exit_price is None
                              else round(o.exit_price, 6),
                "exit_at": o.exit_at.isoformat() if o.exit_at else None,
                "gross_r": None if o.gross_r is None else round(o.gross_r, 4),
                "net_r": None if o.net_r is None else round(o.net_r, 4)}
            for v, o in t.outcomes.items()},
    }


def _run_one(task) -> tuple[int, bool, list[Trade], float]:
    """Воркер: один конфиг (swing_window, strict) в отдельном процессе."""
    data, sw, strict = task
    t0 = time.time()
    trades = run_config(data, sw, strict)
    return sw, strict, trades, round(time.time() - t0, 1)


def main() -> int:
    data = load_symbols()
    if not data:
        print("FATAL: no 15m parquet data in ohlcv_cache/")
        return 1
    print(f"Loaded symbols: {len(data)}")
    params = cost_params_from_config(config, funding_model="continuous")

    all_trades: list[Trade] = []
    tasks = [(data, sw, strict) for sw, strict in RUN_CONFIGS]
    if len(tasks) > 1 and os.environ.get("DR_SERIAL") != "1":
        print(f"Running {len(tasks)} configs in parallel "
              f"(DR_SERIAL=1 to disable)")
        with ProcessPoolExecutor(max_workers=len(tasks)) as ex:
            results = list(ex.map(_run_one, tasks))
    else:
        results = []
        for task in tasks:
            print(f"Running config swing_window={task[1]} "
                  f"strict={task[2]} ...")
            results.append(_run_one(task))
    for sw, strict, cfg_trades, secs in results:
        print(f"  config swing_window={sw} strict={strict}: "
              f"trades={len(cfg_trades)} ({secs}s)")
        for t in cfg_trades:
            compute_r(t, params)
        all_trades.extend(cfg_trades)

    report_md, meta = build_report(all_trades)
    meta.update({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_configs": [list(c) for c in RUN_CONFIGS],
        "main_config": list(MAIN_CONFIG),
        "horizon_1h_bars": HORIZON_1H,
        "ltf_timeout_bars": LTF_TIMEOUT_BARS,
        "symbols": sorted(data.keys()),
        "cost_params": {"fee_rate": params.fee_rate,
                        "slippage_rate": params.slippage_rate,
                        "funding_rate_8h": params.funding_rate_8h,
                        "funding_model": params.funding_model},
    })

    header = (
        "# H-001 — Dealing Range replay (read-only)\n\n"
        f"- generated: {meta['generated_at']}\n"
        f"- configs: {meta['run_configs']} (main = {meta['main_config']})\n"
        f"- symbols: {len(data)}, trades total: {len(all_trades)}\n"
        f"- horizon: {HORIZON_1H} x 1h bars (7d), SL priority in-bar\n"
        "- costs: execution/costs.py (cost_params_from_config → "
        "position_costs, funding continuous)\n"
    )
    full_md = header + report_md
    print()
    print(full_md)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    md_path = REPORT_DIR / f"H-001_measure_{stamp}.md"
    json_path = REPORT_DIR / "H-001_measure.json"
    md_path.write_text(full_md, encoding="utf-8")
    json_path.write_text(
        json.dumps({**meta, "trades": [trade_to_dict(t)
                                       for t in all_trades]},
                   ensure_ascii=False, indent=1, default=_json_default),
        encoding="utf-8")
    print(f"\nSaved: {md_path}")
    print(f"Saved: {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



