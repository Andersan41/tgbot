"""P1.4 — совокупный направленный риск и дневной лимит потерь (A06).

Проверяется:
  * сумма риска всех OPEN одного направления ограничена
    `MAX_DIRECTIONAL_RISK_PCT` (связанные крипто-риски ≠ независимые ставки),
    проверка атомарна внутри `save_signal_with_risk`;
  * дневной лимит реализованных потерь (`DAILY_LOSS_LIMIT_PCT`) блокирует
    новые сигналы до следующих UTC-суток; вчерашние потери не считаются;
  * агрегаты `get_open_risk_by_direction` / `get_realized_pnl_today`;
  * 0 отключает соответствующий лимит.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import config
from storage.database import Base, SignalOutcome, db


@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db._engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/test_limits.db", echo=False
    )
    db._session_factory = sessionmaker(
        db._engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await db._engine.dispose()


import itertools

_SEQ = itertools.count()


async def _admit(direction="BUY", risk=0.6, symbol=None, timeframe="1h"):
    # Уникальный символ на вызов: иначе cooldown (symbol, timeframe) блокирует
    # второй допуск в тесте, а проверяются лимиты портфеля, не cooldown.
    if symbol is None:
        symbol = f"SYM{next(_SEQ)}/USDT"
    return await db.save_signal_with_risk(
        risk_pct=risk, symbol=symbol, timeframe=timeframe,
        signal_type=direction, close_price=100.0,
        sl=95.0 if direction == "BUY" else 105.0,
        tp=110.0 if direction == "BUY" else 90.0,
        score=5, reasons=["p1.4"],
    )


async def _close_with_pnl(pnl: float, closed_at: datetime) -> None:
    signal, error = await _admit()
    assert error is None and signal is not None
    outcomes = await db.get_open_outcomes()
    outcome = outcomes[0]
    await db.close_outcome(outcome.id, "HIT_TP", 110.0, pnl)
    async with db._session_factory() as session:
        await session.execute(
            update(SignalOutcome).where(SignalOutcome.id == outcome.id)
            .values(closed_at=closed_at)
        )
        await session.commit()


class TestDirectionalRisk:
    @pytest.mark.asyncio
    async def test_directional_cap_blocks_beyond_three_slots(self):
        assert (await _admit("BUY", 0.6))[1] is None
        assert (await _admit("BUY", 0.6))[1] is None
        sig, reason = await _admit("BUY", 0.7)
        assert sig is None
        assert reason is not None and reason.startswith("directional_risk")
        assert "1.2000+0.7000>1.8000 (BUY)" in reason

        # Другое направление не ограничено этим лимитом.
        sig, error = await _admit("SELL", 0.6)
        assert error is None and sig is not None

    @pytest.mark.asyncio
    async def test_aggregate_by_direction(self):
        await _admit("BUY", 0.6)
        await _admit("BUY", 0.5)
        await _admit("SELL", 0.4)
        totals = await db.get_open_risk_by_direction()
        assert totals["buy"] == pytest.approx(1.1)
        assert totals["sell"] == pytest.approx(0.4)

    @pytest.mark.asyncio
    async def test_cap_disabled_by_zero(self, monkeypatch):
        monkeypatch.setattr(config.risk_engine, "max_directional_risk_pct", 0.0)
        for _ in range(4):
            sig, error = await _admit("BUY", 0.6)
            assert error is None and sig is not None

    @pytest.mark.asyncio
    async def test_total_cap_still_applies(self, monkeypatch):
        # направленный лимит отключён — общий портфельный cap остаётся
        monkeypatch.setattr(config.risk_engine, "max_directional_risk_pct", 10.0)
        # .env поднимает MAX_PORTFOLIO_RISK_PCT до 10.0; тест фиксирует
        # бюджет 3.0 явно (как в дефолте кода), чтобы проверка гейта
        # risk_budget не зависела от окружения
        monkeypatch.setattr(config, "max_portfolio_risk_pct", 3.0)
        for _ in range(4):
            sig, error = await _admit("BUY", 0.7)
            assert error is None and sig is not None
        sig, reason = await _admit("BUY", 0.7)   # 2.8 + 0.7 > 3.0
        assert sig is None and "risk_budget" in (reason or "")


class TestDailyLossLimit:
    @pytest.mark.asyncio
    async def test_limit_blocks_after_realized_loss(self, monkeypatch):
        monkeypatch.setattr(config.risk_engine, "daily_loss_limit_pct", 2.0)
        now = datetime.now(timezone.utc)
        await _close_with_pnl(-2.5, now)

        sig, reason = await _admit()
        assert sig is None
        assert reason is not None and reason.startswith("daily_loss_limit")

    @pytest.mark.asyncio
    async def test_loss_below_limit_allows(self, monkeypatch):
        monkeypatch.setattr(config.risk_engine, "daily_loss_limit_pct", 2.0)
        await _close_with_pnl(-1.2, datetime.now(timezone.utc))
        sig, error = await _admit()
        assert error is None and sig is not None

    @pytest.mark.asyncio
    async def test_yesterday_loss_does_not_count(self, monkeypatch):
        monkeypatch.setattr(config.risk_engine, "daily_loss_limit_pct", 2.0)
        yesterday = datetime.now(timezone.utc) - timedelta(days=2)
        await _close_with_pnl(-5.0, yesterday)
        sig, error = await _admit()
        assert error is None and sig is not None

    @pytest.mark.asyncio
    async def test_limit_disabled_by_zero(self, monkeypatch):
        monkeypatch.setattr(config.risk_engine, "daily_loss_limit_pct", 0.0)
        await _close_with_pnl(-9.0, datetime.now(timezone.utc))
        sig, error = await _admit()
        assert error is None and sig is not None

    @pytest.mark.asyncio
    async def test_realized_pnl_helper(self):
        now = datetime.now(timezone.utc)
        await _close_with_pnl(-1.0, now)
        await _close_with_pnl(-0.5, now)
        assert await db.get_realized_pnl_today(now=now) == pytest.approx(-1.5)
        # вчерашняя сделка не входит в сегодняшний итог
        await _close_with_pnl(-5.0, now - timedelta(days=1))
        assert await db.get_realized_pnl_today(now=now) == pytest.approx(-1.5)
