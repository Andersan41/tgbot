"""
risk/engine.py — Risk Engine (Layer 3)

Capital protection + position sizing.

Hard gates (MUST pass):
- R:R minimum
- SL absolute limits
- Portfolio risk
- Max active signals
- Data integrity

Soft adjustments (affect sizing, not blocking):
- Volatility scaling
- SL distance quality
- Probability-based Kelly sizing
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

from loguru import logger

from config.settings import config
from execution.costs import CostParams, cost_params_from_config
from risk.sl_policy import SlBounds, evaluate_sl_bounds
from risk.trade_economics import (
    execution_cost_r,
    expected_net_r,
    net_kelly_fraction,
    partial_payout_r,
)


@dataclass
class PortfolioState:
    """Current portfolio state for risk calculations."""
    active_count: int = 0
    total_risk_pct: float = 0.0
    max_active_signals: int = 3
    max_portfolio_risk_pct: float = 3.0


@dataclass
class RiskDecision:
    """Output of the Risk Engine."""
    should_trade: bool
    risk_pct: float = 0.0  # % of capital to risk
    rr_ratio: float = 0.0
    sl_price: float = 0.0
    tp_price: float = 0.0
    rejection_reason: Optional[str] = None

    # Sizing details (for logging/analytics)
    kelly_fraction: float = 0.0
    volatility_adjustment: float = 1.0
    probability_confidence: float = 0.0
    # ── P1.3: полная стоимость риска (R) ─────────────────────────────────
    cost_r: float = 0.0            # оборот комиссии+slippage в единицах R
    payout_r: float = 0.0          # выплата выигрышной ветки (с partial), R
    expected_net_r: float = 0.0    # ожидание после издержек, R
    sl_bounds_exception: Optional[str] = None  # объявленное исключение SL


class RiskEngine:
    """Evaluates whether a trade can be executed and sizes the position.

    Only checks capital protection constraints. Does NOT evaluate setup quality.
    """

    def __init__(
        self,
        min_rr_ratio: float = 1.5,
        sl_absolute_min_pct: float = 0.25,
        sl_absolute_max_pct: float = 5.0,
        base_risk_pct: float = 1.0,
        min_risk_pct: float = 0.1,
        max_risk_pct: float = 1.0,
        max_active_signals: int = 3,
        max_portfolio_risk_pct: float = 3.0,
        sl_min_atr_multiplier: float = 1.5,
        cost_aware_sizing: bool = True,
        require_positive_net_ev: bool = False,
        sl_bounds_mode: str = "soft",
    ):
        self.min_rr_ratio = min_rr_ratio
        self.sl_absolute_min_pct = sl_absolute_min_pct
        self.sl_absolute_max_pct = sl_absolute_max_pct
        self.base_risk_pct = base_risk_pct
        self.min_risk_pct = min_risk_pct
        self.max_risk_pct = max_risk_pct
        self.max_active_signals = max_active_signals
        self.max_portfolio_risk_pct = max_portfolio_risk_pct
        self.sl_min_atr_multiplier = sl_min_atr_multiplier
        self.cost_aware_sizing = cost_aware_sizing
        self.require_positive_net_ev = require_positive_net_ev
        self.sl_bounds_mode = sl_bounds_mode

    def evaluate(
        self,
        portfolio: PortfolioState,
        entry_price: float,
        sl: float,
        tp: float,
        atr_pct: float = 0.0,
        p_tp: float = 0.5,
        confidence: float = 0.5,
        mss_quality: float = 0.0,
        atr: float = 0.0,
        sl_source: Optional[str] = None,
        *,
        direction: Optional[str] = None,
        tp1: Optional[float] = None,
        partial_share: float = 0.0,
        costs: Optional[CostParams] = None,
    ) -> RiskDecision:
        """Evaluate risk and size the position.

        Args:
            portfolio: current portfolio state
            entry_price: entry price
            sl: stop loss price
            tp: take profit price
            atr_pct: ATR as percentage of price (for volatility scaling)
            p_tp: probability of take profit [0, 1]
            confidence: model confidence [0, 1]
            mss_quality: MSS score from Pattern Engine [0, 100]
            atr: raw ATR value
            sl_source: source of SL calculation (bos, ob, fractal, atr)
            direction: 'buy' or 'sell' (inferred from SL if omitted)
            tp1: partial TP level (P1.3: снижает payout выигрышной ветки)
            partial_share: доля, фиксируемая на TP1 (0 = без partial)
            costs: замороженные CostParams сделки (None → из config один раз)

        Returns:
            RiskDecision with should_trade, risk_pct, and details.
        """
        import math

        # Validate before arithmetic: comparisons against NaN do not reject it.
        values = (entry_price, sl, tp, atr_pct, p_tp, confidence, mss_quality, atr)
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in values):
            return RiskDecision(False, rejection_reason="non-finite risk input")
        if not 0 <= p_tp <= 1 or not 0 <= confidence <= 1:
            return RiskDecision(False, rejection_reason="probability/confidence outside [0, 1]")
        if direction is None:
            direction = "buy" if sl < entry_price else "sell"
        if direction not in ("buy", "sell"):
            return RiskDecision(False, rejection_reason="invalid direction")
        if atr_pct < 0 or atr < 0 or not 0 <= mss_quality <= 100:
            return RiskDecision(False, rejection_reason="invalid sizing input")
        if not math.isfinite(portfolio.total_risk_pct) or portfolio.total_risk_pct < 0:
            return RiskDecision(False, rejection_reason="invalid portfolio risk")
        if not math.isfinite(portfolio.max_portfolio_risk_pct) or portfolio.max_portfolio_risk_pct <= 0:
            return RiskDecision(False, rejection_reason="invalid portfolio cap")
        if portfolio.active_count >= portfolio.max_active_signals:
            return RiskDecision(False, rejection_reason="max active signals")

        # === DATA VALIDITY ===

        if entry_price <= 0 or sl <= 0 or tp <= 0:
            return RiskDecision(
                should_trade=False,
                rejection_reason="invalid price data",
            )

        geometry_valid = (
            sl < entry_price < tp if direction == "buy" else tp < entry_price < sl
        )
        if not geometry_valid:
            return RiskDecision(False, rejection_reason=f"invalid {direction} SL/entry/TP geometry")

        risk_dist = abs(entry_price - sl)
        reward_dist = abs(tp - entry_price)

        if risk_dist <= 0:
            return RiskDecision(
                should_trade=False,
                rejection_reason="zero risk distance",
            )

        rr_ratio = reward_dist / risk_dist
        sl_distance_pct = risk_dist / entry_price * 100

        # === P1.3: явная политика границ SL (см. risk/sl_policy.py) ===
        sl_verdict = evaluate_sl_bounds(
            sl_distance_pct, sl_source, atr_pct,
            SlBounds(
                min_pct=self.sl_absolute_min_pct,
                max_pct=self.sl_absolute_max_pct,
                min_atr_mult=self.sl_min_atr_multiplier,
                mode=self.sl_bounds_mode,
            ),
        )
        for reason in sl_verdict.reasons:
            logger.info(f"Risk SL policy ({self.sl_bounds_mode}): {reason}")
        if sl_verdict.blocked:
            return RiskDecision(
                should_trade=False,
                rr_ratio=round(rr_ratio, 2),
                sl_bounds_exception=sl_verdict.exception,
                rejection_reason="SL bounds: " + "; ".join(
                    r for r in sl_verdict.reasons if r.startswith("hard")
                ),
            )

        if rr_ratio < self.min_rr_ratio:
            logger.info(f"Risk hard gate: RR={rr_ratio:.2f} < {self.min_rr_ratio} (BLOCKED)")
            return RiskDecision(
                should_trade=False,
                rr_ratio=round(rr_ratio, 2),
                sl_bounds_exception=sl_verdict.exception,
                rejection_reason=f"RR {rr_ratio:.2f} < min {self.min_rr_ratio}",
            )

        # === P1.3: полная стоимость риска в R и ожидание после издержек ===
        cost_params = costs if costs is not None else cost_params_from_config(config)
        cost_r = execution_cost_r(
            entry_price, risk_dist, cost_params.round_trip_rate,
        )
        rr_tp1 = (
            abs(tp1 - entry_price) / risk_dist
            if tp1 is not None and tp1 > 0 else None
        )
        payout_r = partial_payout_r(rr_ratio, rr_tp1, partial_share)
        expected_r = expected_net_r(p_tp, payout_r, cost_r)
        if self.require_positive_net_ev and expected_r <= 0:
            return RiskDecision(
                should_trade=False,
                rr_ratio=round(rr_ratio, 2),
                cost_r=round(cost_r, 4),
                payout_r=round(payout_r, 4),
                expected_net_r=round(expected_r, 4),
                sl_bounds_exception=sl_verdict.exception,
                rejection_reason=(
                    f"negative net expectancy after costs ({expected_r:+.3f}R)"
                ),
            )

        # === POSITION SIZING ===
        # (confidence ∈ [0, 1] was validated above — a 0-100 scale caller is
        # rejected with "probability/confidence outside [0, 1]", not sized.)

        # P1.3: Kelly с издержками и частичным выходом (A04):
        #   b = payout_r − cost_r; loss = 1 + cost_r
        # Легаси-режим (RISK_COST_AWARE_SIZING=false) — геометрический b=RR.
        p = p_tp
        if self.cost_aware_sizing:
            kelly = net_kelly_fraction(p, payout_r, cost_r)
        else:
            q = 1 - p
            b = rr_ratio
            kelly = (p * b - q) / b if b > 0 else 0.0
        if kelly <= 0 or confidence <= 0:
            return RiskDecision(False, rr_ratio=round(rr_ratio, 2),
                                cost_r=round(cost_r, 4),
                                payout_r=round(payout_r, 4),
                                expected_net_r=round(expected_r, 4),
                                sl_bounds_exception=sl_verdict.exception,
                                rejection_reason="non-positive Kelly allocation")
        kelly = min(kelly, 0.20)  # cap at 20% (half-Kelly)

        # Scale by model confidence. NOTE: estimate_p_tp() returns
        # confidence ≡ p_tp, so today this is an intentional f·p haircut
        # (conservative shrink of the Kelly fraction), not an independent
        # signal — kept as-is by design (see plan/14-env-config.md).
        kelly *= confidence

        # Cap before the quality multipliers: they modulate the capped value.
        risk_pct = min(kelly * 100, self.base_risk_pct)

        # Volatility adjustment
        vol_adj = 1.0
        if atr_pct > 4.0:
            vol_adj = 0.5
        elif atr_pct > 2.5:
            vol_adj = 0.75
        risk_pct *= vol_adj

        # MSS quality soft adjustment (0-100 → 0.8x-1.1x)
        mss_adj = 1.0
        if mss_quality > 0:
            mss_adj = 0.8 + (mss_quality / 100.0) * 0.3
            mss_adj = max(0.8, min(1.1, mss_adj))
        risk_pct *= mss_adj

        # SL distance quality (soft)
        if sl_distance_pct < 1.0:
            risk_pct *= 1.1  # bonus for tight SL
        elif sl_distance_pct > 3.0:
            risk_pct *= 0.8  # penalty for wide SL

        # Clamp — base_risk_pct is a HARD per-signal cap applied after the
        # quality bonuses: MAX_ACTIVE_SIGNALS × base must fit inside
        # max_portfolio_risk_pct (5 × 0.6% = 3.0%). Bonuses can only bring
        # the size back up to base, never past it; downward adjustments
        # (volatility, wide SL) still apply.
        risk_pct = round(
            max(self.min_risk_pct, min(risk_pct, self.base_risk_pct, self.max_risk_pct)),
            4,
        )
        if not math.isfinite(risk_pct) or risk_pct <= 0:
            return RiskDecision(False, rejection_reason="invalid calculated risk")
        if round(portfolio.total_risk_pct + risk_pct, 10) > portfolio.max_portfolio_risk_pct:
            return RiskDecision(False, rr_ratio=round(rr_ratio, 2),
                                rejection_reason="portfolio risk including new trade exceeds cap")

        logger.info(
            f"Risk decision: risk={risk_pct:.2f}% | "
            f"RR={rr_ratio:.2f} | SL={sl_distance_pct:.2f}% | "
            f"P(TP)={p_tp:.1%} | Kelly={kelly:.3f} | "
            f"cost={cost_r:.2f}R | payout={payout_r:.2f}R | "
            f"EV_net={expected_r:+.3f}R | "
            f"vol_adj={vol_adj:.2f} | mss_adj={mss_adj:.2f}"
        )

        return RiskDecision(
            should_trade=True,
            risk_pct=round(risk_pct, 4),
            rr_ratio=round(rr_ratio, 2),
            sl_price=sl,
            tp_price=tp,
            kelly_fraction=round(kelly, 4),
            volatility_adjustment=vol_adj,
            probability_confidence=confidence,
            cost_r=round(cost_r, 4),
            payout_r=round(payout_r, 4),
            expected_net_r=round(expected_r, 4),
            sl_bounds_exception=sl_verdict.exception,
        )


# Singleton
risk_engine = RiskEngine(
    min_rr_ratio=config.trading.min_rr_threshold,
    sl_absolute_min_pct=config.risk_engine.sl_absolute_min_pct,
    sl_absolute_max_pct=config.risk_engine.sl_absolute_max_pct,
    base_risk_pct=config.risk_engine.base_risk_pct,
    min_risk_pct=config.risk_engine.min_risk_pct,
    max_risk_pct=config.risk_engine.max_risk_pct,
    max_active_signals=config.max_active_signals,
    max_portfolio_risk_pct=config.max_portfolio_risk_pct,
    sl_min_atr_multiplier=config.risk_engine.sl_min_atr_multiplier,
    cost_aware_sizing=config.risk_engine.cost_aware_sizing,
    require_positive_net_ev=config.risk_engine.require_positive_net_ev,
    sl_bounds_mode=config.risk_engine.sl_bounds_mode,
)
