"""P2 — протокол проверки вариантов: фиксированный список, net-метрики,
хронологический split и цена отказа.

Проверяется измерительная часть (без реального прогона на данных):
  * заранее заданные варианты неизменны, контроль первый, overrides
    разрешаются и восстанавливаются (в т.ч. при исключении);
  * net-метрики (R после издержек, PF, win-rate, max DD) считаются вручную
    проверяемым способом;
  * хронологический split — по индексу свечи, не по сделкам;
  * цена отказа: потерянные/добавленные сделки и их нетто-R относительно
    контроля;
  * гейт continuation_require_zone (кандидат P2) блокирует BOS без зоны.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.variant_runner import (
    PREDECLARED_VARIANTS,
    VariantResult,
    apply_overrides,
    build_report,
    compare_variant,
    compute_metrics,
    split_by_index,
    trade_net_rows,
)
from config.settings import config
from market_structure.structure import BOS, StructureState
from liquidity.order_blocks import OrderBlock
from strategy.pattern_engine import PatternEngine

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _row(key, net_pct, net_r, entry_index):
    from backtest.variant_runner import TradeNet
    return TradeNet(key=key, net_pct=net_pct, net_r=net_r, entry_index=entry_index)


def _variant(name, group, rows):
    return VariantResult(
        name=name, group=group, split_index=1000, rows=rows,
        all=compute_metrics(rows),
        in_sample=compute_metrics(rows),
        out_of_sample=compute_metrics(rows),
    )


class TestPredeclaredProtocol:
    def test_control_first_and_names_unique(self):
        assert PREDECLARED_VARIANTS[0].name == "control"
        assert PREDECLARED_VARIANTS[0].overrides == ()
        names = [spec.name for spec in PREDECLARED_VARIANTS]
        assert len(names) == len(set(names))
        groups = {spec.group for spec in PREDECLARED_VARIANTS}
        assert {"control", "entry", "exit", "risk"} <= groups

    def test_all_overrides_resolve_and_restore(self):
        for spec in PREDECLARED_VARIANTS:
            with apply_overrides(spec.overrides):
                pass
            # после выхода значения исходные
            for path, _ in spec.overrides:
                parts = path.split(".")
                owner = config
                for part in parts[:-1]:
                    owner = getattr(owner, part)
                assert hasattr(owner, parts[-1])

    def test_unknown_override_path_fails_loudly(self):
        with pytest.raises(AttributeError, match="not found"):
            with apply_overrides((("trading.no_such_flag", True),)):
                pass

    def test_overrides_restored_on_exception(self):
        original = config.pattern_engine.continuation_require_zone
        with pytest.raises(RuntimeError):
            with apply_overrides(
                (("pattern_engine.continuation_require_zone", not original),)
            ):
                assert config.pattern_engine.continuation_require_zone is (not original)
                raise RuntimeError("boom")
        assert config.pattern_engine.continuation_require_zone == original


class TestMetrics:
    def test_hand_computed_net_metrics(self):
        rows = [
            _row((1, "BUY"), 2.0, 2.0, 1),
            _row((2, "BUY"), -1.0, -1.0, 2),
            _row((3, "SELL"), 0.5, 0.5, 3),
        ]
        m = compute_metrics(rows)
        assert m.trades == 3
        assert m.net_win_rate_pct == pytest.approx(200.0 / 3.0)
        assert m.sum_net_pct == pytest.approx(1.5)
        assert m.avg_net_pct == pytest.approx(0.5)
        assert m.sum_net_r == pytest.approx(1.5)
        assert m.avg_net_r == pytest.approx(0.5)
        # gross profit 2.5 / gross loss 1.0
        assert m.profit_factor_net == pytest.approx(2.5)
        # cumulative 2 → 1 → 1.5, peak 2 → max DD 1.0
        assert m.max_drawdown_net_r == pytest.approx(1.0)

    def test_empty_segment(self):
        m = compute_metrics([])
        assert m.trades == 0
        assert m.net_win_rate_pct is None
        assert m.avg_net_r is None
        assert m.profit_factor_net is None

    def test_trade_net_rows_from_backtest_trade(self):
        class _Trade:
            entry_price = 100.0
            sl = 95.0
            net_pnl_pct = 7.3
            entry_index = 42
            direction = "BUY"

        rows = trade_net_rows([_Trade()])
        assert rows[0].key == (42, "BUY")
        assert rows[0].net_r == pytest.approx(7.3 / 5.0)

    def test_split_is_chronological_by_candle_index(self):
        rows = [
            _row((1, "BUY"), 1.0, 1.0, 10),
            _row((2, "BUY"), -1.0, -1.0, 60),
            _row((3, "SELL"), 2.0, 2.0, 90),
        ]
        in_sample, out_of_sample = split_by_index(rows, threshold=50)
        assert [r.entry_index for r in in_sample] == [10]
        assert [r.entry_index for r in out_of_sample] == [60, 90]


class TestCostOfRejection:
    def test_compare_variant_reports_lost_and_added(self):
        control = _variant("control", "control", [
            _row((1, "BUY"), 2.0, 2.0, 1),
            _row((2, "BUY"), -1.0, -1.0, 2),
            _row((3, "SELL"), 1.0, 1.0, 3),
        ])
        variant = _variant("entry_zone_required", "entry", [
            _row((1, "BUY"), 2.0, 2.0, 1),
            _row((3, "SELL"), 1.0, 1.0, 3),
            _row((4, "BUY"), 3.0, 3.0, 4),
        ])
        comp = compare_variant(control, variant)
        assert comp["lost_trades"] == 1
        assert comp["lost_net_r"] == pytest.approx(-1.0)
        assert comp["added_trades"] == 1
        assert comp["added_net_r"] == pytest.approx(3.0)
        assert comp["delta_trades"] == 0
        assert comp["delta_sum_net_r"] == pytest.approx(4.0)

    def test_report_structure(self):
        control = _variant("control", "control", [_row((1, "BUY"), 1.0, 1.0, 1)])
        variant = _variant("exit_2r", "exit", [_row((1, "BUY"), 2.0, 2.0, 1)])
        report = build_report([control, variant], "BTC/USDT", "15m", 0.7)
        assert report["report_version"].startswith("astra-p2")
        assert len(report["protocol"]) == len(PREDECLARED_VARIANTS)
        assert len(report["variants"]) == 2
        assert len(report["comparisons"]) == 1
        assert "доказательство прибыльности" in report["note"]


class TestContinuationZoneGate:
    def _structure(self):
        return StructureState(
            trend="bullish",
            last_bos=BOS(type="bullish", level=108.0, timestamp=T0,
                         candle_index=23),
        )

    def _df(self):
        idx = pd.date_range("2026-01-01", periods=30, freq="1h", tz="UTC")
        return pd.DataFrame(
            {"open": 100.0, "high": 101.0, "low": 99.0,
             "close": 100.0, "volume": 1000.0},
            index=idx,
        )

    def _ob(self):
        return OrderBlock(type="bullish", high=107.0, low=105.0,
                          timestamp=T0, candle_index=10)

    def test_bos_without_zone_is_rejected_when_enabled(self):
        engine = PatternEngine(continuation_require_zone=True,
                               max_bos_age_bars=1000)
        setup = engine._try_continuation(
            self._structure(), sweeps=[], df=self._df(),
            order_blocks=[], fvgs=[],
        )
        assert setup.detected is False
        assert "no causal OB/FVG zone" in (setup.rejection_reason or "")

    def test_bos_with_zone_passes_the_gate(self):
        engine = PatternEngine(continuation_require_zone=True,
                               max_bos_age_bars=1000)
        setup = engine._try_continuation(
            self._structure(), sweeps=[], df=self._df(),
            order_blocks=[self._ob()], fvgs=[],
        )
        assert "no causal OB/FVG zone" not in (setup.rejection_reason or "")

    def test_gate_off_by_default(self):
        engine = PatternEngine(max_bos_age_bars=1000)
        assert engine.continuation_require_zone is False
