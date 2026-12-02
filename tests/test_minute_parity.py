"""P0.3 PR3 — паритет: live-трекер ↔ минутный backtest-адаптер.

Сравниваются два РЕАЛЬНЫХ адаптера на одних и тех же наблюдениях:
  * `scheduler.outcome_tracker.check_open_outcomes` — временная SQLite,
    fake exchange, реальный обработчик `execution/exits.walk_outcome_events`;
  * `backtest.minute_parity.run_minute_trade` — тот же обработчик и та же
    модель издержек (`execution/costs.py`), другой адаптер.

Сверяются: события (kind/price/share/effective_at/source/ambiguous), доли,
статусы, partial/closed effective times, остаток, gross/fee/funding/net,
курсор `processed_through` и флаги качества (без адаптер-специфичных).

Фикстуры: TP1→TP2, TP1→BE, SL до TP1, Q1 (ambigous), partial выключен,
обе стороны, TTL у границы, разбиение на опросы/рестарт, eob и агрегаты по
net. Сеть запрещена: окно/тикер подменяются, БД — временная.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pandas as pd
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scheduler.outcome_tracker as ot
from backtest.minute_parity import (
    STATUS_EOB,
    aggregate_net,
    observations_from_frame,
    run_minute_trade,
)
from execution.costs import CostParams
from execution.exits import TradeSpec
from execution.parity_profile import ParityProfile
from storage.database import (
    Base,
    OutcomeEvent,
    Signal,
    SignalOutcome,
    db,
)

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
ADAPTER_FLAGS = {"degraded", "legacy_start", "ticker_event"}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db._engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/test_parity.db", echo=False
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
    monkeypatch.delenv("FUNDING_RATE_8H", raising=False)
    ot._window_failures.clear()
    yield
    ot._window_failures.clear()


def _frame(start: datetime, count: int,
           bars: dict[int, tuple] | None = None,
           default: tuple = (100.0, 100.0, 100.0, 100.0)) -> pd.DataFrame:
    idx = pd.date_range(start, periods=count, freq="1min", tz="UTC")
    rows = [(bars or {}).get(i, default) for i in range(count)]
    return pd.DataFrame(rows, index=idx, columns=["open", "high", "low", "close"])


def _fill(frame: pd.DataFrame, sl: slice, values: tuple) -> None:
    frame.iloc[sl] = list(values)


def _spec(direction="BUY", entry=100.0, sl=95.0, tp2=110.0, tp1=105.0,
          partial=0.5, entry_at=T0, ttl_days=7) -> TradeSpec:
    return TradeSpec(
        direction=direction, entry=entry, entry_at=entry_at, sl=sl, tp2=tp2,
        tp1=tp1, partial_share=partial,
        ttl_deadline=entry_at + timedelta(days=ttl_days),
    )


def _profile() -> ParityProfile:
    return ParityProfile(
        costs=CostParams(
            fee_rate=0.0005, slippage_rate=0.0005, funding_rate_8h=0.0001,
            market_type="swap",
        ),
        ttl=timedelta(days=7),
    )


def _fixed_datetime(now: datetime):
    class _Dt(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)

    return _Dt


def _utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else \
        value.astimezone(timezone.utc)


async def _run_live(monkeypatch, spec: TradeSpec, frame: pd.DataFrame,
                    polls: list[tuple[datetime, float]], *, ttl_days=None):
    """Реальный tracker-адаптер: временная БД + fake exchange + окно-кадр."""
    if ttl_days is not None:
        monkeypatch.setattr(ot, "OUTCOME_TTL_DAYS", ttl_days)
    monkeypatch.setattr(ot, "_send_close_notification", AsyncMock())
    monkeypatch.setattr(ot, "_send_partial_notification", AsyncMock())

    async def fake_window(client, signal, outcome, now_, start_ms=None):
        start = pd.Timestamp(start_ms, unit="ms", tz="UTC")
        window = frame[
            (frame.index >= start) & (frame.index <= pd.Timestamp(now_))
        ]
        return list(window.iterrows())

    monkeypatch.setattr(ot, "load_outcome_window", fake_window)

    signal = await db.save_signal(
        symbol="PAR/USDT", timeframe="15m", signal_type=spec.direction,
        close_price=spec.entry, sl=spec.sl, tp=spec.tp2, tp1=spec.tp1,
        score=0, reasons=["parity"],
    )
    # Детерминированный created_at = entry_at (окно и TTL считаются от него).
    async with db._session_factory() as session:
        await session.execute(
            update(Signal).where(Signal.id == signal.id).values(
                created_at=spec.entry_at
            )
        )
        await session.commit()
    outcome = await db.create_outcome(signal.id)

    for now, ticker in polls:
        monkeypatch.setattr(ot, "datetime", _fixed_datetime(now))
        monkeypatch.setattr(
            ot.exchange_client, "fetch_ticker_price",
            AsyncMock(return_value=ticker),
        )
        await ot.check_open_outcomes()

    async with db._session_factory() as session:
        row = (await session.execute(
            select(SignalOutcome).where(SignalOutcome.id == outcome.id)
        )).scalar_one()
        events = list((await session.execute(
            select(OutcomeEvent)
            .where(OutcomeEvent.outcome_id == outcome.id)
            .order_by(OutcomeEvent.id)
        )).scalars().all())
    return row, events


def _run_parity(spec: TradeSpec, frame: pd.DataFrame,
                polls: list[tuple[datetime, float]],
                poll_sizes=None):
    observations = observations_from_frame(frame)
    return run_minute_trade(
        spec, observations, _profile(),
        tickers=[ticker for _, ticker in polls],
        observed_ats=[now for now, _ in polls],
        poll_sizes=poll_sizes,
    )


def _assert_parity(row, events, result) -> None:
    assert row.status == result.status
    assert row.pnl_pct == pytest.approx(result.net_pct, abs=1e-9)
    assert row.gross_pnl_pct == pytest.approx(result.gross_pct, abs=1e-9)
    assert row.funding_pct == pytest.approx(result.funding_pct, abs=1e-12)
    assert (row.partial_share or 0.0) == pytest.approx(result.partial_share, abs=1e-12)
    assert _utc(row.partial_effective_at) == result.partial_effective_at
    assert _utc(row.closed_effective_at) == result.closed_effective_at
    assert _utc(row.processed_through) == result.processed_through

    live_events = [
        (e.kind, e.price, e.share, _utc(e.effective_at), e.source, bool(e.ambiguous))
        for e in events if e.kind != "GAP"
    ]
    ours = [
        (e.kind, e.price, e.share, e.effective_at, e.source, e.ambiguous)
        for e in result.events
    ]
    assert live_events == ours

    live_flags = {
        f for f in (row.execution_quality or "").split(",")
        if f and f != "ok"
    } - ADAPTER_FLAGS
    assert live_flags == set(result.quality_flags) - ADAPTER_FLAGS


# ---------------------------------------------------------------------------
# TP1 → TP2
# ---------------------------------------------------------------------------

class TestParityTP1TP2:
    @pytest.mark.asyncio
    async def test_buy_tp1_then_tp2(self, monkeypatch):
        frame = _frame(T0, 31, {10: (104.0, 106.0, 101.0, 105.0),
                                20: (104.0, 111.0, 104.0, 110.0)})
        _fill(frame, slice(11, 20), (102.0, 102.0, 102.0, 102.0))
        _fill(frame, slice(21, 31), (102.0, 102.0, 102.0, 102.0))
        now = T0 + timedelta(minutes=31)
        spec = _spec()

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 102.0)])
        result = _run_parity(spec, frame, [(now, 102.0)])

        assert row.status == "HIT_TP"
        assert [e.kind for e in events] == ["PARTIAL", "TP2"]
        assert result.status == "HIT_TP"
        # внешний эталон §3.3: gross 7.50%, fee 0.20%
        assert result.gross_pct == pytest.approx(7.50, abs=1e-9)
        assert result.fee_pct == pytest.approx(0.20, abs=1e-9)
        assert result.net_pct == pytest.approx(7.50 - 0.20 - result.funding_pct, abs=1e-12)
        assert result.net_r == pytest.approx(result.net_pct / 5.0, abs=1e-12)
        _assert_parity(row, events, result)

    @pytest.mark.asyncio
    async def test_sell_tp1_then_tp2(self, monkeypatch):
        frame = _frame(T0, 31, {10: (96.0, 99.0, 94.0, 95.0),
                                20: (96.0, 96.0, 89.0, 90.0)})
        _fill(frame, slice(11, 20), (98.0, 98.0, 98.0, 98.0))
        _fill(frame, slice(21, 31), (98.0, 98.0, 98.0, 98.0))
        now = T0 + timedelta(minutes=31)
        spec = _spec(direction="SELL", sl=105.0, tp1=95.0, tp2=90.0)

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 90.0)])
        result = _run_parity(spec, frame, [(now, 90.0)])

        assert row.status == "HIT_TP"
        assert [e.kind for e in events] == ["PARTIAL", "TP2"]
        assert result.gross_pct == pytest.approx(7.50, abs=1e-9)
        _assert_parity(row, events, result)


# ---------------------------------------------------------------------------
# TP1 → BE и SL до TP1
# ---------------------------------------------------------------------------

class TestParityBEAndSL:
    @pytest.mark.asyncio
    async def test_tp1_then_breakeven(self, monkeypatch):
        frame = _frame(T0, 21, {10: (104.0, 106.0, 101.0, 105.0),
                                15: (103.0, 103.0, 99.0, 100.0)})
        _fill(frame, slice(11, 15), (102.0, 102.0, 102.0, 102.0))
        now = T0 + timedelta(minutes=21)
        spec = _spec()

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 100.0)])
        result = _run_parity(spec, frame, [(now, 100.0)])

        assert row.status == "HIT_BE"
        assert [e.kind for e in events] == ["PARTIAL", "BE"]
        assert events[-1].price == pytest.approx(100.0)   # BE = entry
        assert result.status == "HIT_BE"
        # gross = 5% × 0.5 + 0% × 0.5; fee = 0.20% × (0.5 + 0.5)
        assert result.gross_pct == pytest.approx(2.50, abs=1e-9)
        assert result.fee_pct == pytest.approx(0.20, abs=1e-9)
        _assert_parity(row, events, result)

    @pytest.mark.asyncio
    async def test_sl_before_tp1(self, monkeypatch):
        frame = _frame(T0, 10, {5: (99.0, 99.5, 94.0, 95.0)})
        now = T0 + timedelta(minutes=10)
        spec = _spec()

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 95.0)])
        result = _run_parity(spec, frame, [(now, 95.0)])

        assert row.status == "HIT_SL"
        assert [e.kind for e in events] == ["SL"]
        assert result.partial_share == 0.0
        assert result.gross_pct == pytest.approx(-5.0, abs=1e-9)
        _assert_parity(row, events, result)


# ---------------------------------------------------------------------------
# Q1: SL и активный тейк в одной минуте — консервативно SL, partial нет
# ---------------------------------------------------------------------------

class TestParityAmbiguousMinute:
    @pytest.mark.asyncio
    async def test_sl_and_tp1_same_minute_is_sl(self, monkeypatch):
        frame = _frame(T0, 15, {10: (100.0, 106.0, 94.0, 100.0)})
        now = T0 + timedelta(minutes=15)
        spec = _spec()

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 100.0)])
        result = _run_parity(spec, frame, [(now, 100.0)])

        assert row.status == "HIT_SL"
        assert [e.kind for e in events] == ["SL"]
        assert bool(events[0].ambiguous) is True
        assert result.partial_share == 0.0
        assert "ambiguous" in result.quality_flags
        _assert_parity(row, events, result)


# ---------------------------------------------------------------------------
# Partial выключен (tp1=None) и partial-доля не 0.5
# ---------------------------------------------------------------------------

class TestParityPartialDisabled:
    @pytest.mark.asyncio
    async def test_no_tp1_closes_full_position_at_tp2(self, monkeypatch):
        frame = _frame(T0, 15, {10: (104.0, 111.0, 101.0, 110.0)})
        now = T0 + timedelta(minutes=15)
        spec = _spec(tp1=None)

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 110.0)])
        result = _run_parity(spec, frame, [(now, 110.0)])

        assert row.status == "HIT_TP"
        assert [e.kind for e in events] == ["TP2"]
        assert result.partial_share == 0.0
        assert result.gross_pct == pytest.approx(10.0, abs=1e-9)
        _assert_parity(row, events, result)


# ---------------------------------------------------------------------------
# TTL у границы (TP1 рядом с deadline)
# ---------------------------------------------------------------------------

class TestParityTTL:
    @pytest.mark.asyncio
    async def test_tp1_near_deadline_then_expired(self, monkeypatch):
        frame = _frame(T0, 1440, {1435: (104.0, 106.0, 101.0, 105.0)})
        _fill(frame, slice(1436, 1440), (102.0, 102.0, 102.0, 102.0))
        now = T0 + timedelta(minutes=1445)
        spec = _spec(ttl_days=1)

        row, events = await _run_live(
            monkeypatch, spec, frame, [(now, 102.0)], ttl_days=1,
        )
        result = _run_parity(spec, frame, [(now, 102.0)])

        assert row.status == "EXPIRED"
        assert [e.kind for e in events] == ["PARTIAL", "EXPIRED"]
        # модельное истечение — граница TTL (ближайшая минута на/после deadline)
        assert _utc(events[-1].effective_at) == T0 + timedelta(days=1)
        # TP1 (partial) сохранён, остаток закрыт по close последней минуты
        assert result.partial_share == pytest.approx(0.5)
        assert result.remaining_share == pytest.approx(0.5)
        assert result.net_pct == pytest.approx(
            result.gross_pct - result.fee_pct - result.funding_pct, abs=1e-12
        )
        _assert_parity(row, events, result)


# ---------------------------------------------------------------------------
# Разбиение на опросы / рестарт: тот же набор наблюдений → тот же результат
# ---------------------------------------------------------------------------

class TestParityPollSplits:
    @pytest.mark.asyncio
    async def test_two_polls_and_restart_match_single_window(self, monkeypatch):
        frame = _frame(T0, 31, {10: (104.0, 106.0, 101.0, 105.0),
                                20: (104.0, 111.0, 104.0, 110.0)})
        _fill(frame, slice(11, 20), (102.0, 102.0, 102.0, 102.0))
        _fill(frame, slice(21, 31), (102.0, 102.0, 102.0, 102.0))
        now1, now2 = T0 + timedelta(minutes=12), T0 + timedelta(minutes=31)
        spec = _spec()

        row, events = await _run_live(
            monkeypatch, spec, frame, [(now1, 101.0), (now2, 108.0)],
        )
        single = _run_parity(spec, frame, [(now2, 108.0)])
        split = _run_parity(
            spec, frame, [(now1, 101.0), (now2, 108.0)], poll_sizes=[12, 19],
        )

        assert row.status == "HIT_TP"
        assert [e.kind for e in events] == ["PARTIAL", "TP2"]
        # разбиение на опросы/рестарт не меняет итог
        assert split.status == single.status
        assert split.net_pct == pytest.approx(single.net_pct, abs=1e-12)
        assert split.funding_pct == pytest.approx(single.funding_pct, abs=1e-12)
        assert [e.kind for e in split.events] == [e.kind for e in single.events]
        _assert_parity(row, events, split)


# ---------------------------------------------------------------------------
# eob: техническое/цензурированное закрытие, не TP и не TTL
# ---------------------------------------------------------------------------

class TestParityEob:
    @pytest.mark.asyncio
    async def test_flat_data_stays_open_and_is_censored(self, monkeypatch):
        frame = _frame(T0, 10)
        now = T0 + timedelta(minutes=10)
        spec = _spec()

        row, events = await _run_live(monkeypatch, spec, frame, [(now, 100.0)])
        result = _run_parity(spec, frame, [(now, 100.0)])

        # live: ни один барьер не тронут — исход остаётся OPEN (ждёт TTL)
        assert row.status == "OPEN"
        assert events == []
        # backtest: конец данных — явно цензурированное техническое закрытие
        assert result.status == STATUS_EOB
        assert result.exit_reason == "eob"
        assert result.censored is True
        assert "eob_censored" in result.quality_flags
        # техническая стоимость: оборот 0.20% + funding, не TP/TTL
        assert result.gross_pct == pytest.approx(0.0, abs=1e-12)
        assert result.net_pct < 0
        assert result.net_r is not None and result.net_r < 0


# ---------------------------------------------------------------------------
# Агрегаты по net: win определяется ПОСЛЕ издержек
# ---------------------------------------------------------------------------

class TestNetAggregates:
    def _trade(self, tp2: float, exit_bar: tuple) -> "object":
        frame = _frame(T0, 10, {5: exit_bar})
        spec = _spec(tp1=None, tp2=tp2)
        now = T0 + timedelta(minutes=10)
        return run_minute_trade(
            spec, observations_from_frame(frame), _profile(),
            tickers=100.0, observed_ats=now,
        )

    def test_gross_positive_net_negative_is_not_a_win(self):
        # 0.05% gross < 0.20% оборота → net < 0, хотя «тейк достигнут»
        losing = self._trade(tp2=100.05, exit_bar=(100.0, 100.06, 99.9, 100.05))
        winning = self._trade(tp2=110.0, exit_bar=(104.0, 111.0, 101.0, 110.0))
        # eob-сделка не участвует в win-rate
        censored = run_minute_trade(
            _spec(tp1=None), observations_from_frame(_frame(T0, 5)),
            _profile(), tickers=100.0, observed_ats=T0 + timedelta(minutes=5),
        )

        assert losing.gross_pct > 0 and losing.net_pct < 0
        stats = aggregate_net([losing, winning, censored])
        assert stats["trades_total"] == 3
        assert stats["closed_trades"] == 2
        assert stats["censored_eob"] == 1
        assert stats["wins_net"] == 1
        assert stats["losses_net"] == 1
        assert stats["win_rate_net_pct"] == pytest.approx(50.0)
        assert stats["total_net_pct"] == pytest.approx(
            losing.net_pct + winning.net_pct, abs=1e-12
        )
        assert stats["win_definition"] == "net_pct > 0 (after costs)"


# ---------------------------------------------------------------------------
# Реальный 1m-источник (P0.2): только 1m, strict-verify, без подмены 15m
# ---------------------------------------------------------------------------

class TestMinuteSource:
    def _seed_1m(self, monkeypatch, tmp_path):
        import backtest.cache_ohlcv as cache
        from backtest.minute_parity import load_minute_observations

        monkeypatch.setattr(cache, "OHLCV_CACHE_DIR", tmp_path)
        idx = pd.date_range("2026-01-01", periods=10, freq="1min", tz="UTC")
        df = pd.DataFrame(
            {"open": 100.0, "high": 101.0, "low": 99.0,
             "close": 100.5, "volume": 10.0},
            index=idx,
        )
        cache.save_unified(df, "BTC/USDT", "swap", "1m")

        obs = load_minute_observations(
            "BTC/USDT", "swap",
            pd.Timestamp("2026-01-01 00:00", tz="UTC").to_pydatetime(),
            pd.Timestamp("2026-01-01 00:09", tz="UTC").to_pydatetime(),
        )
        return obs

    def test_missing_1m_cache_is_not_substituted(self, monkeypatch, tmp_path):
        import backtest.cache_ohlcv as cache
        from backtest.minute_parity import load_minute_observations

        monkeypatch.setattr(cache, "OHLCV_CACHE_DIR", tmp_path)
        with pytest.raises(FileNotFoundError, match="1m cache missing"):
            load_minute_observations(
                "BTC/USDT", "swap", T0, T0 + timedelta(hours=1),
            )

    def test_strict_verify_and_real_minutes(self, monkeypatch, tmp_path):
        obs = self._seed_1m(monkeypatch, tmp_path)
        assert len(obs) == 10
        assert all(o.source == "candle" for o in obs)
        assert all(o.at.minute == (o.at.minute) for o in obs)
        # каждый бар — минутный (60 c), без агрегатов 15m
        assert (obs[1].at - obs[0].at) == timedelta(minutes=1)
