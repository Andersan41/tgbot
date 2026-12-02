"""P0.3 PR1 — общая модель издержек и контракт профиля паритета.

Тесты чистых функций: без БД, сети, .env и рабочих файлов. Ожидания
денежных фикстур заданы ВРУЧНУЮ (не вычисляются тестируемой функцией) —
внешний эталон плана §3.3: BUY 100→TP1 105 (50%)→TP2 110 (50%),
комиссия+slippage за оборот 0.20%, funding=0 → gross=7.50%, net=7.30%.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from execution.costs import (
    FUNDING_MODEL_CONTINUOUS,
    FUNDING_MODEL_DISCRETE_8H,
    CostParams,
    ExitLeg,
    cost_params_from_config,
    funding_periods,
    gross_pct,
    leg_cost,
    position_costs,
)
from execution.parity_profile import (
    MINUTE_SOURCE_APPROXIMATE,
    MINUTE_SOURCE_STRICT,
    PARITY_PROFILE_VERSION,
    ParityProfile,
)

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def _params(**overrides) -> CostParams:
    """Дефолты live: комиссия 0.05% + slippage 0.05% за сторону (0.20% оборот)."""
    base = dict(
        fee_rate=0.0005,
        slippage_rate=0.0005,
        funding_rate_8h=0.0,
        market_type="swap",
        funding_model=FUNDING_MODEL_CONTINUOUS,
    )
    base.update(overrides)
    return CostParams(**base)


# ---------------------------------------------------------------------------
# Внешний эталон (§3.3): ручной расчёт, не через код под тестом
# ---------------------------------------------------------------------------

class TestReferenceFixture:
    def test_buy_tp1_tp2_hand_computed(self):
        """BUY 100→105 (50%)→110 (50%), оборот 0.20%, funding=0."""
        result = position_costs(
            _params(),
            direction="BUY",
            entry_price=100.0,
            entry_at=T0,
            legs=[
                ExitLeg(105.0, T0 + timedelta(hours=4), 0.5),
                ExitLeg(110.0, T0 + timedelta(hours=12), 0.5),
            ],
        )
        # вручную: (5% × 0.5) + (10% × 0.5) = 7.5%
        assert result.gross_pct == pytest.approx(7.50, abs=1e-9)
        # вручную: 0.20% оборота × 0.5 + × 0.5 = 0.20%
        assert result.fee_pct == pytest.approx(0.20, abs=1e-9)
        assert result.funding_pct == pytest.approx(0.0, abs=1e-9)
        # вручную: 7.50 − 0.20 = 7.30%
        assert result.net_pct == pytest.approx(7.30, abs=1e-9)
        assert result.is_fully_closed
        assert result.share_total == pytest.approx(1.0, abs=1e-12)
        assert len(result.legs) == 2
        assert result.max_duration_hours == pytest.approx(12.0)

    def test_sell_reference_mirror(self):
        """SELL 100→95 (50%)→90 (50%) — тот же gross/net, что у BUY-зеркала."""
        result = position_costs(
            _params(),
            direction="SELL",
            entry_price=100.0,
            entry_at=T0,
            legs=[
                ExitLeg(95.0, T0 + timedelta(hours=4), 0.5),
                ExitLeg(90.0, T0 + timedelta(hours=12), 0.5),
            ],
        )
        assert result.gross_pct == pytest.approx(7.50, abs=1e-9)
        assert result.net_pct == pytest.approx(7.30, abs=1e-9)

    def test_full_round_trip_is_split_invariant(self):
        """Деление позиции на доли не меняет оборотную стоимость 0.20%."""
        split = position_costs(
            _params(),
            direction="BUY",
            entry_price=100.0,
            entry_at=T0,
            legs=[
                ExitLeg(105.0, T0 + timedelta(hours=8), 0.25),
                ExitLeg(107.0, T0 + timedelta(hours=16), 0.25),
                ExitLeg(110.0, T0 + timedelta(hours=24), 0.5),
            ],
        )
        single = position_costs(
            _params(),
            direction="BUY",
            entry_price=100.0,
            entry_at=T0,
            legs=[ExitLeg(110.0, T0 + timedelta(hours=24), 1.0)],
        )
        assert split.fee_pct == pytest.approx(0.20, abs=1e-9)
        assert single.fee_pct == pytest.approx(0.20, abs=1e-9)
        # вход начислен ровно один раз: сумма долей = 1
        assert split.fee_pct == pytest.approx(single.fee_pct, abs=1e-12)


# ---------------------------------------------------------------------------
# Funding: одна явно обозначенная модель, только swap/future, только до закрытия доли
# ---------------------------------------------------------------------------

class TestFunding:
    def test_continuous_matches_live_formula(self):
        """Live: hold_hours/8 × rate × 100 (ручной расчёт)."""
        # 4h удержания при 0.0001/8h = 0.5 периода = 0.005%
        r4 = position_costs(
            _params(funding_rate_8h=0.0001),
            direction="BUY", entry_price=100.0, entry_at=T0,
            legs=[ExitLeg(100.0, T0 + timedelta(hours=4), 1.0)],
        )
        assert r4.funding_pct == pytest.approx(0.005, abs=1e-12)
        # 12h = 1.5 периода = 0.015%
        r12 = position_costs(
            _params(funding_rate_8h=0.0001),
            direction="BUY", entry_price=100.0, entry_at=T0,
            legs=[ExitLeg(100.0, T0 + timedelta(hours=12), 1.0)],
        )
        assert r12.funding_pct == pytest.approx(0.015, abs=1e-12)
        # стоимость входа/выхода при flat-цене = только оборот 0.20%
        assert r12.net_pct == pytest.approx(-0.20 - 0.015, abs=1e-12)

    def test_funding_stops_on_closed_share(self):
        """Закрытая на TP1 доля не платит funding дальше своего effective_at."""
        result = position_costs(
            _params(funding_rate_8h=0.0001),
            direction="BUY",
            entry_price=100.0,
            entry_at=T0,
            legs=[
                ExitLeg(105.0, T0 + timedelta(hours=4), 0.5),   # 0.5 периода × 50%
                ExitLeg(110.0, T0 + timedelta(hours=12), 0.5),  # 1.5 периода × 50%
            ],
        )
        # вручную: 0.0001×0.5×100×0.5 + 0.0001×1.5×100×0.5 = 0.0025 + 0.0075 = 0.010%
        assert result.funding_pct == pytest.approx(0.010, abs=1e-12)
        # не как если бы обе доли держались 12h (0.015%)
        assert result.funding_pct < 0.015

    def test_spot_never_pays_funding(self):
        result = position_costs(
            _params(funding_rate_8h=0.0001, market_type="spot"),
            direction="BUY", entry_price=100.0, entry_at=T0,
            legs=[ExitLeg(110.0, T0 + timedelta(hours=24), 1.0)],
        )
        assert result.funding_pct == 0.0
        assert result.net_pct == pytest.approx(9.80, abs=1e-9)  # 10% − 0.20%

    def test_discrete_legacy_model_is_explicit(self):
        """Legacy backtest: floor(duration/8h) — отдельно названная модель."""
        assert funding_periods(T0, T0 + timedelta(hours=12), FUNDING_MODEL_DISCRETE_8H) == 1.0
        assert funding_periods(T0, T0 + timedelta(hours=7, minutes=59), FUNDING_MODEL_DISCRETE_8H) == 0.0
        assert funding_periods(T0, T0 + timedelta(hours=12), FUNDING_MODEL_CONTINUOUS) == 1.5
        r = position_costs(
            _params(funding_rate_8h=0.0001, funding_model=FUNDING_MODEL_DISCRETE_8H),
            direction="BUY", entry_price=100.0, entry_at=T0,
            legs=[ExitLeg(110.0, T0 + timedelta(hours=12), 1.0)],
        )
        assert r.funding_pct == pytest.approx(0.01, abs=1e-12)  # 1 период, не 1.5

    def test_funding_monotonic_in_hold_time(self):
        def net(hours):
            return position_costs(
                _params(funding_rate_8h=0.0001),
                direction="BUY", entry_price=100.0, entry_at=T0,
                legs=[ExitLeg(110.0, T0 + timedelta(hours=hours), 1.0)],
            ).net_pct

        assert net(1) > net(9) > net(24)


# ---------------------------------------------------------------------------
# Доли, валидация, компоненты
# ---------------------------------------------------------------------------

class TestLegsAndValidation:
    def test_shares_must_sum_to_one(self):
        with pytest.raises(ValueError, match="sum to 1"):
            position_costs(
                _params(), direction="BUY", entry_price=100.0, entry_at=T0,
                legs=[ExitLeg(105.0, T0 + timedelta(hours=1), 0.5),
                      ExitLeg(110.0, T0 + timedelta(hours=2), 0.4)],
            )

    @pytest.mark.parametrize("share", [0.0, -0.5, 1.5, float("nan")])
    def test_leg_share_out_of_range(self, share):
        with pytest.raises(ValueError, match="share"):
            leg_cost(
                _params(), direction="BUY", entry_price=100.0, entry_at=T0,
                leg=ExitLeg(105.0, T0 + timedelta(hours=1), share),
            )

    def test_empty_legs_rejected(self):
        with pytest.raises(ValueError, match="at least one exit leg"):
            position_costs(
                _params(), direction="BUY", entry_price=100.0, entry_at=T0, legs=[],
            )

    @pytest.mark.parametrize(
        "direction,entry,exit_,match",
        [
            ("HOLD", 100.0, 105.0, "direction"),
            ("BUY", 0.0, 105.0, "entry_price"),
            ("BUY", 100.0, float("inf"), "exit_price"),
            ("BUY", 100.0, -1.0, "exit_price"),
        ],
    )
    def test_bad_prices_and_direction(self, direction, entry, exit_, match):
        with pytest.raises(ValueError, match=match):
            gross_pct(direction, entry, exit_)

    def test_exit_before_entry_rejected(self):
        with pytest.raises(ValueError, match="earlier than entry_at"):
            position_costs(
                _params(), direction="BUY", entry_price=100.0, entry_at=T0,
                legs=[ExitLeg(105.0, T0 - timedelta(minutes=1), 1.0)],
            )

    @pytest.mark.parametrize("bad", [{"fee_rate": -0.1}, {"slippage_rate": float("nan")},
                                     {"funding_rate_8h": float("inf")}])
    def test_cost_params_validate_rates(self, bad):
        with pytest.raises(ValueError):
            _params(**bad)

    def test_unknown_funding_model_rejected(self):
        with pytest.raises(ValueError, match="funding_model"):
            _params(funding_model="real_exchange")

    def test_leg_components_add_up(self):
        leg = leg_cost(
            _params(funding_rate_8h=0.0001), direction="SELL", entry_price=100.0,
            entry_at=T0, leg=ExitLeg(90.0, T0 + timedelta(hours=8), 0.4),
        )
        assert leg.gross_pct == pytest.approx(10.0 * 0.4, abs=1e-12)   # 4.0%
        assert leg.fee_pct == pytest.approx(0.2 * 0.4, abs=1e-12)      # 0.08%
        assert leg.funding_pct == pytest.approx(0.0001 * 1.0 * 0.4 * 100, abs=1e-12)
        assert leg.net_pct == pytest.approx(
            leg.gross_pct - leg.fee_pct - leg.funding_pct, abs=1e-12
        )

    def test_higher_fees_lower_net(self):
        def net(fee):
            return position_costs(
                _params(fee_rate=fee, slippage_rate=0.0),
                direction="BUY", entry_price=100.0, entry_at=T0,
                legs=[ExitLeg(110.0, T0 + timedelta(hours=1), 1.0)],
            ).net_pct

        assert net(0.0) > net(0.0005) > net(0.002)


# ---------------------------------------------------------------------------
# Нормализация единиц config и контракт профиля паритета
# ---------------------------------------------------------------------------

class TestConfigNormalizationAndProfile:
    def _cfg(self, **overrides):
        base = dict(
            trading=SimpleNamespace(exchange_fee_pct=0.05, slippage_pct=0.05),
            derivatives=SimpleNamespace(funding_rate_pct_8h=0.01),
            exchange=SimpleNamespace(market_type="swap"),
            outcome_ttl_days=7,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_percent_to_fraction_once(self):
        params = cost_params_from_config(self._cfg())
        assert params.fee_rate == pytest.approx(0.0005)       # 0.05% → доля
        assert params.slippage_rate == pytest.approx(0.0005)
        assert params.funding_rate_8h == pytest.approx(0.0001)  # 0.01% → доля
        assert params.market_type == "swap"
        assert params.funding_model == FUNDING_MODEL_CONTINUOUS
        # 0.0001 доли = 0.01% — оборот без funding = 0.20%
        assert params.round_trip_rate * 100 == pytest.approx(0.20)

    def test_market_type_override(self):
        params = cost_params_from_config(self._cfg(), market_type="spot")
        assert params.market_type == "spot"
        assert not params.funding_applies

    def test_profile_from_config_frozen(self):
        profile = ParityProfile.from_config(self._cfg())
        assert profile.ttl == timedelta(days=7)
        assert profile.max_trade_duration_bars == 0
        assert profile.is_strict
        assert profile.costs.fee_rate == pytest.approx(0.0005)
        # параметры заморожены: изменение config после сборки не влияет
        self._cfg().trading.exchange_fee_pct = 9.0
        assert profile.costs.fee_rate == pytest.approx(0.0005)

    def test_profile_expiry_rounds_up_to_minute(self):
        profile = ParityProfile(costs=_params(), ttl=timedelta(days=7))
        entry = T0 + timedelta(seconds=30)
        assert profile.expiry_deadline(entry) == T0 + timedelta(days=7, minutes=1)
        # ровная минута не округляется вперёд
        assert profile.expiry_deadline(T0) == T0 + timedelta(days=7)

    def test_profile_forbids_bar_count_exit(self):
        with pytest.raises(ValueError, match="MAX_TRADE_DURATION_BARS=0"):
            ParityProfile(costs=_params(), ttl=timedelta(days=7),
                          max_trade_duration_bars=72)

    def test_profile_requires_continuous_funding(self):
        with pytest.raises(ValueError, match="continuous"):
            ParityProfile(
                costs=_params(funding_model=FUNDING_MODEL_DISCRETE_8H),
                ttl=timedelta(days=7),
            )

    @pytest.mark.parametrize("bad_ttl", [timedelta(0), timedelta(minutes=-1)])
    def test_profile_requires_positive_ttl(self, bad_ttl):
        with pytest.raises(ValueError, match="ttl"):
            ParityProfile(costs=_params(), ttl=bad_ttl)

    def test_profile_approximate_is_named_not_parity(self):
        profile = ParityProfile(
            costs=_params(), ttl=timedelta(days=7),
            minute_source=MINUTE_SOURCE_APPROXIMATE,
        )
        assert not profile.is_strict
        assert profile.to_dict()["strict"] is False

    def test_profile_to_dict_snapshot(self):
        profile = ParityProfile(costs=_params(funding_rate_8h=0.0001),
                                ttl=timedelta(days=7))
        data = profile.to_dict()
        assert data["profile_version"] == PARITY_PROFILE_VERSION
        assert data["ttl_seconds"] == 7 * 86400
        assert data["ttl_rounding"] == "ceil_minute"
        assert data["minute_source"] == MINUTE_SOURCE_STRICT
        assert data["entry_fill"] == "signal_bar_close"
        assert data["costs"]["fee_rate"] == pytest.approx(0.0005)
        assert data["costs"]["funding_model"] == FUNDING_MODEL_CONTINUOUS
