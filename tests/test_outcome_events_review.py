"""
tests/test_outcome_events_review.py — регрессии P0.1 по итогам ревью
Astra (P0_1_Review_v1.0.md, замечания R1–R5).

- R1 — production-путь `save_signal_with_risk` инициализирует курсор; всё
  состояние (checked_at/курсор/события/качество) сохраняется ОДНОЙ
  транзакцией: сбой до применения пачки не меняет БД, повторный проход
  обрабатывает все минуты от исходного курсора.
- R2 — open свечи применяется первой точкой с известным временем: TP/SL на
  открытии не заменяются последующими high/low; PARTIAL на open без ложного
  ambiguous; effective_at открытой точки отделён от закрытия минуты.
- R3 — конкурентный допуск на уровне БД (условный UPDATE + rowcount):
  две разные пачки → ровно одна; устаревший проход не откатывает курсор.
- R4 — одна effective TTL boundary (ceil(deadline)) для адаптера и walker:
  интервал «между сроком и минутной границей» не даёт преждевременный
  degraded-EXPIRED, на границе сначала барьеры бара, затем TTL.
- R5 — строгая валидация входа до выпуска событий: обратный
  порядок/дубликаты свечей, невыровненные метки, доля вне (0;1), тикер вне
  [entry_at, observed_at], неизвестная фаза → ValueError, БД не меняется.

Сеть запрещена: биржа/окно/уведомления подменяются, БД — временные в tmp_path.
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storage.database import db, Base, Signal, SignalOutcome, OutcomeEvent
from execution.exits import (
    Observation,
    OutcomeState,
    WalkPolicy,
    ceil_to_minute,
    walk_outcome_events,
)
import scheduler.outcome_tracker as tracker_mod
from scheduler.outcome_tracker import (
    WINDOW_FAILURE_LIMIT,
    _symbol_cooldown_until,
    _symbol_fail_count,
    _window_failures,
    _state_from_outcome,
    check_open_outcomes,
)

T0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)


# ─────────────────────────────────────────────────────────────────────────────
# Хелперы (геометрия и фикстуры — как в test_outcome_events.py)
# ─────────────────────────────────────────────────────────────────────────────

def buy_spec(entry_at=None, tp1=105.0, share=0.5, ttl=None, entry=100.0,
             sl=95.0, tp2=110.0):
    from execution.exits import TradeSpec
    return TradeSpec(
        direction="BUY", entry=entry,
        entry_at=entry_at if entry_at is not None else T0,
        sl=sl, tp2=tp2, tp1=tp1, partial_share=share, ttl_deadline=ttl,
    )


def sell_spec(entry_at=None, tp1=95.0, share=0.5, ttl=None, entry=100.0,
              sl=105.0, tp2=90.0):
    from execution.exits import TradeSpec
    return TradeSpec(
        direction="SELL", entry=entry,
        entry_at=entry_at if entry_at is not None else T0,
        sl=sl, tp2=tp2, tp1=tp1, partial_share=share, ttl_deadline=ttl,
    )


def candle(minute, o, h, l, c, at=None):
    opened = at if at is not None else T0 + minute * M
    return Observation.candle(opened, o, h, l, c)


def quiet(minute):
    """Без касаний для BUY в любой фазе (для SELL — только в OPEN)."""
    return candle(minute, 101.0, 102.0, 100.5, 101.5)


def walk(spec, observations, state=None, observed_at=None, **policy_kwargs):
    return walk_outcome_events(
        spec,
        state if state is not None else OutcomeState(),
        observations,
        WalkPolicy(observed_at=observed_at or (T0 + 30 * M), **policy_kwargs),
    )


def aware(value):
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/test_review_events.db"
    db._engine = create_async_engine(db_url, echo=False)
    db._session_factory = sessionmaker(
        db._engine, class_=AsyncSession, expire_on_commit=False
    )
    async with db._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await db._engine.dispose()


@pytest.fixture(autouse=True)
def reset_tracker_state():
    _window_failures.clear()
    _symbol_fail_count.clear()
    _symbol_cooldown_until.clear()
    yield
    _window_failures.clear()
    _symbol_fail_count.clear()
    _symbol_cooldown_until.clear()


@pytest.fixture(autouse=True)
def no_network():
    """Сеть и уведомления запрещены; тесты подменяют их точечно."""
    with patch(
        "scheduler.outcome_tracker.load_outcome_window",
        new_callable=AsyncMock,
        side_effect=AssertionError("network forbidden: load_outcome_window"),
    ), patch(
        "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
        new_callable=AsyncMock,
        side_effect=AssertionError("network forbidden: fetch_ticker_price"),
    ), patch(
        "scheduler.outcome_tracker._send_close_notification",
        new_callable=AsyncMock,
    ), patch(
        "scheduler.outcome_tracker._send_partial_notification",
        new_callable=AsyncMock,
    ):
        yield


async def make_signal(direction="BUY", entry=100.0, sl=95.0, tp=110.0,
                      tp1=105.0, created=None, symbol="BTC/USDT"):
    if created is None:
        created = (datetime.now(timezone.utc) - timedelta(minutes=30)
                   ).replace(second=0, microsecond=0)
    sig = await db.save_signal(
        symbol=symbol, timeframe="1m", signal_type=direction,
        close_price=entry, sl=sl, tp=tp, tp1=tp1,
        score=5, reasons=["t"], entry_candle_open=created,
    )
    async with db._session_factory() as session:
        row = (await session.execute(
            select(Signal).where(Signal.id == sig.id)
        )).scalar_one()
        row.created_at = created
        await session.commit()
    outcome = await db.create_outcome(sig.id)
    return sig, outcome, created


async def reload_outcome(outcome_id):
    async with db._session_factory() as session:
        return (await session.execute(
            select(SignalOutcome).where(SignalOutcome.id == outcome_id)
        )).scalar_one()


async def journal(outcome_id):
    async with db._session_factory() as session:
        rows = (await session.execute(
            select(OutcomeEvent)
            .where(OutcomeEvent.outcome_id == outcome_id)
            .order_by(OutcomeEvent.id)
        )).scalars().all()
        return list(rows)


def bar_tuple(minute_offset, o, h, l, c, base=None):
    base = base if base is not None else T0
    return (base + minute_offset * M,
            {"open": o, "high": h, "low": l, "close": c})


def partial_row(event_key, at):
    return {
        "event_key": event_key,
        "kind": "PARTIAL",
        "price": 105.0,
        "share": 0.5,
        "source": "ticker",
        "bar_open": None,
        "bar_close": None,
        "effective_at": at,
        "observed_at": at,
        "ambiguous": False,
        "reason": "probe",
    }


# ─────────────────────────────────────────────────────────────────────────────
# R1: production-создание + сбой до пачки не теряет минуты
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewR1CursorAndAtomicFallback:
    @pytest.mark.asyncio
    async def test_save_signal_with_risk_initializes_cursor(self):
        """R1: рабочий путь создания задаёт начальный курсор (не NULL)."""
        created = (datetime.now(timezone.utc) - timedelta(minutes=30)
                   ).replace(second=20, microsecond=0)
        sig, error = await db.save_signal_with_risk(
            risk_pct=0.5, symbol="BTC/USDT", timeframe="1m",
            signal_type="BUY", close_price=100.0, sl=95.0, tp=110.0,
            tp1=105.0, score=5, reasons=["t"], created_at=created,
        )
        assert error is None

        async with db._session_factory() as session:
            outcome = (await session.execute(
                select(SignalOutcome).where(SignalOutcome.signal_id == sig.id)
            )).scalar_one()

        expected = created.replace(second=0, microsecond=0) + M
        assert aware(outcome.processed_through) == expected
        assert outcome.processed_through is not None

        state, legacy = _state_from_outcome(outcome, created)
        assert legacy is False                     # не legacy-инициализация
        assert aware(state.processed_through) == expected

    @pytest.mark.asyncio
    async def test_crash_before_batch_keeps_state_then_full_replay(self):
        """R1: сбой ДО записи пачки не меняет сохранённое состояние, а
        повторный проход обрабатывает все минуты от исходного курсора.

        Сценарий ревью: создание через save_signal_with_risk → отказ окна
        (fallback) → исключение до применения пачки → новый проход.
        """
        created = (datetime.now(timezone.utc) - timedelta(minutes=30)
                   ).replace(second=20, microsecond=0)
        sig, error = await db.save_signal_with_risk(
            risk_pct=0.5, symbol="ETH/USDT", timeframe="1m",
            signal_type="BUY", close_price=100.0, sl=95.0, tp=110.0,
            tp1=105.0, score=5, reasons=["t"], created_at=created,
        )
        assert error is None
        async with db._session_factory() as session:
            outcome = (await session.execute(
                select(SignalOutcome).where(SignalOutcome.signal_id == sig.id)
            )).scalar_one()
        expected_cursor = created.replace(second=0, microsecond=0) + M
        assert aware(outcome.processed_through) == expected_cursor
        checked_before = aware(outcome.checked_at)
        assert checked_before is not None

        # Достигнут лимит отказов окна → ticker-only fallback, но пачка
        # падает ДО коммита (сбой процесса между расчётом и записью).
        _window_failures[outcome.id] = WINDOW_FAILURE_LIMIT - 1
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock,
            side_effect=ValueError("outcome history unavailable"),
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=101.0,
        ), patch.object(
            db, "apply_outcome_events",
            new=AsyncMock(side_effect=RuntimeError("crash before batch commit")),
        ):
            with pytest.raises(RuntimeError, match="crash before batch"):
                await check_open_outcomes()

        after = await reload_outcome(outcome.id)
        assert after.status == "OPEN"
        # Ни checked_at, ни курсор не сдвинулись отдельным коммитом (R1).
        assert aware(after.checked_at) == checked_before
        assert aware(after.processed_through) == expected_cursor
        assert await journal(outcome.id) == []

        # Повторный проход после «рестарта»: все минуты от исходного курсора.
        window = [
            bar_tuple(0, 101.0, 102.0, 100.5, 101.5, expected_cursor),
            bar_tuple(1, 100.5, 105.2, 100.4, 105.0, expected_cursor),
            bar_tuple(2, 101.0, 102.0, 100.5, 101.5, expected_cursor),
            bar_tuple(3, 101.0, 102.0, 100.5, 101.5, expected_cursor),
        ]
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"               # PARTIAL не закрывает позицию
        assert row.partial_at is not None
        assert aware(row.processed_through) == expected_cursor + 4 * M
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["PARTIAL"]   # без GAP и двойных ног
        flags = set((row.execution_quality or "").split(","))
        assert "legacy_start" not in flags        # курсор был задан при создании
        assert aware(row.checked_at) > checked_before


# ─────────────────────────────────────────────────────────────────────────────
# R2: open свечи — первая точка с известным порядком
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewR2OpenPoint:
    def test_buy_open_above_full_tp_is_tp2_not_later_sl(self):
        """BUY без частичного выхода: O=111 уже даёт TP2, L=94 не отменяет."""
        result = walk(buy_spec(tp1=None),
                      [candle(0, 111.0, 112.0, 94.0, 98.0)])
        assert [e.kind for e in result.events] == ["TP2"]
        ev = result.events[0]
        assert ev.ambiguous is False
        assert ev.effective_at == T0              # момент открытия, не close
        assert result.new_state.phase == "CLOSED"
        assert result.processed_through == T0 + 1 * M

    def test_sell_open_below_full_tp_is_tp2_not_later_sl(self):
        """SELL-зеркало: O=88 уже даёт TP2, H=106 (зона SL) не применяется."""
        result = walk(sell_spec(tp1=None),
                      [candle(0, 88.0, 106.0, 87.0, 96.0)])
        assert [e.kind for e in result.events] == ["TP2"]
        assert result.events[0].ambiguous is False
        assert result.events[0].effective_at == T0

    def test_buy_after_partial_open_above_tp2_is_tp2_not_be(self):
        """AFTER_PARTIAL: O=111 → TP2, последующий L=94 не даёт BE."""
        state = OutcomeState(phase="AFTER_PARTIAL", processed_through=T0)
        result = walk(buy_spec(), [candle(0, 111.0, 112.0, 94.0, 98.0)],
                      state=state)
        assert [e.kind for e in result.events] == ["TP2"]
        assert result.events[0].ambiguous is False
        assert result.events[0].effective_at == T0

    def test_sell_after_partial_open_below_tp2_is_tp2_not_be(self):
        """AFTER_PARTIAL SELL-зеркало: O=88 → TP2, H=106 не даёт BE."""
        state = OutcomeState(phase="AFTER_PARTIAL", processed_through=T0)
        result = walk(sell_spec(), [candle(0, 88.0, 106.0, 87.0, 96.0)],
                      state=state)
        assert [e.kind for e in result.events] == ["TP2"]
        assert result.events[0].ambiguous is False
        assert result.events[0].effective_at == T0

    def test_buy_sl_on_open_not_overwritten_by_later_tp_touch(self):
        """SL на open — по известной точке, а не консервативный ambiguous."""
        result = walk(buy_spec(), [candle(0, 94.0, 106.0, 94.0, 95.0)])
        assert [e.kind for e in result.events] == ["SL"]
        assert result.events[0].ambiguous is False
        assert result.events[0].effective_at == T0

    def test_buy_partial_at_open_then_be_unambiguous(self):
        """PARTIAL на open: сама фиксация не ambiguous из-за смены состояния,
        последующий BE доказан порядком (open раньше остатка бара)."""
        result = walk(buy_spec(), [candle(0, 105.0, 106.0, 100.0, 102.0)])
        assert [e.kind for e in result.events] == ["PARTIAL", "BE"]
        partial, be = result.events
        assert partial.ambiguous is False
        assert partial.effective_at == T0             # известная точка открытия
        assert partial.reason == "barrier_open"
        assert be.ambiguous is False                 # порядок первой точки доказан
        assert be.effective_at == T0 + 1 * M         # неизвестное касание минуты
        assert partial.effective_at < be.effective_at

    def test_buy_partial_at_open_be_and_tp2_both_stay_conservative(self):
        """Порядок внутри ОСТАТКА бара после open-PARTIAL всё ещё неизвестен."""
        result = walk(buy_spec(), [candle(0, 105.0, 111.0, 100.0, 102.0)])
        assert [e.kind for e in result.events] == ["PARTIAL", "BE"]
        assert result.events[1].ambiguous is True

    def test_sell_partial_at_open_then_be_unambiguous(self):
        """SELL-зеркало PARTIAL на open: O=95 (==TP1), H=100 (BE)."""
        result = walk(sell_spec(), [candle(0, 95.0, 100.0, 94.0, 96.0)])
        assert [e.kind for e in result.events] == ["PARTIAL", "BE"]
        partial, be = result.events
        assert partial.ambiguous is False
        assert partial.effective_at == T0
        assert be.ambiguous is False
        assert be.effective_at == T0 + 1 * M
        assert be.price == 100.0

    def test_state_after_open_partial_continues_into_next_minute(self):
        """Остаток позиции после PARTIAL на open продолжается со следующей
        минуты: TP2 в следующей свече закрывает сделку."""
        result = walk(buy_spec(), [
            candle(0, 105.0, 106.0, 101.0, 102.0),
            candle(1, 106.0, 111.0, 105.0, 110.0),
        ])
        assert [e.kind for e in result.events] == ["PARTIAL", "TP2"]
        assert result.events[1].ambiguous is False
        assert result.events[1].effective_at == T0 + 2 * M
        assert result.new_state.phase == "CLOSED"


# ─────────────────────────────────────────────────────────────────────────────
# R3: конкурентный допуск на уровне БД
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewR3Concurrency:
    @pytest.mark.asyncio
    async def test_concurrent_different_keys_apply_once(self):
        """Две разные пачки с синхронизированным чтением старого состояния:
        применяется ровно одна, вторая получает отказ."""
        _, outcome, _ = await make_signal()
        # Времена пачек — от КУРСОРА исхода: значения до него некорректны
        # (позиция уже обработана), read-check/CAS обязаны их отклонить.
        base = aware(outcome.processed_through)
        cursor = outcome.processed_through
        arrived = 0
        rendezvous = asyncio.Event()

        class SynchronizedRead(AsyncSession):
            async def execute(self, statement, *args, **kwargs):
                nonlocal arrived
                result = await super().execute(statement, *args, **kwargs)
                if getattr(statement, "is_select", False):
                    arrived += 1
                    if arrived == 2:
                        rendezvous.set()
                    await rendezvous.wait()
                return result

        factory = sessionmaker(db._engine, class_=SynchronizedRead,
                               expire_on_commit=False)
        original = db._session_factory
        db._session_factory = factory

        def batch(i):
            at = base + i * M
            return db.apply_outcome_events(
                outcome.id,
                [partial_row(f"{outcome.id}:PARTIAL:ticker:{i}:0", at)],
                {
                    "checked_at": at, "partial_at": at, "partial_price": 105.0,
                    "partial_share": 0.5, "partial_pnl_pct": 2.4,
                    "partial_effective_at": at, "processed_through": at,
                },
                expected_status="OPEN", expected_has_partial=False,
                expected_processed_through=cursor, expected_resume_from=None,
                expected_checked_at=outcome.checked_at,
                expected_policy_version=outcome.execution_policy_version,
                expected_quality=outcome.execution_quality,
            )

        try:
            results = await asyncio.wait_for(
                asyncio.gather(batch(1), batch(2)), timeout=8,
            )
        finally:
            db._session_factory = original

        assert sorted(results) == [False, True]
        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"
        assert row.partial_at is not None
        events = await journal(outcome.id)
        assert len(events) == 1                    # одна пачка, не две
        assert events[0].share == 0.5

    @pytest.mark.asyncio
    async def test_concurrent_no_event_updates_do_not_regress_cursor(self):
        """Конкурентные проходы без событий: ровно один успешный, курсор
        равен целевому значению победителя и не откатывается."""
        _, outcome, _ = await make_signal()
        base = aware(outcome.processed_through)
        cursor = outcome.processed_through

        async def apply_cursor(target):
            ok = await db.apply_outcome_events(
                outcome.id, [],
                {"checked_at": target, "processed_through": target},
                expected_status="OPEN", expected_has_partial=False,
                expected_processed_through=cursor, expected_resume_from=None,
                expected_checked_at=outcome.checked_at,
                expected_policy_version=outcome.execution_policy_version,
                expected_quality=outcome.execution_quality,
            )
            return ok, target

        results = await asyncio.wait_for(
            asyncio.gather(apply_cursor(base + 5 * M), apply_cursor(base + 2 * M)),
            timeout=8,
        )
        winners = [target for ok, target in results if ok]
        assert len(winners) == 1
        row = await reload_outcome(outcome.id)
        assert aware(row.processed_through) == winners[0]
        assert await journal(outcome.id) == []

    @pytest.mark.asyncio
    async def test_stale_replay_rejected_and_cursor_kept(self):
        """Устаревшее чтение (ожидает старый курсор) после успешной пачки:
        отказ, курсор остаётся новым, события не дублируются."""
        _, outcome, _ = await make_signal()
        base = aware(outcome.processed_through)
        cursor = outcome.processed_through
        first = await db.apply_outcome_events(
            outcome.id, [],
            {"checked_at": base + 5 * M, "processed_through": base + 5 * M},
            expected_status="OPEN", expected_has_partial=False,
            expected_processed_through=cursor, expected_resume_from=None,
            expected_checked_at=outcome.checked_at,
            expected_policy_version=outcome.execution_policy_version,
            expected_quality=outcome.execution_quality,
        )
        assert first is True

        # Устаревший СНИМОК: ожидает исходные checked_at/качество/курсор —
        # после первой пачки они изменились → отказ по read-check.
        stale = await db.apply_outcome_events(
            outcome.id, [],
            {"checked_at": base + 2 * M, "processed_through": base + 2 * M},
            expected_status="OPEN", expected_has_partial=False,
            expected_processed_through=cursor, expected_resume_from=None,
            expected_checked_at=outcome.checked_at,
            expected_policy_version=outcome.execution_policy_version,
            expected_quality=outcome.execution_quality,
        )
        assert stale is False
        row = await reload_outcome(outcome.id)
        assert aware(row.processed_through) == base + 5 * M
        assert await journal(outcome.id) == []


class TestReviewR3StaleSnapshot:
    """R3 (P2): CAS связывает пачку с ИСХОДНЫМ снимком адаптера.

    Расчёт пачки начинается с `get_open_outcomes()`; expected_* поля
    передаются из этого снимка, поэтому задержанный проход не может
    перезаписать результат более нового (checked_at, degraded).
    """

    @pytest.mark.asyncio
    async def test_delayed_pass_rejected_after_newer_checked_at_and_quality(self):
        """Проход A приостановлен НЕПОСРЕДСТВЕННО перед настоящим
        apply_outcome_events; пока он в паузе, проход B (отказ истории →
        fallback) сохраняет checked_at=now_b и degraded. Продолжение A
        рассчитано по снимку с исходным checked_at → apply A должен получить
        False, а время/качество B — сохраниться, событий не прибавиться.

        Проверка идёт ЧЕРЕЗ АДАПТЕР: отсутствие передачи ожидаемых полей
        снимка ловится падением (обязательные параметры apply) или ложным
        применением устаревшей пачки.
        """
        created = (datetime.now(timezone.utc) - timedelta(minutes=30)
                   ).replace(second=0, microsecond=0)
        _, outcome, _ = await make_signal(created=created)

        # Хронология как в ревью: checked_at снимка < момент A < момент B.
        snapshot_checked = created + timedelta(seconds=5)
        async with db._session_factory() as session:
            db_row = (await session.execute(
                select(SignalOutcome).where(SignalOutcome.id == outcome.id)
            )).scalar_one()
            db_row.checked_at = snapshot_checked
            await session.commit()
        cursor = aware(db_row.processed_through)

        now_a = created + timedelta(seconds=20)
        now_b = created + timedelta(seconds=40)

        real_apply = db.apply_outcome_events
        apply_results: list = []
        a_at_apply = asyncio.Event()
        release_a = asyncio.Event()

        async def pausing_apply(*args, **kwargs):
            # Первый вызов (проход A) ставим в паузу перед РЕАЛЬНЫМ apply.
            if not a_at_apply.is_set():
                a_at_apply.set()
                await release_a.wait()
            result = await real_apply(*args, **kwargs)
            apply_results.append(result)
            return result

        load_calls = {"n": 0}

        async def fake_load(*args, **kwargs):
            load_calls["n"] += 1
            if load_calls["n"] == 1:
                return []          # A: окно читается, закрытых минут нет
            raise ValueError("outcome history unavailable")  # B: отказ истории

        with patch.object(db, "apply_outcome_events", new=pausing_apply), patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, side_effect=fake_load,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=101.0,
        ), patch.object(tracker_mod, "datetime", Clock):
            try:
                # Проход A: обычное окно, тикер 101, качество ok; курсор не
                # продвигается. Снимок: checked_at=snapshot_checked, quality=None.
                Clock.value = now_a
                task_a = asyncio.create_task(check_open_outcomes())
                await asyncio.wait_for(a_at_apply.wait(), timeout=8)

                # Проход B: отказ истории при достигнутом пороге → fallback:
                # checked_at=now_b, quality=degraded; курсор/resume — прежние.
                _window_failures[outcome.id] = WINDOW_FAILURE_LIMIT - 1
                Clock.value = now_b
                await check_open_outcomes()

                # Задержанный A продолжает по своему (старому) снимку.
                release_a.set()
                await asyncio.wait_for(task_a, timeout=8)
            finally:
                release_a.set()
                if not task_a.done():
                    await asyncio.wait_for(task_a, timeout=8)

        # B записался первым и успешно; A — отказ (False), не перезапись.
        assert apply_results == [True, False]

        saved = await reload_outcome(outcome.id)
        assert saved.status == "OPEN"
        assert aware(saved.checked_at) == now_b    # отката на now_a не случилось
        flags = set((saved.execution_quality or "").split(","))
        assert "degraded" in flags                 # признак B не потерян
        assert "ok" not in flags
        assert aware(saved.processed_through) == cursor
        assert saved.resume_from is None
        assert await journal(outcome.id) == []     # событий не прибавилось


# ─────────────────────────────────────────────────────────────────────────────
# R4: единая effective TTL boundary адаптера и walker (через адаптер)
# ─────────────────────────────────────────────────────────────────────────────

class Clock(datetime):
    """Подмена datetime.now в трекере: управляемая шкала времени."""
    value: datetime = T0

    @classmethod
    def now(cls, tz=None):
        return cls.value


class TestReviewR4TtlBoundary:
    def _horizon(self, created):
        """(deadline, ceil(deadline)) по конфигу трекера."""
        deadline = created + timedelta(days=tracker_mod.OUTCOME_TTL_DAYS)
        return deadline, ceil_to_minute(deadline)

    def _quiet_window(self, base, last_open):
        """Свечи minute-за-минутой без касаний от выровненной базы до
        last_open включительно (последняя свеча закрывается last_open+1M)."""
        window = []
        stamp = base
        while stamp <= last_open:
            window.append(bar_tuple(0, 100.0, 101.0, 99.5, 100.5, stamp))
            stamp += M
        return window

    async def _run(self, created, now, window, ticker=101.0):
        with patch.object(tracker_mod, "datetime", Clock), patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=ticker,
        ):
            Clock.value = now
            await check_open_outcomes()

    @pytest.mark.asyncio
    async def test_open_just_before_deadline(self):
        """Непосредственно перед сроком: исход остаётся OPEN."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        deadline, boundary = self._horizon(created)
        # Окно — только уже закрытые свечи (как реальный load_outcome_window):
        # бар boundary-1M закроется на границе, но now ещё до границы.
        window = self._quiet_window(ceil_to_minute(created),
                                    boundary - 2 * M)

        await self._run(created, deadline - timedelta(seconds=15), window)

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"
        assert row.closed_at is None

    @pytest.mark.asyncio
    async def test_no_expiry_between_deadline_and_boundary(self):
        """R4: срок прошёл, но минутная граница ещё нет — история просто
        ждёт закрытия последней минуты, НЕ degraded-EXPIRED."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        deadline, boundary = self._horizon(created)
        assert boundary > deadline
        window = self._quiet_window(ceil_to_minute(created),
                                    boundary - 2 * M)

        now = deadline + timedelta(seconds=15)
        assert now < boundary
        await self._run(created, now, window)

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"                # бывший дефект: EXPIRED
        assert row.closed_at is None
        assert row.closed_effective_at is None
        assert await journal(outcome.id) == []
        # entry_fragment (вход внутри минуты) — честный флаг; важно, что нет
        # degraded/gap: окно прочитано и обработано целиком.
        flags = set((row.execution_quality or "").split(","))
        assert "degraded" not in flags
        assert "gap" not in flags

    @pytest.mark.asyncio
    async def test_unreadable_window_between_deadline_and_boundary_stays_open(self):
        """R4: и при нечитаемом окне интервал до границы — не истечение."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        deadline, boundary = self._horizon(created)
        _window_failures[outcome.id] = WINDOW_FAILURE_LIMIT - 1
        now = deadline + timedelta(seconds=15)

        with patch.object(tracker_mod, "datetime", Clock), patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock,
            side_effect=ValueError("outcome history unavailable"),
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=101.0,
        ):
            Clock.value = now
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"                # ticker fallback, не EXPIRED
        assert row.closed_at is None
        flags = set((row.execution_quality or "").split(","))
        assert "degraded" in flags                 # режим честно помечен
        assert await journal(outcome.id) == []

    @pytest.mark.asyncio
    async def test_barriers_of_boundary_bar_before_expired(self):
        """R4: ровно на границе — сначала барьеры последнего разрешённого
        бара (PARTIAL в нём), затем TTL для остатка."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        deadline, boundary = self._horizon(created)
        # Тихие минуты + бар, закрывающийся ровно на границе, с касанием TP1.
        window = self._quiet_window(ceil_to_minute(created),
                                    boundary - 2 * M)
        window.append(bar_tuple(0, 100.5, 105.2, 100.4, 105.0,
                                boundary - 1 * M))

        await self._run(created, boundary, window)

        row = await reload_outcome(outcome.id)
        assert row.status == "EXPIRED"
        assert row.partial_at is not None
        assert aware(row.partial_effective_at) == boundary
        assert aware(row.closed_effective_at) == boundary
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["PARTIAL", "EXPIRED"]
        assert events[1].reason == "ttl_boundary"

    @pytest.mark.asyncio
    async def test_expired_on_boundary_bar_when_still_open(self):
        """R4: остаток открыт на границе → EXPIRED с effective_at=граница."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        deadline, boundary = self._horizon(created)
        window = self._quiet_window(ceil_to_minute(created),
                                    boundary - 1 * M)

        await self._run(created, boundary, window)

        row = await reload_outcome(outcome.id)
        assert row.status == "EXPIRED"
        assert aware(row.closed_effective_at) == boundary
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["EXPIRED"]
        assert events[0].reason == "ttl_boundary"

    @pytest.mark.asyncio
    async def test_now_past_boundary_expires_at_boundary_effective_time(self):
        """R4: now ПОЗЖЕ границы — EXPIRED, но модельное время закрытия
        остаётся границей (не now)."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        _, boundary = self._horizon(created)
        window = self._quiet_window(ceil_to_minute(created),
                                    boundary - 1 * M)

        await self._run(created, boundary + 3 * M, window)

        row = await reload_outcome(outcome.id)
        assert row.status == "EXPIRED"
        assert aware(row.closed_effective_at) == boundary
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["EXPIRED"]
        assert events[0].reason == "ttl_boundary"

    @pytest.mark.asyncio
    async def test_barriers_of_boundary_bar_win_over_ttl_tp2(self):
        """R4: TP2 на границе закрывает позицию — EXPIRED не выдаётся
        (барьеры последнего разрешённого бара приоритетнее TTL)."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        _, boundary = self._horizon(created)
        window = self._quiet_window(ceil_to_minute(created),
                                    boundary - 2 * M)
        # O=106 уже касается TP1=105 → PARTIAL на open (известная точка),
        # затем диапазон H=111 даёт TP2 той же минуты — до EXPIRED.
        window.append(bar_tuple(0, 106.0, 111.0, 105.0, 110.0,
                                boundary - 1 * M))

        await self._run(created, boundary, window)

        row = await reload_outcome(outcome.id)
        assert row.status == "HIT_TP"
        assert aware(row.closed_effective_at) == boundary
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["PARTIAL", "TP2"]
        assert events[0].ambiguous is False
        assert events[1].ambiguous is False
        assert "EXPIRED" not in [e.kind for e in events]

    @pytest.mark.asyncio
    async def test_degraded_expiry_at_boundary_when_window_unreadable(self):
        """На самой границе нечитаемое окно → EXPIRED c degraded-фолбэком."""
        created = T0 + timedelta(seconds=30)
        _, outcome, _ = await make_signal(created=created)
        _, boundary = self._horizon(created)
        _window_failures[outcome.id] = WINDOW_FAILURE_LIMIT - 1

        with patch.object(tracker_mod, "datetime", Clock), patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock,
            side_effect=ValueError("outcome history unavailable"),
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=101.0,
        ):
            Clock.value = boundary
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "EXPIRED"
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["EXPIRED"]
        assert events[0].reason == "ttl_fallback_degraded"
        assert "degraded" in set((row.execution_quality or "").split(","))


# ─────────────────────────────────────────────────────────────────────────────
# R5: строгая валидация входа до выпуска событий
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewR5Validation:
    def test_unsorted_candles_rejected(self):
        """Обратный порядок минут: processed_through не откатывается —
        ValueError до обработки."""
        with pytest.raises(ValueError):
            walk(buy_spec(), [quiet(0), quiet(1), quiet(0)])

    def test_unsorted_candles_rejected_sell(self):
        with pytest.raises(ValueError):
            walk(sell_spec(), [quiet(0), quiet(1), quiet(0)])

    def test_conflicting_duplicate_minute_rejected(self):
        """Две версии одного timestamp (сначала TP1, затем иной low)."""
        bars = [
            Observation.candle(T0, 101.0, 106.0, 101.0, 105.0),
            Observation.candle(T0, 101.0, 106.0, 99.0, 101.0),
        ]
        with pytest.raises(ValueError):
            walk(buy_spec(), bars)
        with pytest.raises(ValueError):
            walk(sell_spec(), bars)

    def test_partial_share_out_of_range_rejected(self):
        with pytest.raises(ValueError):
            walk(buy_spec(share=1.5), [quiet(0)])
        with pytest.raises(ValueError):
            walk(buy_spec(share=0.0), [quiet(0)])
        with pytest.raises(ValueError):
            walk(sell_spec(share=1.5), [quiet(0)])

    def test_future_ticker_rejected(self):
        """Тикер позже observed_at не даёт события с effective_at в будущем."""
        with pytest.raises(ValueError):
            walk(buy_spec(), [Observation.ticker(T0 + 20 * M, 106.0)],
                 observed_at=T0 + 10 * M)
        with pytest.raises(ValueError):
            walk(sell_spec(), [Observation.ticker(T0 + 20 * M, 94.0)],
                 observed_at=T0 + 10 * M)

    def test_ticker_before_entry_rejected(self):
        entry_at = T0 + 5 * M
        with pytest.raises(ValueError):
            walk(buy_spec(entry_at=entry_at),
                 [Observation.ticker(T0 + 1 * M, 101.0)],
                 observed_at=T0 + 10 * M)

    def test_non_minute_aligned_candle_rejected(self):
        with pytest.raises(ValueError):
            walk(buy_spec(), [
                Observation.candle(T0 + timedelta(seconds=30),
                                   101.0, 102.0, 100.5, 101.5),
            ])

    def test_unknown_state_phase_rejected(self):
        with pytest.raises(ValueError):
            walk(buy_spec(), [quiet(0)],
                 state=OutcomeState(phase="BOGUS"))

    def test_invalid_direction_and_geometry_rejected(self):
        from execution.exits import TradeSpec
        with pytest.raises(ValueError):
            walk(TradeSpec(direction="HOLD", entry=100.0, entry_at=T0,
                           sl=95.0, tp2=110.0), [quiet(0)])
        # BUY со стопом выше входа — неверная геометрия барьеров.
        with pytest.raises(ValueError):
            walk(buy_spec(sl=101.0), [quiet(0)])

    @pytest.mark.asyncio
    async def test_invalid_window_leaves_database_untouched(self):
        """Ошибка входа не создаёт событий, не двигает курсор и не меняет БД."""
        _, outcome, created = await make_signal()
        before = await reload_outcome(outcome.id)
        window = [
            bar_tuple(0, 101.0, 102.0, 100.5, 101.5, created),
            bar_tuple(1, 101.0, 102.0, 100.5, 101.5, created),
            bar_tuple(0, 101.0, 102.0, 100.5, 101.5, created),   # дубль/назад
        ]
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=101.0,
        ):
            await check_open_outcomes()

        after = await reload_outcome(outcome.id)
        assert after.status == "OPEN"
        assert aware(after.checked_at) == aware(before.checked_at)
        assert aware(after.processed_through) == aware(before.processed_through)
        assert after.execution_quality == before.execution_quality
        assert await journal(outcome.id) == []
