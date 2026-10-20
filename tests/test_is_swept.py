"""is_swept (spec v2.4) — персистентный дедуп сбитых уровней.

Уровень, с которого уже вышел сигнал, блокируется на swept_level_ttl_bars —
повторный свип того же уровня не должен re-enter.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storage.database import db, Base, SweptLevel


@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/test_is_swept.db"
    db._engine = create_async_engine(db_url, echo=False)
    db._session_factory = sessionmaker(
        db._engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await db._engine.dispose()


class TestMarkAndCheck:
    @pytest.mark.asyncio
    async def test_mark_then_check_true(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is True

    @pytest.mark.asyncio
    async def test_unmarked_level_false(self, setup_db):
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is False

    @pytest.mark.asyncio
    async def test_direction_mismatch_false(self, setup_db):
        # bullish swept level must not block a bearish sweep of same price
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bearish", 0.15) is False

    @pytest.mark.asyncio
    async def test_symbol_mismatch_false(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        assert await db.is_level_swept("ETH/USDT", "4h", 65000.0, "bullish", 0.15) is False

    @pytest.mark.asyncio
    async def test_timeframe_mismatch_false(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        assert await db.is_level_swept("BTC/USDT", "1h", 65000.0, "bullish", 0.15) is False

    @pytest.mark.asyncio
    async def test_tolerance_band_match(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        # 65050 is within 0.15% of 65000 (65000*0.0015 = 97.5)
        assert await db.is_level_swept("BTC/USDT", "4h", 65050.0, "bullish", 0.15) is True

    @pytest.mark.asyncio
    async def test_outside_tolerance_false(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        # 66000 is ~1.5% away — outside 0.15% band
        assert await db.is_level_swept("BTC/USDT", "4h", 66000.0, "bullish", 0.15) is False


class TestTTLExpiry:
    @pytest.mark.asyncio
    async def test_expired_level_false(self, setup_db):
        # ttl_minutes=0 → expires_at == now → not > now → expired
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=0)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is False

    @pytest.mark.asyncio
    async def test_negative_ttl_false(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=-5)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is False

    @pytest.mark.asyncio
    async def test_long_ttl_true(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=100000)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is True


class TestCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_removes_expired(self, setup_db):
        from storage.database import SweptLevel
        # one expired, one live
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=-10)
        await db.mark_level_swept("BTC/USDT", "4h", 66000.0, "bullish", ttl_minutes=1000)
        deleted = await db.cleanup_expired_swept()
        assert deleted == 1
        # expired one gone, live one remains
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is False
        assert await db.is_level_swept("BTC/USDT", "4h", 66000.0, "bullish", 0.15) is True

    @pytest.mark.asyncio
    async def test_cleanup_nothing_to_delete(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        deleted = await db.cleanup_expired_swept()
        assert deleted == 0


class TestMultipleLevels:
    @pytest.mark.asyncio
    async def test_multiple_levels_independent(self, setup_db):
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        await db.mark_level_swept("BTC/USDT", "4h", 60000.0, "bullish", ttl_minutes=1000)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is True
        assert await db.is_level_swept("BTC/USDT", "4h", 60000.0, "bullish", 0.15) is True
        # a third, unmarked level is not blocked
        assert await db.is_level_swept("BTC/USDT", "4h", 62000.0, "bullish", 0.15) is False

    @pytest.mark.asyncio
    async def test_repeated_marks_accumulate(self, setup_db):
        # marking same level twice is fine — still blocked
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        await db.mark_level_swept("BTC/USDT", "4h", 65000.0, "bullish", ttl_minutes=1000)
        assert await db.is_level_swept("BTC/USDT", "4h", 65000.0, "bullish", 0.15) is True
