"""Offline T3 adapter. Caller supplies reviewed estimates and a test evaluator."""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal as D


@dataclass(frozen=True)
class Limits:
    active: int = 5
    per_symbol: int = 1
    portfolio_pct: D = D("3")
    directional_pct: D = D("1.8")
    daily_loss_pct: D = D("2")
    per_signal_pct: D = D("0.6")
    min_rr_net: D = D("1.5")

    def bounded_by(self, approved: Limits) -> bool:
        """No zero-as-disabled limits or increase relative to either ceiling."""
        return (
            type(self.active) is int and 0 < self.active <= approved.active
            and type(self.per_symbol) is int and self.per_symbol == approved.per_symbol == 1
            and all(isinstance(value, D) and value.is_finite() and 0 < value <= cap
                    for value, cap in ((self.portfolio_pct, approved.portfolio_pct),
                                       (self.directional_pct, approved.directional_pct),
                                       (self.daily_loss_pct, approved.daily_loss_pct),
                                       (self.per_signal_pct, approved.per_signal_pct)))
            and isinstance(self.min_rr_net, D) and self.min_rr_net.is_finite()
            and self.min_rr_net >= approved.min_rr_net
        )


@dataclass(frozen=True)
class Portfolio:
    active_count: int
    total_risk_pct: float
    max_active_signals: int
    max_portfolio_risk_pct: float


@dataclass(frozen=True)
class Inputs:
    entry: D
    sl: D
    tp: D
    atr: D
    atr_pct: D
    sl_source: str
    p_tp: D
    confidence: D
    mss_quality: D
    calibration_id: str
    tp1: D | None = None
    partial_share: D = D(0)


@dataclass(frozen=True)
class Assessment:
    risk_pct: D | None
    reason: str


def finite(value):
    return isinstance(value, D) and value.is_finite() and math.isfinite(float(value))


class RiskAdapter:
    """No estimated Kelly, no second scaling and no fallback evaluator."""

    def __init__(self, evaluator, costs, *, costs_id: str, calibration_id: str):
        self.evaluator = evaluator
        self.costs = costs
        self.costs_id = costs_id
        self.calibration_id = calibration_id

    def assess(self, x: Inputs, side: str, limits: Limits, count: int, total: D):
        if (not isinstance(x, Inputs) or not self.calibration_id
                or x.calibration_id != self.calibration_id
                or self.costs is None or not self.costs_id):
            return Assessment(None, "RZ_UNCALIBRATED")
        values = (x.entry, x.sl, x.tp, x.atr, x.atr_pct, x.p_tp,
                  x.confidence, x.mss_quality, x.partial_share, total)
        if (not all(finite(v) for v in values) or not 0 < x.confidence <= 1
                or not 0 < x.p_tp <= 1 or not 0 <= x.mss_quality <= 100
                or min(x.entry, x.sl, x.tp, x.atr, x.atr_pct) <= 0
                or not x.sl_source or total < 0 or not 0 <= count < limits.active):
            return Assessment(None, "RZ_INVALID_RISK_INPUT")
        if side not in ("LONG", "SHORT"):
            return Assessment(None, "RZ_GEOMETRY")
        sign = 1 if side == "LONG" else -1
        if (sign * (x.entry - x.sl) <= 0 or sign * (x.tp - x.entry) <= 0
                or not 0 <= x.partial_share < 1
                or (x.tp1 is None) != (x.partial_share == 0)
                or (x.tp1 is not None and (not finite(x.tp1) or
                    not 0 < sign * (x.tp1 - x.entry) < sign * (x.tp - x.entry)))):
            return Assessment(None, "RZ_GEOMETRY")
        portfolio = Portfolio(count, float(total), limits.active, float(limits.portfolio_pct))
        try:
            result = self.evaluator.evaluate(
                portfolio=portfolio, entry_price=float(x.entry), sl=float(x.sl),
                tp=float(x.tp), atr_pct=float(x.atr_pct), p_tp=float(x.p_tp),
                confidence=float(x.confidence), mss_quality=float(x.mss_quality),
                atr=float(x.atr), sl_source=x.sl_source,
                direction="buy" if side == "LONG" else "sell",
                tp1=float(x.tp1) if x.tp1 is not None else None,
                partial_share=float(x.partial_share), costs=self.costs,
            )
            if result.should_trade is not True:
                return Assessment(None, "RZ_RISK_DENIED")
            risk = D(str(result.risk_pct))
        except Exception:
            # Never leak engine exceptions or guess approval on failure.
            return Assessment(None, "RZ_RISK_UNAVAILABLE")
        if not finite(risk) or not 0 < risk <= limits.per_signal_pct:
            return Assessment(None, "RZ_INVALID_SIZE")
        if total + risk > limits.portfolio_pct:
            return Assessment(None, "RZ_PORTFOLIO_LIMIT")
        return Assessment(risk, "RZ_RISK_OK")
