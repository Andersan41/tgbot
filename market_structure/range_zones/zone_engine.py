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
    ZoneState, duration, record_id,
)

__all__ = [
    "detect_fvg", "detect_ob", "internal_sweep", "flip_depth", "flip_retest",
    "break_series_step", "update_role", "fill_bucket",
    "ZoneLifecycleEngine", "ZoneStep",
]

_ZERO = D("0")
_QUARTER = D("0.25")
_HALF = D("0.5")
_ONE = D("1")


# ------------------------------------------------------------- детекторы 3.2

def _body(b: Bar) -> tuple:
    return min(b.o, b.c), max(b.o, b.c)


def _fvg_zone(prev: Bar, cur: Bar, nxt: Bar,
              basis: str) -> Optional[tuple]:
    """Знаковый зазор тройки (prev, cur, nxt): (lo, hi, dir) или None.

    Перекрытие и равенство краёв — не зазор (никакой сортировки двух цен).
    dir: +1 — бычий зазор (L[k] > H[k−2]), −1 — медвежий (H[k] < L[k−2])."""
    if basis == "body":
        p_lo, p_hi = _body(prev)
        n_lo, n_hi = _body(nxt)
    else:
        p_lo, p_hi, n_lo, n_hi = prev.l, prev.h, nxt.l, nxt.h
    if n_lo > p_hi:
        return p_hi, n_lo, 1
    if n_hi < p_lo:
        return n_hi, p_lo, -1
    return None


def _swing_low(vals: Sequence[D], p: int, l: int, r: int,
               rightmost: bool) -> bool:
    if p - l < 0 or p + r >= len(vals):
        return False
    me = vals[p]
    for x in vals[p - l:p]:
        if (x < me) if rightmost else (x <= me):
            return False
    for x in vals[p + 1:p + r + 1]:
        if me >= x:
            return False
    return True


def _swing_high(vals: Sequence[D], p: int, l: int, r: int,
                rightmost: bool) -> bool:
    if p - l < 0 or p + r >= len(vals):
        return False
    me = vals[p]
    for x in vals[p - l:p]:
        if (x > me) if rightmost else (x >= me):
            return False
    for x in vals[p + 1:p + r + 1]:
        if me <= x:
            return False
    return True


def _counter_bos(bars: Sequence[Bar], k: int, up: bool,
                 cfg: RangeZoneConfig, atr: Optional[D]) -> bool:
    """Встречный BOS на баре k (A08): для бычьего выхода — медвежий
    пробой последнего подтверждённого свинг-минимума закрытием, для
    медвежьего — зеркальный пробой максимума."""
    l, r = cfg.fractal_lr
    rightmost = cfg.equal_pivot == "rightmost"
    buf = cfg.bos_buf_atr * atr if (atr is not None and atr > 0) \
        else D("0")
    c = bars[k].c
    if up:
        vals = [b.l for b in bars]
        for p in range(k - r - 1, l - 1, -1):
            if _swing_low(vals, p, l, r, rightmost):
                return c < vals[p] - buf
        return False
    vals = [b.h for b in bars]
    for p in range(k - r - 1, l - 1, -1):
        if _swing_high(vals, p, l, r, rightmost):
            return c > vals[p] + buf
    return False


def detect_fvg(bars: Sequence[Bar], i: int, cfg: RangeZoneConfig,
               atr: Optional[D] = None,
               atr_impulse: Optional[D] = None) -> Optional[tuple]:
    """FVG: непрерывная тройка (i−1, i, i+1), i — средняя свеча (m=k−1).

    Зазор знаковый: бычий `L[k]>H[k−2]` зона `[H[k−2],L[k]]`, медвежий
    `H[k]<L[k−2]`. В режиме тела L/H заменяются на BL/BH. Ширина не
    меньше `max(τ, fvg_min_atr·ATR[k−1], fvg_min_pct·|C[k−1]|)`; при
    нулевых порогах проходит настоящий зазор (≥ тика). При включённом
    `impulse_atr` средняя свеча m=k−1 должна быть направленной и не
    меньше `impulse_atr·ATR[k−2]`. `atr` — ATR[k−1] (ширина),
    `atr_impulse` — ATR[k−2] (импульс средней свечи) — разные моменты.
    Возвращает `(lo, hi, side, (prev.idx, cur.idx, nxt.idx))`."""
    if i - 1 < 0 or i + 1 >= len(bars):
        return None
    prev, cur, nxt = bars[i - 1], bars[i], bars[i + 1]
    if prev.idx + 1 != cur.idx or cur.idx + 1 != nxt.idx:
        return None                      # только непрерывная тройка
    zone = _fvg_zone(prev, cur, nxt, cfg.fvg_basis)
    if zone is None:
        return None                      # перекрытие/равенство — не FVG
    lo, hi, dirn = zone
    # Ширина: тик, порог ATR[k−1] и доля C[k−1] (средней свечи, A08).
    need = cfg.tick_size
    if cfg.fvg_min_atr > 0:
        if atr is None or atr <= 0:
            return None
        need = max(need, cfg.fvg_min_atr * atr)
    if cfg.fvg_min_pct > 0:
        need = max(need, cfg.fvg_min_pct * abs(cur.c))
    if hi - lo < need:
        return None
    # Импульс средней свечи m=k−1: знак и величина по ATR[k−2].
    if cfg.impulse_atr is not None:
        if atr_impulse is None or atr_impulse <= 0:
            return None
        signed = (cur.c - cur.o) * dirn
        if signed <= 0 or signed < cfg.impulse_atr * atr_impulse:
            return None
    side = Side.LONG if dirn > 0 else Side.SHORT
    return lo, hi, side, (prev.idx, cur.idx, nxt.idx)


def detect_ob(bars: Sequence[Bar], m: int, cfg: RangeZoneConfig,
              atr: Optional[D] = None) -> Optional[tuple]:
    """OB перед первым направленным выходом m (3.2/A08).

    Блок — последняя встречная свеча (full_candle/body) или непрерывная
    серия минимум из двух подряд идущих встречных свечей до смены знака
    или доджи (series_wick/series_body), в пределах `leg_lookback`, без
    разрыва индексов и не дальше встречного BOS. `m` — первая свеча,
    закрывшаяся строго за блоком по направлению выхода. При
    `ob_require_fvg` нужен совпадающий по направлению зазор на тройке
    (m−1, m, m+1): видимость только по закрытию m+1 (ненулевой ATR-порог
    без положительного ATR не подтверждается). Возвращает
    `(lo, hi, side, origin_indices)`."""
    if m < 1 or m >= len(bars):
        return None
    ext = bars[m]
    if bars[m - 1].idx + 1 != ext.idx:
        return None                      # разрыв перед m
    if ext.c == ext.o:
        return None                      # доджи не задаёт направление выхода
    up = ext.c > ext.o                   # бычий выход -> блок из медвежьих
    # 1) последняя встречная свеча j < m не дальше leg_lookback; слева
    #    поиск останавливается на разрыве или встречном BOS (A08).
    j: Optional[int] = None
    used = 0
    k = m - 1
    while k >= 0 and used < cfg.leg_lookback:
        if k < m - 1 and bars[k].idx + 1 != bars[k + 1].idx:
            break                        # разрыв
        b = bars[k]
        if (b.c < b.o) if up else (b.c > b.o):
            j = k
            break
        if _counter_bos(bars, k, up, cfg, atr):
            return None                  # встречный BOS: блока нет
        k -= 1
        used += 1
    if j is None:
        return None
    # 2) блок: одиночная свеча или серия подряд идущих встречных (>= 2).
    series = cfg.ob_shape in ("series_wick", "series_body")
    block = [j]
    if series:
        k = j - 1
        used += 1
        while k >= 0 and used < cfg.leg_lookback:
            if bars[k].idx + 1 != bars[k + 1].idx:
                break                    # разрыв
            b = bars[k]
            if not ((b.c < b.o) if up else (b.c > b.o)):
                break                    # смена знака или доджи
            block.append(k)
            k -= 1
            used += 1
        if len(block) < 2:
            return None                  # серия минимум из двух
    # 3) границы блока: тень (L,H) либо тело (BL,BH).
    use_body = cfg.ob_shape in ("body", "series_body")
    if use_body:
        los = [_body(bars[x])[0] for x in block]
        his = [_body(bars[x])[1] for x in block]
    else:
        los = [bars[x].l for x in block]
        his = [bars[x].h for x in block]
    lo, hi = min(los), max(his)
    if lo >= hi:
        return None
    # 4) m — первая свеча выхода: ранее закрытия за блоком быть не должно.
    first = min(block)
    for x in range(first + 1, m):
        if (bars[x].c > hi) if up else (bars[x].c < lo):
            return None
    if up:
        if not (ext.c > hi) or not (ext.c > ext.o):
            return None
    else:
        if not (ext.c < lo) or not (ext.c < ext.o):
            return None
    # 5) импульс выхода по ATR.
    if cfg.impulse_atr is not None:
        if atr is None or atr <= 0:
            return None
        if abs(ext.c - ext.o) < cfg.impulse_atr * atr:
            return None
    # 6) обязательный FVG: видимость только на закрытии m+1.
    if cfg.ob_require_fvg:
        if m + 1 >= len(bars):
            return None
        if bars[m + 1].idx != bars[m].idx + 1:
            return None
        zone = _fvg_zone(bars[m - 1], bars[m], bars[m + 1], cfg.fvg_basis)
        if zone is None or zone[2] != (1 if up else -1):
            return None
        need = cfg.tick_size
        if cfg.fvg_min_atr > 0:
            # A08: ненулевой ATR-порог нельзя молча пропустить без ATR.
            if atr is None or atr <= 0:
                return None
            need = max(need, cfg.fvg_min_atr * atr)
        if cfg.fvg_min_pct > 0:
            need = max(need, cfg.fvg_min_pct * abs(bars[m].c))
        if zone[1] - zone[0] < need:
            return None
    side = Side.LONG if up else Side.SHORT
    origin = tuple(sorted(bars[x].idx for x in block))
    return lo, hi, side, origin


def internal_sweep(bars: Sequence[Bar], i: int, level: D,
                   cfg: RangeZoneConfig, *, width: Optional[D] = None,
                   atr: Optional[D] = None) -> Optional[D]:
    """Внутренний свип уровня: тень пробила уровень, цена вернулась.

    Возврат `close` — закрытие снова за уровнем; `full_body` — всё тело
    вернулось за уровень (BH<F при свипе сверху, BL>F снизу). Глубина —
    выход тени за уровень. Допуск ε=max(τ, sweep_min_atr·A,
    sweep_min_frac·W) считается от ширины DR (W), а не от уровня."""
    if i < 0 or i >= len(bars):
        return None
    b = bars[i]
    above = b.h > level and b.c < level      # свип сверху, возврат вниз
    below = b.l < level and b.c > level      # свип снизу, возврат вверх
    if not (above or below):
        return None
    if cfg.sweep_return == "full_body":
        blo, bhi = _body(b)
        if above and not (bhi < level):
            return None                      # всё тело под уровнем
        if below and not (blo > level):
            return None                      # всё тело над уровнем
    depth = (b.h - level) if above else (level - b.l)
    if depth <= 0:
        return None
    eps = cfg.tick_size
    if cfg.sweep_min_atr > 0:
        if atr is None or atr <= 0:
            return None
        eps = max(eps, cfg.sweep_min_atr * atr)
    if cfg.sweep_min_frac > 0:
        if width is None or width <= 0:
            return None
        eps = max(eps, cfg.sweep_min_frac * width)
    if depth < eps:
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
    Срок: последний допустимый бар first_active_idx+zone_ttl-1, то есть
    elapsed_bars == zone_ttl уже истечение (лишний бар TTL убран, A09)."""
    if elapsed_bars >= cfg.zone_ttl:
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
    """Класс глубины заполнения по таблице 3.4 (без обрезки f).

    Порог q обратного теста (retest_fill_max) не определяет FULL_FILL:
    0.5 — это CE_50, а не полное заполнение."""
    if fill_pct is None:
        return "LEVEL"                   # w=0: доля не вычисляется
    if fill_pct < _ZERO:
        return "NEAR"
    if fill_pct == _ZERO:
        return "TOUCH"
    if fill_pct < _QUARTER:
        return "SHALLOW"
    if fill_pct < _HALF:
        return "FILL_25"
    if fill_pct < _ONE:
        return "CE_50"
    if fill_pct == _ONE:
        return "FULL_FILL"
    return "DEVIATION"


# ------------------------------------------------- автомат жизненного цикла


@dataclass(frozen=True)
class ZoneStep:
    """Результат одного шага автомата зон."""

    zone: object              # ZoneObject (из contracts) — без цикла импортов
    event: Optional[ZoneEvent]
    changed: bool


_FLIP_KIND = {ZoneKind.FVG: ZoneKind.IFVG, ZoneKind.OB: ZoneKind.BREAKER}
_CROSS_LEVELS = (_ZERO, _QUARTER, _HALF, _ONE)


class ZoneLifecycleEngine:
    """Автомат жизненного цикла зоны (раздел 3.4, X-1).

    Один шаг принимает закрытый бар и взаимодействие с зоной; возвращает
    новое неизменяемое состояние и событие (или None). Исходная и
    перевёрнутая роли разделены: геометрия flip_depth применяется только
    в перевёрнутой роли; пробой подтверждается серией закрытий, а не
    внешним флагом; времена событий — закрытие слота бара (A09)."""

    def __init__(self, cfg: RangeZoneConfig, zone, *, symbol: str, tf: TF,
                 segment_id: str, config_hash: str) -> None:
        self.cfg = cfg
        self.zone = zone
        self.symbol = symbol
        self.tf = TF(tf)
        self.segment_id = segment_id
        self.config_hash = config_hash
        self._start_idx = zone.first_active_idx
        self._crossed: list = []
        self._prev_close: Optional[D] = None
        self._decision_idx: Optional[int] = None

    # ------------------------------------------------------------- утилиты

    def _closed(self, bar: Bar) -> datetime:
        return bar.open_ts + duration(self.tf)

    def _event(self, zone, bar: Bar, *, before: ZoneState,
               after: ZoneState, interaction: Interaction, reason: str,
               first_contact_idx: Optional[int] = None,
               extreme: Optional[D] = None, fill_pct: Optional[D] = None,
               bucket: str = "NO_CONTACT", crossed: Sequence = (),
               excursion: Optional[D] = None, eligible: bool = True,
               test_no: Optional[int] = None) -> ZoneEvent:
        closed = self._closed(bar)
        return ZoneEvent(
            symbol=self.symbol, tf=self.tf,
            created_idx=zone.created_idx, observed_idx=bar.idx,
            observed_at_utc=closed, as_of_utc=closed,
            segment_id=self.segment_id, config_hash=self.config_hash,
            event_id=record_id("zev", zone.zone_id, str(bar.idx),
                               str(zone.role_version), reason),
            zone_id=zone.zone_id, role_version=zone.role_version,
            zone_kind=zone.zone_kind, side=zone.side,
            before=before, after=after,
            interaction_type=interaction,
            test_no=zone.test_no if test_no is None else test_no,
            first_contact_idx=first_contact_idx, extreme=extreme,
            fill_pct=fill_pct, fill_bucket=bucket,
            crossed_levels=tuple(crossed), excursion_atr=excursion,
            eligible=eligible, reason_code=reason)

    def _unchanged(self, zone=None) -> ZoneStep:
        z = zone if zone is not None else self.zone
        self.zone = z
        return ZoneStep(zone=z, event=None, changed=False)

    def _step(self, zone, bar: Bar, *, interaction: Interaction,
              reason: str, **kw) -> ZoneStep:
        before = kw.pop("before")
        after = zone.state
        self.zone = zone
        ev = self._event(zone, bar, before=before, after=after,
                         interaction=interaction, reason=reason, **kw)
        return ZoneStep(zone=zone, event=ev, changed=True)

    def _expire(self, bar: Bar, zone, reason: str = "TTL") -> ZoneStep:
        before = zone.state
        nz = replace(zone, state=ZoneState.EXPIRED)
        return self._step(nz, bar, before=before,
                          interaction=Interaction.EXPIRED, reason=reason)

    def _f_fill(self, zone, x: D) -> tuple:
        """(f, f_или_None): f не обрезается; w=0 -> LEVEL (None)."""
        w = zone.hi - zone.lo
        if w <= 0:
            return None, None
        f = (zone.hi - x) / w if zone.side is Side.LONG \
            else (x - zone.lo) / w
        return f, f

    def _crossed_add(self, f: Optional[D]) -> list:
        if f is None:
            return list(self._crossed)
        for level in _CROSS_LEVELS:
            if f >= level and level not in self._crossed:
                self._crossed.append(level)
        return list(self._crossed)

    def _is_flip(self, zone) -> bool:
        return zone.zone_kind in (ZoneKind.IFVG, ZoneKind.BREAKER,
                                  ZoneKind.FLIP)

    # ------------------------------------------------------------- шаги

    def on_contact(self, bar: Bar, fill_pct: Optional[D] = None,
                   extreme: Optional[D] = None, *, atr: Optional[D] = None,
                   eligible: bool = True,
                   reason_code: str = "") -> ZoneStep:
        """Контакт/тест зоны по закрытому бару (3.4/A09).

        `extreme` — экстремум бара (LONG — минимум, SHORT — максимум);
        при None берётся соответствующая тень бара."""
        z = self.zone
        prev_close = self._prev_close
        self._prev_close = bar.c
        if z.state in (ZoneState.INVALID, ZoneState.EXPIRED):
            return self._unchanged(z)
        # A09: зона видима с first_active_idx — до него теста нет.
        if bar.idx < z.first_active_idx:
            return self._unchanged(z)
        # A09: BREAK_CONFIRMED обрабатывается ДО старого TTL — обратная
        # роль активируется ровно с break_idx+1 и этот бар проверяется
        # один раз в новой роли.
        if z.state is ZoneState.BROKEN:
            return self._on_broken(bar, z, extreme=extreme,
                                   eligible=eligible,
                                   prev_close=prev_close,
                                   reason_code=reason_code)
        # Срок роли: последний допустимый бар first_active+zone_ttl-1.
        if bar.idx > z.first_active_idx + self.cfg.zone_ttl - 1:
            return self.on_expire(bar)
        # Заморозка A перед первым контактом или серией пробоя.
        if z.frozen_atr is None and atr is not None:
            z = replace(z, frozen_atr=atr)
        a = z.frozen_atr
        # 1) Серия пробойных закрытий — ровно раз на бар (в т.ч. WAIT_EXIT).
        run = z.break_run
        if a is not None:
            v = self.cfg.break_buf_atr * a
            if self.cfg.zone_break_price == "full_body":
                br = (max(bar.o, bar.c) < z.lo - v) if z.side is Side.LONG \
                    else (min(bar.o, bar.c) > z.hi + v)
            else:
                br = (bar.c < z.lo - v) if z.side is Side.LONG \
                    else (bar.c > z.hi + v)
            run = run + 1 if br else 0
        if run != z.break_run:
            z = replace(z, break_run=run)
        is_flip = self._is_flip(z)
        if run > self.cfg.max_dev_bars:
            if is_flip:
                # Обратный подтверждённый пробой перевёрнутой роли:
                # FLIP_INVALIDATED без второго переворота.
                before = z.state
                nz = replace(z, state=ZoneState.INVALID)
                return self._step(nz, bar, before=before,
                                  interaction=Interaction.DEV,
                                  reason="FLIP_INVALIDATED")
            before = z.state
            nz = replace(z, state=ZoneState.BROKEN, break_idx=bar.idx)
            return self._step(nz, bar, before=before,
                              interaction=Interaction.BREAK,
                              reason="BREAK_CONFIRMED")
        x = extreme if extreme is not None else (
            bar.l if z.side is Side.LONG else bar.h)
        # 2) Перевёрнутая роль.
        if is_flip:
            return self._flip_step(bar, z, x, prev_close, eligible,
                                   reason_code)
        # 3) Исходная роль.
        return self._source_step(bar, z, x, prev_close, eligible)

    def _on_broken(self, bar: Bar, z, *, extreme: Optional[D],
                   eligible: bool, prev_close: Optional[D],
                   reason_code: str) -> ZoneStep:
        """BREAK_CONFIRMED -> обратная роль на break_idx+1 (A09).

        Бар break+1 обрабатывается ровно один раз: активация новой роли
        и, если условия выполнены, контакт/отбой на этой же свече."""
        if z.break_idx is not None and bar.idx <= z.break_idx:
            return self._unchanged(z)
        if z.break_idx is None or bar.idx != z.break_idx + 1:
            return self._expire(bar, z, "EXPIRED")
        nz = self._make_flip(bar, z)
        self._start_idx = bar.idx
        self._crossed = []
        self._decision_idx = None
        x = extreme if extreme is not None else (
            bar.l if nz.side is Side.LONG else bar.h)
        step = self._flip_step(bar, nz, x, prev_close, eligible,
                               reason_code)
        if step.changed:
            self.zone = step.zone
            if step.event is not None:
                ev = replace(step.event, before=z.state)
                return ZoneStep(zone=step.zone, event=ev, changed=True)
            return step
        self.zone = nz
        ev = self._event(nz, bar, before=z.state, after=nz.state,
                         interaction=Interaction.BREAK,
                         reason="FLIP_ACTIVE")
        return ZoneStep(zone=nz, event=ev, changed=True)

    def on_expire(self, bar: Bar) -> ZoneStep:
        """Срок жизни зоны: последний допустимый бар
        first_active_idx+zone_ttl-1 (первый недопустимый — сам срок)."""
        z = self.zone
        if z.state in (ZoneState.INVALID, ZoneState.EXPIRED):
            return self._unchanged(z)
        if bar.idx <= z.first_active_idx + self.cfg.zone_ttl - 1:
            return self._unchanged(z)
        return self._expire(bar, z, "TTL")

    def on_break(self, bar: Bar, *, confirmed: Optional[bool] = None
                 ) -> ZoneStep:
        """Совместимость: внешний флаг подтверждения не решает пробой —
        подтверждение считает серия закрытий (A09)."""
        return self.on_contact(bar)

    def on_reclaim(self, bar: Bar) -> ZoneStep:
        """Совместимость: возврат оценивается общим шагом по бару."""
        return self.on_contact(bar)

    # ------------------------------------------------------ переходы

    def _make_flip(self, bar: Bar, z):
        """Новая обратная роль с тем же ценами, новой версией и сроком."""
        return replace(
            z, state=ZoneState.FLIP_ACTIVE,
            side=Side.SHORT if z.side is Side.LONG else Side.LONG,
            zone_kind=_FLIP_KIND.get(z.zone_kind, ZoneKind.FLIP),
            role_version=z.role_version + 1,
            first_active_idx=bar.idx,
            expires_idx=bar.idx + self.cfg.zone_ttl - 1,
            test_no=0, test_start=None, deviation_start=None,
            extreme=None, break_run=0, break_idx=None, rearmed=False)

    def _maybe_rearm(self, bar: Bar, z, *, is_flip: bool) -> ZoneStep:
        """Повторный взвод — только отдельным более поздним баром целиком
        снаружи со стороны подхода; начинает новый эпизод (A09: ATR
        эпизода сбрасывается)."""
        if self._decision_idx is not None and bar.idx <= self._decision_idx:
            return self._unchanged(z)
        full_exit = (bar.l > z.hi) if z.side is Side.LONG else \
            (bar.h < z.lo)
        if not full_exit:
            return self._unchanged(z)
        before = z.state
        nz = replace(
            z, state=ZoneState.FLIP_ACTIVE if is_flip else ZoneState.ACTIVE,
            extreme=None, test_start=None, deviation_start=None,
            frozen_atr=None, break_run=0, rearmed=True)
        self._crossed = []
        return self._step(nz, bar, before=before,
                          interaction=Interaction.CONTACT,
                          reason="REARM")

    def _source_step(self, bar: Bar, z, x: D,
                     prev_close: Optional[D], eligible: bool) -> ZoneStep:
        st = z.state
        a = z.frozen_atr
        w = z.hi - z.lo
        if st in (ZoneState.WAIT_EXIT,):
            return self._maybe_rearm(bar, z, is_flip=False)
        if st is ZoneState.SUSPENDED:
            # Возврат без подтверждённого пробоя -> EXPIRED.
            if self._returned(bar, z):
                return self._expire(bar, z, "EXPIRED")
            return self._unchanged(z)
        if st is ZoneState.RECLAIMED:
            # Решение после возврата (inside допускает вход сразу).
            if self.cfg.reclaim_entry == "inside" or \
                    self._strict_rebound(bar, z):
                before = z.state
                nz = replace(z, state=ZoneState.WAIT_EXIT)
                self._decision_idx = bar.idx
                return self._step(nz, bar, before=before,
                                  interaction=Interaction.DEV,
                                  reason="RECLAIM_DECISION")
            return self._unchanged(z)
        if st is ZoneState.ACTIVE:
            # Подход к зоне с нужной стороны (если предыдущий бар известен).
            if prev_close is not None:
                if z.side is Side.LONG and not (prev_close > z.hi):
                    return self._unchanged(z)
                if z.side is Side.SHORT and not (prev_close < z.lo):
                    return self._unchanged(z)
            # A09: контакт требует реального пересечения зоны баром
            # (LONG: L≤b и H≥a; SHORT: H≥a и L≤b) — полный гэп целиком
            # за зоной не тест, учитывается только серия пробоя.
            if z.side is Side.LONG:
                if x > z.hi or bar.h < z.lo:
                    return self._unchanged(z)
            else:
                if x < z.lo or bar.l > z.hi:
                    return self._unchanged(z)
            # Первый контакт: TESTED, j, test_no+1, extreme.
            self._crossed = []
            nz = replace(z, state=ZoneState.TESTED,
                         test_no=z.test_no + 1, test_start=bar.idx,
                         extreme=x)
            return self._decide_source(bar, nz, x, eligible,
                                       before=st, first=True)
        if st in (ZoneState.TESTED, ZoneState.PARTIAL, ZoneState.DEVIATING):
            return self._decide_source(bar, z, x, eligible,
                                       before=st, first=False)
        if st is ZoneState.FLIP_ACTIVE:
            return self._unchanged(z)
        return self._unchanged(z)

    def _returned(self, bar: Bar, z) -> bool:
        return (bar.c > z.lo) if z.side is Side.LONG else (bar.c < z.hi)

    def _strict_rebound(self, bar: Bar, z) -> bool:
        return (bar.c > z.hi) if z.side is Side.LONG else (bar.c < z.lo)

    def _decide_source(self, bar: Bar, z, x: D, eligible: bool, *,
                       before: ZoneState, first: bool) -> ZoneStep:
        """Глубина, выход и отбой исходной роли на закрытии бара."""
        a = z.frozen_atr
        w = z.hi - z.lo
        # Экстремум эпизода от первого контакта.
        if not first and z.extreme is not None:
            x = min(z.extreme, x) if z.side is Side.LONG else \
                max(z.extreme, x)
        z = replace(z, extreme=x)
        f, f_store = self._f_fill(z, x)
        crossed = self._crossed_add(f)
        bucket = fill_bucket(f_store, self.cfg)
        j = z.test_start if z.test_start is not None else bar.idx
        far = (x < z.lo) if z.side is Side.LONG else (x > z.hi)
        if not far:
            # Внутри зоны: отбой в срок реакции -> TOUCH_REJECT/DEEP_FILL.
            if self._strict_rebound(bar, z) and \
                    bar.idx <= j + self.cfg.reaction_bars:
                nz = replace(z, state=ZoneState.WAIT_EXIT)
                self._decision_idx = bar.idx
                why = "TOUCH_REJECT" if (f is not None and f == 0) \
                    else "DEEP_FILL"
                inter = Interaction.TOUCH if why == "TOUCH_REJECT" \
                    else Interaction.DEEP
                return self._step(
                    nz, bar, before=before, interaction=inter, reason=why,
                    first_contact_idx=j, extreme=x, fill_pct=f_store,
                    bucket=bucket, crossed=crossed,
                    excursion=(D("0") if f_store is not None
                               and f_store == 0 else None),
                    eligible=eligible)
            # Срок реакции без отбоя -> WAIT_EXIT без входа.
            if bar.idx >= j + self.cfg.reaction_bars:
                nz = replace(z, state=ZoneState.WAIT_EXIT)
                self._decision_idx = bar.idx
                return self._step(
                    nz, bar, before=before, interaction=Interaction.EXPIRED,
                    reason="WAIT_EXIT", first_contact_idx=j, extreme=x,
                    fill_pct=f_store, bucket=bucket, crossed=crossed,
                    eligible=eligible)
            # Проникновение без выхода за дальний край.
            new_state = ZoneState.TESTED if (f is not None and f == _ONE) \
                else ZoneState.PARTIAL
            if first or new_state is not z.state:
                nz = replace(z, state=new_state)
                return self._step(
                    nz, bar, before=before,
                    interaction=Interaction.CONTACT, reason="CONTACT",
                    first_contact_idx=j, extreme=x, fill_pct=f_store,
                    bucket=bucket, crossed=crossed, eligible=eligible)
            return self._unchanged(z)
        # Выход за дальний край: девиация.
        e = (z.lo - x) if z.side is Side.LONG else (x - z.hi)
        if z.deviation_start is None:
            z = replace(z, deviation_start=bar.idx)
        d = z.deviation_start
        n = self.cfg.max_dev_bars
        u = self.cfg.max_dev_atr * a if a is not None else None
        returned = self._returned(bar, z)
        excursion = (e / a) if (a is not None and a > 0) else None
        if returned:
            if u is not None and e <= u and d <= bar.idx <= d + n:
                # SWEPT_AND_RECLAIMED: одно событие DEVIATION_RECLAIM.
                nz = replace(z, state=ZoneState.RECLAIMED)
                return self._step(
                    nz, bar, before=before,
                    interaction=Interaction.DEV,
                    reason="DEVIATION_RECLAIM", first_contact_idx=j,
                    extreme=x, fill_pct=f_store, bucket=bucket,
                    crossed=crossed, excursion=excursion,
                    eligible=eligible)
            # Недопустимый возврат (просрочка либо чрезмерный прокол).
            nz = replace(z, state=ZoneState.EXPIRED)
            return self._step(
                nz, bar, before=before, interaction=Interaction.EXPIRED,
                reason="EXPIRED", first_contact_idx=j, extreme=x,
                fill_pct=f_store, bucket=bucket, crossed=crossed,
                excursion=excursion, eligible=eligible)
        if (u is not None and e > u) or bar.idx >= d + n:
            # Чрезмерная девиация либо дедлайн без возврата -> SUSPENDED.
            nz = replace(z, state=ZoneState.SUSPENDED)
            return self._step(
                nz, bar, before=before, interaction=Interaction.DEV,
                reason="SUSPENDED", first_contact_idx=j, extreme=x,
                fill_pct=f_store, bucket=bucket, crossed=crossed,
                excursion=excursion, eligible=eligible)
        if z.state is not ZoneState.DEVIATING:
            nz = replace(z, state=ZoneState.DEVIATING)
            return self._step(
                nz, bar, before=before, interaction=Interaction.CONTACT,
                reason="DEVIATING", first_contact_idx=j, extreme=x,
                fill_pct=f_store, bucket=bucket, crossed=crossed,
                excursion=excursion, eligible=eligible)
        return self._unchanged(z)

    def _flip_step(self, bar: Bar, z, x: D, prev_close: Optional[D],
                   eligible: bool, reason_code: str) -> ZoneStep:
        """Перевёрнутая роль: ёмкость q·w+δ, срок j+reaction_bars.

        A09: отмена роли по дальней границе проверяется во всех
        состояниях (включая WAIT_EXIT/RETESTED) до повторного взвода;
        в первом контакте требуется подход и пересечение зоны баром;
        в идущем эпизоде сначала накапливается экстремум (отбой не
        теряется при y<0 по отдельному бару)."""
        st = z.state
        a = z.frozen_atr
        w = z.hi - z.lo
        extra = (min(self.cfg.retest_tol_atr, self.cfg.max_dev_atr) * a
                 if a is not None else _ZERO)
        if st in (ZoneState.WAIT_EXIT, ZoneState.RETESTED):
            # Повторный выход по текущим L,H: y>w+δ отменяет роль.
            y = (z.hi - x) if z.side is Side.LONG else (x - z.lo)
            if y > w + extra:
                nz = replace(z, state=ZoneState.INVALID)
                return self._step(nz, bar, before=st,
                                  interaction=Interaction.DEV,
                                  reason="FLIP_INVALIDATED",
                                  extreme=x)
            return self._maybe_rearm(bar, z, is_flip=True)
        # FLIP_ACTIVE
        if z.test_start is None:
            y = (z.hi - x) if z.side is Side.LONG else (x - z.lo)
            if y < 0:
                return self._unchanged(z)
            if y > w + extra:
                nz = replace(z, state=ZoneState.INVALID)
                return self._step(nz, bar, before=st,
                                  interaction=Interaction.DEV,
                                  reason="FLIP_INVALIDATED")
            # Первый обратный контакт: подход с новой стороны и
            # фактическое пересечение зоны.
            if prev_close is not None:
                if z.side is Side.LONG and not (prev_close > z.hi):
                    return self._unchanged(z)
                if z.side is Side.SHORT and not (prev_close < z.lo):
                    return self._unchanged(z)
            if z.side is Side.LONG:
                if x > z.hi or bar.h < z.lo:
                    return self._unchanged(z)
            else:
                if x < z.lo or bar.l > z.hi:
                    return self._unchanged(z)
            self._crossed = []
            nz = replace(z, test_no=z.test_no + 1, test_start=bar.idx,
                         extreme=x)
            f, f_store = self._f_fill(nz, x)
            crossed = self._crossed_add(f)
            return self._decide_flip(bar, nz, x, y, w, extra, before=st,
                                     first=True, eligible=eligible,
                                     f_store=f_store,
                                     bucket=fill_bucket(f, self.cfg),
                                     crossed=crossed)
        # Эпизод уже идёт: экстремум накапливается до отбоя.
        if z.extreme is not None:
            x = min(z.extreme, x) if z.side is Side.LONG else \
                max(z.extreme, x)
        z = replace(z, extreme=x)
        y = (z.hi - x) if z.side is Side.LONG else (x - z.lo)
        if y > w + extra:
            nz = replace(z, state=ZoneState.INVALID)
            return self._step(nz, bar, before=st,
                              interaction=Interaction.DEV,
                              reason="FLIP_INVALIDATED")
        f, f_store = self._f_fill(z, x)
        crossed = self._crossed_add(f)
        return self._decide_flip(bar, z, x, y, w, extra, before=st,
                                 first=False, eligible=eligible,
                                 f_store=f_store,
                                 bucket=fill_bucket(f, self.cfg),
                                 crossed=crossed)

    def _decide_flip(self, bar: Bar, z, x: D, y: D, w: D, extra: D, *,
                     before: ZoneState, first: bool, eligible: bool,
                     f_store: Optional[D], bucket: str,
                     crossed: list) -> ZoneStep:
        a = z.frozen_atr
        j = z.test_start if z.test_start is not None else bar.idx
        verdict = flip_depth(y, w, a, self.cfg) if a is not None \
            else "DEPTH_OK"
        if verdict == "FLIP_INVALIDATED":
            nz = replace(z, state=ZoneState.INVALID)
            return self._step(nz, bar, before=before,
                              interaction=Interaction.DEV,
                              reason="FLIP_INVALIDATED", extreme=x,
                              fill_pct=f_store, bucket=bucket,
                              crossed=crossed)
        if verdict == "WAIT_EXIT":
            nz = replace(z, state=ZoneState.WAIT_EXIT)
            self._decision_idx = bar.idx
            return self._step(nz, bar, before=before,
                              interaction=Interaction.DEV,
                              reason="WAIT_EXIT", first_contact_idx=j,
                              extreme=x, fill_pct=f_store, bucket=bucket,
                              crossed=crossed, eligible=eligible)
        # DEPTH_OK: отбой за ближний край включительно до j+reaction_bars.
        rebound = (bar.c > z.hi) if z.side is Side.LONG else (bar.c < z.lo)
        if rebound and bar.idx <= j + self.cfg.reaction_bars:
            nz = replace(z, state=ZoneState.RETESTED)
            self._decision_idx = bar.idx
            return self._step(nz, bar, before=before,
                              interaction=Interaction.RETEST,
                              reason="FLIP_RETESTED", first_contact_idx=j,
                              extreme=x, fill_pct=f_store, bucket=bucket,
                              crossed=crossed, eligible=eligible)
        if bar.idx >= j + self.cfg.reaction_bars:
            nz = replace(z, state=ZoneState.WAIT_EXIT)
            self._decision_idx = bar.idx
            return self._step(nz, bar, before=before,
                              interaction=Interaction.DEV,
                              reason="WAIT_EXIT", first_contact_idx=j,
                              extreme=x, fill_pct=f_store, bucket=bucket,
                              crossed=crossed, eligible=eligible)
        if first:
            return self._step(z, bar, before=before,
                              interaction=Interaction.CONTACT,
                              reason="FLIP_CONTACT", first_contact_idx=j,
                              extreme=x, fill_pct=f_store, bucket=bucket,
                              crossed=crossed, eligible=eligible)
        return self._unchanged(z)
