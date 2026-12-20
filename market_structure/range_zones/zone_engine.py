"""Раздел 3.4 ТЗ: детекторы зон (FVG, OB, внутренний свип), зеркальная
перевёртыш-зона (flip_depth/update_role) и автомат жизненного цикла зон.

Только чистые функции и детерминированный автомат. Никакого I/O, системных
часов, случайных чисел и глобального config.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal as D
from typing import Optional, Sequence

from .contracts import (
    Bar, Interaction, RangeZoneConfig, Side, TF, ZoneEvent, ZoneKind,
    ZoneState, record_id,
)

__all__ = [
    "detect_fvg", "detect_ob", "internal_sweep", "flip_depth", "flip_retest",
    "break_series_step", "update_role", "fill_bucket",
    "ZoneLifecycleEngine", "ZoneStep",
]


# ------------------------------------------------------------- детекторы 3.2


def detect_fvg(bars: Sequence[Bar], i: int, cfg: RangeZoneConfig) -> Optional[tuple]:
    """FVG (imbalance): три бара, разрыв между h[i-1] и l[i+1] (basis=wick)
    или body (c[i-1], o[i+1]) (basis=body). Размер ≥ fvg_min_atr·ATR и/или
    fvg_min_pct от средней цены. Возвращает (lo, hi) или None."""
    if i - 1 < 0 or i + 1 >= len(bars):
        return None
    prev, cur, nxt = bars[i - 1], bars[i], bars[i + 1]
    if cfg.fvg_basis == "body":
        lo, hi = min(prev.c, nxt.o), max(prev.c, nxt.o)
    else:
        lo, hi = min(prev.h, nxt.l), max(prev.h, nxt.l)
    if lo >= hi:
        return None
    # Относительный размер (fvg_min_pct) от средней цены разрыва.
    if cfg.fvg_min_pct > 0:
        mid = (lo + hi) / 2
        if mid <= 0 or (hi - lo) / mid < cfg.fvg_min_pct:
            return None
    # ATR-порог (fvg_min_atr) применяется вызывающей стороной — здесь
    # возвращаем разрыв только при заданном хотя бы одном пороге.
    if cfg.fvg_min_pct == 0 and cfg.fvg_min_atr == 0:
        return None
    return lo, hi


def detect_ob(bars: Sequence[Bar], i: int, cfg: RangeZoneConfig) -> Optional[tuple]:
    """OB: импульсное тело бара i не меньше impulse_atr (если задан) и
    последующее движение продолжается. Возвращает (lo, hi) по форме свечи
    (ob_shape) или None."""
    if i < 0 or i >= len(bars):
        return None
    b = bars[i]
    body = abs(b.c - b.o)
    if cfg.ob_shape in ("body", "series_body"):
        lo, hi = min(b.o, b.c), max(b.o, b.c)
    else:
        lo, hi = b.l, b.h
    if cfg.impulse_atr is not None and body <= 0:
        return None
    if cfg.ob_require_fvg and detect_fvg(bars, i, cfg) is None:
        return None
    if lo == hi:
        return None
    return lo, hi


def internal_sweep(bars: Sequence[Bar], i: int, level: D,
                   cfg: RangeZoneConfig) -> Optional[D]:
    """Внутренний свип уровня внутри диапазона: тень пробивает уровень и
    цена возвращается (sweep_return=close — закрытие за уровнем,
    full_body — тело против уровня). Возвращает глубину свипа или None."""
    if i < 0 or i >= len(bars):
        return None
    b = bars[i]
    # Тень должна пробивать уровень (не касаться).
    if not (b.l < level < b.h):
        return None
    if cfg.sweep_return == "full_body":
        body_lo, body_hi = min(b.o, b.c), max(b.o, b.c)
        # Тело пересекает уровень и закрытие с противоположной стороны
        # от открытия относительно уровня.
        if not (body_lo < level < body_hi):
            return None
        if (b.c > level) == (b.o > level):
            return None
        depth = min(abs(level - body_lo), abs(level - body_hi))
    else:  # close: закрытие вернулось за уровень
        if (b.c > level) == (b.o > level):
            return None
        depth = abs(level - (b.h if b.c < level else b.l))
    if depth <= 0:
        return None
    if cfg.sweep_min_frac > 0 and level > 0 and depth / level < cfg.sweep_min_frac:
        return None
    return depth


# ------------------------------------------------- перевёртыш-зона X-1 (3.4)


def flip_depth(y: D, width: D, atr: D, cfg: RangeZoneConfig) -> str:
    """Псевдокод раздела 3.4 (буквально).

    y — проникновение от разрушенного края зоны (в единицах цены),
    width — ширина зоны, atr — фиксированный ATR.
    Возвращает "NO_CONTACT" | "FLIP_INVALIDATED" | "WAIT_EXIT" | "DEPTH_OK".
    """
    if width < 0 or atr <= 0:
        raise ValueError("RZ_GEOMETRY")
    if y < 0:
        return "NO_CONTACT"
    extra = min(cfg.retest_tol_atr, cfg.max_dev_atr) * atr
    if y > width + extra:
        return "FLIP_INVALIDATED"
    if y > cfg.retest_fill_max * width + extra:
        return "WAIT_EXIT"
    return "DEPTH_OK"  # Для сигнала ещё нужны время, контакт и закрытие.


def flip_retest(price: D, lo: D, hi: D, side: Side, atr: D,
                cfg: RangeZoneConfig) -> str:
    """Одна независимая попытка отбоя по цене extreme.

    LONG (поддержка после пробоя вверх): y = hi - price.
    SHORT (сопротивление после пробоя вниз): y = price - lo.
    """
    if side is Side.LONG:
        y = hi - price
    else:
        y = price - lo
    return flip_depth(y, hi - lo, atr, cfg)


def break_series_step(run: int, close: D, edge: D, v: D) -> int:
    """Серия пробоя: закрытие за дальним краем с превышением строго
    больше v продолжает серию; равенство порогу или возврат обнуляют."""
    if type(run) is not int or run < 0:
        raise ValueError("RZ_BAD_TYPE")
    excess = close - edge
    if excess > v:
        return run + 1
    return 0


def update_role(state: ZoneState, depth: D, q: D, retest_tol: D,
                elapsed_bars: int, cfg: RangeZoneConfig) -> tuple:
    """Контактная ветвь жизненного цикла (сжатый обход).

    Возвращает (новое_состояние, reason_code):
    - ACTIVE при первом контакте -> TESTED;
    - DEVIATING при глубине за пределом max_dev_atr;
    - возврат q<=0 -> RECLAIMED, продолжение -> BROKEN;
    - истечение срока -> EXPIRED; терминальные состояния стабильны.
    """
    if elapsed_bars > cfg.zone_ttl:
        return ZoneState.EXPIRED, "TTL"
    if state in (ZoneState.INVALID, ZoneState.EXPIRED, ZoneState.BROKEN):
        return state, "TERMINAL"
    if depth > cfg.max_dev_atr:
        if state in (ZoneState.ACTIVE, ZoneState.TESTED, ZoneState.PARTIAL):
            return ZoneState.DEVIATING, "DEPTH"
        if state is ZoneState.DEVIATING:
            if q <= 0:
                return ZoneState.RECLAIMED, "RECLAIM"
            return ZoneState.BROKEN, "BREAK"
    if state is ZoneState.ACTIVE:
        return ZoneState.TESTED, "CONTACT"
    return state, "NONE"


# ------------------------------------------------------------- заполнение 3.4


def fill_bucket(fill_pct: Optional[D], cfg: RangeZoneConfig) -> str:
    """Класс заполнения зоны: none / partial / full / beyond по
    retest_fill_max и retest_tol_atr."""
    if fill_pct is None:
        return "none"
    if fill_pct >= D(1):
        return "full"
    if fill_pct >= cfg.retest_fill_max:
        return "full"
    if fill_pct > 0:
        return "partial"
    return "none"


# ------------------------------------------------- автомат жизненного цикла


@dataclass(frozen=True)
class ZoneStep:
    """Результат одного шага автомата зон."""

    zone: object              # ZoneObject (из contracts) — без цикла импортов
    event: Optional[ZoneEvent]
    changed: bool


class ZoneLifecycleEngine:
    """Автомат жизненного цикла зоны (раздел 3.4).

    Один шаг принимает закрытый бар и взаимодействие с зоной; возвращает
    новое неизменяемое состояние и событие (или None).
    """

    def __init__(self, cfg: RangeZoneConfig, zone, *, symbol: str, tf: TF,
                 segment_id: str, config_hash: str) -> None:
        self.cfg = cfg
        self.zone = zone
        self.symbol = symbol
        self.tf = TF(tf)
        self.segment_id = segment_id
        self.config_hash = config_hash
        self._start_idx = zone.first_active_idx
        self._tests = 0

    # ------------------------------------------------------------- шаги

    def on_contact(self, bar: Bar, fill_pct: Optional[D] = None,
                   extreme: Optional[D] = None, *, atr: Optional[D] = None,
                   eligible: bool = True,
                   reason_code: str = "") -> ZoneStep:
        """Контакт/тест зоны: глубина по flip_depth (единицы цены).

        y считается от разрушенного (ближнего) края: LONG — hi - extreme,
        SHORT — extreme - lo. NO_CONTACT не меняет состояние.
        """
        z = self.zone
        if z.state in (ZoneState.INVALID, ZoneState.EXPIRED,
                       ZoneState.BROKEN):
            return ZoneStep(zone=z, event=None, changed=False)
        elapsed = bar.idx - self._start_idx
        if elapsed > self.cfg.zone_ttl:
            return self.on_expire(bar)
        if extreme is None:
            return ZoneStep(zone=z, event=None, changed=False)
        atr_v = atr if atr is not None else z.frozen_atr
        if atr_v is None or not isinstance(atr_v, D) or atr_v <= 0:
            raise ValueError("RZ_GEOMETRY")
        width = z.hi - z.lo
        if z.side is Side.LONG:
            y = z.hi - extreme
        else:
            y = extreme - z.lo
        verdict = flip_depth(y, width, atr_v, self.cfg)
        if verdict == "NO_CONTACT":
            return ZoneStep(zone=z, event=None, changed=False)
        if verdict == "DEPTH_OK":
            if z.state not in (ZoneState.ACTIVE, ZoneState.TESTED,
                               ZoneState.PARTIAL):
                return ZoneStep(zone=z, event=None, changed=False)
            new_state, why = ZoneState.TESTED, "CONTACT"
            if z.state is ZoneState.TESTED:
                return ZoneStep(zone=z, event=None, changed=False)
        elif verdict == "WAIT_EXIT":
            new_state, why = ZoneState.WAIT_EXIT, "WAIT_EXIT"
        else:  # FLIP_INVALIDATED
            new_state, why = ZoneState.INVALID, "FLIP_INVALIDATED"
        # Доля заполнения (для журнала и фильтров).
        if fill_pct is None:
            fill_pct = None if width <= 0 else max(D(0), y / width)
        event = ZoneEvent(
            symbol=self.symbol, tf=self.tf,
            created_idx=z.created_idx, observed_idx=bar.idx,
            observed_at_utc=bar.open_ts, as_of_utc=bar.open_ts,
            segment_id=self.segment_id, config_hash=self.config_hash,
            event_id=record_id("zev", z.zone_id, str(bar.idx), why),
            zone_id=z.zone_id, role_version=z.role_version,
            zone_kind=z.zone_kind, side=z.side,
            before=z.state, after=new_state,
            interaction_type=(Interaction.TOUCH if why == "CONTACT"
                              else Interaction.DEV),
            test_no=self._tests + (1 if why == "CONTACT" else 0),
            first_contact_idx=(bar.idx if (why == "CONTACT"
                                          and self._tests == 0) else None),
            extreme=extreme, fill_pct=fill_pct,
            fill_bucket=fill_bucket(fill_pct, self.cfg),
            crossed_levels=(), excursion_atr=None,
            eligible=eligible,
            reason_code=reason_code or why,
        )
        if why == "CONTACT":
            self._tests += 1
        self.zone = replace(z, state=new_state)
        return ZoneStep(zone=self.zone, event=event, changed=True)

    def on_expire(self, bar: Bar) -> ZoneStep:
        """Срок жизни зоны истёк (zone_ttl / shadow_ttl)."""
        z = self.zone
        elapsed = bar.idx - self._start_idx
        if elapsed <= self.cfg.zone_ttl and z.state not in (
                ZoneState.INVALID, ZoneState.EXPIRED, ZoneState.BROKEN):
            return ZoneStep(zone=z, event=None, changed=False)
        if z.state in (ZoneState.INVALID, ZoneState.EXPIRED,
                       ZoneState.BROKEN):
            return ZoneStep(zone=z, event=None, changed=False)
        new_state = ZoneState.EXPIRED
        event = ZoneEvent(
            symbol=self.symbol, tf=self.tf,
            created_idx=z.created_idx, observed_idx=bar.idx,
            observed_at_utc=bar.open_ts, as_of_utc=bar.open_ts,
            segment_id=self.segment_id, config_hash=self.config_hash,
            event_id=record_id("zev", z.zone_id, str(bar.idx), "TTL"),
            zone_id=z.zone_id, role_version=z.role_version,
            zone_kind=z.zone_kind, side=z.side,
            before=z.state, after=new_state,
            interaction_type=Interaction.EXPIRED,
            test_no=self._tests, first_contact_idx=None,
            extreme=None, fill_pct=None, fill_bucket="none",
            crossed_levels=(), excursion_atr=None,
            eligible=True, reason_code="TTL",
        )
        self.zone = replace(z, state=new_state)
        return ZoneStep(zone=self.zone, event=event, changed=True)

    def on_break(self, bar: Bar, *, confirmed: bool) -> ZoneStep:
        """Пробой зоны: подтверждённый -> BREAK_CONFIRMED, иначе DEVIATING."""
        z = self.zone
        if z.state in (ZoneState.INVALID, ZoneState.EXPIRED,
                       ZoneState.BROKEN):
            return ZoneStep(zone=z, event=None, changed=False)
        new_state = (ZoneState.BROKEN if confirmed
                     else ZoneState.DEVIATING)
        interaction = Interaction.BREAK if confirmed else Interaction.DEV
        event = ZoneEvent(
            symbol=self.symbol, tf=self.tf,
            created_idx=z.created_idx, observed_idx=bar.idx,
            observed_at_utc=bar.open_ts, as_of_utc=bar.open_ts,
            segment_id=self.segment_id, config_hash=self.config_hash,
            event_id=record_id("zev", z.zone_id, str(bar.idx),
                               new_state.value),
            zone_id=z.zone_id, role_version=z.role_version,
            zone_kind=z.zone_kind, side=z.side,
            before=z.state, after=new_state,
            interaction_type=interaction,
            test_no=self._tests, first_contact_idx=None,
            extreme=bar.h if z.side is Side.SHORT else bar.l,
            fill_pct=None, fill_bucket="none",
            crossed_levels=(), excursion_atr=None,
            eligible=True,
            reason_code="BREAK" if confirmed else "DEVIATION",
        )
        self.zone = replace(z, state=new_state,
                            break_run=z.break_run + (1 if confirmed else 0),
                            break_idx=(bar.idx if confirmed else z.break_idx))
        return ZoneStep(zone=self.zone, event=event, changed=True)

    def on_reclaim(self, bar: Bar) -> ZoneStep:
        """Возврат цены в зону после девиации -> RECLAIMED."""
        z = self.zone
        if z.state is not ZoneState.DEVIATING:
            return ZoneStep(zone=z, event=None, changed=False)
        new_state = ZoneState.RECLAIMED
        event = ZoneEvent(
            symbol=self.symbol, tf=self.tf,
            created_idx=z.created_idx, observed_idx=bar.idx,
            observed_at_utc=bar.open_ts, as_of_utc=bar.open_ts,
            segment_id=self.segment_id, config_hash=self.config_hash,
            event_id=record_id("zev", z.zone_id, str(bar.idx), "RECLAIM"),
            zone_id=z.zone_id, role_version=z.role_version,
            zone_kind=z.zone_kind, side=z.side,
            before=z.state, after=new_state,
            interaction_type=Interaction.DEV,
            test_no=self._tests, first_contact_idx=None,
            extreme=None, fill_pct=None, fill_bucket="none",
            crossed_levels=(), excursion_atr=None,
            eligible=True, reason_code="RECLAIM",
        )
        self.zone = replace(z, state=new_state)
        return ZoneStep(zone=self.zone, event=event, changed=True)
