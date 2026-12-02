"""P0.3 PR2 — live-адаптер на общих издержках, замороженных на сделку.

Проверяет:
  * параметры издержек фиксируются при СОЗДАНИИ исхода (оба пути:
    `create_outcome` и `save_signal_with_risk`);
  * изменение config после создания не влияет на уже открытую позицию
    (не перечитываются между ногами);
  * legacy-строка (колонки NULL) получает параметры из config один раз и
    дозаписывается тем же `apply_outcome_events` (без backfill миграцией);
  * live `_combined_pnl` даёт внешний эталон плана §3.3 на тех же данных:
    BUY 100→TP1 105 (50%)→TP2 110 (50%), оборот 0.20%, funding=0 →
    gross 7.50%, net 7.30%.

Без сети: окно и тикер подменяются; БД — временный SQLite.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import config
from execution.costs import (
    FUNDING_MODEL_CONTINUOUS,
    CostParams,
    ExitLeg,
    position_costs,
)
from scheduler.outcome_tracker import (
    _calculate_net_pnl,
    _combined_pnl,
    _cost_params_for_outcome,
    _legacy_cost_updates,
    _window_failures,
    check_open_outcomes,
)
from storage.database import Base, SignalOutcome, db, frozen_cost_values

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db._engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/test_costs.db", echo=False
    )
    db._session_factory = sessionmaker(
        db._engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await db._engine.dispose()


@pytest.fixture(autouse=True)
def hermetic_env(monkeypatch):
    """Никакого внешнего FUNDING_RATE_8H: тесты не зависят от окружения."""
    monkeypatch.delenv("FUNDING_RATE_8H", raising=False)
    _window_failures.clear()
    yield
    _window_failures.clear()


@pytest.fixture(autouse=True)
def no_notifications(monkeypatch):
    monkeypatch.setattr(
        "scheduler.outcome_tracker._send_close_notification", AsyncMock()
    )
    monkeypatch.setattr(
        "scheduler.outcome_tracker.load_outcome_window",
        AsyncMock(return_value=[]),
    )


async def _make_signal(**overrides):
    values = dict(
        symbol="BTC/USDT",
        timeframe="1h",
        signal_type="BUY",
        close_price=100.0,
        sl=95.0,
        tp=110.0,
        score=5,
        reasons=["test"],
    )
    values.update(overrides)
    return await db.save_signal(**values)


async def _outcome_row(outcome_id: int) -> SignalOutcome:
    async with db._session_factory() as session:
        return (await session.execute(
            select(SignalOutcome).where(SignalOutcome.id == outcome_id)
        )).scalar_one()


def _params(**overrides) -> CostParams:
    base = dict(
        fee_rate=0.0005, slippage_rate=0.0005, funding_rate_8h=0.0,
        market_type="swap", funding_model=FUNDING_MODEL_CONTINUOUS,
    )
    base.update(overrides)
    return CostParams(**base)


# ---------------------------------------------------------------------------
# Заморозка при создании (оба реальных пути)
# ---------------------------------------------------------------------------

class TestFreezeAtCreation:
    @pytest.mark.asyncio
    async def test_create_outcome_freezes_config_once(self, monkeypatch):
        monkeypatch.setattr(config.trading, "exchange_fee_pct", 0.07)
        monkeypatch.setattr(config.trading, "slippage_pct", 0.03)
        monkeypatch.setattr(config.derivatives, "funding_rate_pct_8h", 0.02)
        monkeypatch.setattr(config.exchange, "market_type", "swap")

        signal = await _make_signal()
        outcome = await db.create_outcome(signal.id)
        row = await _outcome_row(outcome.id)

        assert row.cost_fee_rate == pytest.approx(0.0007)
        assert row.cost_slippage_rate == pytest.approx(0.0003)
        assert row.cost_funding_rate_8h == pytest.approx(0.0002)
        assert row.cost_market_type == "swap"
        assert row.cost_funding_model == FUNDING_MODEL_CONTINUOUS
        assert row.costs_frozen_at is not None

        # Замороженное значение переживает последующее изменение config.
        monkeypatch.setattr(config.trading, "exchange_fee_pct", 9.0)
        params = _cost_params_for_outcome(row)
        assert params.fee_rate == pytest.approx(0.0007)

    @pytest.mark.asyncio
    async def test_save_signal_with_risk_freezes_costs(self):
        signal, reason = await db.save_signal_with_risk(
            risk_pct=1.0,
            symbol="ETH/USDT", timeframe="1h", signal_type="SELL",
            close_price=100.0, sl=105.0, tp=90.0, score=5,
            reasons=["test"], confidence_v2_factors=None,
        )
        assert reason is None and signal is not None

        outcomes = await db.get_open_outcomes()
        assert len(outcomes) == 1
        row = outcomes[0]
        assert row.cost_fee_rate == pytest.approx(0.0005)
        assert row.cost_slippage_rate == pytest.approx(0.0005)
        assert row.cost_funding_rate_8h == pytest.approx(0.0001)
        assert row.cost_market_type == config.exchange.market_type
        assert row.cost_funding_model == FUNDING_MODEL_CONTINUOUS
        assert row.costs_frozen_at is not None

    @pytest.mark.asyncio
    async def test_frozen_values_cover_all_columns(self):
        signal = await _make_signal()
        outcome = await db.create_outcome(signal.id)
        row = await _outcome_row(outcome.id)
        values = frozen_cost_values(_params(fee_rate=0.001))
        # тот же набор колонок, что пишут оба пути создания
        for key in values:
            assert hasattr(SignalOutcome, key), key
        assert set(values) == {
            "cost_fee_rate", "cost_slippage_rate", "cost_funding_rate_8h",
            "cost_market_type", "cost_funding_model", "costs_frozen_at",
        }
        assert row.cost_fee_rate is not None


# ---------------------------------------------------------------------------
# PnL считает по замороженным параметрам, а не по текущему config
# ---------------------------------------------------------------------------

class TestFrozenPnL:
    @pytest.mark.asyncio
    async def test_config_change_does_not_affect_open_position(self, monkeypatch):
        signal = await _make_signal()
        outcome = await db.create_outcome(signal.id)
        row = await _outcome_row(outcome.id)

        # config «подорожал» уже после входа — сделка обязана считать по
        # замороженным 0.05%/0.05%.
        monkeypatch.setattr(config.trading, "exchange_fee_pct", 5.0)
        monkeypatch.setattr(config.trading, "slippage_pct", 5.0)

        params = _cost_params_for_outcome(row)
        assert params.fee_rate == pytest.approx(0.0005)
        assert params.slippage_rate == pytest.approx(0.0005)

        gross, net = _calculate_net_pnl(
            "BUY", 100.0, 110.0, T0, T0 + timedelta(hours=4), params,
        )
        assert gross == pytest.approx(10.0)
        # 10% − 0.20% оборота − funding 0.0001 × 0.5 периода × 100 = 0.005%
        assert net == pytest.approx(9.795, abs=1e-12)

    @pytest.mark.asyncio
    async def test_tracker_pnl_matches_shared_module(self):
        signal = await _make_signal()
        outcome = await db.create_outcome(signal.id)
        row = await _outcome_row(outcome.id)
        params = _cost_params_for_outcome(row)

        created, exited = T0, T0 + timedelta(hours=12)
        _, tracker_net = _calculate_net_pnl(
            "SELL", 100.0, 90.0, created, exited, params,
        )
        shared = position_costs(
            params, direction="SELL", entry_price=100.0, entry_at=created,
            legs=[ExitLeg(90.0, exited, 1.0)],
        )
        assert tracker_net == pytest.approx(shared.net_pct, abs=1e-12)


# ---------------------------------------------------------------------------
# Legacy-строка: параметры из config один раз + дозапись в apply
# ---------------------------------------------------------------------------

class TestLegacyRow:
    async def _blank_costs(self, outcome_id: int) -> None:
        async with db._session_factory() as session:
            await session.execute(
                update(SignalOutcome).where(SignalOutcome.id == outcome_id).values(
                    cost_fee_rate=None, cost_slippage_rate=None,
                    cost_funding_rate_8h=None, cost_market_type=None,
                    cost_funding_model=None, costs_frozen_at=None,
                )
            )
            await session.commit()

    @pytest.mark.asyncio
    async def test_legacy_row_freezes_on_first_apply(self):
        signal = await _make_signal()
        outcome = await db.create_outcome(signal.id)
        await self._blank_costs(outcome.id)

        row = await _outcome_row(outcome.id)
        assert row.cost_fee_rate is None
        updates = _legacy_cost_updates(row, _cost_params_for_outcome(row))
        assert updates["cost_fee_rate"] == pytest.approx(0.0005)
        assert updates["costs_frozen_at"] is not None

        with patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=112.0,
        ):
            await check_open_outcomes()

        closed = await _outcome_row(outcome.id)
        assert closed.status == "HIT_TP"
        # заморозка дозаписана тем же apply (без отдельного backfill)
        assert closed.cost_fee_rate == pytest.approx(0.0005)
        assert closed.cost_slippage_rate == pytest.approx(0.0005)
        assert closed.cost_funding_rate_8h == pytest.approx(0.0001)
        assert closed.cost_market_type == config.exchange.market_type
        assert closed.costs_frozen_at is not None
        # PnL посчитан по этим же (config-дефолтным) параметрам:
        # 10% − 0.20% (создание и effective_at совпадают → funding 0)
        assert closed.pnl_pct == pytest.approx(9.8, abs=1e-6)

    @pytest.mark.asyncio
    async def test_frozen_row_does_not_get_rewritten(self):
        signal = await _make_signal()
        outcome = await db.create_outcome(signal.id)
        row = await _outcome_row(outcome.id)
        assert _legacy_cost_updates(row, _cost_params_for_outcome(row)) == {}

        with patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=93.0,
        ):
            await check_open_outcomes()

        closed = await _outcome_row(outcome.id)
        assert closed.status == "HIT_SL"
        assert closed.cost_fee_rate == pytest.approx(0.0005)


# ---------------------------------------------------------------------------
# Внешний эталон §3.3 на live-адаптере: TP1 50% → TP2 50%
# ---------------------------------------------------------------------------

class TestLiveReferenceFixture:
    def _signal(self):
        return SimpleNamespace(signal_type="BUY", close_price=100.0)

    def test_tp1_tp2_hand_computed_via_stored_partial(self):
        """BUY 100→105 (50%)→110 (50%), 0.20% оборот, funding=0 → 7.50/7.30."""
        outcome = SimpleNamespace(
            partial_at=T0 + timedelta(hours=4),
            partial_effective_at=None,
            partial_price=105.0,
            partial_pnl_pct=2.4,      # 4.8% net × 0.5, посчитано при PARTIAL
            partial_share=0.5,
        )
        gross, net = _combined_pnl(
            self._signal(), outcome, 110.0, 0.5,
            T0 + timedelta(hours=12), T0, _params(),
        )
        assert gross == pytest.approx(7.50, abs=1e-9)
        assert net == pytest.approx(7.30, abs=1e-9)

    def test_tp1_tp2_same_batch(self):
        """TP1 и TP2 в одном окне (batch_partial) — тот же результат."""
        outcome = SimpleNamespace(
            partial_at=None, partial_price=None,
            partial_pnl_pct=None, partial_share=None,
        )
        gross, net = _combined_pnl(
            self._signal(), outcome, 110.0, 0.5,
            T0 + timedelta(hours=12), T0, _params(),
            batch_partial=(105.0, 0.5, T0 + timedelta(hours=4)),
        )
        assert gross == pytest.approx(7.50, abs=1e-9)
        assert net == pytest.approx(7.30, abs=1e-9)

    def test_no_partial_matches_flat_full_position(self):
        outcome = SimpleNamespace(
            partial_at=None, partial_price=None,
            partial_pnl_pct=None, partial_share=None,
        )
        gross, net = _combined_pnl(
            self._signal(), outcome, 110.0, 0.5,
            T0 + timedelta(hours=12), T0, _params(),
        )
        assert gross == pytest.approx(10.0, abs=1e-9)   # вся позиция до TP2
        assert net == pytest.approx(9.8, abs=1e-9)
