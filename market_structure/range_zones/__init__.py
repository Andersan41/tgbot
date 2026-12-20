"""Чистое ядро диапазонов, зон и X-2 (T0A).

Только экспорт уже существующих моделей и функций; вычисления при импорте
не запускаются. `scenarios.py` (T0B) этим модулем не импортируется.

Изоляция импорта: подпакет тестируется по пути через
`importlib.util.spec_from_file_location("_rz_test", init_path,
submodule_search_locations=[str(pkg_dir)])` без загрузки `config` и
родительского пакета `market_structure` (раздел 1.2 ТЗ).
"""
from .contracts import (
    TF, Side, RangeState, ZoneKind, ZoneState, Interaction, Scenario, Mode,
    Decision, Entry,
    RangeZoneConfig, Bar, Stamp, RangeSnapshot, ZoneObject, ZoneEvent,
    CandleEvidence, Plan, ScenarioCandidate, FilterDecision,
    TF_DURATION, EXPECTED_15M, duration, floor_15m_utc,
    to_canonical, canonical_json, record_id,
    validate_bar, validate_stamp, validate_snapshot, validate_zone,
    MATRIX_ALLOWED, utc, as_utc,
)
from .time_gaps import (
    bucket_start, bucket_end, slot_grid, expected_slots,
    advance_missing_run, htf_quality, classify_bucket, detect_time_gaps,
    TimeGapsState, BucketClose, Slot15,
    true_range, next_atr, WilderATR, warm_atr,
)
from .range_engine import (
    fractal_low, fractal_high, true_fractal_low, true_fractal_high,
    bos_level_ready, bos_confirmed, RangeEngine, RangeEvent, AnchorEpisode,
)
from .zone_engine import (
    detect_fvg, detect_ob, internal_sweep, flip_depth, flip_retest,
    break_series_step, update_role, fill_bucket,
    ZoneLifecycleEngine, ZoneStep,
)
from .candle_volume import (
    tri_and, tri_or, CandleVolumeEvaluator,
)
from .scenarios import (
    EventNote, agree_event_ids, Intention, CloseFlow, CloseResult,
    ZoneRef, RangeRef, HourlyStructure, PairState, H1Sequence,
    gen_ict_reversal, gen_deviation_reclaim, gen_break_and_retest,
    gen_cascade_trend, gen_cascade_counter,
    FILTER_ORDER, FilterContext, PipelineResult, ScenarioFilterPipeline,
    round_away_from_entry, round_towards_entry, plan_geometry,
    plan_geometry_f64, PlanGeometry, zone_entry, zone_entry_f64,
    eq_position, eq_position_f64, eq_decision, fib_grid, fib_grid_f64, p4,
    pair_rule_close_below, pair_location_ok, target_still_ahead,
    pair_h1_premium_ok, counter_pair_valid, counter_depth_ok,
    reclaim_close_verdict, counter_entry, estimate_tick_min_delta,
    grid_consistent,
)

__all__ = [
    # contracts
    "TF", "Side", "RangeState", "ZoneKind", "ZoneState", "Interaction",
    "Scenario", "Mode", "Decision", "Entry",
    "RangeZoneConfig", "Bar", "Stamp", "RangeSnapshot", "ZoneObject",
    "ZoneEvent", "CandleEvidence", "Plan", "ScenarioCandidate",
    "FilterDecision",
    "TF_DURATION", "EXPECTED_15M", "duration", "floor_15m_utc",
    "to_canonical", "canonical_json", "record_id",
    "validate_bar", "validate_stamp", "validate_snapshot", "validate_zone",
    "MATRIX_ALLOWED", "utc", "as_utc",
    # time_gaps
    "bucket_start", "bucket_end", "slot_grid", "expected_slots",
    "advance_missing_run", "htf_quality", "classify_bucket",
    "detect_time_gaps", "TimeGapsState", "BucketClose", "Slot15",
    "true_range", "next_atr", "WilderATR", "warm_atr",
    # range_engine
    "fractal_low", "fractal_high", "true_fractal_low", "true_fractal_high",
    "bos_level_ready", "bos_confirmed", "RangeEngine", "RangeEvent",
    "AnchorEpisode",
    # zone_engine
    "detect_fvg", "detect_ob", "internal_sweep", "flip_depth", "flip_retest",
    "break_series_step", "update_role", "fill_bucket",
    "ZoneLifecycleEngine", "ZoneStep",
    # candle_volume
    "tri_and", "tri_or", "CandleVolumeEvaluator",
    # scenarios (T0B)
    "EventNote", "agree_event_ids", "Intention", "CloseFlow", "CloseResult",
    "ZoneRef", "RangeRef", "HourlyStructure", "PairState", "H1Sequence",
    "gen_ict_reversal", "gen_deviation_reclaim", "gen_break_and_retest",
    "gen_cascade_trend", "gen_cascade_counter",
    "FILTER_ORDER", "FilterContext", "PipelineResult",
    "ScenarioFilterPipeline",
    "round_away_from_entry", "round_towards_entry", "plan_geometry",
    "plan_geometry_f64", "PlanGeometry", "zone_entry", "zone_entry_f64",
    "eq_position", "eq_position_f64", "eq_decision", "fib_grid",
    "fib_grid_f64", "p4", "pair_rule_close_below", "pair_location_ok",
    "target_still_ahead", "pair_h1_premium_ok", "counter_pair_valid",
    "counter_depth_ok", "reclaim_close_verdict", "counter_entry",
    "estimate_tick_min_delta", "grid_consistent",
]
