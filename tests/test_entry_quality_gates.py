"""Entry-quality gates: BOS freshness for continuation + structural SL floor.

Covers the two fixes from the WR/PF post-mortem:
1. `PatternEngine._try_continuation` rejects stale BOS (age > PATTERN_MAX_BOS_AGE_BARS).
2. `invalidation.find_invalidation_*` never places SL closer than
   max(MIN_SL_DISTANCE_PCT%, MIN_SL_ATR * ATR) for structural levels
   (OB / swing / BOS) and the ATR fallback.
"""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strategy.invalidation import find_invalidation_buy, find_invalidation_sell
from strategy.pattern_engine import PatternEngine


class MockBOS:
    def __init__(self, type="bullish", level=100.0, candle_index=-1):
        self.type = type
        self.level = level
        self.candle_index = candle_index


class MockStructure:
    def __init__(self, trend="bullish", last_bos=None, last_mss=None):
        self.trend = trend
        self.last_bos = last_bos
        self.last_choch = None
        self.last_mss = last_mss
        self.recent_highs = []
        self.recent_lows = []
        self.swing_points = []
        self.sweep_confirmed = False
        self.mss_candle_index = -1
        self.bos_type = last_bos.type if last_bos else None


def _df(n: int) -> pd.DataFrame:
    close = [50.0] * n
    return pd.DataFrame({
        "open": close,
        "high": [51.0] * n,
        "low": [49.0] * n,
        "close": close,
        "volume": [100.0] * n,
    })


def _detect(structure, df=None):
    engine = PatternEngine(max_bos_age_bars=10)
    return engine.detect(
        sweeps=[], order_blocks=[], structure=structure,
        fvgs=[], candle_quality=None, current_price=50.0, atr=1.0,
        df=df,
    )


class TestBOSAgeGate:
    def test_stale_bos_rejected(self):
        # df len 50 → last index 49; BOS at index 5 → age 44 > limit 10.
        structure = MockStructure(
            trend="bullish",
            last_bos=MockBOS(type="bullish", level=48.0, candle_index=5),
        )
        setup = _detect(structure, df=_df(50))
        assert setup.detected is False
        assert "BOS too old" in setup.rejection_reason
        assert "age 44" in setup.rejection_reason

    def test_fresh_bos_detected(self):
        # age = 49 - 45 = 4 <= 10 → continuation passes.
        structure = MockStructure(
            trend="bullish",
            last_bos=MockBOS(type="bullish", level=48.0, candle_index=45),
        )
        setup = _detect(structure, df=_df(50))
        assert setup.detected is True
        assert setup.setup_type == "continuation"
        assert setup.direction == "buy"

    def test_bos_age_at_limit_accepted(self):
        # age = 49 - 39 = 10 == limit → boundary case, not older than limit.
        structure = MockStructure(
            trend="bullish",
            last_bos=MockBOS(type="bullish", level=48.0, candle_index=39),
        )
        setup = _detect(structure, df=_df(50))
        assert setup.detected is True

    def test_age_gate_skipped_without_df(self):
        # Callers that pass no candle data (unit tests, legacy paths) keep
        # the old behaviour: no age check possible → setup is detected.
        structure = MockStructure(
            trend="bullish",
            last_bos=MockBOS(type="bullish", level=48.0, candle_index=5),
        )
        setup = _detect(structure, df=None)
        assert setup.detected is True

    def test_zero_limit_disables_gate(self):
        engine = PatternEngine(max_bos_age_bars=0)
        structure = MockStructure(
            trend="bullish",
            last_bos=MockBOS(type="bullish", level=48.0, candle_index=5),
        )
        setup = engine.detect(
            sweeps=[], order_blocks=[], structure=structure,
            fvgs=[], candle_quality=None, current_price=50.0, atr=1.0,
            df=_df(50),
        )
        assert setup.detected is True


class TestStructuralSLFloorBuy:
    # entry=100, atr=1.0 → floor = max(100*1.0/100, 1.0*1.0) = 1.0
    # max_dist = 1.0 * 3.0 = 3.0

    def test_close_ob_and_swing_skipped_falls_to_bos(self):
        inv = find_invalidation_buy(
            entry=100.0,
            sweep_lows=[],
            ob_lows=[99.5],        # dist 0.5 < floor 1.0 → skipped
            swing_lows=[99.9],     # dist 0.1 < floor 1.0 → skipped
            bos_level=98.0,        # dist 2.0 in [1.0, 3.0] → chosen
            atr=1.0,
            min_sl_pct=1.0,
            min_sl_atr=1.0,
        )
        assert inv is not None
        assert inv.type == "structure_break"
        assert inv.level == 98.0

    def test_floor_uses_atr_when_larger(self):
        # entry=100, atr=5.0 → floor = max(1.0, 5.0) = 5.0, max_dist = 15.0
        inv = find_invalidation_buy(
            entry=100.0,
            sweep_lows=[],
            ob_lows=[],
            swing_lows=[97.0],     # dist 3.0 < floor 5.0 → skipped
            bos_level=None,
            atr=5.0,
            min_sl_pct=1.0,
            min_sl_atr=1.0,
        )
        assert inv is not None
        assert inv.type == "atr"
        assert inv.distance_pct >= 5.0

    def test_all_levels_too_close_rejects_plan(self):
        # entry=100, atr=0.3 → floor = max(1.0, 0.3) = 1.0
        # ATR fallback = 100 - 0.45 = 99.55 (dist 0.45 < 1.0) → None.
        inv = find_invalidation_buy(
            entry=100.0,
            sweep_lows=[],
            ob_lows=[99.5],
            swing_lows=[99.9],
            bos_level=99.7,
            atr=0.3,
            min_sl_pct=1.0,
            min_sl_atr=1.0,
        )
        assert inv is None

    def test_sweep_keeps_legacy_floor(self):
        # Sweep extremes are outside the structural floor per spec: they keep
        # min_distance_pct=0.5 (dist 0.6 >= 0.5 passes even below floor 1.0).
        inv = find_invalidation_buy(
            entry=100.0,
            sweep_lows=[99.4],
            ob_lows=[],
            swing_lows=[],
            bos_level=None,
            atr=0.3,
            min_sl_pct=1.0,
            min_sl_atr=1.0,
        )
        assert inv is not None
        assert inv.type == "sweep_extreme"

    def test_floor_disabled_by_zero(self):
        inv = find_invalidation_buy(
            entry=100.0,
            sweep_lows=[],
            ob_lows=[],
            swing_lows=[99.9],
            bos_level=None,
            atr=0.3,
            min_sl_pct=0.0,
            min_sl_atr=0.0,
        )
        assert inv is not None
        assert inv.type == "swing_point"


class TestStructuralSLFloorSell:
    # Mirror of the BUY rules above the entry.

    def test_close_swing_skipped_falls_to_bos(self):
        inv = find_invalidation_sell(
            entry=100.0,
            sweep_highs=[],
            ob_highs=[100.5],      # dist 0.5 < floor 1.0 → skipped
            swing_highs=[100.1],   # dist 0.1 < floor 1.0 → skipped
            bos_level=102.0,       # dist 2.0 in [1.0, 3.0] → chosen
            atr=1.0,
            min_sl_pct=1.0,
            min_sl_atr=1.0,
        )
        assert inv is not None
        assert inv.type == "structure_break"
        assert inv.level == 102.0

    def test_all_levels_too_close_rejects_plan(self):
        inv = find_invalidation_sell(
            entry=100.0,
            sweep_highs=[],
            ob_highs=[100.5],
            swing_highs=[100.1],
            bos_level=100.3,
            atr=0.3,
            min_sl_pct=1.0,
            min_sl_atr=1.0,
        )
        assert inv is None
