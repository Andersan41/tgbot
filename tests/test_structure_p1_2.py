"""P1.2 — разделение swing / подтверждения / пробоя (BOS по закрытому бару).

Проверяется:
  * у BOS/CHoCH сохраняются три времени: level_time (экстремум уровня),
    break_time (бар, закрытие которого пробило уровень), observed_at (когда
    событие стало известно); плюс конкретный broken_level;
  * правило пробоя формальное: нужен ЗАКРЫТЫЙ бар с close за прежним
    уровнем, а не просто новый экстремум; уровень становится известен
    только через swing_window баров;
  * возраст BOS считается от момента ПОДТВЕРЖДЕНИЯ, а не от экстремума;
  * Pattern Engine отклоняет неподтверждённый пробой (continuation);
  * контракт P1.1 использует level_time для причины и observed_at для триггера.
"""
from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from market_structure.structure import (
    BOS,
    StructureState,
    analyze_structure,
)
from strategy.pattern_engine import PatternEngine
from strategy.setup_contract import build_setup_contract

FREQ = "1h"


def _path_frame(closes: list[float], highs: dict, lows: dict) -> pd.DataFrame:
    """DF по списку close + точечным high/low (для свингов/проколов)."""
    n = len(closes)
    index = pd.date_range("2026-01-01", periods=n, freq=FREQ, tz="UTC")
    high = np.array(closes, dtype=float)
    low = np.array(closes, dtype=float)
    for i, value in highs.items():
        high[i] = value
    for i, value in lows.items():
        low[i] = value
    open_ = np.concatenate([[closes[0]], np.array(closes[:-1], dtype=float)])
    return pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(high, np.maximum(open_, closes)),
            "low": np.minimum(low, np.minimum(open_, closes)),
            "close": closes,
            "volume": 1000.0,
        },
        index=index,
    )


def _confirmed_break_frame() -> pd.DataFrame:
    """Свинг high 105 (idx 5), затем закрытие 106 (idx 20) за уровнем 103.5."""
    closes = [
        100, 100, 101, 101, 102, 104, 103, 101, 99, 99,
        100, 101, 102, 102, 102, 103, 101, 101, 101, 102,
        106, 106, 107, 108, 107, 107, 107, 107, 107, 107,
        107, 107, 107, 107, 107, 107, 107, 107, 107, 107,
    ]
    highs = {5: 105.0, 15: 103.5, 23: 108.0}
    lows = {9: 98.0, 16: 100.5, 19: 101.0}
    return _path_frame(closes, highs, lows)


def _wick_only_frame() -> pd.DataFrame:
    """Новый экстремум 108 только фитилём: все закрытия ниже 103.5.

    После свинга 103.5 (idx 15) цена растёт без локальных максимумов, поэтому
    ближайший прежний свинг-хай остаётся 103.5; бар 23 пробивает его только
    high=108 при close=103.2 — формального (по закрытию) пробоя нет.
    """
    closes = [
        100, 100, 101, 101, 102, 104, 103, 101, 99, 99,
        100, 101, 102, 102, 102, 103,
        101, 101, 101, 102, 102.5, 103.0, 103.4,
        103.2,
        103.1, 103.0, 103.0, 103.0, 103.0, 103.0,
        103.0, 103.0, 103.0, 103.0, 103.0, 103.0, 103.0, 103.0, 103.0, 103.0,
    ]
    highs = {5: 105.0, 15: 103.5, 23: 108.0}
    lows = {9: 98.0, 16: 100.5, 19: 101.0}
    return _path_frame(closes, highs, lows)


def _bullish_event(state):
    for event in (state.last_bos, state.last_choch):
        if event is not None and event.type == "bullish":
            return event
    return None


class TestBosThreeTimes:
    def test_confirmed_break_records_all_times(self):
        df = _confirmed_break_frame()
        state = analyze_structure(df, lookback=40, swing_window=2)
        event = _bullish_event(state)
        assert event is not None

        assert event.broken_level is not None
        assert event.broken_level == pytest.approx(103.5)
        assert event.confirmed_by_close is True
        assert event.break_candle_index is not None
        assert event.break_time is not None
        assert event.observed_at is not None
        assert event.level_time is not None

        # три момента времени идут строго по порядку
        assert event.level_time < event.break_time < event.observed_at
        # пробой подтверждён ЗАКРЫТИЕМ за конкретным уровнем
        assert df["close"].iloc[event.break_candle_index] > event.broken_level
        # observed_at = момент закрытия бара (open + TF)
        bar = df.index[event.break_candle_index]
        assert event.break_time == bar.to_pydatetime()
        assert event.observed_at == bar.to_pydatetime() + timedelta(hours=1)
        # уровень известен только через swing_window баров
        level_idx = list(df.index).index(pd.Timestamp(event.level_time))
        assert event.break_candle_index >= level_idx + 2
        # compat: level/timestamp по-прежнему указывают на новый экстремум
        assert event.level == pytest.approx(108.0)

    def test_wick_above_level_is_not_a_confirmed_break(self):
        df = _wick_only_frame()
        state = analyze_structure(df, lookback=40, swing_window=2)
        event = _bullish_event(state)
        assert event is not None
        assert event.broken_level == pytest.approx(103.5)
        assert event.confirmed_by_close is False
        assert event.break_candle_index is None
        assert event.break_time is None
        assert event.observed_at is None


class TestPatternEngineFormalRule:
    def _structure(self, **bos_overrides) -> StructureState:
        fields = dict(type="bullish", level=108.0,
                      timestamp=pd.Timestamp("2026-01-01 05:00", tz="UTC").to_pydatetime(),
                      candle_index=23)
        fields.update(bos_overrides)
        return StructureState(trend="bullish", last_bos=BOS(**fields))

    def test_unconfirmed_bos_is_rejected(self):
        df = _path_frame([100.0] * 30, {}, {})
        structure = self._structure(broken_level=103.5, confirmed_by_close=False)
        setup = PatternEngine(max_bos_age_bars=1000)._try_continuation(
            structure, sweeps=[], df=df,
        )
        assert setup.detected is False
        assert "not confirmed by closed bar" in (setup.rejection_reason or "")
        assert "103.5" in setup.rejection_reason

    def test_confirmed_bos_passes_formal_rule(self):
        df = _path_frame([100.0] * 30, {}, {})
        structure = self._structure(
            broken_level=103.5, confirmed_by_close=True,
            break_candle_index=29,
        )
        setup = PatternEngine(max_bos_age_bars=1000)._try_continuation(
            structure, sweeps=[], df=df,
        )
        assert "not confirmed by closed bar" not in (setup.rejection_reason or "")

    def test_bos_age_measured_from_confirmation(self):
        # Экстремум на 2-й свече, подтверждение — на 12-й; df из 20 баров.
        # Возраст от подтверждения = 7 (принято при лимите 10); от экстремума
        # было бы 17 — старый гейт отклонил бы.
        df = _path_frame([100.0] * 20, {}, {})
        structure = self._structure(
            candle_index=2, broken_level=99.0, confirmed_by_close=True,
            break_candle_index=12,
        )
        setup = PatternEngine(max_bos_age_bars=10)._try_continuation(
            structure, sweeps=[], df=df,
        )
        assert "too old" not in (setup.rejection_reason or "")

    def test_manual_bos_without_broken_level_skips_formal_rule(self):
        # structure, собранная без df (unit-тесты), формальное правило не
        # применяет — broken_level отсутствует.
        df = _path_frame([100.0] * 20, {}, {})
        structure = self._structure()
        setup = PatternEngine(max_bos_age_bars=10)._try_continuation(
            structure, sweeps=[], df=df,
        )
        assert "not confirmed by closed bar" not in (setup.rejection_reason or "")


class TestContractUsesSeparateTimes:
    def test_trigger_uses_confirmation_time_and_causal_uses_level_time(self):
        level_time = pd.Timestamp("2026-01-01 02:00", tz="UTC").to_pydatetime()
        break_time = pd.Timestamp("2026-01-01 07:00", tz="UTC").to_pydatetime()
        observed_at = pd.Timestamp("2026-01-01 08:00", tz="UTC").to_pydatetime()
        bos = BOS(
            type="bullish", level=108.0,
            timestamp=level_time, candle_index=2,
            broken_level=103.5, level_time=level_time,
            break_time=break_time, break_candle_index=12,
            observed_at=observed_at, confirmed_by_close=True,
        )
        contract = build_setup_contract(
            direction="buy", entry_price=106.0, timeframe="1h",
            structure=StructureState(trend="bullish", last_bos=bos),
            setup=None, current_index=20, max_trigger_age=10,
        )
        assert contract.causal.kind == "bos"
        assert contract.causal.at == level_time          # когда уровень сформирован
        assert contract.causal.age_bars == 18            # от экстремума
        assert contract.trigger.at == observed_at        # когда стало известно
        assert contract.trigger.candle_index == 12
        assert contract.trigger.age_bars == 8            # от подтверждения
        assert contract.trigger.fresh is True
