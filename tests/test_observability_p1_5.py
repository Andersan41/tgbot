"""P1.5 — наблюдаемость: причинные ID в trace, config hash, code SHA,
единые определения исходов (A11).

Проверяется:
  * `analytics/outcome_definitions.py`: win — только net PnL > 0, событие
    выхода (TP/BE/SL/TTL) хранится отдельно; eob — цензурировано;
  * `get_outcome_stats` возвращает классы исходов и версию определения
    (аддитивно к прежним ключам);
  * `DecisionTraceBuilder`: strategy_version у КАЖДОЙ трассировки (включая
    отказы), config_hash конфиг-снимка, git_sha (не «unknown» при наличии
    git), причинные ID/уровни/зоны сетапа и HTF-направление в БД.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analytics.outcome_definitions import (
    BREAKEVEN,
    CENSORED,
    EVENT_BE,
    EVENT_EXPIRED,
    EVENT_SL,
    EVENT_TP,
    LOSS,
    OPEN,
    OUTCOME_CLASSES,
    OUTCOME_DEFINITION_VERSION,
    UNKNOWN,
    WIN,
    classify_outcome,
    count_classes,
    event_class,
    is_win,
)
from config.settings import VERSION, build_config_snapshot
from liquidity.order_blocks import OrderBlock
from market_structure.structure import BOS, StructureState
from storage.database import Base, DecisionTrace, db
from storage.trace import GIT_SHA, DecisionTraceBuilder, config_hash_of
from strategy.invalidation import Invalidation
from strategy.setup_contract import build_setup_contract

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db._engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/test_obs.db", echo=False
    )
    db._session_factory = sessionmaker(
        db._engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await db._engine.dispose()


class TestOutcomeDefinitions:
    @pytest.mark.parametrize(
        "status,pnl,expected",
        [
            ("HIT_TP", 9.8, WIN),
            ("HIT_SL", -2.0, LOSS),
            ("HIT_BE", 0.0, BREAKEVEN),
            ("EXPIRED", 0.4, WIN),      # TTL-событие, но положительный net
            ("EXPIRED", -0.4, LOSS),
            ("OPEN", None, OPEN),
            ("EOB", 1.0, CENSORED),
            ("HIT_TP", None, UNKNOWN),
            ("HIT_TP", float("nan"), UNKNOWN),
        ],
    )
    def test_classify_outcome(self, status, pnl, expected):
        assert classify_outcome(status, pnl) == expected

    def test_censored_flag_wins_over_status(self):
        assert classify_outcome("HIT_TP", 5.0, censored=True) == CENSORED

    def test_event_class_is_separate_from_profitability(self):
        assert event_class("HIT_TP") == EVENT_TP
        assert event_class("HIT_BE") == EVENT_BE
        assert event_class("HIT_SL") == EVENT_SL
        assert event_class("EXPIRED") == EVENT_EXPIRED
        # TP-событие не равно win
        assert event_class("HIT_TP") == EVENT_TP
        assert is_win("HIT_SL", -1.0) is False
        assert is_win("EXPIRED", 0.5) is True

    def test_count_classes_has_all_keys(self):
        counts = count_classes([
            ("HIT_TP", 1.0), ("HIT_SL", -1.0), ("HIT_BE", 0.0),
            ("OPEN", None), ("EOB", 1.0), ("HIT_TP", None),
        ])
        assert set(counts) == set(OUTCOME_CLASSES)
        assert counts[WIN] == 1 and counts[LOSS] == 1
        assert counts[BREAKEVEN] == 1 and counts[OPEN] == 1
        assert counts[CENSORED] == 1 and counts[UNKNOWN] == 1


class TestOutcomeStatsUnified:
    @pytest.mark.asyncio
    async def test_stats_include_classes_and_definition_version(self):
        async def _add(status, pnl, close=False):
            sig = await db.save_signal(
                symbol=f"S{status}{pnl}/USDT", timeframe="1h",
                signal_type="BUY", close_price=100.0, sl=95.0, tp=110.0,
                score=0, reasons=["x"],
            )
            outcome = await db.create_outcome(sig.id, risk_pct=0.5)
            if close:
                await db.close_outcome(outcome.id, status, 100.0, pnl)
            return outcome

        await _add("HIT_TP", 9.8, close=True)
        await _add("HIT_SL", -2.0, close=True)
        await _add("HIT_BE", 0.0, close=True)
        await _add("OPEN", None)

        stats = await db.get_outcome_stats()
        assert stats["definition_version"] == OUTCOME_DEFINITION_VERSION
        assert stats["wins"] == 1 and stats["losses"] == 1
        assert stats["tp_events"] == 1
        assert stats["outcome_classes"] == {
            "win": 1, "loss": 1, "breakeven": 1, "open": 1,
            "censored": 0, "unknown": 0,
        }
        assert stats["event_counts"] == {"tp": 1, "sl": 1, "be": 1}


class TestTraceObservability:
    def test_default_strategy_version_is_set(self):
        builder = DecisionTraceBuilder("BTC/USDT", "1h")
        assert builder._strategy_version == VERSION

    def test_config_hash_is_stable_and_differentiates_configs(self):
        snapshot_a = '{"x": 1, "y": 2}'
        snapshot_b = '{"x": 1, "y": 3}'
        hash_a = config_hash_of(snapshot_a)
        assert len(hash_a) == 64
        assert hash_a == config_hash_of(snapshot_a)
        assert hash_a != config_hash_of(snapshot_b)

    def test_set_version_computes_hash(self):
        builder = DecisionTraceBuilder("BTC/USDT", "1h")
        builder.set_version(VERSION, build_config_snapshot())
        assert builder._config_hash is not None
        assert len(builder._config_hash) == 64

    @pytest.mark.asyncio
    async def test_contract_and_context_persisted(self):
        bos = BOS(
            type="bullish", level=108.0, timestamp=T0, candle_index=2,
            broken_level=103.5, level_time=T0,
            break_time=T0 + timedelta(hours=5), break_candle_index=12,
            observed_at=T0 + timedelta(hours=6), confirmed_by_close=True,
        )
        ob = OrderBlock(type="bullish", high=107.0, low=105.0,
                        timestamp=T0, candle_index=10)
        contract = build_setup_contract(
            direction="buy", entry_price=106.0, timeframe="1h",
            structure=StructureState(trend="bullish", last_bos=bos),
            order_blocks=[ob],
            invalidation=Invalidation(level=103.0, type="structure_break",
                                      reason="below broken level"),
            setup=None, current_index=20, max_trigger_age=10,
        )
        builder = DecisionTraceBuilder("BTC/USDT", "1h")
        builder.set_version(VERSION, build_config_snapshot())
        builder.set_setup_contract(contract, htf_direction="bullish",
                                   causal_sl=103.0)
        builder.passed("cooldown")
        trace_id = await builder.save(db)
        assert trace_id > 0

        async with db._session_factory() as session:
            row = (await session.execute(
                select(DecisionTrace).where(DecisionTrace.id == trace_id)
            )).scalar_one()

        assert row.strategy_version == VERSION
        assert row.config_hash and len(row.config_hash) == 64
        assert row.causal_kind == "bos"
        assert row.causal_ref == "bos:bullish:2:108"
        assert row.causal_level == pytest.approx(108.0)
        assert row.causal_age_bars == 18
        assert row.trigger_kind == "bos"
        assert row.trigger_age_bars == 8
        assert row.trigger_fresh is True
        assert row.zone_kind == "ob"
        assert row.zone_ref.startswith("ob:bullish:10")
        assert row.contract_complete is True
        assert row.htf_direction == "bullish"
        assert row.causal_sl == pytest.approx(103.0)
        payload = json.loads(row.setup_contract)
        assert payload["version"] and payload["complete"] is True

        features = json.loads(row.feature_snapshot)
        assert features["config_hash"] == row.config_hash
        assert features["git_sha"] == GIT_SHA
        if GIT_SHA != "unknown":
            assert len(GIT_SHA) >= 7

    @pytest.mark.asyncio
    async def test_blocked_trace_still_has_version_and_hash(self):
        builder = DecisionTraceBuilder("ETH/USDT", "4h")
        builder.blocked("cooldown", "too soon")
        trace_id = await builder.save(db)
        assert trace_id > 0

        async with db._session_factory() as session:
            row = (await session.execute(
                select(DecisionTrace).where(DecisionTrace.id == trace_id)
            )).scalar_one()

        assert row.signal_generated is False
        assert row.strategy_version == VERSION
        assert row.config_hash is not None
        assert row.causal_ref is None
