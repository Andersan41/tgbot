"""Раздел 3.1 ТЗ: слоты UTC, качество данных, закрытие старших корзин,
detect_time_gaps, прогрев ATR. Только чистые функции и неизменяемые записи.

Корзины собираются непосредственно из слотов 15m (не из отфильтрованных
дней). Никакого I/O, системных часов и глобального config.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Iterable, Optional

from .contracts import (
    EXPECTED_15M, TF, RangeZoneConfig, as_utc, duration, floor_15m_utc,
)

__all__ = [
    "bucket_start", "bucket_end", "slot_grid", "expected_slots",
    "advance_missing_run", "htf_quality", "classify_bucket",
    "detect_time_gaps", "TimeGapsState", "BucketClose", "Slot15",
    "true_range", "next_atr", "WilderATR",
]

_SLOTTED = (TF.M15, TF.H1, TF.H4, TF.D1, TF.W1)
_GAP_TF = (TF.D1, TF.W1)


# ------------------------------------------------------------- слоты и корзины


def bucket_start(t: datetime, tf: TF) -> datetime:
    """Начало календарной корзины UTC, содержащей момент t (открытие)."""
    tf = TF(tf)
    t = as_utc(t)
    if tf is TF.M15:
        return t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)
    if tf is TF.H1:
        return t.replace(minute=0, second=0, microsecond=0)
    if tf is TF.H4:
        return t.replace(hour=(t.hour // 4) * 4, minute=0, second=0,
                         microsecond=0)
    if tf is TF.D1:
        return t.replace(hour=0, minute=0, second=0, microsecond=0)
    # W1 — понедельник 00:00 UTC
    day = t.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def bucket_end(start: datetime, tf: TF) -> datetime:
    """Номинальное время закрытия корзины: start + duration(tf)."""
    return as_utc(start) + duration(tf)


def expected_slots(tf: TF) -> int:
    return EXPECTED_15M[TF(tf)]


def slot_grid(start: datetime, tf: TF) -> list[datetime]:
    """Ожидаемая сетка открытий 15m внутри корзины [start, end)."""
    start = bucket_start(start, tf)
    end = bucket_end(start, tf)
    out, cur = [], start
    while cur < end:
        out.append(cur)
        cur += timedelta(minutes=15)
    return out


def detect_time_gaps(slot_opens: Iterable[datetime], tf: TF,
                     until: datetime) -> list[tuple[datetime, datetime]]:
    """Пропущенные завершённые слоты 15m на ожидаемой сетке.

    Сетка строится от корзины, содержащей первый слот, до until
    включительно (хвост до T). Возвращает интервалы
    (первый_пропуск, конец_исключительно) в UTC.
    """
    until = floor_15m_utc(as_utc(until))
    seen = {floor_15m_utc(as_utc(t)) for t in slot_opens}
    if not seen:
        return []
    grid_start = bucket_start(min(seen), TF.M15)
    grid: list[datetime] = []
    cur = grid_start
    while cur <= until:
        grid.append(cur)
        cur += timedelta(minutes=15)
    gaps: list[tuple[datetime, datetime]] = []
    run_start: Optional[datetime] = None
    prev: Optional[datetime] = None
    for t in grid:
        if t not in seen:
            if run_start is None:
                run_start = t
        elif run_start is not None:
            gaps.append((run_start, t))
            run_start = None
        prev = t
    if run_start is not None:
        gaps.append((run_start, prev + timedelta(minutes=15)))
    return gaps


# ------------------------------------------------------- политика пропусков


def advance_missing_run(previous_run: int, slot_ok: bool,
                        cfg: RangeZoneConfig) -> tuple[int, tuple]:
    """Псевдокод раздела 3.1: рост серии пропусков и сбросы по порогу.

    Сброс соответствующего масштаба выполняется ровно один раз — при первом
    достижении порога каждой серии.
    """
    run = 0 if slot_ok else previous_run + 1
    resets = []
    if run == 1:
        resets.extend((TF.M15, TF.H1, TF.H4))
    if run == cfg.d1_gap_reset_bars_15m:
        resets.append(TF.D1)
    if run == cfg.w1_gap_reset_bars_15m:
        resets.append(TF.W1)
    return run, tuple(resets)


def htf_quality(tf: TF, present: int, closed: bool, reset_in_bucket: bool,
                cfg: RangeZoneConfig) -> str:
    """Качество корзины: FORMING / RESET / MISSING / PARTIAL / FULL.

    На торговых графиках (15m/1h/4h) допустима только полная корзина без
    разрыва. На 1d/1w — порог htf_min_completeness без округления процента.
    """
    tf = TF(tf)
    if not closed:
        return "FORMING"
    expected = EXPECTED_15M[tf]
    if type(present) is not int or not 0 <= present <= expected:
        raise ValueError("RZ_BAD_SLOT_COUNT")
    if tf not in _GAP_TF:
        if reset_in_bucket:
            return "RESET"
        if present != expected:
            return "MISSING"
        return "FULL"
    if reset_in_bucket:
        return "RESET"
    if D(present) < D(expected) * cfg.htf_min_completeness:
        return "MISSING"
    return "FULL" if present == expected else "PARTIAL"


def classify_bucket(tf: TF, present: int, closed: bool,
                    reset_in_bucket: bool, cfg: RangeZoneConfig) -> str:
    """classify_with_reset_priority: приоритет у сброса."""
    return htf_quality(tf, present, closed, reset_in_bucket, cfg)


# --------------------------------------------------------------- ATR (Уайлер)


def true_range(h: D, l: D, previous_accepted_close: Optional[D]) -> D:
    if previous_accepted_close is None:
        return h - l
    return max(h - l, abs(h - previous_accepted_close),
               abs(l - previous_accepted_close))


def next_atr(old_atr: Optional[D], tr: D, n: int) -> D:
    """Рекуррентный ATR Уайлдера: ((n-1)*old + tr)/n."""
    if old_atr is None:
        raise ValueError("RZ_ATR_WARMUP")
    return ((n - 1) * old_atr + tr) / n


@dataclass
class WilderATR:
    """Прогрев ATR: первое значение — среднее atr_len ТР с известным
    предыдущим закрытием. До прогрева value=None (константа не
    подставляется). Флаг частичного происхождения не стирается одной
    полной свечой."""

    n: int = 14
    value: Optional[D] = None
    _trs: list = field(default_factory=list)
    from_partial: bool = False

    def seed(self, trs: Iterable[D]) -> Optional[D]:
        trs = list(trs)
        if len(trs) >= self.n:
            self.value = sum(trs[-self.n:], D(0)) / self.n
        return self.value

    def push(self, tr: D, from_partial: bool = False) -> Optional[D]:
        if from_partial:
            self.from_partial = True
        if self.value is None:
            self._trs.append(tr)
            if len(self._trs) >= self.n:
                self.value = sum(self._trs[-self.n:], D(0)) / self.n
            return self.value
        self.value = next_atr(self.value, tr, self.n)
        return self.value


# ------------------------------------------------------------ состояние ряда


@dataclass(frozen=True)
class Slot15:
    """Один завершённый слот 15m. v=None — объём неизвестен (не ноль)."""
    open_ts: datetime
    o: D
    h: D
    l: D
    c: D
    v: Optional[D] = None

    def __post_init__(self) -> None:
        t = floor_15m_utc(as_utc(self.open_ts))
        object.__setattr__(self, "open_ts", t)
        for name in ("o", "h", "l", "c"):
            val = getattr(self, name)
            if not isinstance(val, D) or not val.is_finite() or val <= 0:
                raise ValueError("RZ_BAD_PRICE")
        if not (self.l <= min(self.o, self.c) <= max(self.o, self.c) <= self.h):
            raise ValueError("RZ_BAD_PRICE_ORDER")
        if self.v is not None:
            if (not isinstance(self.v, D) or not self.v.is_finite()
                    or self.v < 0):
                raise ValueError("RZ_BAD_VOLUME")


@dataclass(frozen=True)
class BucketClose:
    """Итог закрытой корзины одного ТФ (неизменяемый)."""
    tf: TF
    start: datetime
    end: datetime
    present: int
    quality: str            # FULL / PARTIAL / MISSING / RESET
    reset_in_bucket: bool
    first_seen_open_utc: Optional[datetime]
    last_seen_open_utc: Optional[datetime]
    gap_count: int = 0
    gap_runs: tuple = ()


@dataclass
class TimeGapsState:
    """Состояние одной серии 15m (на инструмент). Не разделяется между
    инструментами. Ведёт непрерывную серию пропусков и накопление корзин."""

    cfg: RangeZoneConfig
    run: int = 0
    present_slots: dict = field(default_factory=dict)   # key -> set(open_ts)
    missing_slots: dict = field(default_factory=dict)   # key -> set(open_ts)
    bucket_first: dict = field(default_factory=dict)
    bucket_last: dict = field(default_factory=dict)
    bucket_reset: dict = field(default_factory=dict)

    @staticmethod
    def _key(tf: TF, start: datetime) -> tuple:
        return (tf, start)

    def on_slot(self, T: datetime, slot: Optional[Slot15]) -> tuple:
        """Один вызов на границу 15m. slot=None — слот потерян.

        Возвращает (run, resets, closed_buckets). Пропуск последней 15m не
        отменяет календарное закрытие дня/недели: корзина закрывается по
        границе start+duration <= T независимо от наличия слота.
        """
        T = floor_15m_utc(as_utc(T))
        slot_ok = slot is not None
        if slot_ok:
            if slot.open_ts + timedelta(minutes=15) != T:
                raise ValueError("RZ_SLOT_TIME")

        self.run, resets = advance_missing_run(self.run, slot_ok, self.cfg)

        if slot_ok:
            anchor = slot.open_ts
        else:
            anchor = T - timedelta(minutes=15)

        # Накопление слота во всех корзинах, содержащих его открытие.
        for tf in _SLOTTED:
            key = self._key(tf, bucket_start(anchor, tf))
            bucket = (self.present_slots if slot_ok
                      else self.missing_slots)
            bucket.setdefault(key, set()).add(anchor)
            if slot_ok:
                if key not in self.bucket_first:
                    self.bucket_first[key] = anchor
                self.bucket_last[key] = anchor

        # Сбросы пороговых серий — ко всей затронутой корзине.
        for tf in resets:
            key = self._key(tf, bucket_start(anchor, tf))
            self.bucket_reset[key] = True

        # Закрытие корзин: старшие первыми, пока start+duration <= T.
        closed_now: list = []
        for tf in (TF.W1, TF.D1, TF.H4, TF.H1, TF.M15):
            keys = sorted(set(k for k in self.present_slots if k[0] == tf)
                          | set(k for k in self.missing_slots if k[0] == tf))
            for key in keys:
                start = key[1]
                if bucket_end(start, tf) > T:
                    continue
                present = len(self.present_slots.get(key, ()))
                reset = bool(self.bucket_reset.pop(key, False))
                self.missing_slots.pop(key, None)
                quality = classify_bucket(tf, present, True, reset, self.cfg)
                gap_runs: tuple = ()
                gap_count = 0
                if tf in _GAP_TF:
                    grid = set(slot_grid(start, tf))
                    absent = sorted(grid - self.present_slots.get(key, set()))
                    gap_count = len(absent)
                    gap_runs = _runs(absent)
                bc = BucketClose(
                    tf=tf, start=start, end=bucket_end(start, tf),
                    present=present, quality=quality,
                    reset_in_bucket=reset,
                    first_seen_open_utc=self.bucket_first.get(key),
                    last_seen_open_utc=self.bucket_last.get(key),
                    gap_count=gap_count, gap_runs=gap_runs,
                )
                self.present_slots.pop(key, None)
                self.bucket_first.pop(key, None)
                self.bucket_last.pop(key, None)
                closed_now.append(bc)
        return self.run, tuple(resets), tuple(closed_now)


def _runs(slots: list) -> tuple:
    """Непрерывные серии пропусков (открытия) -> кортеж интервалов."""
    if not slots:
        return ()
    out, start, prev = [], slots[0], slots[0]
    step = timedelta(minutes=15)
    for s in slots[1:]:
        if s == prev + step:
            prev = s
        else:
            out.append((start, prev + step))
            start = prev = s
    out.append((start, prev + step))
    return tuple(out)


def warm_atr(cfg: RangeZoneConfig,
             bars: Iterable[tuple]) -> Optional[D]:
    """Прогрев ATR на принятых барах (h, l, close) с известным предыдущим
    закрытием. До atr_len ТР возвращает None."""
    atr = WilderATR(n=cfg.atr_len)
    prev_close: Optional[D] = None
    for h, l, c in bars:
        if prev_close is None:
            prev_close = c
            continue
        atr.push(true_range(h, l, prev_close))
        prev_close = c
    return atr.value
