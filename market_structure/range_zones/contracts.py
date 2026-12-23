"""Контракты T0A: перечисления, неизменяемые записи, конфигурация, сериализация.

Модуль ни от кого внутри пакета не зависит (раздел 1.2 ТЗ). Никакого I/O,
системных часов, случайных чисел, логирования и глобального config.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields as dc_fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, InvalidOperation
from enum import Enum
from typing import Any, Optional

__all__ = [
    "TF", "Side", "RangeState", "ZoneKind", "ZoneState", "Interaction",
    "Scenario", "Mode", "Decision", "Entry",
    "RangeZoneConfig", "Bar", "Stamp", "RangeSnapshot", "ZoneObject",
    "ZoneEvent", "CandleEvidence", "Plan", "ScenarioCandidate", "FilterDecision",
    "TF_DURATION", "EXPECTED_15M", "duration", "floor_15m_utc",
    "to_canonical", "canonical_json", "record_id",
    "validate_bar", "validate_stamp", "validate_snapshot", "validate_zone",
    "MATRIX_ALLOWED", "utc", "as_utc",
]

# ---------------------------------------------------------------- перечисления


class TF(str, Enum):
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class RangeState(str, Enum):
    SEEK = "SEEK"
    PENDING_STRETCH = "PENDING_STRETCH"
    WAIT_PIVOT = "WAIT_PIVOT"
    ACTIVE = "ACTIVE"
    DEVIATING = "DEVIATING"
    COMPLETED = "COMPLETED"
    INVALIDATED = "RANGE_INVALIDATED"
    WAIT_PARENT = "WAIT_PARENT"
    EXPIRED = "EXPIRED"


class ZoneKind(str, Enum):
    OB = "OB"
    FVG = "FVG"
    LEVEL = "LEVEL"
    EDGE = "DR_EDGE"
    IFVG = "iFVG"
    BREAKER = "BREAKER"
    FLIP = "FLIP_ZONE"


class ZoneState(str, Enum):
    ACTIVE = "ACTIVE"
    TESTED = "TESTED"
    PARTIAL = "MITIGATED_PARTIAL"
    DEVIATING = "DEVIATING"
    RECLAIMED = "SWEPT_AND_RECLAIMED"
    BROKEN = "BREAK_CONFIRMED"
    FLIP_ACTIVE = "FLIP_ACTIVE"
    RETESTED = "FLIP_RETESTED"
    INVALID = "FLIP_INVALIDATED"
    WAIT_EXIT = "WAIT_EXIT"
    SUSPENDED = "SUSPENDED"
    EXPIRED = "EXPIRED"


class Interaction(str, Enum):
    CONTACT = "CONTACT"
    TOUCH = "TOUCH_REJECT"
    DEEP = "DEEP_FILL"
    SWEEP = "INTERNAL_SWEEP"
    DEV = "DEVIATION_RECLAIM"
    BREAK = "BREAK_CONFIRMED"
    RETEST = "BREAK_AND_RETEST"
    EXPAND = "WICK_EXPANSION"
    RANGE_DEV = "RANGE_DEVIATION_RECLAIM"
    INVALID = "RANGE_INVALIDATED"
    EXPIRED = "EXPIRED"


class Scenario(str, Enum):
    ICT = "ICT_REVERSAL"
    DEV = "SCENARIO_DEVIATION_RECLAIM"
    RETEST = "SCENARIO_BREAK_AND_RETEST"
    CASCADE = "SCENARIO_DR_V2_CASCADE"


class Mode(str, Enum):
    OFF = "off"
    SHADOW = "shadow"
    VETO = "veto"
    LIVE = "live"


class Decision(str, Enum):
    PASS = "PASS"
    SKIP = "SKIP"
    WOULDBLOCK = "WOULD_BLOCK"
    BLOCK = "BLOCK"
    UNKNOWN = "UNKNOWN"


class Entry(str, Enum):
    LIMIT = "limit"
    NEXT_OPEN = "next_15m_open"
    BASE = "base_ict"


# ------------------------------------------------------------- временные конс

TF_DURATION: dict[TF, timedelta] = {
    TF.M15: timedelta(minutes=15),
    TF.H1: timedelta(hours=1),
    TF.H4: timedelta(hours=4),
    TF.D1: timedelta(days=1),
    TF.W1: timedelta(days=7),
}

EXPECTED_15M: dict[TF, int] = {
    TF.M15: 1, TF.H1: 4, TF.H4: 16, TF.D1: 96, TF.W1: 672,
}

EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
WEEK_EPOCH_UTC = datetime(1970, 1, 5, tzinfo=timezone.utc)  # понедельник


def duration(tf: TF) -> timedelta:
    return TF_DURATION[TF(tf)]


def as_utc(value: datetime) -> datetime:
    """Все даты со смещением UTC; наивные значения отклонять."""
    if not isinstance(value, datetime):
        raise ValueError("RZ_BAD_TIME")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("RZ_NAIVE_TIME")
    return value.astimezone(timezone.utc)


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0,
        second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second,
                    tzinfo=timezone.utc)


def floor_15m_utc(t: datetime) -> datetime:
    t = as_utc(t)
    return t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)


def slot_index_15m(t: datetime) -> int:
    """Стабильный номер временного слота 15m относительно 1970-01-01 UTC."""
    t = floor_15m_utc(t)
    return int((t - EPOCH_UTC).total_seconds() // 900)


def slot_index(t: datetime, tf: TF) -> int:
    """Стабильный индекс слота ТФ; для недели — от понедельника 1970-01-05."""
    tf = TF(tf)
    t = as_utc(t)
    if tf is TF.W1:
        start = WEEK_EPOCH_UTC
    else:
        start = EPOCH_UTC
    secs = (t - start).total_seconds()
    return int(secs // TF_DURATION[tf].total_seconds())


# ------------------------------------------------------- матрица значений (2.2)

def _d(*vals: Any) -> tuple:
    out = []
    for v in vals:
        out.append(D(str(v)) if not isinstance(v, bool) else v)
    return tuple(out)


_NONE = None

MATRIX_ALLOWED: dict[str, tuple] = {
    "session_calendar": ("crypto_utc",),
    "atr_len": (10, 14, 20),
    "fvg_gap_policy": ("strict",),
    "impulse_atr": (_NONE, D("0.5"), D("1"), D("1.5")),
    "order_ttl": (1, 3, 4, 6, 12),
    "min_stop_atr": (D("1"),),
    "max_stop_atr": (D("3"),),
    "cost": ("execution_costs",),
    "sweep_min_atr": _d(0, 0.05, 0.10, 0.20),
    "pullback_frac": _d(0, 0.02, 0.05, 0.10),
    "sweep_return": ("close", "full_body"),
    "h1_stop_anchor": ("sweep", "parent_edge"),
    "zone_break_price": ("close", "full_body"),
    "reclaim_entry": ("inside", "beyond_near_edge"),
    "retest_fill_max": _d(0.25, 0.5, 1),
    "retest_tol_atr": _d(0, 0.05, 0.10, 0.20),
    "zone_entry": ("break_close", "retest_close", "observe"),
    "vol_sma_len": (10, 20, 30, 50),
    "volume_kind": ("trades", "ticks", "unavailable"),
    "close_third": (False, True),
    "min_body_ratio": _d(0, 0.5, 0.6, 0.7),
    "small_body": _d(0.15, 0.25, 0.35),
    "long_wick": _d(0.5, 0.6, 0.7),
    "spike_mult": _d(1.5, 2, 3),
    "spike_policy": ("off", "veto", "wait_one"),
    "bos_ref": ("wick_close", "body_close", "wick_full_body", "body_full_body"),
    "bos_buf_atr": _d(0, 0.05, 0.10, 0.20),
    "cycle_bos_count": (1, 2),
    "fvg_basis": ("wick", "body"),
    "fvg_min_atr": _d(0, 0.05, 0.10, 0.20),
    "fvg_min_pct": _d(0, 0.0002, 0.0005, 0.001),
    "fractal_lr": ((1, 1), (2, 2), (3, 3)),
    "anchor_basis": ("wick", "body"),
    "equal_pivot": ("strict", "rightmost"),
    "no_rebalance_fallback": ("last_opposite", "first_fvg", "bos_bar",
                              "leg_base", "off"),
    "fallback_exempt": (False, True),
    "leg_lookback": (5, 10, 20, 40),
    "left_mode": ("touch", "pierce_reclaim", "near", "ce"),
    "left_interaction_tol_atr": _d(0, 0.02, 0.05, 0.10),
    "anchor_confirm": ("on_bos", "both_pivots"),
    "extreme_tie": ("last", "first"),
    "ob_shape": ("full_candle", "body", "series_wick", "series_body"),
    "ob_require_fvg": (False, True),
    "entry_fill_frac": _d(0, 0.25, 0.5, 1),
    "internal_lr": ((1, 1), (2, 2)),
    "sweep_min_frac": _d(0, 0.0025, 0.005, 0.01),
    "reclaim_bars": (0, 1, 2, 3),
    "entry_mode": ("direct", "h1_edge", "h1_quarter", "h1_ce", "h1_close",
                   "h1_zone"),
    "sl_buf_atr": _d(0, 0.05, 0.10, 0.20),
    "confirm_ttl": (4, 8, 12, 24),
    "dr_break_mode": ("immediate", "reclaim_window"),
    "both_wicks": ("pause", "expand_both"),
    "max_dev_bars": (1, 2, 3),
    "context_tf": ("1d", "1w"),
    "gap_bos": ("close_allowed", "require_cross"),
    "eq_policy": ("strict", "exclude_band", "observe", "relaxed"),
    "eq_band": _d(0, 0.02, 0.05),
    "min_rr": _d(1, 1.5, 2, 2.5),
    "tp_mode": ("boundary", "split", "capped", "split_capped"),
    "partial_frac": _d(0.25, 0.5, 0.75),
    "max_rr_cap": (_NONE, D("2"), D("3"), D("4"), D("6")),
    "h1_ob_basis": ("full_candle", "body", "series_wick", "series_body"),
    "h1_ob_entry": ("limit", "reaction_close"),
    "reaction_bars": (0, 1, 2, 3),
    "test_selector": ("last", "extreme", "strongest_first"),
    "anchor_event": ("sweep_after_test", "sweep_or_fvg"),
    "impulse_window": (2, 3, 5, 8),
    "pair_rule": ("close_below", "lower_structure", "weak_first"),
    "pair_location": ("high_gt_0.5", "high_gt_0.6", "high_gt_0.7",
                      "whole_half"),
    "pair_ttl": (8, 16, 24, 48),
    "fib_origin": ("low", "high"),
    "fib_entry": _d(0.6, 0.705, 0.786),
    "require_h1_premium": (False, True),
    "post_sweep_fvg": ("off", "soft", "hard"),
    "post_sweep_window": (3, 5, 8),
    "fvg_timing": ("after", "overlap", "either"),
    "invalidation_policy": ("escalate_x_plus_1", "flip", "hybrid"),
    "parent_contact": ("fresh_only", "active_known"),
    "tf_ladder": ("standard",),
    "anchor_min_fill": _d(0, 0.25, 0.5),
    "h4_bos_buf_atr": (_NONE, D("0"), D("0.05"), D("0.10"), D("0.20")),
    "counter_entry": ("ob_only", "fib_only", "ob_first", "best_known_rr"),
    "ob_wait": (0, 2, 4, 8),
    "counter_tp": ("parent_mid", "capped_lower_low"),
    "stretch_side": ("missing_only", "both_until_contact"),
    "stretch_ttl": (4, 8, 12, 24),
    "stretch_exit": ("expire", "try_fallback"),
    "max_fib_depth": _d(0.705, 0.786, 1.0),
    "fib_reaction": ("hold_limit", "deeper_limit", "reclaim_close"),
    "max_dev_atr": _d(0.10, 0.25, 0.50),
    "break_buf_atr": _d(0, 0.05, 0.10, 0.20),
    "max_zone_retests": (1, 2, 3),
    "engulf_mode": ("body_close", "body_cover", "wick_close", "range_cover"),
    "volume_mode": ("previous", "sma", "both", "off"),
    "vol_mult": _d(1, 1.2, 1.5, 2),
    "detect_time_gaps": (True,),
    "anchor_policy": ("last_interaction_stretch",),
    "range_atr_floor_pct": _d(0.01),
    "micro_stop_pct": _d(0.006),
    "zone_ttl": (60, 120, 240),
    "shadow_ttl_days": (7,),
    "execution_rule": ("same_15m_sl_first",),
    "flip_rule": ("confirmed_only",),
    "htf_min_completeness": _d(0.95),
    "d1_gap_reset_bars_15m": (16,),
    "w1_gap_reset_bars_15m": (96,),
}

_INT_FIELDS = {
    "atr_len", "order_ttl", "vol_sma_len", "cycle_bos_count", "leg_lookback",
    "reclaim_bars", "confirm_ttl", "max_dev_bars", "reaction_bars",
    "impulse_window", "pair_ttl", "post_sweep_window", "ob_wait",
    "stretch_ttl", "max_zone_retests", "zone_ttl", "shadow_ttl_days",
    "d1_gap_reset_bars_15m", "w1_gap_reset_bars_15m",
}
_BOOL_FIELDS = {
    "close_third", "fallback_exempt", "ob_require_fvg",
    "require_h1_premium", "detect_time_gaps",
}
_STR_FIELDS = {
    "session_calendar", "fvg_gap_policy", "cost", "sweep_return",
    "h1_stop_anchor", "zone_break_price", "reclaim_entry", "zone_entry",
    "volume_kind", "spike_policy", "bos_ref", "fvg_basis", "anchor_basis",
    "equal_pivot", "no_rebalance_fallback", "left_mode", "anchor_confirm",
    "extreme_tie", "ob_shape", "entry_mode", "dr_break_mode", "both_wicks",
    "context_tf", "gap_bos", "eq_policy", "tp_mode", "h1_ob_basis",
    "h1_ob_entry", "test_selector", "anchor_event", "pair_rule",
    "pair_location", "fib_origin", "post_sweep_fvg", "fvg_timing",
    "invalidation_policy", "parent_contact", "tf_ladder", "counter_entry",
    "counter_tp", "stretch_side", "stretch_exit", "fib_reaction",
    "engulf_mode", "volume_mode", "anchor_policy", "execution_rule",
    "flip_rule",
}
_TUPLE_FIELDS = {"fractal_lr", "internal_lr"}


# --------------------------------------------------------- RangeZoneConfig 2.1


@dataclass(frozen=True)
class RangeZoneConfig:
    tick_size: D
    session_calendar: str = "crypto_utc"
    atr_len: int = 14
    fvg_gap_policy: str = "strict"
    impulse_atr: Optional[D] = None
    order_ttl: int = 4
    min_stop_atr: D = D("1")
    max_stop_atr: D = D("3")
    cost: str = "execution_costs"
    sweep_min_atr: D = D("0")
    pullback_frac: D = D("0")
    sweep_return: str = "close"
    h1_stop_anchor: str = "sweep"
    zone_break_price: str = "close"
    reclaim_entry: str = "inside"
    retest_fill_max: D = D("1")
    retest_tol_atr: D = D("0.10")
    zone_entry: str = "retest_close"
    vol_sma_len: int = 20
    volume_kind: str = "unavailable"
    close_third: bool = False
    min_body_ratio: D = D("0.5")
    small_body: D = D("0.25")
    long_wick: D = D("0.6")
    spike_mult: D = D("2")
    spike_policy: str = "off"
    bos_ref: str = "wick_close"
    bos_buf_atr: D = D("0")
    cycle_bos_count: int = 1
    fvg_basis: str = "wick"
    fvg_min_atr: D = D("0.05")
    fvg_min_pct: D = D("0")
    fractal_lr: tuple = (2, 2)
    anchor_basis: str = "wick"
    equal_pivot: str = "strict"
    no_rebalance_fallback: str = "first_fvg"
    fallback_exempt: bool = False
    leg_lookback: int = 20
    left_mode: str = "touch"
    left_interaction_tol_atr: D = D("0")
    anchor_confirm: str = "both_pivots"
    extreme_tie: str = "last"
    ob_shape: str = "full_candle"
    ob_require_fvg: bool = False
    entry_fill_frac: D = D("0")
    internal_lr: tuple = (1, 1)
    sweep_min_frac: D = D("0")
    reclaim_bars: int = 0
    entry_mode: str = "h1_edge"
    sl_buf_atr: D = D("0.05")
    confirm_ttl: int = 8
    dr_break_mode: str = "immediate"
    both_wicks: str = "pause"
    max_dev_bars: int = 2
    context_tf: str = "1d"
    gap_bos: str = "close_allowed"
    eq_policy: str = "strict"
    eq_band: D = D("0.05")
    min_rr: D = D("1.5")
    tp_mode: str = "split_capped"
    partial_frac: D = D("0.5")
    max_rr_cap: Optional[D] = D("6")
    h1_ob_basis: str = "full_candle"
    h1_ob_entry: str = "limit"
    reaction_bars: int = 2
    test_selector: str = "last"
    anchor_event: str = "sweep_or_fvg"
    impulse_window: int = 3
    pair_rule: str = "close_below"
    pair_location: str = "high_gt_0.5"
    pair_ttl: int = 24
    fib_origin: str = "low"
    fib_entry: D = D("0.6")
    require_h1_premium: bool = True
    post_sweep_fvg: str = "soft"
    post_sweep_window: int = 5
    fvg_timing: str = "after"
    invalidation_policy: str = "escalate_x_plus_1"
    parent_contact: str = "fresh_only"
    tf_ladder: str = "standard"
    anchor_min_fill: D = D("0")
    h4_bos_buf_atr: Optional[D] = None
    counter_entry: str = "fib_only"
    ob_wait: int = 4
    counter_tp: str = "parent_mid"
    stretch_side: str = "missing_only"
    stretch_ttl: int = 12
    stretch_exit: str = "expire"
    max_fib_depth: D = D("0.786")
    fib_reaction: str = "hold_limit"
    max_dev_atr: D = D("0.25")
    break_buf_atr: D = D("0.05")
    max_zone_retests: int = 2
    engulf_mode: str = "body_close"
    volume_mode: str = "previous"
    vol_mult: D = D("1.5")
    detect_time_gaps: bool = True
    anchor_policy: str = "last_interaction_stretch"
    range_atr_floor_pct: D = D("0.01")
    micro_stop_pct: D = D("0.006")
    zone_ttl: int = 120
    shadow_ttl_days: int = 7
    execution_rule: str = "same_15m_sl_first"
    flip_rule: str = "confirmed_only"
    htf_min_completeness: D = D("0.95")
    d1_gap_reset_bars_15m: int = 16
    w1_gap_reset_bars_15m: int = 96

    def __post_init__(self) -> None:
        # Неизвестные ключи dataclass отклоняет сам (TypeError).
        values = (self.tick_size, self.retest_fill_max, self.retest_tol_atr,
                  self.htf_min_completeness)
        if any(not isinstance(v, D) or not v.is_finite() for v in values):
            raise ValueError("RZ_DECIMAL_REQUIRED")
        if self.tick_size <= 0:
            raise ValueError("RZ_BAD_TICK")
        if self.retest_fill_max not in (D("0.25"), D("0.5"), D("1")):
            raise ValueError("RZ_BAD_DEPTH")
        if self.retest_tol_atr not in (D("0"), D("0.05"), D("0.10"), D("0.20")):
            raise ValueError("RZ_BAD_TOLERANCE")
        if self.retest_tol_atr > 0 and self.retest_fill_max < 1:
            raise ValueError("RZ_DISCONTINUOUS_RETEST")
        limits = (self.d1_gap_reset_bars_15m, self.w1_gap_reset_bars_15m)
        if (self.detect_time_gaps is not True
                or self.htf_min_completeness != D("0.95")
                or any(type(n) is not int for n in limits)
                or limits != (16, 96)):
            raise ValueError("RZ_GAP_POLICY")
        self._validate_matrix()
        self._validate_contradictions()

    # -- полная валидация строк матрицы 2.2 (раздел 2.1 ТЗ)
    def _validate_matrix(self) -> None:
        for f in dc_fields(self):
            name, val = f.name, getattr(self, f.name)
            if name == "tick_size":
                continue
            if name in _INT_FIELDS and type(val) is not int:
                raise ValueError("RZ_BAD_TYPE")
            if name in _BOOL_FIELDS and type(val) is not bool:
                raise ValueError("RZ_BAD_TYPE")
            if name in _STR_FIELDS and not isinstance(val, str):
                raise ValueError("RZ_BAD_TYPE")
            if name in _TUPLE_FIELDS:
                if (not isinstance(val, tuple) or len(val) != 2
                        or any(type(x) is not int for x in val)):
                    raise ValueError("RZ_BAD_TYPE")
            if isinstance(val, D) and not val.is_finite():
                raise ValueError("RZ_BAD_TYPE")
            allowed = MATRIX_ALLOWED.get(name)
            if allowed is not None and not any(
                    type(val) is type(a) and val == a for a in allowed):
                # Строгое сравнение типов: bool не равен Decimal-нулю
                # и bool не равен целому (A01).
                raise ValueError("RZ_BAD_VALUE")

    # -- противоречия из таблицы раздела 2.1
    def _validate_contradictions(self) -> None:
        if (self.bos_ref.endswith("full_body")
                and self.gap_bos == "require_cross"):
            raise ValueError("RZ_INCOMPATIBLE_BOS")
        if self.entry_mode == "h1_close" and self.h1_ob_entry != "reaction_close":
            raise ValueError("RZ_BAD_H1_ENTRY")
        if (self.entry_mode in ("h1_edge", "h1_quarter", "h1_ce")
                and self.h1_ob_entry != "limit"):
            raise ValueError("RZ_BAD_H1_ENTRY")
        if (self.spike_policy != "off" and self.min_body_ratio > 0
                and self.small_body >= self.min_body_ratio):
            raise ValueError("RZ_BAD_BODY_RANGE")


# ------------------------------------------------------- неизменяемые записи


@dataclass(frozen=True)
class Bar:
    symbol: str
    tf: TF
    idx: int
    open_ts: datetime
    o: D
    h: D
    l: D
    c: D
    v: Optional[D]
    partial_htf_bucket: bool = field(default=False, kw_only=True)
    present_15m: int = field(kw_only=True)

    def __post_init__(self) -> None:
        validate_bar(self)


@dataclass(frozen=True)
class Stamp:
    symbol: str
    tf: TF
    created_idx: int
    observed_idx: int
    observed_at_utc: datetime
    as_of_utc: datetime
    segment_id: str
    config_hash: str
    partial_htf_bucket: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        validate_stamp(self)


@dataclass(frozen=True)
class RangeSnapshot(Stamp):
    range_id: str
    version: int
    state: RangeState
    side: Optional[Side]
    parent_ref: Optional[tuple]
    dr_low: Optional[D]
    dr_high: Optional[D]
    eq: Optional[D]
    anchor_ref_ts: Optional[datetime]
    low_idx: Optional[int]
    high_idx: Optional[int]
    bos_idx: Optional[int]
    left_low_id: Optional[str]
    left_high_id: Optional[str]
    pending_since: Optional[int]
    expires_idx: Optional[int]
    transition: Optional[Interaction]
    cause_id: str

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_snapshot(self)


@dataclass(frozen=True)
class ZoneObject(Stamp):
    zone_id: str
    role_version: int
    origin_kind: ZoneKind
    zone_kind: ZoneKind
    side: Side
    state: ZoneState
    lo: D
    hi: D
    anchor_ref_ts: datetime
    source_indices: tuple
    range_ref: Optional[tuple]
    first_active_idx: int
    expires_idx: int
    test_no: int
    test_start: Optional[int]
    deviation_start: Optional[int]
    extreme: Optional[D]
    frozen_atr: Optional[D]
    break_run: int
    break_idx: Optional[int]
    rearmed: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_zone(self)


@dataclass(frozen=True)
class ZoneEvent(Stamp):
    event_id: str
    zone_id: str
    role_version: int
    zone_kind: ZoneKind
    side: Side
    before: ZoneState
    after: ZoneState
    interaction_type: Interaction
    test_no: int
    first_contact_idx: Optional[int]
    extreme: Optional[D]
    fill_pct: Optional[D]
    fill_bucket: str
    crossed_levels: tuple
    excursion_atr: Optional[D]
    eligible: bool
    reason_code: str

    def __post_init__(self) -> None:
        super().__post_init__()


@dataclass(frozen=True)
class CandleEvidence(Stamp):
    reference_idx: int
    body_engulf: Optional[bool]
    body_cover: Optional[bool]
    wick_close: Optional[bool]
    range_cover: Optional[bool]
    close_in_third: Optional[bool]
    body_ratio: Optional[D]
    vol_vs_prev: Optional[D]
    vol_vs_sma: Optional[D]
    climax: Optional[bool]
    volume_engulf_confirm: Optional[bool]

    def __post_init__(self) -> None:
        super().__post_init__()


@dataclass(frozen=True)
class Plan:
    entry_kind: Entry
    reference_entry: D
    limit_price: Optional[D]
    earliest_open_utc: datetime
    limit_deadline_utc: Optional[datetime]
    sl_raw: D
    sl_source: str
    atr_4h: D
    structural_target: D
    sl: D
    tp1: Optional[D]
    tp2: D
    partial_share: D
    min_rr: D
    max_rr_cap: Optional[D]
    cost_snapshot_id: str

    def __post_init__(self) -> None:
        for name in ("reference_entry", "sl_raw", "atr_4h",
                     "structural_target", "sl", "tp2", "partial_share",
                     "min_rr"):
            v = getattr(self, name)
            if not isinstance(v, D) or not v.is_finite():
                raise ValueError("RZ_DECIMAL_REQUIRED")
        as_utc(self.earliest_open_utc)
        if self.limit_deadline_utc is not None:
            as_utc(self.limit_deadline_utc)
        if self.limit_price is not None and not isinstance(self.limit_price, D):
            raise ValueError("RZ_DECIMAL_REQUIRED")


@dataclass(frozen=True)
class ScenarioCandidate(Stamp):
    candidate_id: str
    scenario_id: Scenario
    variant_id: str
    side: Side
    signal_bar_open_utc: datetime
    base_key: Optional[str]
    range_refs: tuple
    zone_refs: tuple
    event_ids: tuple
    evidence: Optional[CandleEvidence]
    ref_price: D
    d1_zone_aligned: Optional[bool]
    h4_zone_depth: Optional[D]
    plan: Optional[Plan]

    def __post_init__(self) -> None:
        super().__post_init__()
        as_utc(self.signal_bar_open_utc)
        if not isinstance(self.ref_price, D) or not self.ref_price.is_finite():
            raise ValueError("RZ_DECIMAL_REQUIRED")
        if (self.d1_zone_aligned is not None
                and not isinstance(self.d1_zone_aligned, bool)):
            raise ValueError("RZ_BAD_TYPE")
        if self.h4_zone_depth is not None and (
                not isinstance(self.h4_zone_depth, D)
                or not self.h4_zone_depth.is_finite()):
            raise ValueError("RZ_DECIMAL_REQUIRED")


@dataclass(frozen=True)
class FilterDecision(Stamp):
    candidate_id: str
    stage: str
    filter_id: str
    mode: Mode
    result: Decision
    reason_code: str
    measured: Optional[D]
    threshold: Optional[D]
    would_block: bool
    blocks_live: bool
    synthetic_plan: bool
    plan_ref: Optional[str]

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("measured", "threshold"):
            v = getattr(self, name)
            if v is not None and (not isinstance(v, D) or not v.is_finite()):
                raise ValueError("RZ_DECIMAL_REQUIRED")
        if type(self.would_block) is not bool or type(self.blocks_live) is not bool:
            raise ValueError("RZ_BAD_TYPE")
        if type(self.synthetic_plan) is not bool:
            raise ValueError("RZ_BAD_TYPE")
        if self.synthetic_plan and self.plan_ref is None:
            raise ValueError("RZ_PLAN_REF_REQUIRED")


# ------------------------------------------------------------ проверки 2.3

_FULL_TF = {TF.M15: 1, TF.H1: 4, TF.H4: 16}
_PARTIAL_TF = {TF.D1: 96, TF.W1: 672}
# Минимальная полнота старшего ТФ (фиксирована RZ_GAP_POLICY как 0.95):
# ниже порога бар не создаётся (2.1 п.3).
_HTF_MIN_COMPLETENESS = D("0.95")


def _slot_open(idx: int, tf: TF) -> datetime:
    """Открытие слота по его индексу: 01.01.1970 UTC, для W1 — 05.01.1970."""
    start = WEEK_EPOCH_UTC if tf is TF.W1 else EPOCH_UTC
    return start + TF_DURATION[tf] * idx


def validate_bar(b: "Bar") -> None:
    tf = TF(b.tf)
    if not isinstance(b.symbol, str) or not b.symbol:
        raise ValueError("RZ_BAD_SYMBOL")
    if type(b.idx) is not int or b.idx < 0:
        raise ValueError("RZ_BAD_INDEX")
    as_utc(b.open_ts)
    # A01 (2.1 п.5): открытие бара обязано совпадать с абсолютным idx на
    # сетке ТФ (эпоха 01.01.1970 UTC, W1 — понедельник 05.01.1970).
    if as_utc(b.open_ts) != _slot_open(b.idx, tf):
        raise ValueError("RZ_INDEX_TIME_MISMATCH")
    for name in ("o", "h", "l", "c"):
        v = getattr(b, name)
        if not isinstance(v, D) or not v.is_finite() or v <= 0:
            raise ValueError("RZ_BAD_PRICE")
    if not (b.l <= min(b.o, b.c) <= max(b.o, b.c) <= b.h):
        raise ValueError("RZ_BAD_PRICE_ORDER")
    if b.v is not None:
        if not isinstance(b.v, D) or not b.v.is_finite() or b.v < 0:
            raise ValueError("RZ_BAD_VOLUME")
    if type(b.present_15m) is not int:
        raise ValueError("RZ_BAD_SLOT_COUNT")
    if type(b.partial_htf_bucket) is not bool:
        raise ValueError("RZ_BAD_TYPE")
    if tf in _FULL_TF:
        if b.present_15m != _FULL_TF[tf]:
            raise ValueError("RZ_BAD_SLOT_COUNT")
        if b.partial_htf_bucket:
            raise ValueError("RZ_BAD_SLOT_COUNT")
    elif tf in _PARTIAL_TF:
        expected = _PARTIAL_TF[tf]
        if not 0 <= b.present_15m <= expected:
            raise ValueError("RZ_BAD_SLOT_COUNT")
        # Порог полноты важнее флага: ниже 95% бара нет вовсе (A01).
        if D(b.present_15m) < D(expected) * _HTF_MIN_COMPLETENESS:
            raise ValueError("RZ_HTF_INSUFFICIENT")
        if b.present_15m < expected and not b.partial_htf_bucket:
            raise ValueError("RZ_PARTIAL_REQUIRED")
        if b.present_15m == expected and b.partial_htf_bucket:
            raise ValueError("RZ_BAD_SLOT_COUNT")
    else:  # pragma: no cover
        raise ValueError("RZ_BAD_TF")


def validate_stamp(s: "Stamp") -> None:
    if not isinstance(s.symbol, str) or not s.symbol:
        raise ValueError("RZ_BAD_SYMBOL")
    tf = TF(s.tf)
    if type(s.created_idx) is not int or type(s.observed_idx) is not int:
        raise ValueError("RZ_BAD_INDEX")
    if not (0 <= s.created_idx <= s.observed_idx):
        raise ValueError("RZ_BAD_INDEX_ORDER")
    observed_at = as_utc(s.observed_at_utc)
    as_of = as_utc(s.as_of_utc)
    if observed_at > as_of:
        raise ValueError("RZ_TIME_ORDER")
    # Наблюдаемое время — обязательно закрытие слота observed_idx (2.1 п.5):
    # observed_at == open(observed_idx)+duration(tf) <= as_of.
    if observed_at != _slot_open(s.observed_idx, tf) + TF_DURATION[tf]:
        raise ValueError("RZ_INDEX_TIME_MISMATCH")
    if not isinstance(s.segment_id, str) or not s.segment_id:
        raise ValueError("RZ_BAD_SEGMENT")
    if not isinstance(s.config_hash, str) or not s.config_hash:
        raise ValueError("RZ_BAD_HASH")
    if type(s.partial_htf_bucket) is not bool:
        raise ValueError("RZ_BAD_TYPE")


_UNFINISHED = {
    RangeState.SEEK, RangeState.PENDING_STRETCH, RangeState.WAIT_PIVOT,
    RangeState.WAIT_PARENT,
}


def validate_snapshot(s: "RangeSnapshot") -> None:
    if type(s.version) is not int or s.version < 1:
        raise ValueError("RZ_BAD_VERSION")
    # Строгие типы перечислений: строка не должна миновать ветвь ACTIVE
    # через discarded-конверсию (A01).
    if type(s.state) is not RangeState:
        raise ValueError("RZ_BAD_TYPE")
    if s.side is not None and type(s.side) is not Side:
        raise ValueError("RZ_BAD_TYPE")
    if s.transition is not None and type(s.transition) is not Interaction:
        raise ValueError("RZ_BAD_TYPE")
    if s.state is RangeState.ACTIVE:
        if s.side is None:
            raise ValueError("RZ_RANGE_SIDE_REQUIRED")
        if s.dr_low is None or s.dr_high is None:
            raise ValueError("RZ_RANGE_BOUNDS_REQUIRED")
    if s.dr_low is not None or s.dr_high is not None:
        if s.dr_low is None or s.dr_high is None:
            raise ValueError("RZ_RANGE_BOUNDS_REQUIRED")
        if not (isinstance(s.dr_low, D) and isinstance(s.dr_high, D)):
            raise ValueError("RZ_DECIMAL_REQUIRED")
        if not (s.dr_low.is_finite() and s.dr_high.is_finite()):
            raise ValueError("RZ_DECIMAL_REQUIRED")
        if s.dr_low >= s.dr_high:
            raise ValueError("RZ_BAD_RANGE")
        if s.state is RangeState.ACTIVE:
            if s.dr_low <= 0:
                raise ValueError("RZ_BAD_RANGE")
            # eq=(dr_low+dr_high)/2 без потери точности округления
            if s.eq is None or not isinstance(s.eq, D) or s.eq * 2 != (
                    s.dr_low + s.dr_high):
                raise ValueError("RZ_BAD_EQ")
            # A01: публикуемая ACTIVE обязана иметь непустой ID, доказанную
            # опору и оба индекса краёв (новые коды — после старых проверок).
            if not isinstance(s.range_id, str) or not s.range_id:
                raise ValueError("RZ_RANGE_ID_REQUIRED")
            has_anchor = s.anchor_ref_ts is not None or (
                isinstance(s.left_low_id, str) and bool(s.left_low_id)
                and isinstance(s.left_high_id, str) and bool(s.left_high_id))
            if not has_anchor:
                raise ValueError("RZ_ANCHOR_REQUIRED")
            if s.low_idx is None or s.high_idx is None:
                raise ValueError("RZ_EDGE_IDX_REQUIRED")
    if s.anchor_ref_ts is not None:
        as_utc(s.anchor_ref_ts)


_ROLE_FLIP_KIND = {ZoneKind.FVG: ZoneKind.IFVG, ZoneKind.OB: ZoneKind.BREAKER}
# R1-02: допустимые исходные виды и состояния по версиям роли.
_ROLE_ORIGIN_KINDS = (ZoneKind.OB, ZoneKind.FVG, ZoneKind.LEVEL,
                      ZoneKind.EDGE)
_ROLE_V1_STATES = (ZoneState.ACTIVE, ZoneState.TESTED, ZoneState.PARTIAL,
                   ZoneState.DEVIATING, ZoneState.RECLAIMED,
                   ZoneState.BROKEN, ZoneState.WAIT_EXIT,
                   ZoneState.SUSPENDED, ZoneState.EXPIRED)
_ROLE_V2_STATES = (ZoneState.FLIP_ACTIVE, ZoneState.RETESTED,
                   ZoneState.INVALID, ZoneState.WAIT_EXIT,
                   ZoneState.EXPIRED)


def validate_zone(z: "ZoneObject") -> None:
    # Строгие типы перечислений до геометрии: строка "LEVEL" не минует
    # проверку нулевой ширины через in (A01).
    if type(z.origin_kind) is not ZoneKind:
        raise ValueError("RZ_BAD_TYPE")
    if type(z.zone_kind) is not ZoneKind:
        raise ValueError("RZ_BAD_TYPE")
    if type(z.side) is not Side:
        raise ValueError("RZ_BAD_TYPE")
    if type(z.state) is not ZoneState:
        raise ValueError("RZ_BAD_TYPE")
    if not isinstance(z.lo, D) or not isinstance(z.hi, D):
        raise ValueError("RZ_DECIMAL_REQUIRED")
    if not (z.lo.is_finite() and z.hi.is_finite()):
        raise ValueError("RZ_DECIMAL_REQUIRED")
    if not (0 < z.lo <= z.hi):
        raise ValueError("RZ_BAD_ZONE_GEOMETRY")
    # A09/A01: нулевая ширина допустима только у LEVEL/DR_EDGE либо у
    # FLIP-роли, происходящей от LEVEL/DR_EDGE (f=null, без деления).
    if z.lo == z.hi and not (
            z.zone_kind in (ZoneKind.LEVEL, ZoneKind.EDGE)
            or (z.zone_kind is ZoneKind.FLIP
                and z.origin_kind in (ZoneKind.LEVEL, ZoneKind.EDGE))):
        raise ValueError("RZ_BAD_ZONE_GEOMETRY")
    as_utc(z.anchor_ref_ts)
    if type(z.source_indices) is not tuple or any(
            type(i) is not int for i in z.source_indices):
        raise ValueError("RZ_BAD_TYPE")
    for name in ("first_active_idx", "expires_idx", "test_no", "break_run",
                 "role_version"):
        if type(getattr(z, name)) is not int:
            raise ValueError("RZ_BAD_TYPE")
    for name in ("test_start", "deviation_start", "break_idx"):
        v = getattr(z, name)
        if v is not None and type(v) is not int:
            raise ValueError("RZ_BAD_TYPE")
    # A01/R1-02: совместимость версии роли (происхождение, состояние,
    # вид). role_version строго int из {1, 2}: вторая смена роли
    # запрещена (3.4), поэтому 3 и далее не проходят.
    if z.role_version not in (1, 2):
        raise ValueError("RZ_ZONE_ROLE_INCOMPATIBLE")
    if z.role_version == 1:
        # Исходная роль: происхождение в {OB,FVG,LEVEL,EDGE}, вид роли
        # равен происхождению, состояние — только исходной роли.
        if z.origin_kind not in _ROLE_ORIGIN_KINDS \
                or z.zone_kind is not z.origin_kind \
                or z.state not in _ROLE_V1_STATES:
            raise ValueError("RZ_ZONE_ROLE_INCOMPATIBLE")
    else:
        # Обратная роль: строгое отображение OB->BREAKER, FVG->IFVG,
        # LEVEL/EDGE->FLIP и состояния перевёрнутой роли (общие
        # WAIT_EXIT/EXPIRED допустимы в обеих версиях).
        if z.origin_kind not in _ROLE_ORIGIN_KINDS:
            raise ValueError("RZ_ZONE_ROLE_INCOMPATIBLE")
        expected = _ROLE_FLIP_KIND.get(z.origin_kind, ZoneKind.FLIP)
        if z.zone_kind is not expected \
                or z.state not in _ROLE_V2_STATES:
            raise ValueError("RZ_ZONE_ROLE_INCOMPATIBLE")
    # A01: сроки роли согласованы по индексам.
    if z.first_active_idx > z.expires_idx:
        raise ValueError("RZ_ZONE_TIME_ORDER")
    for name in ("test_start", "deviation_start", "break_idx"):
        v = getattr(z, name)
        if v is not None and v < z.first_active_idx:
            raise ValueError("RZ_ZONE_TIME_ORDER")
    if z.frozen_atr is not None and (
            not isinstance(z.frozen_atr, D) or z.frozen_atr <= 0):
        raise ValueError("RZ_BAD_ATR")
    if type(z.rearmed) is not bool:
        raise ValueError("RZ_BAD_TYPE")


# ------------------------------------------------- сериализация и идентичность


def to_canonical(value: Any) -> Any:
    """Каноническое представление: Enum→.value, UTC→Z, Decimal→строка."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        t = as_utc(value)
        if t.microsecond:
            return t.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        return t.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, D):
        if not value.is_finite():
            raise ValueError("RZ_NONFINITE_JSON")
        if value == 0:
            return "0"
        s = format(value.normalize(), "f")
        return s
    if isinstance(value, float):
        raise ValueError("RZ_FLOAT_IN_CANONICAL")
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [to_canonical(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_canonical(v) for k, v in value.items()}
    if hasattr(value, "__dataclass_fields__"):
        return {f.name: to_canonical(getattr(value, f.name))
                for f in dc_fields(value)}
    raise ValueError("RZ_UNSUPPORTED_CANONICAL")


def canonical_json(value: Any) -> str:
    """Канонический JSON: сортировка ключов, разделители (",", ":")."""
    return json.dumps(to_canonical(value), sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)


def record_id(*parts: Any) -> str:
    """SHA-256 канонического представления в UTF-8 (не hash() процесса)."""
    payload = canonical_json(list(parts)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
