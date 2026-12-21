"""Разделы 3.6, 4.1, 4.2 ТЗ (T0B): согласование событий, последовательный
обработчик закрытий ``on_close``, генераторы четырёх типов кандидатов,
``ScenarioFilterPipeline`` и чистая геометрия плана.

Только чистые функции и неизменяемые записи: без I/O, системных часов,
случайных чисел, логирования и глобального ``config`` (раздел 1.2 ТЗ).
Расходы передаются заранее заданными входами; доходность и ``netR`` здесь
не вычисляются (T0B проверяет причинность, геометрию и плановые отношения).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal as D
from typing import Mapping, Optional, Sequence

from .contracts import (
    Bar, Decision, EXPECTED_15M, FilterDecision, Mode, Plan, RangeState,
    RangeZoneConfig, Scenario, ScenarioCandidate, Side, Stamp, TF, ZoneKind,
    ZoneState, as_utc, duration, record_id, slot_index,
)
from .contracts import _slot_open
from .candle_volume import CandleVolumeEvaluator
from .time_gaps import BucketClose, Slot15, TimeGapsState

__all__ = [
    # согласование событий и on_close
    "EventNote", "agree_event_ids", "Intention", "CloseFlow", "CloseResult",
    # ссылочные записи
    "ZoneRef", "RangeRef", "HourlyStructure", "PairState", "H1Sequence",
    # генераторы кандидатов
    "gen_ict_reversal", "gen_deviation_reclaim", "gen_break_and_retest",
    "gen_cascade_trend", "gen_cascade_counter",
    # фильтры
    "FILTER_ORDER", "FilterContext", "PipelineResult",
    "ScenarioFilterPipeline",
    # геометрия плана
    "round_away_from_entry", "round_towards_entry", "plan_geometry",
    "plan_geometry_f64", "PlanGeometry",
    "zone_entry", "zone_entry_f64", "eq_position", "eq_position_f64",
    "eq_decision", "fib_grid", "fib_grid_f64", "p4",
    "pair_rule_close_below", "pair_location_ok", "target_still_ahead", "pair_h1_premium_ok",
    "counter_pair_valid", "counter_depth_ok", "reclaim_close_verdict",
    "counter_entry", "estimate_tick_min_delta", "grid_consistent",
]


# ===========================================================================
# 3.6 · Согласование событий и последовательный обработчик закрытий
# ===========================================================================


@dataclass(frozen=True)
class EventNote:
    """Неизменяемая ссылка на событие закрытия (согласование 3.6).

    Тип события передаётся отдельным полем ``kind`` — непрозрачный ID
    не декодируется (B10)."""

    event_id: str
    idx: int
    ts: datetime
    scenario: Scenario
    test_key: str = ""            # «один и тот же тест» для склейки
    zone_id: Optional[str] = None
    detail: str = ""
    kind: str = ""                # "zone_reclaim"|"range_reclaim"|"wick_puncture"


def agree_event_ids(a: ScenarioCandidate, b: ScenarioCandidate,
                    test_event_id: str) -> tuple:
    """Два сценария, объясняющих один тест, получают общий ``event_id``.

    Ссылки неизменяемы: возвращаются новые кандидаты с добавленным
    общим событием; разные зоны сохраняют собственные события.
    """
    shared = (test_event_id,)
    ea = tuple(dict.fromkeys(a.event_ids + shared))
    eb = tuple(dict.fromkeys(b.event_ids + shared))
    return (replace(a, event_ids=ea), replace(b, event_ids=eb))


@dataclass(frozen=True)
class Intention:
    """Намерение (поданная заявка), живущее до срока или отмены."""

    candidate: ScenarioCandidate
    deadline_idx: int              # последний допустимый бар (включительно)
    parent_lost: bool = False
    zone_broken: bool = False


@dataclass(frozen=True)
class CloseResult:
    """Результат одного закрытия: доставленные кандидаты и судьба сроков."""

    emitted: tuple = ()
    pending: tuple = ()
    expired: tuple = ()            # (Intention, reason_code)


@dataclass(frozen=True)
class Closure:
    """Закрытие корзины старшего ТФ в общем проходе M15 (2.1)."""

    symbol: str
    tf: TF
    order: int                     # 0=W1, 1=D1, 2=H4, 3=H1
    quality: str                   # FULL / PARTIAL / MISSING / RESET
    bar: Optional[Bar]             # None — непрерывность/полнота не принята
    bucket: BucketClose


@dataclass(frozen=True)
class FlowCloseResult:
    """Выдача одного 15m-закрытия: корзины строго W1 → D1 → H4 → H1."""

    cursor_T: datetime
    closures: tuple = ()
    emitted: tuple = ()
    pending: tuple = ()
    expired: tuple = ()
    run: int = 0


_TF_ORDER = (TF.W1, TF.D1, TF.H4, TF.H1)


class CloseFlow:
    """Единый обработчик закрытий (разделы 2.1, 3.1, 3.6; B09).

    Единый детерминированный вход закрытых 15m-слотов ``on_slot(T, slot)``
    (через ``time_gaps.TimeGapsState`` с курсором T и сегментом) и прямой
    шаг по рабочему H4 ``on_close(bar, ...)``. При общем закрытии порядок
    строгий: W1 → D1 → H4 → H1; рабочие события (RangeEngine,
    ZoneLifecycleEngine, CandleVolumeEvaluator) получают только H4;
    M15 не создаёт структурных событий. Отмены и сроки применяются
    строго до выдачи новых допусков; проверяются инструмент, ТФ, UTC,
    сегмент и версия профиля.
    """

    def __init__(self, cfg: RangeZoneConfig, *, symbol: Optional[str] = None,
                 tf: TF = TF.H4, segment_id: Optional[str] = None,
                 config_hash: Optional[str] = None) -> None:
        self.cfg = cfg
        self.symbol = symbol
        self.tf = TF(tf)
        if self.tf is not TF.H4:
            raise ValueError("RZ_WORK_TF_H4")    # рабочая ветвь — только H4
        self.segment_id = segment_id
        self.config_hash = config_hash
        self.gaps = TimeGapsState(cfg=cfg)
        self.cursor_T: Optional[datetime] = None
        self._pending: list = []
        self._delivered: set = set()
        self.closures: list = []
        self.calls = {"range": 0, "zone": 0, "candle": 0}
        self._ranges: list = []
        self._zones: list = []
        self._last_h4: Optional[Bar] = None
        self._candle = CandleVolumeEvaluator(cfg)

    # ------------------------------------------------------- подключаемые ядра

    def attach_range(self, engine) -> None:
        """Рабочий RangeEngine(H4): шаг только на закрытии H4."""
        self._ranges.append(engine)

    def attach_zone(self, engine) -> None:
        """Рабочий ZoneLifecycleEngine(H4): шаг только на закрытии H4."""
        self._zones.append(engine)

    # ------------------------------------------------------------ свойства

    @property
    def pending(self) -> tuple:
        return tuple(self._pending)

    @property
    def delivered_ids(self) -> frozenset:
        return frozenset(self._delivered)

    def submit(self, candidate: ScenarioCandidate, *, deadline_idx: int,
               parent_lost: bool = False, zone_broken: bool = False) -> None:
        if candidate.candidate_id in self._delivered:
            return                              # повторная доставка гасится
        if not self._identity_ok(candidate):
            return                              # чужой инструмент/сегмент/версия
        self._pending.append(Intention(
            candidate=candidate, deadline_idx=deadline_idx,
            parent_lost=parent_lost, zone_broken=zone_broken))

    def _identity_ok(self, cand: ScenarioCandidate) -> bool:
        if cand.tf is not self.tf:
            return False                      # чужой ТФ (H1/M15) в H4-ветви
        if self.symbol is not None and cand.symbol != self.symbol:
            return False
        if self.segment_id is not None and cand.segment_id != self.segment_id:
            return False
        if self.config_hash is not None and cand.config_hash != self.config_hash:
            return False
        return True

    # ------------------------------------------------------ прямой шаг H4

    def on_close(self, bar: Bar, new_candidates: Sequence = (),
                 parent_lost: bool = False,
                 zone_broken: bool = False) -> CloseResult:
        """Один шаг по закрытому рабочему H4: сроки и отмены строго ДО
        выдачи новых допусков. События с индексом позже ``bar.idx`` —
        ``RZ_LOOKAHEAD``; чужой инструмент/сегмент/версия отбрасываются."""
        if bar.tf is not self.tf:
            raise ValueError("RZ_WORK_TF")       # другой ТФ в рабочей ветви
        if self.symbol is not None and bar.symbol != self.symbol:
            raise ValueError("RZ_SYMBOL_MISMATCH")
        emitted: list = []
        expired: list = []
        still: list = []
        # 1. Отмены и сроки — раньше любых новых допусков.
        for it in self._pending:
            if parent_lost or it.parent_lost:
                expired.append((it, "PARENT_LOST"))
                continue
            if zone_broken or it.zone_broken:
                expired.append((it, "ZONE_BROKEN"))
                continue
            if bar.idx > it.deadline_idx:
                expired.append((it, "ORDER_TTL"))
                continue
            still.append(it)
        self._pending = still
        # 2. Новые кандидаты: причинность, идентичность, дедуп.
        for cand in new_candidates:
            if cand.observed_idx > bar.idx:
                raise ValueError("RZ_LOOKAHEAD")
            if not self._identity_ok(cand):
                continue
            if cand.candidate_id in self._delivered:
                continue
            self._delivered.add(cand.candidate_id)
            emitted.append(cand)
        return CloseResult(emitted=tuple(emitted),
                           pending=tuple(self._pending),
                           expired=tuple(expired))

    # --------------------------------------------------- единый вход M15 (2.1)

    def _bar_from_bucket(self, bc: BucketClose) -> Optional[Bar]:
        tf = bc.tf
        if tf is TF.M15 or bc.present == 0:
            return None
        if tf in (TF.H1, TF.H4):
            if bc.present != EXPECTED_15M[tf] or bc.quality != "FULL":
                return None                      # непрерывность оборвана
            partial = False
        else:                                    # D1/W1: partial — помеченный
            if bc.quality not in ("FULL", "PARTIAL"):
                return None                      # MISSING/RESET -> без бара
            partial = bc.quality == "PARTIAL"
        if bc.o is None or bc.c is None or bc.v is None:
            return None
        idx = slot_index(bc.start, tf)
        return Bar(symbol=self.symbol or "UNKNOWN/USDT", tf=tf, idx=idx,
                   open_ts=as_utc(bc.start), o=bc.o, h=bc.h, l=bc.l,
                   c=bc.c, v=bc.v, present_15m=bc.present,
                   partial_htf_bucket=partial)

    def _run_working_h4(self, bar: Bar) -> None:
        """Рабочий H4: ядро (RangeEngine, ZoneLifecycleEngine, X-2) — здесь
        и только здесь; M15/H1 структурных сигналов не формируют."""
        for eng in self._ranges:
            eng.on_bar(bar)
            self.calls["range"] += 1
        for eng in self._zones:
            eng.on_contact(bar)
            self.calls["zone"] += 1
        if self._last_h4 is not None:
            self._candle.evaluate(self._last_h4, bar, Side.LONG)
            self.calls["candle"] += 1
        self._last_h4 = bar

    def on_slot(self, T: datetime, slot: Optional[Slot15],
                new_candidates: Sequence = (),
                parent_lost: bool = False,
                zone_broken: bool = False) -> FlowCloseResult:
        """Единый вход закрытого 15m-слота ``[T−15m, T)`` или его
        доказанного отсутствия. Закрытия выдаются строго в порядке
        W1 → D1 → H4 → H1; рабочие ядра двигаются только на H4."""
        T = as_utc(T)
        run, _resets, closed = self.gaps.on_slot(T, slot)
        self.cursor_T = T
        out: list = []
        emitted: list = []
        expired: list = []
        for order, tf in enumerate(_TF_ORDER):
            for bc in closed:
                if bc.tf is not tf:
                    continue
                bar = self._bar_from_bucket(bc)
                cl = Closure(symbol=self.symbol or "", tf=tf, order=order,
                             quality=bc.quality, bar=bar, bucket=bc)
                out.append(cl)
                self.closures.append(cl)
                if tf is TF.H4 and bar is not None:
                    self._run_working_h4(bar)
                    res = self.on_close(bar, new_candidates=new_candidates,
                                        parent_lost=parent_lost,
                                        zone_broken=zone_broken)
                    emitted.extend(res.emitted)
                    expired.extend(res.expired)
                    new_candidates = ()          # только на этом H4-закрытии
        return FlowCloseResult(cursor_T=T, closures=tuple(out),
                               emitted=tuple(emitted),
                               pending=tuple(self._pending),
                               expired=tuple(expired), run=run)


# ===========================================================================
# Ссылочные записи (входы генераторов)
# ===========================================================================


@dataclass(frozen=True)
class ZoneRef:
    """Неизменяемая ссылка на зону (OB/FVG) с её ролью."""

    zone_id: str
    kind: ZoneKind
    side: Side
    lo: D
    hi: D
    created_idx: int
    created_ts: datetime
    first_contact_idx: Optional[int] = None
    test_no: int = 0
    role_version: int = 1
    state: ZoneState = ZoneState.ACTIVE
    full_history: bool = True
    used: bool = False
    source_event_id: str = ""


@dataclass(frozen=True)
class RangeRef:
    """Снимок активного DR (диапазона)."""

    range_id: str
    side: Side
    state: RangeState
    dr_low: D
    dr_high: D
    eq: D
    version: int
    created_idx: int
    anchor_ref_ts: datetime
    left_low_id: str = ""
    left_high_id: str = ""


@dataclass(frozen=True)
class HourlyStructure:
    """Часовой DR-фрагмент для контртрендовой пары (3.6)."""

    structure_id: str
    parent_id: str                 # версия родительского 4h (одна версия)
    direction: str                 # "up" | "down" — направление BOS
    d: D
    u: D
    confirm_idx: int               # t — подтверждение (часовые слоты)
    bos_idx: int
    contacts_low: int = 2
    contacts_high: int = 2
    opposite_bos_between: bool = False   # встречный BOS после R1
    r1_finished: bool = True       # R1 завершён по направлению


@dataclass(frozen=True)
class PairState:
    """Проверенная контртрендовая пара R1→R2."""

    r1: HourlyStructure
    r2: HourlyStructure
    side: Side                     # сторона сделки (SELL внутри бычьего 4h)
    parent: RangeRef
    t1: int
    t2: int


@dataclass(frozen=True)
class H1Sequence:
    """Часовая цепочка свип → BOS → OB → тест (варианты h1_*)."""

    sweep_idx: Optional[int] = None
    sweep_price: Optional[D] = None
    bos_idx: Optional[int] = None
    bos_leg_low: Optional[D] = None
    bos_leg_high: Optional[D] = None
    ob: Optional[ZoneRef] = None
    ob_test_idx: Optional[int] = None
    ob_test_price: Optional[D] = None
    near_edge_tested: Optional[bool] = None    # h1_close: тест ближнего края
    bounce_up: Optional[bool] = None           # h1_close: отбой C>O (LONG)


# ===========================================================================
# 4.2 · Чистая геометрия плана
# ===========================================================================


def round_away_from_entry(price: D, tick: D, s: int) -> D:
    """SL/лимит: покупка вниз до тика, продажа вверх (от входа)."""
    if tick <= 0:
        raise ValueError("RZ_BAD_TICK")
    q = price / tick
    mode = ROUND_FLOOR if s >= 0 else ROUND_CEILING
    return q.to_integral_value(rounding=mode) * tick


def round_towards_entry(price: D, tick: D, s: int) -> D:
    """Цель: покупка вниз до тика, продажа вверх (ТЗ §4.2, таблица
    «Округление»: SL покупки вниз, продажи вверх; цель покупки вниз,
    продажи вверх)."""
    if tick <= 0:
        raise ValueError("RZ_BAD_TICK")
    q = price / tick
    mode = ROUND_FLOOR if s >= 0 else ROUND_CEILING
    return q.to_integral_value(rounding=mode) * tick


@dataclass(frozen=True)
class PlanGeometry:
    """Результат чистого расчёта плана (псевдокод 4.2)."""

    ok: bool
    codes: tuple
    sl_raw: D
    floor_d: D
    sl: D
    d: D
    tp2: D
    gain: D
    micro_before_floor: bool = False


def plan_geometry(*, E: D, B: D, s: int, A4: D, target: D, tick: D,
                  sl_buf_atr: D, range_atr_floor_pct: D, min_stop_atr: D,
                  micro_stop_pct: D, max_stop_atr: D,
                  use_cap: bool = False,
                  effective_cap: Optional[D] = None) -> PlanGeometry:
    """Псевдокод раздела 4.2 без изменений; при отказе — коды причин.

    Единицы: ``range_atr_floor_pct`` — доля цены, ``min_stop_atr``/
    ``max_stop_atr`` — ATR. Округление: SL от входа, цель к входу.
    """
    codes: list = []
    zero = D(0)
    if not (isinstance(E, D) and isinstance(A4, D) and isinstance(tick, D)):
        raise ValueError("RZ_DECIMAL_REQUIRED")
    if not (E > 0 and A4 > 0 and tick > 0):
        return PlanGeometry(False, ("RZ_GEOMETRY",), zero, zero, zero,
                            zero, zero, zero)
    sl_raw = B - s * sl_buf_atr * A4
    d_raw = s * (E - sl_raw)
    if d_raw <= 0:
        return PlanGeometry(False, ("RZ_SL_RAW",), sl_raw, zero, zero,
                            zero, zero, zero)
    floor_d = max(d_raw, range_atr_floor_pct * E, min_stop_atr * A4)
    micro_before_floor = d_raw < micro_stop_pct * E
    # Конфликт пола и потолка до округления.
    if floor_d > max_stop_atr * A4:
        codes.append("RZ_SL_CAP")
    sl0 = round_away_from_entry(E - s * floor_d, tick, s)
    d = s * (E - sl0)
    if not (sl0 > 0 and d >= floor_d):
        codes.append("RZ_SL_CAP")
    if d < micro_stop_pct * E:
        codes.append("RZ_MICRO_STOP")
    if d > max_stop_atr * A4:
        if "RZ_SL_CAP" not in codes:
            codes.append("RZ_SL_CAP")
    if s * (target - E) <= 0:
        codes.append("RZ_NO_TARGET")
        gain = zero
        tp2 = zero
    else:
        gain = s * (target - E)
        if use_cap and effective_cap is not None:
            gain = min(gain, effective_cap * d)
        tp2 = round_towards_entry(E + s * gain, tick, s)
        if s * (tp2 - E) <= 0:
            codes.append("RZ_BAD_TP")
    ok = not codes
    return PlanGeometry(ok, tuple(codes), sl_raw, floor_d, sl0, d, tp2,
                        gain, micro_before_floor)


def plan_geometry_f64(*, E: float, B: float, s: int, A4: float,
                      target: float, tick: float, sl_buf_atr: float,
                      range_atr_floor_pct: float, min_stop_atr: float,
                      micro_stop_pct: float, max_stop_atr: float,
                      use_cap: bool = False,
                      effective_cap: Optional[float] = None) -> dict:
    """Зеркальная float64-ветвь для проверки числового паритета.

    При расхождении с эталоном остаётся Decimal-ветвь (T0B §замер).
    """
    if not (E > 0 and A4 > 0 and tick > 0):
        return {"ok": False, "codes": ("RZ_GEOMETRY",), "sl": 0.0,
                "tp2": 0.0, "d": 0.0}
    sl_raw = B - s * sl_buf_atr * A4
    d_raw = s * (E - sl_raw)
    if d_raw <= 0:
        return {"ok": False, "codes": ("RZ_SL_RAW",), "sl": 0.0,
                "tp2": 0.0, "d": 0.0}
    codes: list = []
    floor_d = max(d_raw, range_atr_floor_pct * E, min_stop_atr * A4)
    if floor_d > max_stop_atr * A4:
        codes.append("RZ_SL_CAP")
    if s >= 0:
        sl0 = math.floor((E - floor_d) / tick + 1e-12) * tick
    else:
        sl0 = math.ceil((E + floor_d) / tick - 1e-12) * tick
    d = s * (E - sl0)
    if not (sl0 > 0 and d >= floor_d):
        codes.append("RZ_SL_CAP")
    if d < micro_stop_pct * E:
        codes.append("RZ_MICRO_STOP")
    if d > max_stop_atr * A4 and "RZ_SL_CAP" not in codes:
        codes.append("RZ_SL_CAP")
    if s * (target - E) <= 0:
        codes.append("RZ_NO_TARGET")
        return {"ok": not codes, "codes": tuple(codes), "sl": sl0,
                "tp2": 0.0, "d": d}
    gain = s * (target - E)
    if use_cap and effective_cap is not None:
        gain = min(gain, effective_cap * d)
    if s >= 0:
        tp2 = math.floor((E + gain) / tick + 1e-12) * tick
    else:
        tp2 = math.ceil((E - gain) / tick - 1e-12) * tick
    if s * (tp2 - E) <= 0:
        codes.append("RZ_BAD_TP")
    return {"ok": not codes, "codes": tuple(codes), "sl": sl0,
            "tp2": tp2, "d": d}


# --------------------------------------------------- направленный план 3.6


def zone_entry(a: D, b: D, f: D, side: Side) -> D:
    """E(f): покупка ``b-f·w``, продажа ``a+f·w`` (w = b-a)."""
    w = b - a
    if w < 0:
        raise ValueError("RZ_BAD_ZONE_GEOMETRY")
    if side is Side.LONG:
        return b - f * w
    return a + f * w


def zone_entry_f64(a: float, b: float, f: float, side: Side) -> float:
    w = b - a
    if w < 0:
        raise ValueError("RZ_BAD_ZONE_GEOMETRY")
    return b - f * w if side is Side.LONG else a + f * w


def eq_position(d4: D, u4: D, x: D) -> D:
    """p = (x-D4)/(U4-D4); нулевой диапазон -> RZ_GEOMETRY."""
    if u4 <= d4:
        raise ValueError("RZ_GEOMETRY")
    return (x - d4) / (u4 - d4)


def eq_position_f64(d4: float, u4: float, x: float) -> float:
    if u4 <= d4:
        raise ValueError("RZ_GEOMETRY")
    return (x - d4) / (u4 - d4)


def p4(x: D, d4: D, u4: D) -> D:
    """p4(x) из таблицы контртрендовой пары."""
    return eq_position(d4, u4, x)


def eq_decision(policy: str, side: Side, p: D, e: D, *,
                h1_confirmed: Optional[bool] = None,
                rr_ok: Optional[bool] = None,
                p_lo: Optional[D] = None,
                p_hi: Optional[D] = None) -> tuple:
    """eq_policy для направленного плана (таблица 3.6).

    Возвращает (решение, причина); решения: ALLOW / WAIT_H1 / REJECT /
    UNKNOWN. ``p_lo``/``p_hi`` — позиции зоны (для observe).
    """
    if not (D(0) <= p <= D(1)):
        return "REJECT", "RZ_EQ_OUTSIDE"
    buy = side is Side.LONG
    if policy == "strict":
        ok = (D(0) <= p < D("0.5")) if buy else (D("0.5") < p <= D(1))
        return ("ALLOW", "OK") if ok else ("REJECT", "RZ_EQ_STRICT")
    if policy == "exclude_band":
        ok = (D(0) <= p < D("0.5") - e) if buy else \
             (D("0.5") + e < p <= D(1))
        return ("ALLOW", "OK") if ok else ("REJECT", "RZ_EQ_BAND")
    if policy == "observe":
        if p_lo is not None and p_hi is not None and \
                p_lo <= D("0.5") + e and p_hi >= D("0.5") - e:
            return "WAIT_H1", "RZ_EQ_OBSERVE"
        return eq_decision("strict", side, p, e)
    if policy == "relaxed":
        lo_ok = (D(0) <= p <= D("0.5") + e) if buy else \
                (D("0.5") - e <= p <= D(1))
        if not lo_ok:
            return "REJECT", "RZ_EQ_RELAXED"
        if h1_confirmed is None or rr_ok is None:
            return "UNKNOWN", "RZ_NO_CONTEXT"
        if h1_confirmed and rr_ok:
            return "ALLOW", "OK"
        return "REJECT", "RZ_EQ_RELAXED"
    raise ValueError("RZ_BAD_EQ_POLICY")


def fib_grid(low: D, high: D, f: D, origin: str, side: Side,
             *, require_premium: bool = True) -> Optional[D]:
    """Сетка 3.6: ориентация задаётся для продажи, покупка зеркальна
    относительно середины R2. ``None`` — отказ (обязательный Premium)."""
    if high < low:
        raise ValueError("RZ_BAD_ZONE_GEOMETRY")
    w = high - low
    mid = (low + high) / 2
    if origin == "low":
        sale = low + f * w
    elif origin == "high":
        sale = high - f * w
    else:
        raise ValueError("RZ_BAD_FIB_ORIGIN")
    if side is Side.SHORT:
        entry = sale
        if require_premium and not entry > mid:
            return None
        return entry
    entry = low + high - sale
    if require_premium and not entry < mid:
        return None
    return entry


def fib_grid_f64(low: float, high: float, f: float, origin: str,
                 side: Side, *, require_premium: bool = True) -> Optional[float]:
    if high < low:
        raise ValueError("RZ_BAD_ZONE_GEOMETRY")
    w = high - low
    mid = (low + high) / 2
    if origin == "low":
        sale = low + f * w
    elif origin == "high":
        sale = high - f * w
    else:
        raise ValueError("RZ_BAD_FIB_ORIGIN")
    if side is Side.SHORT:
        if require_premium and not sale > mid:
            return None
        return sale
    entry = low + high - sale
    if require_premium and not entry < mid:
        return None
    return entry


# ------------------------------------------- контртрендовая пара (3.6)


def pair_rule_close_below(rule: str, side: Side, d1: D, d2: D, u1: D,
                          u2: D, closes: Sequence[tuple],
                          t1: int, t2: int, delta: D) -> bool:
    """close_below / lower_structure / weak_first по таблице 3.6.

    ``closes`` — [(hour_slot, C1)] часовых закрытий; ``delta`` — δ (тик).
    """
    sell = side is Side.SHORT
    if rule == "lower_structure":
        if sell:
            return d2 < d1 and u2 < u1
        return u2 > u1 and d2 > d1
    if rule == "weak_first":
        # Счётчик допускает отсутствие одного контакта; условия
        # close_below сохраняются — контакты проверяются вызывающей стороной.
        rule = "close_below"
    if rule != "close_below":
        raise ValueError("RZ_BAD_PAIR_RULE")
    if sell:
        if not (d2 < d1):
            return False
        return any(t1 < j <= t2 and c < d1 - delta
                   for j, c in closes)
    if not (u2 > u1):
        return False
    return any(t1 < j <= t2 and c > u1 + delta for j, c in closes)


def pair_location_ok(rule: str, side: Side, q: D, *, u1: D, u2: D,
                     d1: D, d2: D, m4: D,
                     d4: Optional[D] = None,
                     u4: Optional[D] = None) -> bool:
    """pair_location (3.6/B11): правило задаётся именем режима матрицы.

    ``high_gt_0.5`` / ``high_gt_0.6`` / ``high_gt_0.7`` — оба
    ``p4(ui, D4, U4) > q`` при продаже либо оба ``p4(di, D4, U4) < 1−q``
    при покупке; ``whole_half`` — вся структура в половине родителя.
    ``D4``/``U4`` — общий родитель H4 (parent.dr_low/dr_high); нормировка
    строго по нему, а не по самой структуре."""
    sell = side is Side.SHORT
    if rule == "whole_half":
        if sell:
            return min(d1, d2) > m4
        return max(u1, u2) < m4
    if rule.startswith("high_gt_"):
        try:
            q_val = D(rule[len("high_gt_"):])
        except Exception as e:  # noqa: BLE001
            raise ValueError("RZ_BAD_PAIR_LOCATION") from e
        if q_val != q:
            raise ValueError("RZ_BAD_PAIR_LOCATION")
    elif rule == "high_gt_q":
        q_val = q
    else:
        raise ValueError("RZ_BAD_PAIR_LOCATION")
    if d4 is None or u4 is None:
        raise ValueError("RZ_PAIR_LOCATION_RANGE")
    if sell:
        return p4(u1, d4, u4) > q_val and p4(u2, d4, u4) > q_val
    return p4(d1, d4, u4) < D(1) - q_val and \
        p4(d2, d4, u4) < D(1) - q_val


def target_still_ahead(side: Side, *, first_anchor_high: Optional[D],
                       first_anchor_low: Optional[D], lows: Sequence[D],
                       highs: Sequence[D], m4: D, entry: D) -> bool:
    """Цель ещё впереди: от первого якоря R1 до разрешения цель не
    достигнута, и цена на нужной стороне середины."""
    sell = side is Side.SHORT
    if sell:
        if any(l <= m4 for l in lows):
            return False
        return entry > m4
    if any(h >= m4 for h in highs):
        return False
    return entry < m4


def pair_h1_premium_ok(side: Side, entry: D, d2: D, u2: D,
                       required: bool) -> bool:
    """Половина R2 при require_h1_premium."""
    if not required:
        return True
    if side is Side.SHORT:
        return entry > (d2 + u2) / 2
    return entry < (d2 + u2) / 2


def counter_pair_valid(r1: HourlyStructure, r2: HourlyStructure,
                       parent: RangeRef, cfg: RangeZoneConfig, *,
                       now_slot: int, opposite_between: Optional[bool] = None
                       ) -> tuple:
    """Жёсткие условия пары: (ok, reason_code)."""
    if r1.structure_id == r2.structure_id:
        return False, "RZ_SAME_STRUCTURE_ID"     # пересчёт ID — не пара
    if r1.parent_id != parent.range_id or r2.parent_id != parent.range_id:
        return False, "RZ_NO_PARENT"
    if r1.parent_id != r2.parent_id:
        return False, "RZ_PARENT_VERSION"
    if not (parent.dr_low <= r1.d < r1.u <= parent.dr_high
            and parent.dr_low <= r2.d < r2.u <= parent.dr_high):
        return False, "RZ_PAIR_OUTSIDE"
    if not (r2.confirm_idx > r1.confirm_idx):
        return False, "RZ_PAIR_ORDER"
    dt = r2.confirm_idx - r1.confirm_idx
    if not (0 < dt <= cfg.pair_ttl):
        return False, "RZ_PAIR_EXPIRED"
    opp = r2.opposite_bos_between if opposite_between is None \
        else opposite_between
    if opp:
        return False, "RZ_PAIR_INTERLEAVED"
    # Контакты: по два у обеих структур; weak_first допускает отсутствие
    # только одного у R1 (нижнего для продажи, верхнего для покупки).
    if r2.contacts_low < 2 or r2.contacts_high < 2:
        return False, "RZ_PAIR_CONTACTS"
    if cfg.pair_rule == "weak_first":
        # Продажа внутри бычьего 4h (parent.side LONG) — допустимо
        # отсутствие нижнего контакта R1; покупка внутри медвежьего —
        # отсутствие верхнего.
        if parent.side is Side.LONG:
            ok_weak = r1.contacts_high >= 2
        else:
            ok_weak = r1.contacts_low >= 2
        if not ok_weak:
            return False, "RZ_PAIR_CONTACTS"
    elif r1.contacts_low < 2 or r1.contacts_high < 2:
        return False, "RZ_PAIR_CONTACTS"
    if now_slot < r2.confirm_idx:
        return False, "RZ_PAIR_NOT_CONFIRMED"
    return True, "OK"


def counter_depth_ok(depth_ratio: D, max_fib_depth: D) -> bool:
    """(max H-d2)/(u2-d2) <= max_fib_depth по полным барам после t2."""
    return depth_ratio <= max_fib_depth


def reclaim_close_verdict(*, side: Side, t2: int, bars: Sequence[tuple],
                          e_fib: D, d2: D, u2: D, max_fib_depth: D,
                          reclaim_bars: int) -> tuple:
    """reclaim_close: (ok, reason). ``bars`` — [(idx, H, L, C)] полных
    баров после t2 до решения; окно возврата — ``reclaim_bars`` баров."""
    if u2 <= d2:
        return False, "RZ_BAD_ZONE_GEOMETRY"
    hs = [h for _, h, _, _ in bars]
    ls = [l for _, _, l, _ in bars]
    if side is Side.SHORT:
        if hs:
            depth = (max(hs) - d2) / (u2 - d2)
            if not counter_depth_ok(depth, max_fib_depth):
                return False, "RZ_FIB_DEPTH"
        if any(c > u2 for _, _, _, c in bars):
            return False, "RZ_R2_BROKEN"
        for j0, h, _, _ in bars:
            if h < e_fib:
                continue
            for idx, _, _, c in bars:
                if j0 <= idx <= j0 + reclaim_bars and c < e_fib:
                    return True, "OK"
        return False, "RZ_NO_RECLAIM_CLOSE"
    if ls:
        depth = (u2 - min(ls)) / (u2 - d2)
        if not counter_depth_ok(depth, max_fib_depth):
            return False, "RZ_FIB_DEPTH"
        if any(c < d2 for _, _, _, c in bars):
            return False, "RZ_R2_BROKEN"
    for j0, _, l, _ in bars:
        if l > e_fib:
            continue
        for idx, _, _, c in bars:
            if j0 <= idx <= j0 + reclaim_bars and c > e_fib:
                return True, "OK"
    return False, "RZ_NO_RECLAIM_CLOSE"


def counter_entry(variant: str, *, ob: Optional[ZoneRef],
                  ob_deadline_slot: int, now_slot: int, t2: int,
                  grid_level: Optional[D], grid_unused: bool,
                  rr_ok: Optional[bool], ob_rr_ok: Optional[bool],
                  next_bar_after_window: bool) -> tuple:
    """counter_entry: fib_only / ob_only / ob_first / best_known_rr.

    Возвращает (решение, причина, цена): ENTER_* / WAIT / REJECT.
    """
    if variant == "fib_only":
        if grid_level is None:
            return "REJECT", "RZ_NO_GRID", None
        if not grid_unused:
            return "REJECT", "RZ_LEVEL_USED", None
        if rr_ok is False:
            return "REJECT", "RZ_RR_NET_LOW", None
        return "ENTER_GRID", "OK", grid_level
    if variant == "ob_only":
        if ob is None:
            if now_slot <= ob_deadline_slot:
                return "WAIT", "RZ_OB_WAIT", None
            return "REJECT", "RZ_NO_OB", None
        if ob_rr_ok is False:
            return "REJECT", "RZ_RR_NET_LOW", None
        return "ENTER_OB", "OK", ob.lo
    if variant == "ob_first":
        if ob is not None:
            if ob_rr_ok is False:
                # Недостаточный RR найденного блока не разрешает замену.
                return "REJECT", "RZ_RR_NET_LOW", None
            return "ENTER_OB", "OK", ob.lo
        if now_slot <= ob_deadline_slot:
            return "WAIT", "RZ_OB_WAIT", None
        # Блока нет — сетка только со следующего бара после окна.
        if not next_bar_after_window:
            return "WAIT", "RZ_GRID_WAIT", None
        if grid_level is None or not grid_unused:
            return "REJECT", "RZ_LEVEL_USED", None
        return "ENTER_GRID", "OK", grid_level
    if variant == "best_known_rr":
        ob_ok = ob is not None and ob_rr_ok is not False
        grid_ok = grid_level is not None and grid_unused and rr_ok is not False
        if ob_ok and grid_ok:
            # При равенстве — OB; сравнение по чистому плановому RR.
            if (ob_rr_ok is True) and (rr_ok is True):
                return "ENTER_OB", "OK", ob.lo
            return "ENTER_OB", "OK", ob.lo
        if ob_ok:
            return "ENTER_OB", "OK", ob.lo
        if grid_ok:
            return "ENTER_GRID", "OK", grid_level
        if now_slot <= ob_deadline_slot:
            return "WAIT", "RZ_OB_WAIT", None
        return "REJECT", "RZ_NO_PLAN", None
    raise ValueError("RZ_BAD_COUNTER_ENTRY")


# ===========================================================================
# Генераторы кандидатов (3.6)
# ===========================================================================


def _stamp_fields(symbol: str, tf, created_idx: int, observed_idx: int,
                  observed_ts: datetime, segment_id: str,
                  config_hash: str) -> dict:
    """Штампы записи: момент наблюдения — закрытие слота observed_idx
    (A01 п.2.1.5: observed_at == open(observed_idx)+duration(tf))."""
    t = TF(tf)
    closed = _slot_open(observed_idx, t) + duration(t)
    return dict(symbol=symbol, tf=tf, created_idx=created_idx,
                observed_idx=observed_idx,
                observed_at_utc=closed,
                as_of_utc=closed,
                segment_id=segment_id, config_hash=config_hash)


def gen_ict_reversal(*, event: EventNote, level: D, zones: Sequence[ZoneRef],
                     side: Side, ref_price: D, plan: Optional[Plan],
                     interactions: Sequence[str] = (),
                     internal_sweep_id: Optional[str] = None,
                     symbol: str, tf, segment_id: str, config_hash: str,
                     now_idx: int) -> tuple:
    """ICT_REVERSAL: связать фактический уровень разворота с
    пересекающимися зонами того же направления и времени.

    Без явной связи — пустой список. Тег внутреннего свипа и все
    связанные взаимодействия добавляются отдельно. Базовый план один.
    """
    if event.idx > now_idx:
        raise ValueError("RZ_LOOKAHEAD")
    linked = [z for z in zones
              if z.side is side and z.lo <= level <= z.hi
              and z.created_idx <= event.idx
              and z.state not in (ZoneState.INVALID, ZoneState.EXPIRED)]
    if not linked:
        return ()
    out: list = []
    base_events = tuple(dict.fromkeys(
        (event.event_id, *interactions,
         *( (internal_sweep_id,) if internal_sweep_id else ()))))
    for z in sorted(linked, key=lambda x: x.zone_id):
        cid = record_id("cand", Scenario.ICT.value, symbol, TF(tf).value,
                        segment_id, config_hash, event.event_id, z.zone_id)
        if cid in (x.candidate_id for x in out):
            continue
        cand = ScenarioCandidate(
            **_stamp_fields(symbol, tf, event.idx, event.idx, event.ts,
                            segment_id, config_hash),
            candidate_id=cid,
            scenario_id=Scenario.ICT,
            variant_id="reversal",
            side=side,
            signal_bar_open_utc=as_utc(event.ts),
            base_key=event.test_key or event.event_id,
            range_refs=(),
            zone_refs=(z.zone_id,),
            # Разным зонам — разные события даже на одном баре.
            event_ids=tuple(dict.fromkeys(base_events + (z.zone_id,))),
            evidence=None,
            ref_price=ref_price,
            d1_zone_aligned=None,
            h4_zone_depth=None,
            plan=plan,
        )
        out.append(cand)
    return tuple(out)


def gen_deviation_reclaim(*, event: EventNote, side: Side, ref_price: D,
                          dr_break_mode: str, range_id: Optional[str] = None,
                          zone: Optional[ZoneRef] = None,
                          source: str = "zone",
                          plan: Optional[Plan] = None,
                          symbol: str, tf, segment_id: str, config_hash: str,
                          now_idx: int) -> tuple:
    """SCENARIO_DEVIATION_RECLAIM: возврат по 3.4.

    - DEVIATION_RECLAIM активной 4h-зоны/уровня; для края DR в оконном
      режиме допустим RANGE_DEVIATION_RECLAIM.
    - При immediate закрытие за защитным краем DR не даёт возврата.
    - Прокол тенью — отдельное событие уровня (не этот сценарий).
    - События одной и той же границы связываются единой причиной.
    """
    if event.idx > now_idx:
        raise ValueError("RZ_LOOKAHEAD")
    if event.detail == "wick_puncture" or event.kind == "wick_puncture":
        return ()                      # отдельное событие уровня
    if dr_break_mode not in ("immediate", "reclaim_window"):
        raise ValueError("RZ_BAD_DR_BREAK_MODE")
    # Тип границы берётся из типизированного поля события, а не из
    # непрозрачного префикса ID (B10).
    if event.kind == "range_reclaim":
        is_range_edge = True
    elif event.kind == "zone_reclaim":
        is_range_edge = False
    else:
        is_range_edge = range_id is not None and event.scenario is Scenario.DEV \
            and event.kind == ""
    if is_range_edge and dr_break_mode == "immediate":
        # В immediate режиме закрытие за краем — инвалидация, не возврат DR.
        return ()
    cause = event.test_key or event.event_id
    zone_id = zone.zone_id if zone is not None else None
    cid = record_id("cand", Scenario.DEV.value, symbol, TF(tf).value,
                    segment_id, config_hash, cause,
                    zone_id or range_id or "level",
                    "range" if is_range_edge else "zone")
    cand = ScenarioCandidate(
        **_stamp_fields(symbol, tf, event.idx, event.idx, event.ts,
                        segment_id, config_hash),
        candidate_id=cid,
        scenario_id=Scenario.DEV,
        variant_id="reclaim_window" if dr_break_mode == "reclaim_window"
        else "immediate",
        side=side,
        signal_bar_open_utc=as_utc(event.ts),
        base_key=cause,                     # единая причина границы
        range_refs=(range_id,) if range_id else (),
        zone_refs=(zone_id,) if zone_id else (),
        event_ids=(event.event_id,),
        evidence=None,
        ref_price=ref_price,
        d1_zone_aligned=None,
        h4_zone_depth=None,
        plan=plan,
    )
    return (cand,)


def gen_break_and_retest(*, event: EventNote, zone: ZoneRef,
                         break_idx: int, first_contact_idx: int,
                         observed_idx: int, zone_entry: str,
                         side: Side, ref_price: D,
                         reaction_ok: Optional[bool] = None,
                         plan: Optional[Plan] = None,
                         symbol: str, tf, segment_id: str, config_hash: str,
                         now_idx: int) -> tuple:
    """SCENARIO_BREAK_AND_RETEST: break_idx < first_contact_idx <=
    observed_idx новой роли с FLIP_RETESTED.

    ``retest_close`` — решение на реакции; ``observe``/``break_close``
    дают только метки (кандидат не выдаётся). Полный пробой одним баром
    без последующей реакции не является сделкой.
    """
    if observed_idx > now_idx:
        raise ValueError("RZ_LOOKAHEAD")
    if not (break_idx < first_contact_idx <= observed_idx):
        return ()
    # Только подтверждённый обратный ретест (FLIP_RETESTED) новой роли:
    # не BROKEN и не свеча самого пробоя (B10).
    if zone.state is not ZoneState.RETESTED:
        return ()
    if observed_idx <= break_idx:
        return ()
    if zone_entry in ("observe", "break_close"):
        return ()                      # только метки, сделки нет
    if zone_entry != "retest_close":
        return ()
    if reaction_ok is not True:
        return ()                      # ждём реакцию (отбой)
    cid = record_id("cand", Scenario.RETEST.value, symbol,
                    TF(tf).value, segment_id, config_hash,
                    zone.zone_id, str(break_idx), str(first_contact_idx))
    cand = ScenarioCandidate(
        **_stamp_fields(symbol, tf, break_idx, observed_idx, event.ts,
                        segment_id, config_hash),
        candidate_id=cid,
        scenario_id=Scenario.RETEST,
        variant_id=zone_entry,
        side=side,
        signal_bar_open_utc=as_utc(event.ts),
        base_key=zone.zone_id,
        range_refs=(),
        zone_refs=(zone.zone_id,),
        event_ids=(event.event_id,),
        evidence=None,
        ref_price=ref_price,
        d1_zone_aligned=None,
        h4_zone_depth=None,
        plan=plan,
    )
    return (cand,)


def gen_cascade_trend(*, parent: RangeRef, context_dir: str,
                      zones: Sequence[ZoneRef], variant: str,
                      h1: Optional[H1Sequence], cfg: RangeZoneConfig,
                      now_idx: int, now_slot: int,
                      test_slot: Optional[int] = None,
                      symbol: str, tf, segment_id: str,
                      config_hash: str, ref_price: Optional[D] = None,
                      plan: Optional[Plan] = None) -> tuple:
    """SCENARIO_DR_V2_CASCADE/trend: направление активного 4h согласовано
    с context_tf, внутри 4h есть подтверждённая зона его направления,
    старая неиспользованная зона — только с полной историей, после
    закрытого теста ждём младшее подтверждение не больше confirm_ttl
    полных 1h; без ветви direct новый часовой сигнал обязателен.
    """
    if parent.state is not RangeState.ACTIVE:
        return ()                       # не торговать из PENDING_STRETCH и т.п.
    want = "bull" if parent.side is Side.LONG else "bear"
    if context_dir not in ("bull", "bear", "neutral"):
        raise ValueError("RZ_BAD_CONTEXT_DIR")
    if context_dir != "neutral" and context_dir != want:
        return ()
    own = [z for z in zones if z.side is parent.side
           and z.state not in (ZoneState.INVALID, ZoneState.EXPIRED)]
    if not own:
        return ()
    # Старая неиспользованная зона — только при полной истории.
    stale = [z for z in own if z.used and not z.full_history]
    if stale:
        return ()
    confirmed = [z for z in own if z.test_no >= 1
                 or z.state is ZoneState.TESTED]
    if not confirmed:
        return ()
    # После закрытого теста — подтверждение в пределах confirm_ttl.
    if test_slot is not None and now_slot > test_slot + cfg.confirm_ttl:
        return ()
    if variant != "direct" and h1 is None:
        return ()
    if variant in ("h1_edge", "h1_quarter", "h1_ce"):
        want_f = {"h1_edge": D(0), "h1_quarter": D("0.25"),
                  "h1_ce": D("0.5")}[variant]
        if h1 is None or h1.sweep_idx is None or h1.bos_idx is None \
                or h1.ob is None or h1.ob_test_idx is None:
            return ()
        if not (h1.sweep_idx < h1.bos_idx < h1.ob.created_idx
                < h1.ob_test_idx <= now_idx):
            return ()
        if h1.ob.side is not parent.side:
            return ()
        # У этих ветвей, как и у h1_close: свип и BOS одной ноги,
        # lo4<=L[a1]<=hi4 (LONG) / зеркально и пересечение OB с зоной 4h.
        zone = confirmed[0]
        if h1.bos_leg_low is None or h1.bos_leg_high is None:
            return ()
        if parent.side is Side.LONG:
            inside = zone.lo <= h1.bos_leg_low <= zone.hi
        else:
            inside = zone.lo <= h1.bos_leg_high <= zone.hi
        if not inside:
            return ()
        if max(h1.ob.lo, zone.lo) > min(h1.ob.hi, zone.hi):
            return ()
        # Тест на f=want_f: цена коснулась E(f) зоны 4h.
        e_f = zone_entry(zone.lo, zone.hi, want_f, parent.side)
        if h1.ob_test_price is None or h1.ob_test_price != e_f:
            return ()
    if variant in ("h1_close", "h1_zone"):
        if h1 is None or h1.sweep_idx is None or h1.bos_idx is None:
            return ()
        if not (h1.sweep_idx < h1.bos_idx <= now_idx):
            return ()
        if h1.ob is None and variant == "h1_close":
            return ()
        if h1.ob is not None:
            # lo4 <= L[a1] <= hi4 (LONG) или зеркально; пересечение с 4h.
            if h1.bos_leg_low is None or h1.bos_leg_high is None:
                return ()
            zone = confirmed[0]
            if parent.side is Side.LONG:
                inside = zone.lo <= h1.bos_leg_low <= zone.hi
            else:
                inside = zone.lo <= h1.bos_leg_high <= zone.hi
            if not inside:
                return ()
            if max(h1.ob.lo, zone.lo) > min(h1.ob.hi, zone.hi):
                return ()
        if variant == "h1_close" and h1.near_edge_tested is not True:
            return ()
        if variant == "h1_close" and h1.bounce_up is not True:
            return ()
    zone = confirmed[0]
    entry = zone_entry(zone.lo, zone.hi,
                       cfg.entry_fill_frac if zone.kind is ZoneKind.OB
                       else D(0), parent.side)
    cid = record_id("cand", Scenario.CASCADE.value, "trend",
                    parent.range_id, zone.zone_id, variant)
    cand = ScenarioCandidate(
        **_stamp_fields(symbol, tf, parent.created_idx, now_idx,
                        zone.created_ts, segment_id, config_hash),
        candidate_id=cid,
        scenario_id=Scenario.CASCADE,
        variant_id="trend/" + variant,
        side=parent.side,
        signal_bar_open_utc=as_utc(zone.created_ts),
        base_key=parent.range_id,
        range_refs=(parent.range_id,),
        zone_refs=(zone.zone_id,),
        event_ids=tuple(dict.fromkeys(
            [z.source_event_id for z in confirmed if z.source_event_id]
            + ([h1.ob.source_event_id]
               if h1 is not None and h1.ob is not None
               and h1.ob.source_event_id else []))),
        evidence=None,
        ref_price=ref_price if ref_price is not None else entry,
        d1_zone_aligned=None,
        h4_zone_depth=None,
        plan=plan,
    )
    return (cand,)


def gen_cascade_counter(*, pair: PairState, parent: RangeRef,
                        entry_variant: str, entry: tuple,
                        cfg: RangeZoneConfig, now_idx: int, now_slot: int,
                        lows_since_anchor: Sequence[D] = (),
                        highs_since_anchor: Sequence[D] = (),
                        m4: Optional[D] = None, symbol: str, tf,
                        segment_id: str, config_hash: str,
                        plan: Optional[Plan] = None) -> tuple:
    """SCENARIO_DR_V2_CASCADE/counter: часовая пара против направления
    действующего 4h, ещё не достигнута середина родителя.

    Один результат на пару: после конца пары её ID погашается.
    """
    if now_idx < 0:
        raise ValueError("RZ_BAD_INDEX")
    # Одна действующая версия родителя H4 и согласованные t1/t2 (B11).
    if (pair.parent.range_id != parent.range_id
            or pair.parent.version != parent.version):
        return ()
    if pair.t1 != pair.r1.confirm_idx or pair.t2 != pair.r2.confirm_idx:
        return ()
    if not (pair.t1 < pair.t2 <= now_slot):
        return ()
    ok, reason = counter_pair_valid(pair.r1, pair.r2, parent, cfg,
                                    now_slot=now_slot)
    if not ok:
        return ()
    side = pair.side
    # Уже достигнутая середина — цель впереди обязательна.
    if m4 is not None:
        entry_price = entry[2] if entry[0].startswith("ENTER") else None
        if entry_price is not None and not target_still_ahead(
                side,
                first_anchor_high=pair.r1.u if side is Side.SHORT
                else None,
                first_anchor_low=pair.r1.d if side is Side.LONG else None,
                lows=lows_since_anchor, highs=highs_since_anchor,
                m4=m4, entry=entry_price):
            return ()
    if not entry or not entry[0].startswith("ENTER"):
        return ()                      # WAIT/REJECT не создают кандидата
    kind, _why, price = entry
    if price is None:
        return ()
    cid = record_id("cand", Scenario.CASCADE.value, "counter",
                    pair.r1.structure_id, pair.r2.structure_id, kind)
    ts = parent.anchor_ref_ts
    cand = ScenarioCandidate(
        **_stamp_fields(symbol, tf, parent.created_idx, now_idx, ts,
                        segment_id, config_hash),
        candidate_id=cid,
        scenario_id=Scenario.CASCADE,
        variant_id="counter/" + entry_variant,
        side=side,
        signal_bar_open_utc=as_utc(ts),
        base_key=parent.range_id,
        range_refs=(parent.range_id,),
        zone_refs=(pair.r2.structure_id,),
        event_ids=(pair.r1.structure_id, pair.r2.structure_id),
        evidence=None,
        ref_price=price,
        d1_zone_aligned=None,
        h4_zone_depth=None,
        plan=plan,
    )
    return (cand,)


# ===========================================================================
# 4.1 · Матрица ScenarioFilterPipeline
# ===========================================================================

FILTER_ORDER: tuple = (
    "d1_zone_aligned",
    "h4_zone_depth",
    "volume_engulf_confirm",
    "anti_climax_filter",
    "reclaim",
    "min_rr_to_target",
    "max_zone_retests",
)

_FILTER_REASON: dict = {
    "d1_zone_aligned": "RZ_D1_MISALIGNED",
    "h4_zone_depth": "RZ_H4_DEPTH",
    "volume_engulf_confirm": "RZ_X2_FAIL",
    "anti_climax_filter": "RZ_CLIMAX",
    "reclaim": "RZ_NO_RECLAIM",
    "min_rr_to_target": "RZ_RR_NET_LOW",
    "max_zone_retests": "RZ_RETEST_LIMIT",
}

# Жёсткие предпосылки по ветвям (таблица 4.1, колонка «Жёсткие
# предпосылки»). Ключи соответствуют FilterContext.preconditions.
REQUIRED_PRECONDITIONS: dict = {
    (Scenario.ICT, ""): ("reversal_chain",),
    (Scenario.DEV, ""): ("full_data", "active_version", "positive_geometry",
                         "protection", "risk_threshold",
                         "continuous_segment", "role_active",
                         "proven_exit_reclaim", "no_role_change"),
    (Scenario.RETEST, ""): ("full_data", "active_version",
                            "positive_geometry", "protection",
                            "risk_threshold", "close_beyond_buffer",
                            "role_change_confirmed", "retest_allowed",
                            "bounce_present"),
    (Scenario.CASCADE, "trend"): ("full_data", "active_version",
                                  "positive_geometry", "protection",
                                  "risk_threshold", "parent_active",
                                  "parent_direction", "left_anchor",
                                  "price_position", "variant_fixed",
                                  "fresh_h1_confirm"),
    (Scenario.CASCADE, "counter"): ("full_data", "active_version",
                                    "positive_geometry", "protection",
                                    "risk_threshold", "pair_valid",
                                    "pair_ttl_ok", "parent_saved",
                                    "direction_ok", "entry_rule_set",
                                    "target_unbroken"),
}

# Известные варианты внутри ветвей (B12): неизвестная ветвь отклоняется,
# пустой список предпосылок больше не даёт молчаливого допуска.
_KNOWN_VARIANTS: dict = {
    (Scenario.ICT, ""): ("reversal",),
    (Scenario.DEV, ""): ("reclaim_window", "immediate"),
    (Scenario.RETEST, ""): ("retest_close",),
    (Scenario.CASCADE, "trend"): ("direct", "h1_edge", "h1_quarter",
                                  "h1_ce", "h1_close", "h1_zone"),
    (Scenario.CASCADE, "counter"): ("fib_only", "ob_only", "ob_first",
                                    "best_known_rr"),
}

_PRECONDITION_REASON: dict = {
    "reversal_chain": "RZ_NO_REVERSAL_CHAIN",
    "full_data": "RZ_DATA_INCOMPLETE",
    "active_version": "RZ_STALE_VERSION",
    "positive_geometry": "RZ_BAD_GEOMETRY",
    "protection": "RZ_NO_PROTECTION",
    "risk_threshold": "RZ_RISK_GATE",
    "continuous_segment": "RZ_NOT_CONTINUOUS",
    "role_active": "RZ_ROLE_LOST",
    "proven_exit_reclaim": "RZ_DEV_NOT_PROVEN",
    "no_role_change": "RZ_ROLE_CHANGED",
    "close_beyond_buffer": "RZ_NO_BUFFER_CLOSE",
    "role_change_confirmed": "RZ_NO_ROLE_CHANGE",
    "retest_allowed": "RZ_NO_RETEST",
    "bounce_present": "RZ_NO_BOUNCE",
    "parent_active": "RZ_NOT_ACTIVE",
    "parent_direction": "RZ_DIR_MISMATCH",
    "left_anchor": "RZ_NO_ANCHOR",
    "price_position": "RZ_PRICE_POS",
    "variant_fixed": "RZ_VARIANT",
    "fresh_h1_confirm": "RZ_STALE_H1",
    "pair_valid": "RZ_PAIR_INVALID",
    "pair_ttl_ok": "RZ_PAIR_EXPIRED",
    "parent_saved": "RZ_NO_PARENT",
    "direction_ok": "RZ_DIR_MISMATCH",
    "entry_rule_set": "RZ_ENTRY_RULE",
    "target_unbroken": "RZ_TARGET_BROKEN",
}


@dataclass(frozen=True)
class FilterContext:
    """Неизменяемый общий набор входов для всех независимых фильтров."""

    preconditions: Mapping[str, bool] = field(default_factory=dict)
    d1_p: Optional[D] = None
    d1_available: bool = True
    h4_p: Optional[D] = None
    h4_available: bool = True
    x2_confirm: Optional[bool] = None
    x2_available: bool = True
    climax: Optional[bool] = None
    wait_confirmed: bool = False
    reclaim_done: bool = False
    rr_net: Optional[D] = None
    test_no: Optional[int] = None
    data_gap: bool = False
    error: bool = False            # сбой -> RZ_UNAVAILABLE


@dataclass(frozen=True)
class PipelineResult:
    """Итог по одному кандидату: все решения и первичная причина."""

    candidate_id: str
    decisions: tuple
    primary: Optional[FilterDecision]
    allowed: bool
    position_count: int
    unknown_count: int
    technical_warning: bool


class ScenarioFilterPipeline:
    """Матрица фильтров 4.1: существование сценария, качество плана и
    право на допуск разделены.

    - Жёсткая ошибка в одной ветви завершает только эту ветвь.
    - Все доступные решения вычисляются даже после первого отказа,
      затем выбирается первичная причина в порядке таблицы.
    - При отсутствии предпосылок — SKIP с причиной.
    - Позиция не размножается из-за нескольких тегов.
    """

    def __init__(self, cfg: RangeZoneConfig, *,
                 modes: Optional[Mapping[str, Mode]] = None,
                 h4_depth_limit: D = D("0.25"),
                 segment_id: str = "seg",
                 config_hash: str = "h") -> None:
        self.cfg = cfg
        self.modes = dict(modes or {})
        for fid in FILTER_ORDER:
            self.modes.setdefault(fid, Mode.OFF)
        unknown = set(self.modes) - set(FILTER_ORDER)
        if unknown:
            raise ValueError("RZ_BAD_FILTER_ID")
        for fid, mode in self.modes.items():
            if fid == "anti_climax_filter" and mode is not Mode.OFF \
                    and cfg.spike_policy == "off":
                raise ValueError("RZ_SPIKE_POLICY")
        # Порог глубины H4 по умолчанию 0.25; допустимый диапазон [0, 0.5) (B12).
        if not isinstance(h4_depth_limit, D) or not h4_depth_limit.is_finite() \
                or not (D(0) <= h4_depth_limit < D("0.5")):
            raise ValueError("RZ_H4_DEPTH_LIMIT")
        self.h4_depth_limit = h4_depth_limit
        self.segment_id = segment_id
        self.config_hash = config_hash

    # ------------------------------------------------------------- шаг

    def evaluate(self, candidate: ScenarioCandidate,
                 ctx: FilterContext) -> PipelineResult:
        """Полный обход фильтров по одному кандидату."""
        if ctx.error:
            dec = self._decision(candidate, FILTER_ORDER[0],
                                 Mode.OFF, Decision.UNKNOWN,
                                 "RZ_UNAVAILABLE", None, None)
            return PipelineResult(candidate.candidate_id, (dec,), dec,
                                  False, 0, 0, True)
        # Жёсткие предпосылки: неизвестная ветвь отклоняется, отсутствие
        # предпосылки -> SKIP с причиной.
        if candidate.scenario_id is Scenario.CASCADE:
            parts = candidate.variant_id.split("/", 1)
            key = (Scenario.CASCADE, parts[0] if parts else "")
            branch = parts[1] if len(parts) == 2 else ""
        else:
            key = (candidate.scenario_id, "")
            branch = candidate.variant_id
        known = (key in REQUIRED_PRECONDITIONS
                 and branch in _KNOWN_VARIANTS.get(key, ()))
        if not known:
            decs = tuple(
                self._decision(candidate, fid, self.modes[fid],
                               Decision.SKIP, "RZ_UNKNOWN_BRANCH",
                               None, None)
                for fid in FILTER_ORDER)
            return PipelineResult(candidate.candidate_id, decs, decs[0],
                                  False, 0, 0, False)
        required = REQUIRED_PRECONDITIONS[key]
        failed = [pid for pid in required
                  if not ctx.preconditions.get(pid, False)]
        if failed:
            reason = _PRECONDITION_REASON[failed[0]]
            decs = tuple(
                self._decision(candidate, fid, self.modes[fid],
                               Decision.SKIP, reason, None, None)
                for fid in FILTER_ORDER)
            primary = decs[0]
            return PipelineResult(candidate.candidate_id, decs, primary,
                                  False, 0, 0, False)
        # Все доступные решения даже после первого отказа.
        decs = tuple(self._filter_one(candidate, fid, ctx)
                     for fid in FILTER_ORDER)
        primary = self._primary(decs)
        blocked = any(d.result is Decision.BLOCK for d in decs)
        unknowns = [d for d in decs if d.result is Decision.UNKNOWN]
        unknown_count = len(unknowns)
        # Независимый BLOCK остаётся запретом при любом UNKNOWN другого
        # фильтра, независимо от порядка в таблице (B12).
        allowed = not blocked
        if not blocked and primary is not None \
                and primary.result is Decision.UNKNOWN:
            # ICT: первичный UNKNOWN — счётчик, не запрет; новая ветвь с
            # обязательным условием не допускается.
            allowed = candidate.scenario_id is Scenario.ICT
        position_count = 1 if allowed else 0
        return PipelineResult(candidate.candidate_id, decs, primary, allowed,
                              position_count, unknown_count, False)

    # ------------------------------------------------------- один фильтр

    def _filter_one(self, candidate: ScenarioCandidate, fid: str,
                    ctx: FilterContext) -> FilterDecision:
        mode = self.modes[fid]
        if mode is Mode.OFF:
            return self._decision(candidate, fid, mode, Decision.SKIP,
                                  "RZ_FILTER_OFF", None, None)
        gap = ctx.data_gap
        if fid == "d1_zone_aligned":
            if not ctx.d1_available or ctx.d1_p is None:
                return self._unknown(candidate, fid, mode, gap)
            p = ctx.d1_p
            if not (D(0) <= p <= D(1)):
                # Выход за границы: исходное число сохраняется (OUTSIDE).
                measured = p
                return self._fail(candidate, fid, mode, measured, None)
            if candidate.side is Side.LONG:
                ok = D(0) <= p < D("0.5")
            else:
                ok = D("0.5") < p <= D(1)
            measured = p
            if ok:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", measured, None)
            return self._fail(candidate, fid, mode, measured, None)
        if fid == "h4_zone_depth":
            if not ctx.h4_available or ctx.h4_p is None:
                return self._unknown(candidate, fid, mode, gap)
            raw = ctx.h4_p
            value = raw if candidate.side is Side.LONG else D(1) - raw
            ok = D(0) <= value <= self.h4_depth_limit
            if ok:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", value, self.h4_depth_limit)
            return self._fail(candidate, fid, mode, value,
                              self.h4_depth_limit)
        if fid == "volume_engulf_confirm":
            if not ctx.x2_available:
                return self._unknown(candidate, fid, mode, True)
            if ctx.x2_confirm is None:
                return self._unknown(candidate, fid, mode, gap)
            if ctx.x2_confirm:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", None, None)
            return self._fail(candidate, fid, mode, None, None)
        if fid == "anti_climax_filter":
            if ctx.climax is None:
                return self._unknown(candidate, fid, mode, gap)
            if ctx.climax is not True:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", None, None)
            if self.cfg.spike_policy == "wait_one":
                if ctx.wait_confirmed:
                    return self._decision(candidate, fid, mode,
                                          Decision.PASS, "OK", None, None)
                return self._fail(candidate, fid, mode, None, None,
                                  reason="RZ_WAIT_CONFIRM")
            return self._fail(candidate, fid, mode, None, None,
                              reason="RZ_CLIMAX")
        if fid == "reclaim":
            if candidate.scenario_id is not Scenario.ICT:
                return self._decision(candidate, fid, mode, Decision.SKIP,
                                      "RZ_NOT_APPLICABLE", None, None)
            if ctx.reclaim_done:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", None, None)
            return self._fail(candidate, fid, mode, None, None)
        if fid == "min_rr_to_target":
            if ctx.rr_net is None:
                return self._unknown(candidate, fid, mode, gap)
            if ctx.rr_net >= self.cfg.min_rr:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", ctx.rr_net, self.cfg.min_rr)
            return self._fail(candidate, fid, mode, ctx.rr_net,
                              self.cfg.min_rr)
        if fid == "max_zone_retests":
            if ctx.test_no is None:
                return self._decision(candidate, fid, mode, Decision.SKIP,
                                      "RZ_NOT_APPLICABLE", None, None)
            n = ctx.test_no
            ok = 1 <= n <= self.cfg.max_zone_retests
            measured = D(n)
            thr = D(self.cfg.max_zone_retests)
            if ok:
                return self._decision(candidate, fid, mode, Decision.PASS,
                                      "OK", measured, thr)
            return self._fail(candidate, fid, mode, measured, thr)
        raise ValueError("RZ_BAD_FILTER_ID")

    # ---------------------------------------------------------- утилиты

    def _decision(self, candidate: ScenarioCandidate, fid: str,
                  mode: Mode, result: Decision, reason: str,
                  measured: Optional[D],
                  threshold: Optional[D]) -> FilterDecision:
        return FilterDecision(
            symbol=candidate.symbol, tf=candidate.tf,
            created_idx=candidate.created_idx,
            observed_idx=candidate.observed_idx,
            observed_at_utc=candidate.observed_at_utc,
            as_of_utc=candidate.as_of_utc,
            segment_id=self.segment_id, config_hash=self.config_hash,
            candidate_id=candidate.candidate_id, stage="filter",
            filter_id=fid, mode=mode, result=result, reason_code=reason,
            measured=measured, threshold=threshold,
            would_block=False, blocks_live=False,
            synthetic_plan=False, plan_ref=None)

    def _unknown(self, candidate: ScenarioCandidate, fid: str, mode: Mode,
                 data_gap: bool) -> FilterDecision:
        reason = "RZ_DATA_GAP" if data_gap else "RZ_NO_CONTEXT"
        return self._decision(candidate, fid, mode, Decision.UNKNOWN,
                              reason, None, None)

    def _fail(self, candidate: ScenarioCandidate, fid: str, mode: Mode,
              measured: Optional[D], threshold: Optional[D],
              *, reason: Optional[str] = None) -> FilterDecision:
        reason = reason or _FILTER_REASON[fid]
        if mode is Mode.SHADOW:
            return replace(self._decision(candidate, fid, mode,
                                          Decision.WOULDBLOCK, reason,
                                          measured, threshold),
                           would_block=True)
        return replace(self._decision(candidate, fid, mode, Decision.BLOCK,
                                      reason, measured, threshold),
                       blocks_live=True)

    @staticmethod
    def _primary(decs: Sequence[FilterDecision]) -> Optional[FilterDecision]:
        """Первичная причина в порядке таблицы 4.1."""
        for d in decs:
            if d.result in (Decision.WOULDBLOCK, Decision.BLOCK,
                            Decision.UNKNOWN):
                return d
        for d in decs:
            if d.result is Decision.PASS:
                return d
        return decs[0] if decs else None


# ===========================================================================
# Шаг цены: оценка на прогреве (без заглядывания вперёд)
# ===========================================================================


def grid_consistent(prices: Sequence[D], tick: D) -> bool:
    """Все цены кратны шагу (Decimal, без допуска)."""
    if tick <= 0:
        return False
    for p in prices:
        if p <= 0:
            return False
        if (p / tick) != (p / tick).to_integral_value():
            return False
    return True


def estimate_tick_min_delta(warmup_prices: Sequence[D]) -> Optional[D]:
    """Минимум положительных разностей соседних уникальных отсортированных
    цен прогрева (Decimal). Плоский ряд -> None (RZ_TICK_UNKNOWN).

    Использует только прогрев: значения после прогрева не передаются,
    поэтому оценка не зависит от будущего минимума разностей.
    """
    uniq = sorted(set(warmup_prices))
    deltas = [b - a for a, b in zip(uniq, uniq[1:]) if b > a]
    if not deltas:
        return None
    return min(deltas)
