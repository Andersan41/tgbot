"""P1.3 — полная стоимость риска: издержки в Kelly и явная политика SL.

Проверяется:
  * стоимость оборота в R (``cost_r``) на примерах аудита A06 (0.20% при
    стопе 0.0706% ≈ 2.83R) и A04 (стоп 0.5% → 0.4R);
  * выплата с частичным выходом (0.75 × RR, A07) и ожидание после издержек
    ровно по арифметике аудита (−0.275R на их примере);
  * Kelly с издержками уменьшает размер и обнуляется при отрицательном
    ожидании;
  * границы SL: режимы soft/hard, объявленное исключение structural_max,
    ATR-пол для неструктурных источников;
  * Risk Engine: cost-aware sizing, частичный выход в Kelly, отказ по
    отрицательному ожиданию (опциональный гейт), поля решения.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from execution.costs import CostParams
from risk.engine import PortfolioState, RiskEngine
from risk.sl_policy import (
    EXCEPTION_STRUCTURAL_MAX,
    SlBounds,
    evaluate_sl_bounds,
)
from risk.trade_economics import (
    execution_cost_r,
    expected_net_r,
    expected_net_r_with_be,
    net_kelly_fraction,
    partial_payout_r,
)

# Live-дефолты: 0.05% комиссия + 0.05% slippage за сторону = 0.20% оборот.
COSTS = CostParams(fee_rate=0.0005, slippage_rate=0.0005,
                   funding_rate_8h=0.0, market_type="swap")


def _engine(**overrides) -> RiskEngine:
    params = dict(
        min_rr_ratio=1.5, sl_absolute_min_pct=0.4, sl_absolute_max_pct=1.5,
        base_risk_pct=0.6, min_risk_pct=0.1, max_risk_pct=2.0,
        max_active_signals=5, max_portfolio_risk_pct=3.0,
    )
    params.update(overrides)
    return RiskEngine(**params)


class TestCostR:
    def test_audit_a04_stop_half_percent_costs_point_four_r(self):
        # entry 100, SL 99.5 → risk 0.5; оборот 0.20% → 0.4R
        assert execution_cost_r(100.0, 0.5, 0.002) == pytest.approx(0.4)

    def test_audit_a06_micro_stop_costs_nearly_three_r(self):
        # entry 100, SL 99.9294 (0.0706%) → 0.002*100/0.0706 ≈ 2.833R
        assert execution_cost_r(100.0, 0.0706, 0.002) == pytest.approx(2.833, abs=1e-3)

    def test_rejects_invalid_inputs(self):
        with pytest.raises(ValueError, match="risk_distance"):
            execution_cost_r(100.0, 0.0, 0.002)
        with pytest.raises(ValueError, match="round_trip_rate"):
            execution_cost_r(100.0, 1.0, -0.1)


class TestPayoutAndExpectancy:
    def test_partial_payout_is_three_quarters_of_declared_rr(self):
        # TP1 на середине пути до TP2, фиксация 50% → 0.75 × RR (A07)
        assert partial_payout_r(rr_tp2=3.0, rr_tp1=1.5, partial_share=0.5) == \
            pytest.approx(2.25)

    def test_expectancy_matches_audit_arithmetic(self):
        # A04: p=0.45, RR=2, 50% partial (payout 1.5), cost 0.4R → −0.275R
        assert expected_net_r(0.45, 1.5, 0.4) == pytest.approx(-0.275)
        # Без partial: 0.45×2 − 0.55 − 0.4 = −0.05R (пример аудита)
        assert expected_net_r(0.45, 2.0, 0.4) == pytest.approx(-0.05)

    def test_expectancy_with_be_branch(self):
        # p(TP2)=0.35, p(TP1)=0.60 → 0.25 идут в BE с выплатой 0.5R
        value = expected_net_r_with_be(
            p_tp2=0.35, p_tp1=0.60,
            payout_tp2_r=1.5, payout_tp1_r=0.5, cost_r=0.4,
        )
        assert value == pytest.approx(0.35 * 1.5 + 0.25 * 0.5 - 0.40 - 0.40)

    def test_net_kelly_shrinks_and_zeroes_negative_ev(self):
        without_costs = net_kelly_fraction(0.55, 2.0, 0.0)
        with_costs = net_kelly_fraction(0.55, 2.0, 0.4)
        assert 0 < with_costs < without_costs
        # 0.45×1.5 − 0.55 − 0.4 < 0 → Kelly = 0
        assert net_kelly_fraction(0.45, 1.5, 0.4) == 0.0

    def test_validation(self):
        with pytest.raises(ValueError, match="p_tp"):
            expected_net_r(1.5, 2.0, 0.1)
        with pytest.raises(ValueError, match="payout_r"):
            expected_net_r(0.5, 0.0, 0.1)
        with pytest.raises(ValueError, match="probabilities"):
            expected_net_r_with_be(0.7, 0.5, 2.0, 1.0, 0.1)
        with pytest.raises(ValueError, match="rr_tp1"):
            partial_payout_r(2.0, 3.0, 0.5)


class TestSlPolicy:
    def _bounds(self, mode="soft") -> SlBounds:
        return SlBounds(min_pct=0.4, max_pct=1.5, min_atr_mult=1.5, mode=mode)

    def test_micro_stop_soft_logs_only(self):
        verdict = evaluate_sl_bounds(0.1, "atr", 1.0, self._bounds("soft"))
        assert verdict.ok and not verdict.blocked
        assert any(r.startswith("soft") for r in verdict.reasons)

    def test_micro_stop_hard_blocks(self):
        verdict = evaluate_sl_bounds(0.1, "atr", 1.0, self._bounds("hard"))
        assert not verdict.ok and verdict.blocked
        assert any(r.startswith("hard") for r in verdict.reasons)

    def test_structural_wide_stop_is_explicit_exception(self):
        verdict = evaluate_sl_bounds(3.0, "sweep_extreme", 1.0, self._bounds("hard"))
        assert verdict.ok and not verdict.blocked
        assert verdict.exception == EXCEPTION_STRUCTURAL_MAX
        assert verdict.structural is True

    def test_non_structural_wide_stop_follows_mode(self):
        soft = evaluate_sl_bounds(3.0, "atr", 1.0, self._bounds("soft"))
        hard = evaluate_sl_bounds(3.0, "atr", 1.0, self._bounds("hard"))
        assert soft.ok and not soft.blocked
        assert hard.blocked

    def test_atr_floor_for_non_structural(self):
        # SL 0.6% при ATR 1% и множителе 1.5 → ниже пола 1.5%
        soft = evaluate_sl_bounds(0.6, "atr", 1.0, self._bounds("soft"))
        hard = evaluate_sl_bounds(0.6, "atr", 1.0, self._bounds("hard"))
        assert not soft.blocked
        assert hard.blocked

    def test_min_bound_applies_to_structural_too(self):
        verdict = evaluate_sl_bounds(0.2, "ob_boundary", 1.0, self._bounds("hard"))
        assert verdict.blocked

    def test_invalid_bounds(self):
        with pytest.raises(ValueError, match="sl_bounds_mode"):
            SlBounds(min_pct=0.4, max_pct=1.5, mode="turbo")
        with pytest.raises(ValueError, match="min_pct"):
            SlBounds(min_pct=2.0, max_pct=1.0)


class TestRiskEngineFullCost:
    def test_cost_aware_sizing_is_smaller_than_geometric(self):
        # confidence=0.01 удерживает размер ниже base, чтобы разница была видна
        args = dict(
            portfolio=PortfolioState(),
            entry_price=100.0, sl=95.0, tp=108.0,   # risk 5%, RR=1.6
            atr_pct=1.0, p_tp=0.50, confidence=0.01,
            mss_quality=0, sl_source="ob",
        )
        cost_aware = _engine().evaluate(costs=COSTS, **args)
        geometric = _engine(cost_aware_sizing=False).evaluate(costs=COSTS, **args)
        assert cost_aware.should_trade and geometric.should_trade
        assert cost_aware.risk_pct < geometric.risk_pct
        assert cost_aware.kelly_fraction < geometric.kelly_fraction
        assert cost_aware.kelly_fraction == pytest.approx(0.0017, abs=1e-4)
        assert geometric.kelly_fraction == pytest.approx(0.0019, abs=1e-4)

    def test_decision_exposes_cost_payout_expectancy(self):
        # risk 5%, RR=2, TP1=105 → rr_tp1=1, share 0.5 → payout 1.5
        dec = _engine().evaluate(
            portfolio=PortfolioState(),
            entry_price=100.0, sl=95.0, tp=110.0,
            atr_pct=1.0, p_tp=0.55, confidence=1.0,
            mss_quality=0, sl_source="ob",
            tp1=105.0, partial_share=0.5, costs=COSTS,
        )
        assert dec.should_trade
        # cost = 0.002*100/5 = 0.04R
        assert dec.cost_r == pytest.approx(0.04, abs=1e-6)
        assert dec.payout_r == pytest.approx(1.5, abs=1e-6)
        assert dec.expected_net_r == pytest.approx(0.55 * 1.5 - 0.45 - 0.04, abs=1e-6)

    def test_partial_lowers_expectancy(self):
        common = dict(
            portfolio=PortfolioState(),
            entry_price=100.0, sl=95.0, tp=110.0,
            atr_pct=1.0, p_tp=0.5, confidence=1.0,
            mss_quality=0, sl_source="ob", costs=COSTS,
        )
        full = _engine().evaluate(**common)
        partial = _engine().evaluate(tp1=105.0, partial_share=0.5, **common)
        assert partial.payout_r < full.payout_r
        assert partial.expected_net_r < full.expected_net_r

    def test_negative_expectancy_rejected_by_kelly(self):
        # audit A04: p=0.45, payout 1.5, cost 0.4R → EV<0 → Kelly 0
        dec = _engine().evaluate(
            portfolio=PortfolioState(),
            entry_price=100.0, sl=99.5, tp=101.0,   # risk 0.5%, RR=2
            atr_pct=1.0, p_tp=0.45, confidence=1.0,
            mss_quality=0, sl_source="atr",
            tp1=100.5, partial_share=0.5, costs=COSTS,
        )
        assert dec.should_trade is False
        assert "Kelly" in (dec.rejection_reason or "")
        assert dec.expected_net_r < 0

    def test_positive_ev_gate_flag(self):
        args = dict(
            portfolio=PortfolioState(),
            entry_price=100.0, sl=99.5, tp=101.0,
            atr_pct=1.0, p_tp=0.45, confidence=1.0,
            mss_quality=0, sl_source="atr",
            tp1=100.5, partial_share=0.5, costs=COSTS,
        )
        dec = _engine(require_positive_net_ev=True).evaluate(**args)
        assert dec.should_trade is False
        assert "negative net expectancy" in (dec.rejection_reason or "")

    def test_hard_sl_bounds_block_micro_stop(self):
        args = dict(
            portfolio=PortfolioState(),
            entry_price=50000.0, sl=49950.0, tp=50500.0,  # SL 0.1% < 0.4%
            atr_pct=1.0, p_tp=0.75, confidence=0.75,
            mss_quality=100, sl_source="atr", costs=COSTS,
        )
        soft = _engine(sl_bounds_mode="soft").evaluate(**args)
        hard = _engine(sl_bounds_mode="hard").evaluate(**args)
        assert soft.should_trade is True
        assert hard.should_trade is False
        assert "SL bounds" in (hard.rejection_reason or "")

    def test_structural_wide_stop_exception_recorded(self):
        dec = _engine(sl_bounds_mode="hard").evaluate(
            portfolio=PortfolioState(),
            entry_price=100.0, sl=95.0, tp=110.0,   # SL 5% > max 1.5%
            atr_pct=1.0, p_tp=0.7, confidence=1.0,
            mss_quality=0, sl_source="sweep_extreme", costs=COSTS,
        )
        assert dec.should_trade is True
        assert dec.sl_bounds_exception == EXCEPTION_STRUCTURAL_MAX
