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
import json
from collections import Counter, deque
from .contracts import Entry, Interaction, ZoneObject, canonical_json, to_canonical
from .range_engine import (RangeEngine, AnchorEpisode, EdgeContact, SweepProof,
                           NoRebalanceProof, fractal_low, fractal_high, bos_confirmed)
from .zone_engine import ZoneLifecycleEngine, detect_fvg, detect_ob, fill_bucket
from .time_gaps import WilderATR, true_range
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
    kind: str = ""
    symbol: str = ""
    segment_id: str = ""
    role_version: Optional[int] = None
    side: Optional[Side] = None
    # "zone_reclaim"|"range_reclaim"|"wick_puncture"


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
    events: tuple = ()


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
                 config_hash: Optional[str] = None, video: bool = False,
                 modes: Optional[Mapping[str, Mode]] = None) -> None:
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
        self._retired: set = set()
        self.closures: list = []
        self.calls = {"range": 0, "zone": 0, "candle": 0}
        self._ranges: list = []
        self._zones: list = []
        self._last_h4: Optional[Bar] = None
        self._candle = CandleVolumeEvaluator(cfg)
        self.video = video
        self.modes = dict(modes or {})
        self._tape = []
        self._frames = {}
        self._watches = {}
        self._orders = {}
        self._hourly = deque(maxlen=2)
        self.quality = {}
        self._segment = segment_id
        self._profile = config_hash or record_id(cfg, video, self.modes)
        self.stats = Counter()

    @property
    def events(self):
        return tuple(self._tape)

    def frame(self, tf):
        if tf not in self._frames:
            self._frames[tf] = _Frame(self, tf)
        return self._frames[tf]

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
        if (candidate.candidate_id in self._delivered or candidate.candidate_id in self._retired
                or any(x.candidate.candidate_id == candidate.candidate_id for x in self._pending)):
            return                              # повторная доставка гасится
        if not candidate.candidate_id or not self._identity_ok(candidate):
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
        self._retired.update(it.candidate.candidate_id for it, _ in expired)
        # 2. Новые кандидаты: причинность, идентичность, дедуп.
        for cand in new_candidates:
            if cand.observed_idx > bar.idx:
                raise ValueError("RZ_LOOKAHEAD")
            if not cand.candidate_id or cand.symbol != bar.symbol or cand.as_of_utc > _closed(bar):
                continue
            if not self._identity_ok(cand):
                continue
            if (cand.candidate_id in self._delivered or cand.candidate_id in self._retired
                    or parent_lost or zone_broken):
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
        if bc.o is None or bc.c is None:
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
            self.calls["candle"] += 1
        self._last_h4 = bar

    def _cancel(self, reason, predicate=lambda key: True):
        for key in list(self._watches):
            if predicate(key):
                del self._watches[key]
        for cid, (key, candidate) in tuple(self._orders.items()):
            if predicate(key):
                del self._orders[cid]
                self._retired.add(cid)
                self.frame(TF.H4).emit("cancel", reason, candidate.side,
                                       (cid,), candidate=candidate)

    def _step_limits(self, slot, T):
        # Only open intentions can be withdrawn. A completed M15 precedes
        # structural changes at its close. Never mutate a filled plan.
        if slot is None:
            return
        for cid, (key, cand) in tuple(self._orders.items()):
            p = cand.plan
            buy = cand.side is Side.LONG
            if slot.open_ts < p.earliest_open_utc:
                continue
            if slot.l <= p.limit_price if buy else slot.h >= p.limit_price:
                del self._orders[cid]
                continue
            ahead = slot.h >= p.tp2 if buy else slot.l <= p.tp2
            if ahead or T >= p.limit_deadline_utc:
                del self._orders[cid]
                self._retired.add(cid)
                self.frame(TF.H4).emit("cancel", "TARGET_FIRST" if ahead else "ORDER_TTL",
                                       cand.side, (cid,), candidate=cand)

    def _reset(self, reason, expired):
        self._cancel(reason)
        for it in self._pending:
            self._retired.add(it.candidate.candidate_id)
            expired.append((it, reason))
        self._pending.clear()
        self._hourly.clear()

    def on_slot(self, T: datetime, slot: Optional[Slot15],
                new_candidates: Sequence = (),
                parent_lost: bool = False,
                zone_broken: bool = False, *, tick: Optional[D] = None) -> FlowCloseResult:
        T = as_utc(T)
        cfg = self.cfg if tick is None or tick == self.cfg.tick_size else replace(self.cfg, tick_size=tick)
        if T == self.cursor_T and cfg != self.cfg:
            raise ValueError("RZ_SLOT_CONFLICT")
        run, resets, closed = self.gaps.on_slot(T, slot)
        if T == self.cursor_T:
            return FlowCloseResult(T, pending=self.pending, run=run)
        self.cursor_T = T
        start = len(self._tape)
        out, emitted, expired = [], [], []
        self.stats["slots"] += 1
        if self._segment is None:
            self._segment = record_id(self.symbol, T, "segment")
            self.segment_id = self._segment
        if cfg == self.cfg:
            self._step_limits(slot, T)
        if run == 1 or parent_lost or zone_broken:
            self._reset("DATA_GAP" if run else "PARENT_LOST" if parent_lost else "ZONE_BROKEN", expired)
        if run == 1:
            self._segment = record_id(self.symbol, T, "gap")
            self.segment_id = self._segment
            for tf in (TF.H4, TF.H1):
                self._frames.pop(tf, None)
            self._last_h4 = None
            self._ranges.clear()
            self._zones.clear()
        for tf in resets:
            self._frames.pop(tf, None)
            self.stats["reset_" + tf.value] += 1
        if cfg != self.cfg:
            self._reset("TICK_CHANGED", expired)
            self.cfg = cfg
            self._profile = record_id(cfg, self.video, self.modes)
            self.config_hash = self._profile
            for f in self._frames.values():
                f.change_profile()
        for order, tf in enumerate(_TF_ORDER):
            for bc in closed:
                if bc.tf is not tf:
                    continue
                bar = self._bar_from_bucket(bc)
                cl = Closure(self.symbol or "", tf, order, bc.quality, bar, bc)
                out.append(cl)
                self.closures.append(cl)
                self.quality[tf.value] = dict(status=bc.quality, present=bc.present,
                                              as_of_utc=T)
                if bar is None:
                    self._frames.pop(tf, None)
                    continue
                f = self.frame(tf)
                if tf is TF.H4:
                    self._run_working_h4(bar)
                    res = self.on_close(bar, new_candidates, parent_lost, zone_broken)
                    emitted.extend(res.emitted)
                    expired.extend(res.expired)
                    new_candidates = ()
                f.advance(bar)
                if tf in (TF.W1, TF.D1) and TF.H4 in self._frames:
                    self.frame(TF.H4).sync_parent()
                if tf in (TF.H1, TF.H4) and not parent_lost and not zone_broken:
                    f.route(emitted)
        return FlowCloseResult(T, tuple(out), tuple(emitted), self.pending,
                               tuple(expired), run, tuple(self._tape[start:]))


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
    symbol: str = ""
    segment_id: str = ""
    parent_version: Optional[int] = None
    contact_slot: Optional[int] = None
    reaction_idx: Optional[int] = None
    break_idx: Optional[int] = None
    config_hash: str = ""
    tf: Optional[TF] = None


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
    symbol: str = ""
    segment_id: str = ""
    config_hash: str = ""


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
    parent_version: int = 1
    anchor_idx: Optional[int] = None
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
    closes: tuple = ()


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
    if not parent.range_id or parent.state is not RangeState.ACTIVE:
        return False, "RZ_NO_PARENT"
    if not r1.structure_id or not r2.structure_id or r1.structure_id == r2.structure_id:
        return False, "RZ_SAME_STRUCTURE_ID"     # пересчёт ID — не пара
    if r1.parent_id != parent.range_id or r2.parent_id != parent.range_id:
        return False, "RZ_NO_PARENT"
    if not r1.parent_version == r2.parent_version == parent.version:
        return False, "RZ_PARENT_VERSION"
    direction = "down" if parent.side is Side.LONG else "up"
    if not r1.direction == r2.direction == direction or not r1.r1_finished:
        return False, "RZ_PAIR_DIRECTION"
    if not r1.bos_idx <= r1.confirm_idx < r2.bos_idx <= r2.confirm_idx:
        return False, "RZ_PAIR_ORDER"
    if r2.anchor_idx is not None and r2.anchor_idx <= r1.confirm_idx:
        return False, "RZ_PAIR_ORDER"
    if r1.parent_id != r2.parent_id:
        return False, "RZ_PARENT_VERSION"
    if not (parent.dr_low <= r1.d < r1.u <= parent.dr_high
            and parent.dr_low <= r2.d < r2.u <= parent.dr_high):
        return False, "RZ_PAIR_OUTSIDE"
    if not (r2.confirm_idx > r1.confirm_idx):
        return False, "RZ_PAIR_ORDER"
    dt = r2.confirm_idx - r1.confirm_idx
    if not (0 < dt <= cfg.pair_ttl) or now_slot > r1.confirm_idx + cfg.pair_ttl:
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
    trade = Side.SHORT if parent.side is Side.LONG else Side.LONG
    q = D(cfg.pair_location.split("_")[-1]) if cfg.pair_location != "whole_half" else D("0.5")
    if not pair_location_ok(cfg.pair_location, trade, q, u1=r1.u, u2=r2.u,
                            d1=r1.d, d2=r2.d, m4=parent.eq,
                            d4=parent.dr_low, u4=parent.dr_high):
        return False, "RZ_PAIR_LOCATION"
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
                  next_bar_after_window: bool, grid_rr: Optional[D] = None,
                  ob_rr: Optional[D] = None) -> tuple:
    """counter_entry: fib_only / ob_only / ob_first / best_known_rr.

    Возвращает (решение, причина, цена): ENTER_* / WAIT / REJECT.
    """
    if now_slot < t2:
        return "WAIT", "RZ_PAIR_NOT_CONFIRMED", None
    if ob is not None and (ob.created_idx > min(now_slot, ob_deadline_slot)
                           or ob.kind is not ZoneKind.OB or ob.used
                           or ob.state in (ZoneState.INVALID, ZoneState.EXPIRED, ZoneState.BROKEN)):
        ob = None
    ob_price = (ob.hi if ob.side is Side.LONG else ob.lo) if ob else None
    if variant == "fib_only":
        if grid_level is None:
            return "REJECT", "RZ_NO_GRID", None
        if not grid_unused:
            return "REJECT", "RZ_LEVEL_USED", None
        if rr_ok is not True:
            return "REJECT", "RZ_RR_NET_LOW", None
        return "ENTER_GRID", "OK", grid_level
    if variant == "ob_only":
        if ob is None:
            if now_slot <= ob_deadline_slot:
                return "WAIT", "RZ_OB_WAIT", None
            return "REJECT", "RZ_NO_OB", None
        if ob_rr_ok is not True:
            return "REJECT", "RZ_RR_NET_LOW", None
        return "ENTER_OB", "OK", ob_price
    if variant == "ob_first":
        if ob is not None:
            if ob_rr_ok is not True:
                # Недостаточный RR найденного блока не разрешает замену.
                return "REJECT", "RZ_RR_NET_LOW", None
            return "ENTER_OB", "OK", ob_price
        if now_slot <= ob_deadline_slot:
            return "WAIT", "RZ_OB_WAIT", None
        # Блока нет — сетка только со следующего бара после окна.
        if not next_bar_after_window:
            return "WAIT", "RZ_GRID_WAIT", None
        if grid_level is None or not grid_unused:
            return "REJECT", "RZ_LEVEL_USED", None
        if rr_ok is not True:
            return "REJECT", "RZ_RR_NET_LOW", None
        return "ENTER_GRID", "OK", grid_level
    if variant == "best_known_rr":
        ob_ok = ob is not None and ob_rr_ok is True
        grid_ok = grid_level is not None and grid_unused and rr_ok is True
        if ob_ok and grid_ok:
            if grid_rr is None or ob_rr is None or min(grid_rr, ob_rr) <= 0:
                return "REJECT", "RZ_RR_UNKNOWN", None
            if grid_rr > ob_rr:
                return "ENTER_GRID", "OK", grid_level
        if ob_ok:
            return "ENTER_OB", "OK", ob_price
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


def _identity(ref, symbol, segment, profile):
    return (ref.symbol in ("", symbol) and ref.segment_id in ("", segment)
            and ref.config_hash in ("", profile))


def _cause(event, scenario, symbol, tf, segment, side, zone=None):
    if (not event.event_id or event.scenario is not scenario
            or event.symbol not in ("", symbol) or event.segment_id not in ("", segment)
            or event.side not in (None, side) or event.idx < 0
            or event.ts != _slot_open(event.idx, TF(tf)) + duration(TF(tf))):
        return False
    return zone is None or (zone.zone_id and event.zone_id == zone.zone_id
        and zone.side is side and zone.created_idx <= event.idx
        and zone.created_ts <= event.ts and zone.tf in (None, TF(tf))
        and event.role_version == zone.role_version
        and zone.source_event_id == event.event_id)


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
    if (not _cause(event, Scenario.ICT, symbol, tf, segment_id, side)
            or any(not x for x in interactions)):
        return ()
    linked = [z for z in zones
              if z.zone_id and z.side is side and z.lo <= level <= z.hi
              and _identity(z, symbol, segment_id, config_hash)
              and z.created_ts <= event.ts and z.tf in (None, TF(tf))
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
                        segment_id, config_hash, event.event_id, z.zone_id, z.role_version)
        if cid in (x.candidate_id for x in out):
            continue
        cand = ScenarioCandidate(
            **_stamp_fields(symbol, tf, event.idx, event.idx, event.ts,
                            segment_id, config_hash),
            candidate_id=cid,
            scenario_id=Scenario.ICT,
            variant_id="reversal",
            side=side,
            signal_bar_open_utc=_slot_open(event.idx, TF(tf)),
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
    if TF(tf) is not TF.H4 or event.kind not in ("range_reclaim", "zone_reclaim"):
        return ()
    is_range_edge = event.kind == "range_reclaim"
    if not _cause(event, Scenario.DEV, symbol, tf, segment_id, side,
                  None if is_range_edge else zone):
        return ()
    if is_range_edge and not range_id:
        return ()
    if zone and (not zone.zone_id or zone.side is not side or zone.created_ts > event.ts
                 or not _identity(zone, symbol, segment_id, config_hash)):
        return ()
    if not is_range_edge and (not zone or zone.state is not ZoneState.RECLAIMED
                              or zone.reaction_idx != event.idx):
        return ()
    if is_range_edge and dr_break_mode == "immediate":
        # В immediate режиме закрытие за краем — инвалидация, не возврат DR.
        return ()
    cause = event.test_key or event.event_id
    zone_id = zone.zone_id if zone is not None else None
    cid = record_id("cand", Scenario.DEV.value, symbol, TF(tf).value,
                    segment_id, config_hash, cause,
                    zone_id, range_id, zone.role_version if zone else None,
                    "range" if is_range_edge else "zone")
    cand = ScenarioCandidate(
        **_stamp_fields(symbol, tf, event.idx, event.idx, event.ts,
                        segment_id, config_hash),
        candidate_id=cid,
        scenario_id=Scenario.DEV,
        variant_id="reclaim_window" if dr_break_mode == "reclaim_window"
        else "immediate",
        side=side,
        signal_bar_open_utc=_slot_open(event.idx, TF(tf)),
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
    if (TF(tf) is not TF.H4 or event.idx != observed_idx
            or not _cause(event, Scenario.RETEST, symbol, tf, segment_id, side, zone)
            or not _identity(zone, symbol, segment_id, config_hash)
            or zone.role_version != 2 or zone.kind not in (ZoneKind.IFVG, ZoneKind.BREAKER, ZoneKind.FLIP)
            or zone.first_contact_idx != first_contact_idx or zone.break_idx != break_idx
            or zone.reaction_idx != observed_idx):
        return ()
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
                    zone.zone_id, zone.role_version, event.event_id, break_idx, first_contact_idx)
    cand = ScenarioCandidate(
        **_stamp_fields(symbol, tf, break_idx, observed_idx, event.ts,
                        segment_id, config_hash),
        candidate_id=cid,
        scenario_id=Scenario.RETEST,
        variant_id=zone_entry,
        side=side,
        signal_bar_open_utc=_slot_open(event.idx, TF(tf)),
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
    if (variant not in _KNOWN_VARIANTS[Scenario.CASCADE, "trend"]
            or not parent.range_id or not _identity(parent, symbol, segment_id, config_hash)):
        return ()
    out = {}
    for z in sorted(zones, key=lambda z: (z.zone_id, z.role_version, z.test_no)):
        if (not z.zone_id or not z.source_event_id or z.side is not parent.side
                or z.used or not z.full_history or z.kind not in (ZoneKind.OB, ZoneKind.FVG)
                or not _identity(z, symbol, segment_id, config_hash)
                or z.parent_version != parent.version or z.tf not in (None, TF.H4)
                or not parent.dr_low <= z.lo < z.hi <= parent.dr_high
                or z.state not in (ZoneState.TESTED, ZoneState.PARTIAL,
                                   ZoneState.RECLAIMED, ZoneState.ACTIVE)
                or (z.test_no < 1 and z.state is not ZoneState.TESTED
                    and not (variant == "direct" and z.tf is TF.H4 and z.state is ZoneState.ACTIVE))):
            continue
        start = z.contact_slot if z.contact_slot is not None else test_slot
        if start is None or not start <= now_slot <= start + cfg.confirm_ttl:
            continue
        events = [z.source_event_id]
        entry = zone_entry(z.lo, z.hi, cfg.entry_fill_frac if z.kind is ZoneKind.OB
                           else D(0), parent.side)
        if variant != "direct":
            if not h1 or not h1.ob:
                continue
            ob = h1.ob
            if (ob.side is not parent.side or not ob.source_event_id or not ob.zone_id
                    or not _identity(ob, symbol, segment_id, config_hash)
                    or ob.tf not in (None, TF.H1) or ob.parent_version != parent.version
                    or ob.state in (ZoneState.EXPIRED, ZoneState.INVALID, ZoneState.BROKEN)
                    or ob.kind not in (ZoneKind.OB, ZoneKind.FVG)
                    or not start < ob.created_idx <= now_slot
                    or max(ob.lo, z.lo) > min(ob.hi, z.hi)):
                continue
            events.append(ob.source_event_id)
            if variant != "h1_zone":
                edge = h1.bos_leg_low if parent.side is Side.LONG else h1.bos_leg_high
                if (ob.kind is not ZoneKind.OB or edge is None or not z.lo <= edge <= z.hi
                        or None in (h1.sweep_idx, h1.bos_idx, h1.ob_test_idx)
                        or not start < h1.sweep_idx < h1.bos_idx <= ob.created_idx
                        < h1.ob_test_idx <= now_slot):
                    continue
                if variant == "h1_close":
                    if not (h1.near_edge_tested and h1.bounce_up):
                        continue
                else:
                    frac = {"h1_edge": D(0), "h1_quarter": D(".25"), "h1_ce": D(".5")}[variant]
                    entry = zone_entry(ob.lo, ob.hi, frac, parent.side)
                    if h1.ob_test_price != entry:
                        continue
            else:
                entry = zone_entry(ob.lo, ob.hi, cfg.entry_fill_frac, parent.side)
        closed = _slot_open(now_idx, TF(tf)) + duration(TF(tf))
        if z.created_ts > closed or (variant != "direct" and h1.ob.created_ts > closed):
            continue
        cid = record_id("cand", symbol, TF(tf), segment_id, config_hash,
                        Scenario.CASCADE, "trend", parent.range_id, parent.version,
                        z.zone_id, z.role_version, z.test_no, events, variant)
        out[cid] = ScenarioCandidate(
            **_stamp_fields(symbol, tf, min(parent.created_idx, now_idx), now_idx,
                            closed, segment_id, config_hash),
            candidate_id=cid, scenario_id=Scenario.CASCADE,
            variant_id="trend/" + variant, side=parent.side,
            signal_bar_open_utc=_slot_open(now_idx, TF(tf)), base_key=parent.range_id,
            range_refs=(parent.range_id,), zone_refs=(z.zone_id,),
            event_ids=tuple(dict.fromkeys(events)), evidence=None,
            ref_price=ref_price if ref_price is not None else entry,
            d1_zone_aligned=None, h4_zone_depth=None, plan=plan)
    return tuple(out.values())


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
    if (pair.parent != parent or not _identity(parent, symbol, segment_id, config_hash)
            or side is parent.side or m4 is None or m4 != parent.eq
            or entry_variant not in _KNOWN_VARIANTS[Scenario.CASCADE, "counter"]
            or not entry or len(entry) != 3 or entry[0] not in ("ENTER_OB", "ENTER_GRID")
            or (entry_variant == "fib_only" and entry[0] != "ENTER_GRID")
            or (entry_variant == "ob_only" and entry[0] != "ENTER_OB")
            or not (lows_since_anchor if side is Side.SHORT else highs_since_anchor)):
        return ()
    if not pair_rule_close_below(cfg.pair_rule, side, pair.r1.d, pair.r2.d,
                                 pair.r1.u, pair.r2.u, pair.closes, pair.t1,
                                 pair.t2, cfg.tick_size):
        return ()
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
    if price is None or not pair_h1_premium_ok(side, price, pair.r2.d,
                                               pair.r2.u, cfg.require_h1_premium):
        return ()
    cid = record_id("cand", symbol, TF(tf), segment_id, config_hash,
                    parent.range_id, parent.version, entry_variant,
                    Scenario.CASCADE.value, "counter",
                    pair.r1.structure_id, pair.r2.structure_id, kind)
    ts = _slot_open(now_idx, TF(tf))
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
    wait_confirmed: bool = False  # compatibility only, never proof
    wait_bar: Optional[Bar] = None
    next_bar: Optional[Bar] = None
    next_segment: Optional[str] = None
    next_sma_ratio: Optional[D] = None
    deadline_idx: Optional[int] = None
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
        required_unknown = any(d.mode in (Mode.VETO, Mode.LIVE) for d in unknowns)
        allowed = not blocked and (candidate.scenario_id is Scenario.ICT or not required_unknown)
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
                b = ctx.wait_bar
                if (b is not None and b.symbol == candidate.symbol and b.tf is candidate.tf
                        and b.idx == candidate.observed_idx and ctx.deadline_idx is not None
                        and CandleVolumeEvaluator(self.cfg).wait_one(
                            {"climax": True}, "climax", cur_bar=b, next_bar=ctx.next_bar,
                            side=candidate.side, cur_segment=candidate.segment_id,
                            next_segment=ctx.next_segment, vol_vs_sma=ctx.next_sma_ratio,
                            structure_ok=ctx.preconditions.get("active_version"),
                            deadline_ok=b.idx + 1 <= ctx.deadline_idx,
                            is_ict=candidate.scenario_id is Scenario.ICT) is True):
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
            segment_id=candidate.segment_id, config_hash=candidate.config_hash,
            candidate_id=candidate.candidate_id, stage="filter",
            filter_id=fid, mode=mode, result=result, reason_code=reason,
            measured=measured, threshold=threshold,
            would_block=False, blocks_live=False,
            synthetic_plan=candidate.plan is not None,
            plan_ref=record_id(candidate.plan) if candidate.plan else None)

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


# A single immutable publication stream for measurement, inspection and audit.
@dataclass(frozen=True)
class FlowEvent:
    event_id: str
    kind: str
    available_utc: datetime
    reason: str
    payload: str
    candidate: Optional[ScenarioCandidate] = None

    @property
    def plan(self):
        return self.candidate.plan if self.candidate else None

    def as_dict(self):
        return json.loads(self.payload)


def metadata_rz(candidate, result, *, snapshot, zones, ctx, quality, deadline=None):
    """Serialize an already evaluated decision. Never re-run filters on export."""
    raw = ctx.h4_p
    depth = (None if raw is None else raw if candidate.side is Side.LONG else 1 - raw)
    denial = next((d for d in result.decisions if d.blocks_live or
                   (d.mode in (Mode.VETO, Mode.LIVE) and d.result is Decision.UNKNOWN
                    and candidate.scenario_id is not Scenario.ICT)), result.primary)
    return to_canonical(dict(
        schema=1, algorithm="RZ-v0.5", symbol=candidate.symbol, tf=candidate.tf,
        as_of_utc=candidate.as_of_utc, observed_at_utc=candidate.observed_at_utc,
        segment_id=candidate.segment_id, config_hash=candidate.config_hash,
        candidate_id=candidate.candidate_id, cause_ids=candidate.event_ids,
        scenario=candidate.scenario_id, branch=candidate.variant_id, side=candidate.side,
        dr=snapshot, zones=zones, p4=raw, depth=depth, quality=quality,
        available=dict(h4=ctx.h4_available, d1=ctx.d1_available, x2=ctx.x2_available),
        filters=result.decisions, primary=result.primary.reason_code if result.primary else None,
        allowed=result.allowed, deadline=deadline, plan=candidate.plan,
        plan_reason=None if candidate.plan else "NO_PLAN",
        reason="OK" if result.allowed else denial.reason_code if denial else "UNAVAILABLE"))


def _closed(bar):
    return bar.open_ts + duration(bar.tf)


def _edges(bar, basis):
    return (min(bar.o, bar.c), max(bar.o, bar.c)) if basis == "body" else (bar.l, bar.h)


@dataclass(frozen=True)
class _Pivot:
    key: str
    idx: int
    known: datetime
    edge: str
    level: D
    target: D


@dataclass
class _Role:
    engine: ZoneLifecycleEngine
    available: datetime
    cause: str
    contact: Optional[datetime] = None
    reaction: Optional[datetime] = None
    fill: Optional[D] = None
    first: Optional[int] = None
    extreme_idx: Optional[int] = None
    extreme: Optional[D] = None
    break_idx: Optional[int] = None

    @property
    def z(self):
        return self.engine.zone

    def snapshot(self):
        z = self.z
        return dict(zone_id=z.zone_id, role_version=z.role_version, zone_kind=z.zone_kind,
                    side=z.side, state=z.state, lo=z.lo, hi=z.hi, avail_ts=self.available,
                    anchor_ref_ts=z.anchor_ref_ts, source_indices=z.source_indices,
                    test_no=z.test_no, contact_utc=self.contact, reaction_utc=self.reaction,
                    break_utc=_slot_open(self.break_idx+1, z.tf) if self.break_idx is not None else None,
                    fill_pct=self.fill, cause_id=self.cause, origin_kind=z.origin_kind,
                    break_idx=self.break_idx, expires_idx=z.expires_idx, extreme=self.extreme,
                    first_contact_idx=slot_index(self.contact, z.tf)-1 if self.contact else None,
                    reaction_idx=slot_index(self.reaction, z.tf)-1 if self.reaction else None,
                    fill_bucket=fill_bucket(self.fill, self.engine.cfg))


class _Frame:
    """State per TF. All times on the wire are closes. No access to future slots."""
    def __init__(self, flow, tf):
        self.flow, self.tf = flow, tf
        self.symbol = flow.symbol or "UNKNOWN/USDT"
        self.segment = flow._segment
        self.roles = {}
        self.bars = []
        self.pivots = []
        self.pending_targets = {}
        self.episodes = []
        self.contacts = []
        self.atr = WilderATR(flow.cfg.atr_len)
        self.before = self.previous_atr = None
        # A4: ATR, известный перед каждым закрытым баром (ATR[t-1]) —
        # знаменатель силы опоры при strongest_first.
        self.atr_by_idx: dict = {}
        self.volumes = deque(maxlen=flow.cfg.vol_sma_len)
        self.x2 = {}
        self.r = RangeEngine(flow.cfg, symbol=self.symbol, tf=tf,
                             segment_id=self.segment, config_hash=flow._profile)
        self.change_profile()
        self.parent_key = None
        self.bos = None
        self.last_bos = {}
        self.sweeps = {}
        self.open_sweeps = {}
        self.post_sweep = {}
        self.inner = {}
        self.last_partial = False

    def change_profile(self):
        self.cfg = self.flow.cfg
        self.profile = self.flow._profile
        self.r.cfg = self.cfg
        self.r.config_hash = self.profile
        for role in self.roles.values():
            role.engine.cfg = self.cfg
            role.engine.config_hash = self.profile

    def snapshot(self):
        if not self.r.range_id:
            return {}
        snap = self.r.snapshot(self.bars[-1])
        snap.update(low=snap["dr_low"], high=snap["dr_high"], tf=self.tf)
        return snap

    def emit(self, kind, reason, side, causes, roles=(), *, candidate=None,
             decision=None, details=None, dr=None, anchor=None):
        b = self.bars[-1]
        T = self.flow.cursor_T
        causes = tuple(dict.fromkeys(x for x in causes if x))
        if not causes or not reason:
            raise ValueError("RZ_EMPTY_CAUSE")
        eid = record_id(self.symbol, self.tf, self.segment, self.profile,
                        T, kind, reason, side, causes)
        if dr is None:
            dr = self.snapshot()
        plan = candidate.plan if candidate else None
        accepted = bool(plan and decision and decision.get("allowed") and kind == "candidate")
        stamp = anchor or (roles[0].z.anchor_ref_ts if roles else dr.get("anchor_ref_ts")) or b.open_ts
        payload = canonical_json(dict(
            event_id=eid, kind=kind, reason=reason, symbol=self.symbol, tf=self.tf,
            side=side, segment_id=self.segment, config_hash=self.profile, tick=self.cfg.tick_size,
            signal_close=b.c,
            created_idx=slot_index(stamp, self.tf), observed_idx=b.idx, anchor_ref_ts=stamp,
            observed_at_utc=T, as_of_utc=T, available_utc=T, cause_ids=causes,
            entry_allowed_from_utc=plan.earliest_open_utc if accepted else None,
            entry_price=plan.reference_entry if accepted else None,
            dr=dr, zones=[role.snapshot() for role in roles], x2=self.x2.get(side, {}),
            decision=decision or {"allowed": False, "reason": reason},
            metadata={"rz":decision} if decision else {},
            eligible=accepted, details=details or {}, atr_prev=self.before,
            partial_htf_bucket=b.partial_htf_bucket,
            candidate_id=candidate.candidate_id if candidate else None))
        self.flow._tape.append(FlowEvent(eid, kind, T, reason, payload, candidate))
        return eid

    def _register(self, kind, found):
        if not found:
            return
        lo, hi, side, origin = found
        if lo >= hi:
            return
        b = self.bars[-1]
        i = b.idx
        T = _closed(b)
        key = record_id(self.symbol, self.tf, self.segment, self.profile, kind, side,
                        lo, hi, origin, i)
        if key in self.roles:
            return
        z = ZoneObject(self.symbol, self.tf, origin[0], i, T, T, self.segment,
                       self.profile, key, 1, kind, kind, side, ZoneState.ACTIVE,
                       lo, hi, _slot_open(origin[0], self.tf), origin, None,
                       i+1, i+self.cfg.zone_ttl, 0, None, None, None, None,
                       0, None, False, partial_htf_bucket=b.partial_htf_bucket)
        engine = ZoneLifecycleEngine(self.cfg, z, symbol=self.symbol, tf=self.tf,
                                     segment_id=self.segment, config_hash=self.profile)
        role = _Role(engine, T, key)
        self.roles[key] = role
        self.fresh.append(role)
        if self.tf is not TF.H4:
            return
        self.emit("zone_created", kind.value, side, (key,), (role,))
        for other in self.roles.values():
            o = other.z
            if o.side != side or {o.zone_kind, kind} != {ZoneKind.OB, ZoneKind.FVG}:
                continue
            if o.state in (ZoneState.BROKEN, ZoneState.SUSPENDED, ZoneState.DEVIATING):
                continue
            self.flow.stats["overlap_comparisons"] += 1
            if max(lo, o.lo) <= min(hi, o.hi):
                pair = sorted((role, other), key=lambda x: x.z.zone_id)
                self.emit("coinciding_zones", "OB_FVG_OVERLAP", side,
                          [r.z.zone_id for r in pair], pair)

    def _roles_step(self, b):
        self.fresh, self.touched, self.reactions = [], [], []
        for key, role in tuple(self.roles.items()):
            old = role.z
            if self.tf is TF.H4:
                self.flow.stats["role_visits"] += 1
            step = role.engine.on_contact(b, atr=self.before)
            z, ev = step.zone, step.event
            if z.break_idx is not None:
                role.break_idx = z.break_idx
            if old.role_version != z.role_version:
                role.available = b.open_ts
                role.contact = role.reaction = role.fill = role.extreme = role.first = None
            buy = z.side is Side.LONG
            if z.role_version == 1 and old.state is not ZoneState.BROKEN:
                near = self.cfg.left_interaction_tol_atr*(self.before or D(0)) if self.cfg.left_mode == "near" else D(0)
                if z.zone_kind is ZoneKind.FVG and (b.l <= z.hi+near if buy else b.h >= z.lo-near):
                    self.contacts.append(EdgeContact("low" if buy else "high", key,
                        b.idx, role.available, _closed(b), z.hi if buy else z.lo, z.lo, z.hi))
                if b.l <= z.hi and b.h >= z.lo and z.state not in (
                        ZoneState.BROKEN, ZoneState.EXPIRED, ZoneState.SUSPENDED):
                    if role.first is None or z.test_no > old.test_no:
                        role.first = b.idx
                        role.extreme = None
                        role.contact = _closed(b)
                        role.reaction = None
                    x = _edges(b, self.cfg.anchor_basis)[0 if buy else 1]
                    if role.extreme is None or (x <= role.extreme if buy else x >= role.extreme):
                        role.extreme, role.extreme_idx = x, b.idx
                    if role.first == b.idx:
                        self.touched.append(role)
                        if z.zone_kind is ZoneKind.FVG:
                            self.episodes.append((z.side, AnchorEpisode(
                                b.idx, b.idx, x, "contact", object_id=key, broken=True)))
                    if z.zone_kind is ZoneKind.FVG and (b.c > z.hi if buy else b.c < z.lo):
                        fill = (z.hi-role.extreme if buy else role.extreme-z.lo)/(z.hi-z.lo)
                        self.episodes.append((z.side, AnchorEpisode(
                            b.idx, role.extreme_idx, role.extreme, "fvg", fill=fill,
                            object_id=key, confirm_idx=z.source_indices[-1], entry_idx=role.first)))
            if ev:
                role.cause = ev.event_id
                if ev.first_contact_idx is not None:
                    role.first = ev.first_contact_idx
                    role.contact = _slot_open(ev.first_contact_idx+1, self.tf)
                if ev.fill_pct is not None:
                    role.fill = ev.fill_pct
                if ev.reason_code in ("DEVIATION_RECLAIM", "FLIP_RETESTED", "TOUCH_REJECT"):
                    role.reaction = _closed(b)
                if self.tf is TF.H4:
                    kind = {"DEVIATION_RECLAIM": "deviation_reclaim",
                            "FLIP_RETESTED": "break_retest"}.get(ev.reason_code, "zone_change")
                    self.emit(kind, ev.reason_code or ev.interaction_type.value, z.side,
                              (key, ev.event_id), (role,), details=ev)
                    if ev.eligible and kind != "zone_change":
                        self.reactions.append((role, ev))
            if z.state in (ZoneState.EXPIRED, ZoneState.INVALID):
                self.roles.pop(key)
                self.flow.stats["archive_len"] += 1
        if self.before and self.before > 0 and not b.partial_htf_bucket:
            i = len(self.bars)-1
            self._register(ZoneKind.FVG, detect_fvg(self.bars, i-1, self.cfg,
                                                   self.before, self.previous_atr))
            cfg = self.cfg
            if self.tf is TF.H1 and cfg.ob_shape != cfg.h1_ob_basis:
                cfg = replace(cfg, ob_shape=cfg.h1_ob_basis)
            self._register(ZoneKind.OB, detect_ob(self.bars, i-int(cfg.ob_require_fvg), cfg,
                                                self.previous_atr if cfg.ob_require_fvg else self.before))
        if self.tf is TF.H4:
            self.flow.stats["active_len"] = len(self.roles)

    def _level_step(self, b):
        close = _closed(b)
        for p in self.pivots:
            low = p.edge == "low"
            hit = b.l <= p.level if low else b.h >= p.level
            near = (self.cfg.left_mode == "near" and self.before and
                    abs((b.l if low else b.h)-p.level) <= self.before*self.cfg.left_interaction_tol_atr)
            if hit or near:
                self.contacts.append(EdgeContact(p.edge, p.key, b.idx, p.known, close, p.level))
            self._sweep(p, b, False)
        for p in tuple(self.inner.values()):
            if b.idx-p.idx > self.cfg.leg_lookback:
                del self.inner[p.key]
            else:
                self._sweep(p, b, True)
        self.open_sweeps = {k:v for k,v in self.open_sweeps.items()
                            if b.idx < v[0]+self.cfg.reclaim_bars}
        self.pivots = [p for p in self.pivots if b.idx-p.idx < self.cfg.leg_lookback]
        self.episodes = [(s,e) for s,e in self.episodes if b.idx-e.t <= self.cfg.leg_lookback]
        self.contacts = [c for c in self.contacts if b.idx-c.extreme_idx <= self.cfg.leg_lookback]

    def _sweep(self, p, b, inner):
        low = p.edge == "low"
        side = Side.LONG if low else Side.SHORT
        x = b.l if low else b.h
        key = (p.key, inner)
        r, width = self.r, D(0)
        if inner:
            if (r.state is not RangeState.ACTIVE or b.l < r.dr_low or b.h > r.dr_high
                    or not (r.dr_low < p.level < r.eq if low else r.eq < p.level < r.dr_high)):
                self.open_sweeps.pop(key, None)
                return
            width = r.dr_high-r.dr_low
            if self.cfg.pullback_frac:
                later = [z for z in self.bars if p.idx < z.idx < b.idx]
                if not later or (max(z.h for z in later)-p.level if low
                        else p.level-min(z.l for z in later)) < self.cfg.pullback_frac*width:
                    return
        if key not in self.open_sweeps:
            if not (x < p.level if low else x > p.level):
                return
            self.open_sweeps[key] = (b.idx,b,x,self.before,width)
        a0, source, ext, atr, width = self.open_sweeps[key]
        if (x<ext if low else x>ext) or (x==ext and self.cfg.extreme_tie=="last"):
            source, ext = b,x
        self.open_sweeps[key] = (a0,source,ext,atr,width)
        body = self.cfg.sweep_return == "full_body"
        returned = ((min(b.c,b.o) if body else b.c)>p.level if low
                    else (max(b.c,b.o) if body else b.c)<p.level)
        if not returned:
            return
        del self.open_sweeps[key]
        if inner:
            if self.cfg.sweep_min_atr and not atr:
                return
            if abs(p.level-ext) < max(self.cfg.tick_size,self.cfg.sweep_min_atr*(atr or D(0)),
                                      self.cfg.sweep_min_frac*width):
                return
        price = _edges(source, self.cfg.anchor_basis)[0 if low else 1]
        ep = AnchorEpisode(b.idx,source.idx,price,"sweep",fill=D(1),entry_idx=a0,
                           object_id=record_id("inner" if inner else "sweep",p.key,a0,b.idx))
        if not inner:
            self.episodes.append((side,ep))
            self.sweeps[side] = ep
            self.post_sweep[side] = (ep, None, None)
        if self.tf is TF.H4:
            self.emit("sweep","INTERNAL_SWEEP" if inner else "ANCHOR_SWEEP",
                      side,(ep.object_id,p.key),details=ep)

    def _post_sweep_step(self, b):
        if self.cfg.post_sweep_fvg == "off":
            return
        for side, (sw, found, zone_id) in tuple(self.post_sweep.items()):
            if found is not None or b.idx <= sw.t:
                continue
            buy = side is Side.LONG
            if (b.l < sw.extreme_price if buy else b.h > sw.extreme_price):
                found = False
            else:
                for role in self.fresh:
                    z = role.z
                    if z.zone_kind is not ZoneKind.FVG or z.side is not side:
                        continue
                    after = z.source_indices[0] > sw.t
                    timing = self.cfg.fvg_timing
                    if timing == "either" or (timing == "after") == after:
                        found, zone_id = True, z.zone_id
                        break
            if found is None and b.idx >= sw.t+self.cfg.post_sweep_window:
                found = False
            self.post_sweep[side] = sw, found, zone_id

    def _confirm(self, b):
        l, r = self.cfg.internal_lr
        window = self.bars[-(l+r+1):]
        if len(window) == l+r+1 and self.tf is TF.H4:
            for edge, field, test in (("high","h",fractal_high), ("low","l",fractal_low)):
                if test([getattr(x,field) for x in window],l,l,r,self.cfg.equal_pivot=="rightmost"):
                    level = getattr(window[l],field)
                    key = record_id("internal",self.symbol,self.segment,self.profile,edge,window[l].idx,level)
                    self.inner[key] = _Pivot(key,window[l].idx,_closed(b),edge,level,level)
        l, r = self.cfg.fractal_lr
        if len(self.bars) <= l+r:
            return
        window = self.bars[-(l+r+1):]
        if any(x.partial_htf_bucket for x in window):
            return
        pivot = window[l]
        for edge, field, test in (("high","h",fractal_high), ("low","l",fractal_low)):
            if not test([getattr(x, field) for x in window], l, l, r,
                        self.cfg.equal_pivot == "rightmost"):
                continue
            level = getattr(pivot, field)
            target = _edges(pivot, "body")[int(edge == "high")] if self.cfg.bos_ref.startswith("body") else level
            key = record_id(self.symbol, self.tf, self.segment, self.profile, edge, pivot.idx, target)
            p = _Pivot(key, pivot.idx, _closed(b), edge, level, target)
            self.pivots.append(p)
            self.pending_targets[edge] = p

    def _proofs(self, b, p, side):
        buy = side is Side.LONG
        bars = self.bars
        start = max(bars[0].idx, b.idx-self.cfg.leg_lookback,
                    self.last_bos.get(Side.SHORT if buy else Side.LONG, -1))
        # A1: время доступности конкретной цели определяет допустимое
        # начало опорного эпизода. Полная история (eps) и допустимые
        # опоры (ok) хранятся раздельно: исключение кандидата не
        # датируется поздним возвратом и не доказывает отсутствие
        # ребаланса (ветвь fallback считается по полной истории).
        # Граница — ОТКРЫТИЕ бара начала не раньше known (равенство на
        # открытии допустимо; закрытие того же бара уже поздно: её
        # открытие раньше known, эпизод начался до известности цели).
        known_utc = as_utc(p.known)
        def begun(e):
            return e.entry_idx if e.entry_idx is not None else e.extreme_idx
        pool = [(s, e) for s, e in self.episodes
                if s is side and e.extreme_idx >= start]
        starts = sorted({begun(e) for _, e in pool})
        eps = []
        for s, e in pool:
            tail = bars[e.extreme_idx-bars[0].idx:]
            def arg(i):
                return (_edges(i, self.cfg.anchor_basis)[1 if buy else 0] * (1 if buy else -1),
                        i.idx if self.cfg.extreme_tie == "last" else -i.idx)
            tip = max(tail, key=arg)
            lo, hi = _edges(tip, self.cfg.anchor_basis)
            role = self.roles.get(e.object_id)
            lost = e.kind == "fvg" and (not role or role.z.role_version != 1 or role.z.state is ZoneState.BROKEN)
            eps.append(replace(e, broken=e.broken or lost, seg_high=hi, seg_low=lo,
                               seg_low_idx=tip.idx, seg_high_idx=tip.idx,
                               strength=self._strength(e, buy, starts, b.idx)))
        ok = [e for e in eps if _slot_open(begun(e), self.tf) >= known_utc]
        # A4/R2: proof на КАЖДЫЙ допустимый свип до селектора — и в
        # строгом режиме (sweep_after_test), и в расширенном
        # (sweep_or_fvg): каждый кандидат проверяется против собственного
        # proof (ID сохраняется), селектор выбирает победителя, журнал и
        # восстановление несут proof фактического победителя; свипы без
        # FVG-теста автономны (в расширенном режиме — proof без k/r).
        strict = self.cfg.anchor_event == "sweep_after_test"
        proofs = []
        sweeps = sorted((e for e in ok if e.kind == "sweep" and e.t < b.idx),
                        key=lambda e: (e.sort_key(), e.object_id))
        for sw in sweeps:
            if sw.entry_idx is None:
                continue
            tests = [e for e in ok if e.kind == "fvg" and not e.broken
                     and e.entry_idx is not None
                     and e.entry_idx <= sw.entry_idx and e.t <= sw.t]
            if tests:
                f = max(tests, key=lambda e: (e.entry_idx, e.object_id))
                proofs.append(SweepProof(f.object_id, sw.object_id,
                                         f.confirm_idx, f.entry_idx,
                                         sw.entry_idx, sw.t))
            elif not strict:
                proofs.append(SweepProof(sweep_id=sw.object_id,
                                         a0=sw.entry_idx, t=sw.t))
        fallback = None
        gaps = sorted((z for z in self.roles.values() if z.z.zone_kind is ZoneKind.FVG
                       and z.z.side is side and z.z.source_indices[0] >= start),
                      key=lambda z: z.available)
        if not eps and gaps:
            k = gaps[0].z.source_indices[-1]
            fallback = NoRebalanceProof(self.symbol, self.tf.value, self.segment, p.key, True,
                _closed(b), k, -1, True, ohlc=tuple((x.idx,x.o,x.h,x.l,x.c) for x in bars),
                m=k-1, leg_base_idx=start)
        return tuple(eps), tuple(proofs), fallback

    def _strength(self, e, buy, starts, b_idx):
        """A4: сила эпизода для strongest_first — движение от экстремума
        опоры (`extreme_price`) за окном после возврата `t`, в единицах
        ATR, известного перед возвратом (ATR[t-1]). Окно — бары
        `(t .. min(b, t+impulse_window, бар перед началом ближайшего
        следующего теста))]`; `starts` отсортировано, поэтому порядок
        эпизодов не влияет. Пустое окно и недоказанный ATR (нет значения
        или не положительный) — сила не доказана, эпизод не участвует в
        ранжировании (None)."""
        t = e.t
        end = min(b_idx, t + self.cfg.impulse_window)
        nxt = [x for x in starts if x > t]
        if nxt:
            end = min(end, nxt[0]-1)
        window = [x for x in self.bars if t < x.idx <= end]
        atr = self.atr_by_idx.get(t)
        if not window or atr is None or atr <= 0:
            return None
        if buy:
            return (max(_edges(x, self.cfg.anchor_basis)[1] for x in window)
                    - e.extreme_price)/atr
        return (e.extreme_price
                - min(_edges(x, self.cfg.anchor_basis)[0] for x in window))/atr

    def _publish_range(self, events):
        if self.tf is not TF.H4:
            return
        for ev in events:
            kind = "range_change"
            if ev.kind in ("COMPLETED", "EDGE_CANCEL", Interaction.INVALID.value, Interaction.EXPAND.value):
                kind = "stretch_or_break"
            elif ev.kind == Interaction.RANGE_DEV.value and self.cfg.dr_break_mode == "reclaim_window":
                kind = "deviation_reclaim"
            elif ev.kind == Interaction.CONTACT.value and self.r.state is RangeState.ACTIVE:
                if self.r.left_low_id and self.r.left_high_id:
                    kind = "plain_dr"
            elif ev.kind == "ANCHOR" and not (self.r.left_low_id and self.r.left_high_id):
                kind = "missing_contact"
            self.emit(kind, ev.detail or ev.kind, ev.side or self.r.side,
                      (ev.cause_id, ev.range_id, self.r.cause_id, self.r.left_low_id, self.r.left_high_id),
                      details=ev)

    def sync_parent(self):
        if self.flow.video or self.tf is not TF.H4:
            return
        parent = None
        for tf in ((TF.D1, TF.W1) if self.cfg.context_tf == "1d" else (TF.W1,)):
            f = self.flow._frames.get(tf)
            if f and f.r.state is RangeState.ACTIVE:
                parent = f
                break
        key = (parent.r.range_id, parent.r.version) if parent else None
        if key != self.parent_key:
            if self.parent_key:
                self.flow._reset("PARENT_LOST", [])
            self.r.note_parent(key, lost=not key, parent_tf=parent.tf if parent else None)
            self.parent_key = key
        if parent and self.bars and self.r.state is RangeState.WAIT_PARENT:
            b = self.bars[-1]
            if _closed(b) == self.flow.cursor_T and not self.r._parent_contact_done:
                price = b.l if self.r.side is Side.LONG else b.h
                if parent.r.dr_low <= price <= parent.r.dr_high:
                    self.r.note_parent_contact(at_utc=_closed(b), price=price,
                        parent_low=parent.r.dr_low, parent_high=parent.r.dr_high)

    def advance(self, b):
        self.bos = None
        self.previous_atr, self.before = self.before, self.atr.value
        if self.bars:
            prev = self.bars[-1]
            self.atr.push(true_range(b.h, b.l, prev.c), b.partial_htf_bucket or prev.partial_htf_bucket)
            if self.tf is TF.H4:
                base = None
                if len(self.volumes) == self.cfg.vol_sma_len and None not in self.volumes:
                    base = sum(self.volumes, D(0))/self.cfg.vol_sma_len
                self.flow.stats["volume_reads"] += len(self.volumes)+1
                self.x2 = {s: self.flow._candle.evaluate(prev, b, s, vol_base_prev=prev.v,
                           vol_base_sma=base, vol_kind=self.cfg.volume_kind) for s in Side}
        self.volumes.append(b.v)
        self.bars.append(b)
        self.atr_by_idx[b.idx] = self.before
        del self.bars[:-max(self.cfg.leg_lookback+5, self.cfg.pair_ttl+2, 64)]
        for i in [i for i in self.atr_by_idx if i < self.bars[0].idx]:
            del self.atr_by_idx[i]
        self.last_partial = b.partial_htf_bucket
        self.sync_parent()
        self._roles_step(b)
        self._level_step(b)
        self._post_sweep_step(b)
        self.prior_active = self.r.state is RangeState.ACTIVE
        contacts = [x for x in self.contacts if x.extreme_idx == b.idx]
        # A valid counter BOS cancels a pending hypothesis before this
        # same close can publish its final pivot (C4).
        waiting = self.r.state in (RangeState.PENDING_STRETCH, RangeState.WAIT_PIVOT)
        counter_up = self.r.side is Side.SHORT
        opposite = self.pending_targets.get("high" if counter_up else "low")
        cancel_first = bool(waiting and opposite and opposite.known <= b.open_ts
                and self.before and self.before > 0 and not b.partial_htf_bucket
                and bos_confirmed(b.c,b.o,b.h,b.l,max(b.o,b.c),min(b.o,b.c),
                    opposite.target,self.before,self.cfg,"up" if counter_up else "down",
                    buf_override=self.cfg.h4_bos_buf_atr if self.tf is TF.H4 else None))
        if not cancel_first:
            transitions = self.r.on_bar(b, atr_prev=self.before, edge_contacts=contacts)
            self._publish_range(transitions)
        if self.tf is TF.H4:
            self.flow.stats["range_calls"] += 1
        if self.before and self.before > 0 and not b.partial_htf_bucket:
            for edge, direction, side in (("high","up",Side.LONG), ("low","down",Side.SHORT)):
                p = self.pending_targets.get(edge)
                if cancel_first and p is not opposite:
                    continue
                if p is None or p.known > b.open_ts:
                    continue
                buf = self.cfg.h4_bos_buf_atr if self.tf is TF.H4 else None
                if not bos_confirmed(b.c, b.o, b.h, b.l, max(b.o,b.c), min(b.o,b.c),
                                     p.target, self.before, self.cfg, direction,
                                     buf_override=buf, require_cross=False):
                    continue
                del self.pending_targets[edge]
                if self.cfg.gap_bos == "require_cross" and (
                        b.o > p.target if side is Side.LONG else b.o < p.target):
                    self.emit("rejected", "GAP_BOS", side, (p.key,))
                    continue
                if self.r.state in (RangeState.ACTIVE, RangeState.DEVIATING):
                    continue
                eps, proofs, fallback = self._proofs(b, p, side)
                changes = self.r.on_bos(b, direction, p.target, p.key, eps,
                    atr_prev=self.before, buf_override=buf, edge_contacts=self.contacts,
                    no_rebalance=fallback, sweep_proof=proofs,
                    anchor_cutoff=p.known)
                if p.key not in self.r._consumed_targets:
                    self.emit("rejected", "BOS_UNAVAILABLE", side, (p.key,))
                    continue
                self.last_bos[side] = b.idx
                self.bos = (p, side, b.idx)
                if self.tf is TF.H4:
                    # A4: журнал несёт proof фактически выбранной опоры
                    # (победителя селектора); без опоры/без привязки —
                    # None, а не первый по порядку.
                    self.emit("bos", direction, side, (p.key,), anchor=_slot_open(p.idx, self.tf),
                              details=dict(target=p, impulse_idx=b.idx, episodes=eps,
                                           sweep=self.r._sweep_proof,
                                           fallback_k=fallback.k if fallback else None))
                    if self.r._anchor_from_fallback and fallback:
                        self.emit("no_rebalance", self.cfg.no_rebalance_fallback, side, (p.key,),
                                  details=dict(k=fallback.k, basis_idx=fallback.k-2))
                self._publish_range(changes)
                break
        self._confirm(b)

    def route(self, emitted):
        if self.tf is TF.H4:
            self._h4_route(emitted)
        elif self.tf is TF.H1:
            self._h1_route(emitted)

    def _h4_route(self, emitted):
        if self.r.state is not RangeState.ACTIVE:
            self.flow._cancel("PARENT_LOST")
            self.flow._hourly.clear()
            if not self.flow.video:
                self._reaction_plans(emitted)
            return
        f = self.flow
        def stale(key):
            rid, version, zid, role, test = key
            if role == 0:
                h1 = f._frames.get(TF.H1)
                return (rid != self.r.range_id or version != self.r.version or not h1
                        or h1.r.range_id != zid or h1.r.state is not RangeState.ACTIVE)
            obj = self.roles.get(zid)
            return (rid != self.r.range_id or version != self.r.version or not obj
                    or obj.z.role_version != role or obj.z.state in (
                        ZoneState.SUSPENDED, ZoneState.DEVIATING, ZoneState.BROKEN,
                        ZoneState.EXPIRED, ZoneState.INVALID))
        f._cancel("STALE_VERSION_OR_ZONE", stale)
        if self.r.gap_ban:
            f._cancel("GAP_BAN")
            return
        if not f.video:
            self._reaction_plans(emitted)
        for role in self.touched if self.prior_active else ():
            z = role.z
            if (z.side is not self.r.side or z.role_version != 1 or
                    not self.r.dr_low <= z.lo < z.hi <= self.r.dr_high):
                continue
            key = (self.r.range_id, self.r.version, z.zone_id, z.role_version, z.test_no)
            slot = slot_index(f.cursor_T, TF.H1)-1
            if self.cfg.entry_mode != "direct":
                f._watches[key] = dict(contact=slot, role=role, cause=role.cause)
            self.emit("zone_contact", "H4_TEST", z.side, (role.cause, self.r.range_id), (role,))

        if self.cfg.entry_mode == "direct":
            for role in self.roles.values():
                z = role.z
                if (z.side is self.r.side and not z.test_no and role.contact is None
                        and z.state is ZoneState.ACTIVE and self.r.dr_low <= z.lo < z.hi <= self.r.dr_high):
                    key = (self.r.range_id, self.r.version, z.zone_id, z.role_version, 0)
                    self._trend(key, role, None, None, emitted)

    def _reaction_plans(self, emitted):
        b = self.bars[-1]
        for role, ev in self.reactions:
            z = role.z
            dev = ev.interaction_type is Interaction.DEV
            scenario = Scenario.DEV if dev else Scenario.RETEST
            buy = z.side is Side.LONG
            note = EventNote(ev.event_id,b.idx,_closed(b),scenario,zone_id=z.zone_id,
                             side=z.side,role_version=z.role_version,
                             kind="zone_reclaim" if dev else "break_retest")
            ref = self._ref(role, self.r.version)
            kw = dict(event=note, zone=ref, side=z.side, ref_price=b.c, symbol=self.symbol,
                      tf=self.tf, segment_id=self.segment, config_hash=self.profile, now_idx=b.idx)
            if dev:
                cands = gen_deviation_reclaim(dr_break_mode=self.cfg.dr_break_mode, **kw)
            elif role.break_idx is not None and ev.first_contact_idx is not None:
                cands = gen_break_and_retest(break_idx=role.break_idx, observed_idx=b.idx,
                    first_contact_idx=ev.first_contact_idx, reaction_ok=True,
                    zone_entry=self.cfg.zone_entry, **kw)
            else:
                cands = ()
            for cand in cands:
                targets = [p.target for p in self.pending_targets.values()
                           if p.edge == ("high" if buy else "low")]
                if dev and self.r.state is RangeState.ACTIVE:
                    targets.append(self.r.dr_high if buy else self.r.dr_low)
                goals = [x for x in targets if (x>b.c if buy else x<b.c)]
                if not goals:
                    self.emit("rejected","RZ_NO_TARGET",z.side,cand.event_ids,(role,),candidate=cand)
                    continue
                anchor = min(z.lo,ev.extreme or b.l) if buy else max(z.hi,ev.extreme or b.h)
                self._decide(cand,(role,),None,b.c,anchor,min(goals) if buy else max(goals),
                             False,emitted,"dev" if dev else "retest")

    def _h1_route(self, emitted):
        h4 = self.flow._frames.get(TF.H4)
        if not h4 or h4.r.state is not RangeState.ACTIVE:
            return
        b = self.bars[-1]
        if not self.flow.video:
            self._pair(h4, emitted)
        if self.cfg.entry_mode == "direct":
            return
        for key, watch in list(self.flow._watches.items()):
            role = watch["role"]
            side = role.z.side
            start = watch["contact"]
            if b.idx <= start:
                continue
            if b.idx > start+self.cfg.confirm_ttl:
                h4.emit("rejected", "CONFIRM_TTL", side, (watch["cause"],), (role,))
                del self.flow._watches[key]
                continue
            seqs = []
            if self.cfg.entry_mode == "h1_zone":
                seqs = [(H1Sequence(ob=self._ref(x, h4.r.version)), x) for x in self.fresh]
            else:
                if self.bos and self.bos[1] is not side:
                    watch.pop("leg", None)
                    watch.pop("blocks", None)
                if self.bos and self.bos[1] is side:
                    sw = self.sweeps.get(side)
                    if sw and start < sw.t < b.idx:
                        window = [x for x in self.bars if x.idx >= sw.t]
                        watch["leg"] = H1Sequence(sw.t, sw.extreme_price, b.idx,
                                                   min(x.l for x in window), max(x.h for x in window))
                        watch["blocks"] = {}
                leg = watch.get("leg")
                if not leg:
                    continue
                for new in self.fresh:
                    if (new.z.zone_kind is ZoneKind.OB and new.z.side is side
                            and min(new.z.source_indices) >= leg.sweep_idx
                            and b.idx <= leg.bos_idx+self.cfg.impulse_window):
                        watch["blocks"][new.z.zone_id] = self._ref(new, h4.r.version)
                for zid, ref in list(watch["blocks"].items()):
                    obj = self.roles.get(zid)
                    if not obj or obj.z.state in (ZoneState.BROKEN, ZoneState.INVALID,
                                                   ZoneState.SUSPENDED) or obj.z.role_version != ref.role_version:
                        del watch["blocks"][zid]
                        continue
                    if b.idx <= ref.created_idx:
                        continue
                    frac = {"h1_quarter": D(".25"), "h1_ce": D(".5")}.get(self.cfg.entry_mode, D(0))
                    price = zone_entry(ref.lo, ref.hi, frac, side)
                    if not b.l <= price <= b.h:
                        if b.idx == start+self.cfg.confirm_ttl:
                            self.emit("rejected","OB_NOT_REACHED",side,(watch["cause"],ref.source_event_id),
                                      (role,obj),dr=h4.snapshot(),details=dict(level=price,low=b.l,high=b.h))
                        continue
                    seqs.append((replace(leg, ob=ref, ob_test_idx=b.idx, ob_test_price=price,
                                         near_edge_tested=True, bounce_up=b.c>b.o if side is Side.LONG
                                         else b.c<b.o), obj))
                    del watch["blocks"][zid]
            for seq, obj in seqs:
                h4._trend(key, role, seq, obj, emitted)

    def _ref(self, role, version):
        z = role.z
        return ZoneRef(z.zone_id, z.zone_kind, z.side, z.lo, z.hi,
                       slot_index(role.available, z.tf)-1, role.available,
                       role.first, z.test_no, z.role_version, z.state,
                       source_event_id=role.cause, symbol=self.symbol, segment_id=self.segment,
                       parent_version=version, config_hash=self.profile, tf=z.tf,
                       break_idx=role.break_idx, reaction_idx=slot_index(role.reaction, z.tf)-1
                       if role.reaction else None)

    def _parent(self):
        r = self.r
        return RangeRef(r.range_id, r.side, r.state, r.dr_low, r.dr_high, r.eq,
                        r.version, r.bos_idx, r.anchor_ref_ts, r.left_low_id,
                        r.left_high_id, self.symbol, self.segment, self.profile)

    def _trend(self, key, role, seq, obj, emitted):
        f, cfg, r = self.flow, self.cfg, self.r
        if r.gap_ban or role.z.state in (ZoneState.SUSPENDED, ZoneState.BROKEN, ZoneState.EXPIRED):
            return
        direct = seq is None
        tf = TF.H4 if direct else TF.H1
        frame = f.frame(tf)
        b = frame.bars[-1]
        parent = self._parent()
        side = parent.side
        buy = side is Side.LONG
        context = "neutral"
        if self.parent_key and not f.video:
            for ctx in f._frames.values():
                if (ctx.r.range_id, ctx.r.version) == self.parent_key:
                    context = "bull" if ctx.r.side is Side.LONG else "bear"
        ref = self._ref(role, r.version)
        now = slot_index(f.cursor_T, TF.H1)-1
        contact = now if direct else f._watches[key]["contact"]
        if not direct:
            ref = replace(ref, source_event_id=f._watches[key]["cause"],
                          state=ZoneState.TESTED if ref.state is ZoneState.WAIT_EXIT else ref.state)
        candidates = gen_cascade_trend(parent=parent, context_dir=context, zones=[ref],
                variant=cfg.entry_mode, h1=seq, cfg=cfg, now_idx=b.idx, now_slot=now,
                test_slot=contact, symbol=self.symbol, tf=tf,
                segment_id=self.segment, config_hash=self.profile)
        for cand in candidates:
            roles = (role,) if direct else (role, obj)
            if not direct:
                post = frame.post_sweep.get(side)
                matching = post and post[0].t == seq.sweep_idx
                confirmed = post[1] if matching and cfg.post_sweep_fvg != "off" else None
                if cfg.post_sweep_fvg == "hard" and confirmed is not True:
                    frame.emit("rejected","RZ_POST_SWEEP_FVG",side,cand.event_ids,
                               roles,candidate=cand,dr=self.snapshot())
                    continue
                frame.emit("h1_confirm", cfg.entry_mode, side, cand.event_ids, roles,
                           dr=self.snapshot(), details=dict(sequence=seq, post_sweep_fvg=confirmed,
                               post_sweep_id=post[2] if matching else None))
            anchor = r.dr_low if buy else r.dr_high
            if seq and seq.sweep_price and cfg.h1_stop_anchor == "sweep":
                anchor = min(seq.sweep_price, b.l) if buy else max(seq.sweep_price, b.h)
            limit = direct or (cfg.entry_mode == "h1_zone" and cfg.h1_ob_entry == "limit")
            price = cand.ref_price if limit else b.c
            self._decide(cand, roles, key, price, anchor, r.dr_high if buy else r.dr_low,
                         limit, emitted, "trend")

    def _decide(self, cand, roles, key, price, anchor, target, limit, emitted, branch):
        cfg, r, f = self.cfg, self.r, self.flow
        if cand.candidate_id in f._delivered or cand.candidate_id in f._retired:
            return
        side, tick = cand.side, cfg.tick_size
        s = 1 if side is Side.LONG else -1
        T, A = f.cursor_T, self.before
        frame = f.frame(cand.tf)
        e = round_away_from_entry(price, tick, s)
        g = plan_geometry(E=e, B=anchor, s=s, A4=A or D(0), target=target, tick=tick,
            sl_buf_atr=cfg.sl_buf_atr, range_atr_floor_pct=cfg.range_atr_floor_pct,
            min_stop_atr=cfg.min_stop_atr, micro_stop_pct=cfg.micro_stop_pct,
            max_stop_atr=cfg.max_stop_atr, use_cap="capped" in cfg.tp_mode,
            effective_cap=cfg.max_rr_cap)
        raw = p4(e, r.dr_low, r.dr_high) if r.state is RangeState.ACTIVE else None
        deadline = T + cfg.order_ttl * duration(TF.M15) if limit else None
        plan = rr = None
        if g.ok:
            mid = round_towards_entry(r.eq, tick, s) if branch == "trend" else round_towards_entry((e+g.tp2)/2,tick,s)
            tp1 = mid if branch != "counter" and "split" in cfg.tp_mode and 0 < s*(mid-e) < s*(g.tp2-e) else None
            a = cfg.partial_frac if tp1 else D(0)
            rr = s*((1-a)*(g.tp2-e)+a*((tp1 or e)-e))/g.d
            plan = Plan(Entry.LIMIT if limit else Entry.NEXT_OPEN, e, e if limit else None,
                        T, deadline, g.sl_raw, branch, A, target, g.sl, tp1, g.tp2,
                        a, cfg.min_rr, cfg.max_rr_cap, record_id(cfg.cost))
        cand = replace(cand, ref_price=e, plan=plan,
                       h4_zone_depth=raw if raw is None or s == 1 else 1-raw)
        eq_ok, eq_reason = ("ALLOW", "OK")
        if branch == "trend":
            eq_ok, eq_reason = eq_decision(cfg.eq_policy, side, raw, cfg.eq_band,
                        h1_confirmed=cand.tf is TF.H1, rr_ok=rr is not None and rr >= cfg.min_rr)
        limit_ok = not limit or s*(frame.bars[-1].c-e) > 0
        flags = dict(full_data=bool(A), active_version=True, positive_geometry=g.ok and limit_ok,
                     protection=bool(plan), risk_threshold=rr is not None and rr>=cfg.min_rr,
                     parent_active=r.state is RangeState.ACTIVE, parent_direction=r.side is side,
                     left_anchor=bool(r.left_low_id and r.left_high_id),
                     price_position=eq_ok=="ALLOW", variant_fixed=True,
                     fresh_h1_confirm=cand.tf is TF.H1 or cfg.entry_mode=="direct",
                     pair_valid=branch=="counter", pair_ttl_ok=branch=="counter",
                     parent_saved=branch=="counter", direction_ok=r.side is not side,
                     entry_rule_set=True, target_unbroken=s*(target-e)>0)
        if branch in ("retest", "dev"):
            flags.update(continuous_segment=True, role_active=True, proven_exit_reclaim=True,
                         no_role_change=True, close_beyond_buffer=True, role_change_confirmed=True,
                         retest_allowed=True, bounce_present=True)
        x2 = self.x2.get(side,{})
        d1 = f._frames.get(TF.D1)
        d1p = p4(e, d1.r.dr_low, d1.r.dr_high) if d1 and d1.r.state is RangeState.ACTIVE else None
        ctx = FilterContext(flags, d1_p=d1p, d1_available=d1p is not None, h4_p=raw,
              h4_available=raw is not None, x2_confirm=x2.get("volume_engulf_confirm"),
              x2_available=bool(x2), climax=x2.get("climax"), rr_net=rr,
              test_no=(roles[0].z.test_no or 1) if roles else None)
        result = ScenarioFilterPipeline(cfg, modes=f.modes, segment_id=self.segment,
                                        config_hash=self.profile).evaluate(cand, ctx)
        meta = metadata_rz(cand,result,snapshot=self.snapshot(),zones=[x.snapshot() for x in roles],
            ctx=ctx, quality=f.quality, deadline=deadline)
        if eq_ok != "ALLOW":
            meta["reason"] = eq_reason
        elif g.codes:
            meta["reason"] = g.codes[0]
        elif not limit_ok:
            meta["reason"] = "RZ_LIMIT_SIDE"
        if raw == D(".5"):
            frame.emit("midpoint", "AT_M", side, cand.event_ids, roles, candidate=cand,
                       dr=self.snapshot(), decision=meta)
        frame.emit("candidate" if result.allowed else "rejected", meta["reason"], side,
            cand.event_ids+(cand.candidate_id,), roles, candidate=cand, dr=self.snapshot(), decision=meta)
        if result.allowed:
            f._delivered.add(cand.candidate_id)
            emitted.append(cand)
            if limit:
                f._orders[cand.candidate_id] = (key, cand)
        else:
            f._retired.add(cand.candidate_id)

    def _pair(self, h4, emitted):
        """Observe H1 at its actual close. Only a completed R1 can precede R2."""
        r, p, f, cfg = self.r, h4._parent(), self.flow, self.cfg
        b, chain = self.bars[-1], f._hourly
        side = Side.SHORT if p.side is Side.LONG else Side.LONG
        buy = side is Side.LONG
        s = 1 if buy else -1
        key = (p.range_id, p.version, self.segment, self.profile)
        if getattr(self, "_pair_parent", None) != key:
            self._pair_parent = key
            self._pair_since = b.idx
            chain.clear()
        if (p.state is not RangeState.ACTIVE or h4.r.gap_ban or r.gap_ban
                or self.segment != h4.segment or self.profile != h4.profile):
            chain.clear()
            return
        if f._orders:
            def obsolete(order):
                if not order or order[3] != 0:
                    return False
                return (order[:2] != key[:2] or order[2] != r.range_id
                        or r.state is not RangeState.ACTIVE
                        or (b.h >= p.eq if buy else b.l <= p.eq)
                        or (chain and (chain[-1].d, chain[-1].u) != (r.dr_low, r.dr_high)))
            f._cancel("COUNTER_INVALIDATED", obsolete)

        if self.bos and self.bos[1] is p.side:
            chain.clear()
            return
        if chain:
            prev = chain[-1]
            if (self.last_bos.get(p.side, -1) > prev.confirm_idx
                    or b.idx-prev.confirm_idx > cfg.pair_ttl
                    or (b.h >= p.eq if buy else b.l <= p.eq)):
                chain.clear()
            elif not prev.r1_finished:
                beyond = b.c > prev.u if buy else b.c < prev.d
                weak = prev.contacts_low < 2 or prev.contacts_high < 2
                # A break and a new BOS can occur on the same H1 close.
                if beyond and (r.state is RangeState.COMPLETED or self.bos or weak):
                    chain[-1] = replace(prev, r1_finished=True)
                elif (r.state in (RangeState.INVALIDATED, RangeState.EXPIRED, RangeState.SEEK)
                      or r.range_id != prev.structure_id):
                    chain.clear()

        if (r.side is not side or not r.range_id or r.bos_idx is None
                or r.low_idx is None or r.high_idx is None
                or r.dr_low is None or r.dr_high is None):
            return
        weak_first = (cfg.pair_rule == "weak_first"
                      and r.state is RangeState.PENDING_STRETCH
                      and r._contact_missing == ("high" if buy else "low")
                      and r._pending_history_complete(b) and r._right_bars_ready(b))
        if r.state is not RangeState.ACTIVE and not weak_first:
            return
        anchor = r.low_idx if buy else r.high_idx
        if anchor < self._pair_since or not p.dr_low <= r.dr_low < r.dr_high <= p.dr_high:
            return
        same = chain and chain[-1].structure_id == r.range_id
        if not same and self.prior_active and not self.bos:
            return  # never relabel a pre-existing H1 under a newer parent
        current = HourlyStructure(
            r.range_id, p.range_id, "up" if buy else "down", r.dr_low, r.dr_high,
            b.idx, r.bos_idx, 2 if r.left_low_id else 1, 2 if r.left_high_id else 1,
            parent_version=p.version, anchor_idx=anchor, r1_finished=False)
        if same:
            old = chain[-1]
            if replace(current, confirm_idx=old.confirm_idx) != old:
                # An expansion is an update, not a second independently tradable ID.
                chain[-1] = current
                self._pair_used = (key, current.structure_id)
                return
        else:
            chain.append(current)
        if (len(chain) != 2 or weak_first or r.state is not RangeState.ACTIVE
                or getattr(self, "_pair_used", None) == (key, r.range_id)):
            return
        a, c = chain
        pair_id = (key, c.structure_id)
        def reject(reason):
            self._pair_used = pair_id
            self.emit("rejected", reason, side, (a.structure_id, c.structure_id),
                      dr=h4.snapshot(), details=dict(r1=a, r2=c))

        ok, reason = counter_pair_valid(a, c, p, cfg, now_slot=b.idx)
        if not ok:
            return reject(reason)
        history = [x for x in self.bars if x.idx >= a.anchor_idx]
        if len(history) != b.idx-a.anchor_idx+1:
            return reject("RZ_INCOMPLETE_PAIR_HISTORY")
        lows, highs = [x.l for x in history], [x.h for x in history]
        if (max(highs) >= p.eq if buy else min(lows) <= p.eq):
            return reject("RZ_TARGET_BROKEN")
        pair = PairState(a, c, side, p, a.confirm_idx, c.confirm_idx,
                         tuple((x.idx, x.c) for x in history))
        if not pair_rule_close_below(cfg.pair_rule, side, a.d, c.d, a.u, c.u,
                                     pair.closes, pair.t1, pair.t2, cfg.tick_size):
            return reject("RZ_PAIR_RULE")
        target = p.eq
        if cfg.counter_tp == "capped_lower_low":
            target = min(target, c.u+cfg.tick_size) if buy else max(target, c.d-cfg.tick_size)
        after = [x for x in history if x.idx > c.confirm_idx]
        if any((x.h >= target if buy else x.l <= target) for x in after):
            return reject("RZ_TARGET_BROKEN")

        # Only a structural RR is available in T0. T1 additionally checks net RR.
        def geometry(price, support, limit=True):
            if price is None or not h4.before:
                return None, None
            price = round_away_from_entry(price, cfg.tick_size, s)
            if (s*(target-price) <= 0 or (limit and s*(b.c-price) <= 0)
                    or not pair_h1_premium_ok(side, price, c.d, c.u, cfg.require_h1_premium)):
                return price, None
            g = plan_geometry(E=price, B=support, s=s, A4=h4.before, target=target,
                tick=cfg.tick_size, sl_buf_atr=cfg.sl_buf_atr,
                range_atr_floor_pct=cfg.range_atr_floor_pct, min_stop_atr=cfg.min_stop_atr,
                micro_stop_pct=cfg.micro_stop_pct, max_stop_atr=cfg.max_stop_atr,
                use_cap="capped" in cfg.tp_mode, effective_cap=cfg.max_rr_cap)
            rr = s*(g.tp2-price)/g.d if g.ok else None
            return price, rr if rr is not None and rr >= cfg.min_rr else None

        deadline = c.confirm_idx + cfg.ob_wait
        mode = cfg.counter_entry
        ob = None
        if mode != "fib_only" and b.idx <= deadline:
            blocks = (x for x in self.roles.values() if x.z.zone_kind is ZoneKind.OB
                      and x.z.side is side and x.z.role_version == 1 and x.z.state is ZoneState.ACTIVE
                      and not x.z.test_no and x.contact is None and x.z.source_indices
                      and min(x.z.source_indices) >= c.anchor_idx and c.d <= x.z.lo < x.z.hi <= c.u)
            ob = min(blocks, key=lambda x: (x.available, x.z.zone_id), default=None)
        ob_price = ob_rr = None
        if ob:
            ob_anchor = ob.z.lo if buy else ob.z.hi
            ob_price, ob_rr = geometry(zone_entry(ob.z.lo, ob.z.hi, cfg.entry_fill_frac, side), ob_anchor)
        grid_anchor = c.d if buy else c.u
        grid = fib_grid(c.d, c.u, cfg.fib_entry, cfg.fib_origin, side,
                        require_premium=cfg.require_h1_premium)
        grid, grid_rr = geometry(grid, grid_anchor)
        unused = grid is not None and all((x.l > grid if buy else x.h < grid) for x in after)
        limit = True
        if cfg.fib_reaction == "deeper_limit" and cfg.fib_entry not in (D(".705"), D(".786")):
            return reject("RZ_DEEP_LEVEL_REQUIRED")
        if cfg.fib_reaction == "reclaim_close" and mode == "fib_only":
            if grid is None:
                return reject("RZ_NO_GRID")
            ok, reason = reclaim_close_verdict(side=side, t2=c.confirm_idx,
                bars=tuple((x.idx, x.h, x.l, x.c) for x in after), e_fib=grid,
                d2=c.d, u2=c.u, max_fib_depth=cfg.max_fib_depth, reclaim_bars=cfg.reclaim_bars)
            if not ok:
                if reason != "RZ_NO_RECLAIM_CLOSE":
                    return reject(reason)
                return
            grid, grid_rr = geometry(b.c, grid_anchor, False)
            unused, limit = True, False
        elif cfg.fib_reaction == "reclaim_close":
            return reject("RZ_UNSUPPORTED_REACTION_COMBINATION")
        if mode == "best_known_rr" and b.idx > c.confirm_idx:
            grid_rr = None  # after t2 only a new OB may be considered
        choice = counter_entry(mode, ob=self._ref(ob, p.version) if ob else None,
            ob_deadline_slot=deadline, now_slot=b.idx, t2=c.confirm_idx,
            grid_level=grid, grid_unused=unused, rr_ok=grid_rr is not None,
            ob_rr_ok=ob_rr is not None, next_bar_after_window=b.idx > deadline,
            grid_rr=grid_rr, ob_rr=ob_rr)
        action, why, price = choice
        if action == "WAIT":
            return
        if action == "REJECT":
            return reject(why)
        use_ob = action == "ENTER_OB"
        if use_ob:
            price, limit = ob_price, True
        candidates = gen_cascade_counter(
            pair=pair, parent=p, entry_variant=mode, entry=(action, why, price), cfg=cfg,
            now_idx=b.idx, now_slot=b.idx, lows_since_anchor=lows, highs_since_anchor=highs,
            m4=p.eq, symbol=self.symbol, tf=self.tf, segment_id=self.segment, config_hash=self.profile)
        if not candidates:
            return reject("RZ_PAIR_INVALID")
        self._pair_used = pair_id
        for cand in candidates:
            if use_ob:
                cand = replace(cand, zone_refs=cand.zone_refs + (ob.z.zone_id,),
                               event_ids=cand.event_ids + (ob.cause,))
            order_key = (p.range_id, p.version, c.structure_id, 0, c.confirm_idx)
            self.emit("h1_pair", action, side, cand.event_ids, candidate=cand,
                      dr=h4.snapshot(), details=dict(r1=a, r2=c, grid_rr=grid_rr, ob_rr=ob_rr))
            h4._decide(cand, (ob,) if use_ob else (), order_key, price,
                       ob_anchor if use_ob else grid_anchor, target, limit, emitted, "counter")
