"""H-001: Dealing Range (DR) — чистый модуль (Phase 1, read-only replay).

Детерминированный state machine на закрытых барах. Никакого I/O, никаких
побочных эффектов, никакого чтения глобального ``config`` — только DataFrame
и структуры данных (Hard Constraints из neon str v3).

Интерпретации спеки, зафиксированные здесь:
  * Правило цикла (телом против подтверждённого свинга) применяется, когда
    активного DR нет (режим построения). Пока DR активен — цикл меняется
    только правилами «фитиль расширяет, тело ломает» (Expansion /
    Invalidation / Continuation BOS).
  * Наблюдаемость: свинг на candle_index известен строго с бара
    candle_index + swing_window (правило ``_find_close_break``,
    market_structure/structure.py:313); FVG/OB — с закрытия бара-триггера;
    свип — с закрытия бара свипа. Все примитивы носят observed_idx и
    используются только при observed_idx <= i → срез df[:k+1] даёт
    идентичное состояние (тест отсутствия lookahead).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Optional

import pandas as pd

from market_structure.structure import _find_swing_points

Cycle = Literal["BULLISH", "BEARISH", "FLAT"]
Side = Literal["bullish", "bearish"]

# ATR-буфер для left-side interaction: |уровень - прежний фрактал| <= 0.5*ATR.
LEFT_INTERACTION_TOL_ATR = 0.5
# ATR-кап боевого бота (strategy/invalidation.py: max_sl_atr=3.0).
MAX_SL_ATR = 3.0
# Пол боевого бота (MIN_SL_DISTANCE_PCT=1.0%, MIN_SL_ATR=1.0).
MIN_SL_DISTANCE_PCT = 1.0
MIN_SL_ATR = 1.0


# ── Примитивы ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class FVGZone:
    """3-свечной гэп. Наблюдаем с закрытия бара ``idx``."""

    idx: int
    top: float
    bottom: float
    direction: Side
    observed_idx: int


@dataclass(frozen=True)
class OBZone:
    """Последняя противоположная свеча перед импульсом, породившим FVG."""

    idx: int
    top: float
    bottom: float
    direction: Side
    observed_idx: int


@dataclass(frozen=True)
class SweepEvent:
    """Снятие свинга с возвратом тела. Наблюдаем с закрытия бара ``idx``."""

    idx: int
    level: float          # снятый уровень (цена свинга)
    extreme: float        # экстремум бара свипа (wick)
    direction: Side       # bullish = свип минимума (возврат вверх)
    swing_idx: int        # candle_index снятого свинга
    observed_idx: int


@dataclass(frozen=True)
class TriggerZone:
    """Триггер входа внутри Discount/Premium (маркируется в логе реплея)."""

    kind: Literal["OB", "FVG", "INTERNAL_SWEEP"]
    top: float
    bottom: float
    created_idx: int


@dataclass
class DRState:
    cycle: Cycle = "FLAT"
    dr_low: Optional[float] = None
    dr_high: Optional[float] = None
    eq: Optional[float] = None
    created_ts: Optional[datetime] = None
    last_updated_ts: Optional[datetime] = None
    bos_bar_idx: Optional[int] = None
    active_triggers: list[TriggerZone] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.dr_low is not None and self.dr_high is not None


# ── Чистые helper-функции (без config) ──────────────────────────────────────

def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """ATR(14) по Уайлдеру (RMA) на закрытых барах. Чистая функция df → Series."""
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def detect_fvgs(df: pd.DataFrame) -> list[FVGZone]:
    """Стандартный 3-свечной гэп; наблюдаем с закрытия бара k."""
    out: list[FVGZone] = []
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    for k in range(2, len(df)):
        if lows[k] > highs[k - 2]:
            out.append(FVGZone(k, float(lows[k]), float(highs[k - 2]), "bullish", k))
        elif highs[k] < lows[k - 2]:
            out.append(FVGZone(k, float(lows[k - 2]), float(highs[k]), "bearish", k))
    return out


def detect_order_blocks(
    df: pd.DataFrame, fvgs: list[FVGZone], lookback: int = 5
) -> list[OBZone]:
    """Последняя противоположная свеча перед импульсом, породившим FVG.

    Наблюдаем вместе с FVG (observed_idx = fvg.observed_idx).
    """
    out: list[OBZone] = []
    opens = df["open"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    seen: set[int] = set()
    for fvg in fvgs:
        if fvg.direction == "bullish":
            match = lambda j: closes[j] < opens[j]   # медвежья свеча до импульса
        else:
            match = lambda j: closes[j] > opens[j]
        for j in range(fvg.idx - 1, max(-1, fvg.idx - 1 - lookback), -1):
            if j < 0:
                break
            if match(j):
                if j not in seen:
                    seen.add(j)
                    out.append(
                        OBZone(j, float(highs[j]), float(lows[j]), fvg.direction,
                               fvg.observed_idx)
                    )
                break
    return out


def detect_sweeps(
    df: pd.DataFrame, swing_window: int = 2
) -> list[SweepEvent]:
    """Снятие подтверждённого свинга с возвратом тела (по одному на свинг).

    Свинг на c наблюдаем с c + swing_window; первый возможный бар свипа —
    c + swing_window + 1 (внутри окна свинга экстремум не пробивается).
    """
    swings = _find_swing_points(df, lookback=len(df), swing_window=swing_window)
    closes = df["close"].to_numpy(dtype=float)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    n = len(df)
    out: list[SweepEvent] = []
    for sw in swings:
        c = sw.candle_index
        start = c + swing_window + 1
        if sw.type == "low":
            for i in range(start, n):
                if lows[i] < sw.price and closes[i] > sw.price:
                    out.append(SweepEvent(i, float(sw.price), float(lows[i]),
                                          "bullish", c, i))
                    break
        else:
            for i in range(start, n):
                if highs[i] > sw.price and closes[i] < sw.price:
                    out.append(SweepEvent(i, float(sw.price), float(highs[i]),
                                          "bearish", c, i))
                    break
    out.sort(key=lambda s: s.idx)
    return out


def sl_live_floor_dist(entry_price: float, sl_raw: float, atr: float) -> float:
    """Боевой пол бота: max(структура, 1.0% цены, 1.0×ATR)."""
    return max(abs(entry_price - sl_raw),
               entry_price * MIN_SL_DISTANCE_PCT / 100.0,
               MIN_SL_ATR * atr)


def exceeds_max_sl_atr(sl_dist: float, atr: float,
                       max_sl_atr: float = MAX_SL_ATR) -> bool:
    """Боевой потолок: живой бот отклоняет sl_dist > 3.0×ATR."""
    return sl_dist > max_sl_atr * atr


# ── Движок ───────────────────────────────────────────────────────────────────

class DealingRangeEngine:
    """State machine Dealing Range на закрытых барах.

    Использование::

        eng = DealingRangeEngine(df_4h, swing_window=2, strict_left_interaction=True)
        for i in range(len(df_4h)):
            state = eng.on_bar(i)   # обрабатывает бар i (закрытие)

    Все примитивы предвычисляются с ``observed_idx`` и используются только при
    ``observed_idx <= i`` → состояние после бара k на ``df[:k+1]`` идентично
    состоянию на полном ``df`` (тест lookahead).
    """

    def __init__(
        self,
        df: pd.DataFrame,
        *,
        swing_window: int = 2,
        strict_left_interaction: bool = True,
        atr_period: int = 14,
        setup_max_age: int = 20,
        left_tol_atr: float = LEFT_INTERACTION_TOL_ATR,
    ) -> None:
        if len(df) < 5:
            raise ValueError("dealing range needs at least 5 bars")
        self.df = df
        self.swing_window = swing_window
        self.strict_left_interaction = strict_left_interaction
        self.setup_max_age = setup_max_age
        self.left_tol_atr = left_tol_atr
        self.state = DRState()

        self.atr = compute_atr(df, atr_period)
        self.fvgs = detect_fvgs(df)
        self.obs = detect_order_blocks(df, self.fvgs)
        self.sweeps = detect_sweeps(df, swing_window)
        swings = _find_swing_points(df, lookback=len(df),
                                    swing_window=swing_window)
        self._sw_highs = sorted(
            [(s.candle_index + swing_window, s.candle_index, s.price)
             for s in swings if s.type == "high"], key=lambda t: t[0])
        self._sw_lows = sorted(
            [(s.candle_index + swing_window, s.candle_index, s.price)
             for s in swings if s.type == "low"], key=lambda t: t[0])
        self._hi_ptr = 0
        self._lo_ptr = 0
        self._cur_high: tuple[int, int, float] | None = None
        self._cur_low: tuple[int, int, float] | None = None
        idx = df.index
        self._bar_delta = (idx[1] - idx[0]) if len(idx) >= 2 else timedelta(0)
        self._highs = df["high"].to_numpy(dtype=float)
        self._lows = df["low"].to_numpy(dtype=float)
        self._closes = df["close"].to_numpy(dtype=float)

    # ── наблюдаемые уровни ──────────────────────────────────────────────

    def prev_confirmed_swing_high(self, i: int) -> float | None:
        self._advance(i)
        return self._cur_high[2] if self._cur_high else None

    def prev_confirmed_swing_low(self, i: int) -> float | None:
        self._advance(i)
        return self._cur_low[2] if self._cur_low else None

    def _advance(self, i: int) -> None:
        while self._hi_ptr < len(self._sw_highs) and self._sw_highs[self._hi_ptr][0] <= i:
            self._cur_high = self._sw_highs[self._hi_ptr]
            self._hi_ptr += 1
        while self._lo_ptr < len(self._sw_lows) and self._sw_lows[self._lo_ptr][0] <= i:
            self._cur_low = self._sw_lows[self._lo_ptr]
            self._lo_ptr += 1

    def atr_at(self, i: int) -> float:
        """Последний доступный ATR на баре i (только бары <= i, без lookahead)."""
        v = self.atr.iloc[: i + 1].dropna()
        return float(v.iloc[-1]) if len(v) else 0.0

    def close_ts(self, i: int) -> datetime:
        ts = self.df.index[i]
        if hasattr(ts, "to_pydatetime"):
            ts = ts.to_pydatetime()
        return ts + self._bar_delta

    def body_break(self, i: int) -> Cycle:
        """Направление закрепления телом против подтверждённых свингов."""
        c = self._closes[i]
        hi = self.prev_confirmed_swing_high(i)
        lo = self.prev_confirmed_swing_low(i)
        if hi is not None and c > hi:
            return "BULLISH"
        if lo is not None and c < lo:
            return "BEARISH"
        return "FLAT"

    # ── main ────────────────────────────────────────────────────────────

    def on_bar(self, i: int) -> DRState:
        s = self.state
        ts = self.close_ts(i)
        c, h, l = self._closes[i], self._highs[i], self._lows[i]

        invalidated = False
        if s.active:
            if s.cycle == "BULLISH":
                if c > s.dr_high:                      # Continuation BOS
                    self._continuation(i, ts, "bullish")
                elif l < s.dr_low and c >= s.dr_low:    # Expansion (фитиль)
                    s.dr_low = l
                    s.eq = (s.dr_low + s.dr_high) / 2.0
                    s.last_updated_ts = ts
                elif c < s.dr_low:                      # Invalidation (тело)
                    self._invalidate(i, ts, "BEARISH")
                    invalidated = True
                    self._try_build(i, ts, "BEARISH")
                else:
                    pass  # обычный бар — состояние не меняется
            else:  # BEARISH
                if c < s.dr_low:                        # Continuation BOS
                    self._continuation(i, ts, "bearish")
                elif h > s.dr_high and c <= s.dr_high:  # Expansion
                    s.dr_high = h
                    s.eq = (s.dr_low + s.dr_high) / 2.0
                    s.last_updated_ts = ts
                elif c > s.dr_high:                     # Invalidation
                    self._invalidate(i, ts, "BULLISH")
                    invalidated = True
                    self._try_build(i, ts, "BULLISH")
                else:
                    pass

        if not s.active and not invalidated:
            # Режим построения: цикл — направление закрепления телом,
            # FLAT если перебития нет → торговля запрещена.
            brk = self.body_break(i)
            if brk == "FLAT":
                s.cycle = "FLAT"
                s.active_triggers = []
            else:
                s.cycle = brk
                self._try_build(i, ts, brk)

        if s.active:
            self._update_triggers(i)
        return s

    # ── построение / разрушение ─────────────────────────────────────────

    def _invalidate(self, i: int, ts: datetime, new_cycle: Cycle) -> None:
        """Тело сломало границу: старый DR уничтожается, цикл меняется.

        Новый DR строится зеркальным 4-шагом (последнее взаимодействие перед
        сломом становится якорем) — см. docstring модуля.
        """
        s = self.state
        s.cycle = new_cycle
        s.dr_low = None
        s.dr_high = None
        s.eq = None
        s.created_ts = None
        s.last_updated_ts = None
        s.bos_bar_idx = None
        s.active_triggers = []

    def _continuation(self, i: int, ts: datetime, side: Side) -> None:
        """Close за границей: новый диапазон от последнего свипа до нового экстремума."""
        s = self.state
        if side == "bullish":
            new_high = max(s.dr_high, self._highs[i])
            anchor = self._last_sweep(i, "bullish", below=new_high)
            if anchor is not None:
                s.dr_low = anchor.extreme
            s.dr_high = new_high
        else:
            new_low = min(s.dr_low, self._lows[i])
            anchor = self._last_sweep(i, "bearish", below=new_low)
            if anchor is not None:
                s.dr_high = anchor.extreme
            s.dr_low = new_low
        s.eq = (s.dr_low + s.dr_high) / 2.0
        s.bos_bar_idx = i
        s.last_updated_ts = ts

    def _last_sweep(self, i: int, direction: Side, *, below: float) -> SweepEvent | None:
        """Последний свип observed <= i, чей экстремум внутри нового диапазона."""
        best: SweepEvent | None = None
        for sw in self.sweeps:
            if sw.observed_idx > i or sw.direction != direction:
                continue
            inside = sw.extreme < below if direction == "bullish" else sw.extreme > below
            if inside:
                best = sw
        return best

    def _try_build(self, i: int, ts: datetime, direction: Cycle) -> bool:
        """4-шаг (или fallback) → активный DR. True если диапазон построен."""
        s = self.state
        side: Side = "bullish" if direction == "BULLISH" else "bearish"
        c = self._closes[i]

        # Шаг 4 (подтверждение телом) — уже проверен вызывающим кодом.
        if side == "bullish":
            sw = self.prev_confirmed_swing_high(i)
            if sw is None or not (c > sw):
                return False
        else:
            sw = self.prev_confirmed_swing_low(i)
            if sw is None or not (c < sw):
                return False

        # Шаг 1: свежий импульсный FVG нужного направления.
        fvg = None
        for z in reversed(self.fvgs):
            if z.observed_idx > i or z.idx < i - self.setup_max_age:
                continue
            if z.direction == side:
                fvg = z
                break
        if fvg is None:
            return False

        start = max(0, fvg.idx - 2)
        # Шаг 2: ребаланс — цена вернулась в зону FVG после его создания.
        rebal = False
        for j in range(fvg.idx + 1, i + 1):
            if self._lows[j] <= fvg.top and self._highs[j] >= fvg.bottom:
                rebal = True
                break
        # Шаг 3: свип локального минимума/максимума на откате.
        sweep = None
        for sw_ev in self.sweeps:
            if (sw_ev.direction == side and fvg.idx < sw_ev.idx <= i
                    and sw_ev.observed_idx <= i):
                sweep = sw_ev

        if side == "bullish":
            if rebal and sweep is not None:
                dr_low = sweep.extreme
            elif not rebal:
                dr_low = float(self._lows[start:i + 1].min())  # fallback
                sweep = None
            else:
                return False  # ребаланс без свипа — кандидата нет
            dr_high = float(self._highs[start:i + 1].max())
        else:
            if rebal and sweep is not None:
                dr_high = sweep.extreme
            elif not rebal:
                dr_high = float(self._highs[start:i + 1].max())
                sweep = None
            else:
                return False
            dr_low = float(self._lows[start:i + 1].min())

        if dr_low >= dr_high:
            return False

        # Left-Side Interaction (strict_left_interaction).
        if self.strict_left_interaction:
            tol = self.left_tol_atr * self.atr_at(i)
            extreme_side = "low" if side == "bullish" else "high"
            if not self._left_ok(dr_low if side == "bullish" else dr_high,
                                 extreme_side, fvg.idx, sweep, tol):
                return False
            if not self._left_ok(dr_high if side == "bullish" else dr_low,
                                 "high" if side == "bullish" else "low",
                                 fvg.idx, None, tol):
                return False

        s.cycle = direction
        s.dr_low = dr_low
        s.dr_high = dr_high
        s.eq = (dr_low + dr_high) / 2.0
        s.created_ts = ts
        s.last_updated_ts = ts
        s.bos_bar_idx = i
        s.active_triggers = []
        return True

    def _left_ok(self, price: float, side: str, before_idx: int,
                 sweep: SweepEvent | None, tol: float) -> bool:
        """Взаимодействие слева: снятие прежнего фрактала ИЛИ тест активного FVG."""
        anchor_idx = before_idx
        level = price
        if sweep is not None:
            # Для свипа проверяем снятый уровень (level), а не wick-экстремум:
            # «снятие предыдущего фрактала» = прежний фрактал на том же уровне.
            level = sweep.level
            anchor_idx = sweep.swing_idx
        swings = self._sw_lows if side == "low" else self._sw_highs
        for observed, candle_idx, p in swings:
            if candle_idx < anchor_idx and abs(p - level) <= tol:
                return True
        for z in self.fvgs:
            if z.observed_idx > anchor_idx:
                continue
            if z.bottom - tol <= level <= z.top + tol:
                return True
            if z.bottom - tol <= price <= z.top + tol:
                return True
        return False

    # ── триггеры ────────────────────────────────────────────────────────

    def _update_triggers(self, i: int) -> None:
        s = self.state
        out: list[TriggerZone] = []
        seen: set[tuple] = set()

        def add(kind, top, bottom, created):
            key = (kind, round(top, 8), round(bottom, 8))
            if key in seen:
                return
            seen.add(key)
            out.append(TriggerZone(kind, top, bottom, created))

        for z in self.fvgs:
            if z.observed_idx > i or self._fvg_filled(z, i):
                continue
            created = z.observed_idx
            if s.cycle == "BULLISH":
                if s.dr_low <= z.top < s.eq:
                    add("FVG", z.top, z.bottom, created)
            else:
                if s.eq < z.bottom <= s.dr_high:
                    add("FVG", z.top, z.bottom, created)
        for ob in self.obs:
            if ob.observed_idx > i or self._ob_dead(ob, i):
                continue
            if s.cycle == "BULLISH":
                if s.dr_low <= ob.top < s.eq:
                    add("OB", ob.top, ob.bottom, ob.observed_idx)
            else:
                if s.eq < ob.bottom <= s.dr_high:
                    add("OB", ob.top, ob.bottom, ob.observed_idx)
        for sw in self.sweeps:
            if sw.observed_idx > i or sw.observed_idx == i:
                continue  # свип текущего бара — триггером не считаем
            if self._sweep_dead(sw, i):
                continue
            if s.cycle == "BULLISH" and s.dr_low <= sw.level < s.eq:
                add("INTERNAL_SWEEP", sw.level, sw.level, sw.observed_idx)
            elif s.cycle == "BEARISH" and s.eq < sw.level <= s.dr_high:
                add("INTERNAL_SWEEP", sw.level, sw.level, sw.observed_idx)
        s.active_triggers = out

    def _fvg_filled(self, z: FVGZone, i: int) -> bool:
        seg_lows = self._lows[z.idx + 1:i + 1]
        seg_highs = self._highs[z.idx + 1:i + 1]
        if z.direction == "bullish":
            return len(seg_lows) > 0 and float(seg_lows.min()) <= z.bottom
        return len(seg_highs) > 0 and float(seg_highs.max()) >= z.top

    def _ob_dead(self, ob: OBZone, i: int) -> bool:
        closes = self._closes[ob.idx + 1:i + 1]
        if len(closes) == 0:
            return False
        if ob.direction == "bullish":
            return float(closes.min()) < ob.bottom
        return float(closes.max()) > ob.top

    def _sweep_dead(self, sw: SweepEvent, i: int) -> bool:
        closes = self._closes[sw.idx + 1:i + 1]
        if len(closes) == 0:
            return False
        if sw.direction == "bullish":
            return float(closes.min()) < sw.level
        return float(closes.max()) > sw.level

    # ── зоны входа ──────────────────────────────────────────────────────

    def can_enter(self, entry_price: float, side: Side) -> tuple[bool, str]:
        """Гейт входа: только Discount для лонга, только Premium для шорта.

        Входы на/за eq (0.5) запрещены.
        """
        s = self.state
        if not s.active:
            return False, "no_active_dr"
        if side == "bullish":
            if s.cycle != "BULLISH":
                return False, "wrong_cycle"
            if entry_price >= s.eq:
                return False, "at_or_above_eq" if entry_price == s.eq else "in_premium"
            if entry_price < s.dr_low:
                return False, "outside_range"
            return True, "ok"
        if s.cycle != "BEARISH":
            return False, "wrong_cycle"
        if entry_price <= s.eq:
            return False, "at_or_below_eq" if entry_price == s.eq else "in_discount"
        if entry_price > s.dr_high:
            return False, "outside_range"
        return True, "ok"

    def zone_depth(self, entry_price: float) -> float | None:
        """Fib-позиция входа во всём диапазоне: 0 — dr_low, 1 — dr_high.

        Глубокий Discount = 0–0.25, верхняя часть Discount = 0.25–0.5;
        зеркально для Premium (0.75–1.0 / 0.5–0.75).
        """
        s = self.state
        if not s.active or s.dr_high == s.dr_low:
            return None
        span = s.dr_high - s.dr_low
        return (entry_price - s.dr_low) / span

