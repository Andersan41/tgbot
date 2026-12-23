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


def _on_grid(t: datetime) -> datetime:
    """Метка строго на сетке 15m: округление до слота запрещено (2.1 п.1)."""
    t = as_utc(t)
    if t != floor_15m_utc(t):
        raise ValueError("RZ_SLOT_TIME")
    return t


def detect_time_gaps(slot_opens: Iterable[datetime], tf: TF,
                     until: datetime) -> list[tuple[datetime, datetime]]:
    """Пропущенные завершённые слоты 15m на ожидаемой сетке.

    Единая граница open<T: учитывается сетка строго до until — слот,
    открывающийся в момент T, ещё формируется и пропуском не считается.
    Сетка начинается с первого наблюдённого слота, поэтому обрезанная
    левая граница источника не превращается в пропуски. Метки вне сетки
    отклоняются, а не округляются. Возвращает интервалы
    (первый_пропуск, конец_исключительно) в UTC.
    """
    until = _on_grid(until)
    seen = {_on_grid(t) for t in slot_opens}
    if not seen:
        return []
    grid_start = min(seen)
    grid: list[datetime] = []
    cur = grid_start
    while cur < until:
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
        t = as_utc(self.open_ts)
        # Проверка сетки до конверсии: округление метки запрещено (2.1 п.1).
        if t != floor_15m_utc(t):
            raise ValueError("RZ_SLOT_TIME")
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
    """Итог закрытой корзины одного ТФ (неизменяемый).

    Несёт полный OHLCV, а не только счётчики: O первого слота, max H,
    min L, C последнего, ненормированную сумму V (неизвестный объём даёт
    None, а не ноль), число слотов, первую и последнюю метки и качество.
    """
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
    o: Optional[D] = None
    h: Optional[D] = None
    l: Optional[D] = None
    c: Optional[D] = None
    v: Optional[D] = None


@dataclass
class TimeGapsState:
    """Состояние одной серии 15m (на инструмент). Не разделяется между
    инструментами. Ведёт непрерывную серию пропусков и накопление корзин."""

    cfg: RangeZoneConfig
    run: int = 0
    present_slots: dict = field(default_factory=dict)   # key -> set(Slot15)
    missing_slots: dict = field(default_factory=dict)   # key -> set(open_ts)
    bucket_first: dict = field(default_factory=dict)
    bucket_last: dict = field(default_factory=dict)
    bucket_reset: dict = field(default_factory=dict)
    # Начало наблюдения: слот или метка первого вызова. Корзины,
    # начавшиеся раньше, — обрезка источника, а не пропуски (2.1 п.2).
    obs_start: Optional[datetime] = None
    # Курсор T и подпись последнего слота — для идемпотентности
    # точного повтора и обнаружения конфликта (2.1 п.1).
    _last_T: Optional[datetime] = field(default=None, init=False,
                                        repr=False, compare=False)
    _last_slot: Optional[tuple] = field(default=None, init=False,
                                        repr=False, compare=False)

    @staticmethod
    def _key(tf: TF, start: datetime) -> tuple:
        return (tf, start)

    def on_slot(self, T: datetime, slot: Optional[Slot15]) -> tuple:
        """Один вызов на границу 15m. slot=None — слот потерян.

        Возвращает (run, resets, closed_buckets) — изменения этого вызова.
        Точный повтор, включая повтор пропуска, ничего не меняет и не
        порождает новых корзин; действительно изменённый повтор того же T —
        конфликт, блокирующий сегмент. Пропуск последней 15m не отменяет
        календарное закрытие дня/недели: корзина закрывается по границе
        start+duration <= T независимо от наличия слота.
        """
        # Проверка UTC, сетки и дублей до изменения состояния (2.1 п.1).
        T = _on_grid(T)
        slot_ok = slot is not None
        sig: Optional[tuple] = None
        if slot_ok:
            if slot.open_ts + timedelta(minutes=15) != T:
                raise ValueError("RZ_SLOT_TIME")
            sig = (slot.o, slot.h, slot.l, slot.c, slot.v)
        if self._last_T is not None:
            if T == self._last_T:
                if sig != self._last_slot:
                    raise ValueError("RZ_SLOT_CONFLICT")
                return (self.run, (), ())
            if T < self._last_T:
                raise ValueError("RZ_TIME_ORDER")
            # A02: после старта шаг строго 15 минут либо точная
            # идемпотентная доставка; пропуск передаётся явно (slot=None),
            # скачок останавливает обработку до изменения состояния.
            if T != self._last_T + timedelta(minutes=15):
                raise ValueError("RZ_SLOT_JUMP")
        self._last_T, self._last_slot = T, sig

        anchor = slot.open_ts if slot_ok else T - timedelta(minutes=15)
        if self.obs_start is None:
            self.obs_start = anchor

        self.run, resets = advance_missing_run(self.run, slot_ok, self.cfg)

        # Накопление слота во всех корзинах, содержащих его открытие.
        for tf in _SLOTTED:
            key = self._key(tf, bucket_start(anchor, tf))
            if slot_ok:
                self.present_slots.setdefault(key, set()).add(slot)
                if key not in self.bucket_first:
                    self.bucket_first[key] = anchor
                self.bucket_last[key] = anchor
            else:
                self.missing_slots.setdefault(key, set()).add(anchor)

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
                slots = sorted(self.present_slots.get(key, ()),
                               key=lambda s: s.open_ts)
                reset = bool(self.bucket_reset.pop(key, False))
                self.missing_slots.pop(key, None)
                first_seen = self.bucket_first.get(key)
                last_seen = self.bucket_last.get(key)
                self.present_slots.pop(key, None)
                self.bucket_first.pop(key, None)
                self.bucket_last.pop(key, None)
                # Обрезанная левая граница источника не создаёт
                # искусственной корзины (2.1 п.2).
                if self.obs_start is not None and start < self.obs_start:
                    continue
                present = len(slots)
                quality = classify_bucket(tf, present, True, reset, self.cfg)
                gap_runs: tuple = ()
                gap_count = 0
                if tf in _GAP_TF:
                    grid = set(slot_grid(start, tf))
                    absent = sorted(grid - {s.open_ts for s in slots})
                    gap_count = len(absent)
                    gap_runs = _runs(absent)
                if slots:
                    o = slots[0].o
                    hi = max(s.h for s in slots)
                    lo = min(s.l for s in slots)
                    c = slots[-1].c
                    # Сумма без масштабирования; неизвестный объём любой
                    # свечи делает сумму неизвестной, а не нулём.
                    v = (sum((s.v for s in slots), D(0))
                         if all(s.v is not None for s in slots) else None)
                else:
                    o = hi = lo = c = v = None
                bc = BucketClose(
                    tf=tf, start=start, end=bucket_end(start, tf),
                    present=present, quality=quality,
                    reset_in_bucket=reset,
                    first_seen_open_utc=first_seen,
                    last_seen_open_utc=last_seen,
                    gap_count=gap_count, gap_runs=gap_runs,
                    o=o, h=hi, l=lo, c=c, v=v,
                )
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
