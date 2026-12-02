"""
tests/test_outcome_events.py — P0.1: тесты T1–T11 ревизии Astra 1.1.

Карта на план (P0_Remediation_Plan_v1.0.md, п.1.5):

- T1  — TP1 в 00:01, TP2 в 00:02, опрос 00:05 → PARTIAL → HIT_TP, обе минуты
- T2  — TP1 в 00:01, BE в 00:02 → PARTIAL → HIT_BE
- T3  — SL+TP1 при неизвестном порядке → только HIT_SL, ambiguous=true
- T4  — TP1+TP2 без доступного BE / с доступным BE (пример п.1.3 + зеркало SELL)
- T5  — окно завершилось на TP1; повтор окна/перезапуск без двойного PARTIAL
- T6  — окно без касаний, последняя минута открыта → курсор до закрытого бара
- T7  — AFTER_PARTIAL, partial выключен, симметрия BUY/SELL и доли
- T8  — исключение до commit / повтор после commit / два конкурентных вызова
- T9  — пропуск, ticker-only, TP1 по тикеру, вход внутри минуты, старое OPEN
- T10 — TTL и касания по правилам п.3.2
- T11 — миграция старой схемы дважды, без backfill

Плюс: оба примера A08 через реальный async-трекер, crash/restart через
реальную SQLite, инварианты п.1.5. Сеть запрещена: биржа/окно/уведомления
подменяются, БД — только временные в tmp_path.
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storage.database import db, Base, Signal, SignalOutcome, OutcomeEvent
from execution.exits import (
    EXECUTION_POLICY_VERSION,
    Observation,
    OutcomeState,
    TradeSpec,
    WalkPolicy,
    walk_outcome_events,
)
from scheduler.outcome_tracker import (
    WINDOW_FAILURE_LIMIT,
    _symbol_cooldown_until,
    _symbol_fail_count,
    _window_failures,
    check_open_outcomes,
)

T0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)


# ─────────────────────────────────────────────────────────────────────────────
# Хелперы чистых тестов
#
# Геометрия свечей валидна: low ≤ min(open, close) ≤ max(open, close) ≤ high.
# BUY: entry=100, SL=95, TP1=105, TP2=110. SELL зеркально: SL=105, TP1=95,
# TP2=90. «Тихий» бар не касается ни одного барьера ни в OPEN, ни в
# AFTER_PARTIAL (low > 100, high < 110 для BUY).
# ─────────────────────────────────────────────────────────────────────────────

def buy_spec(entry_at=None, tp1=105.0, share=0.5, ttl=None, entry=100.0,
             sl=95.0, tp2=110.0):
    return TradeSpec(
        direction="BUY", entry=entry,
        entry_at=entry_at if entry_at is not None else T0,
        sl=sl, tp2=tp2, tp1=tp1, partial_share=share, ttl_deadline=ttl,
    )


def sell_spec(entry_at=None, tp1=95.0, share=0.5, ttl=None, entry=100.0,
              sl=105.0, tp2=90.0):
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


def tp1_buy(minute):
    """Касание TP1 BUY без SL и без доступного BE (low > entry)."""
    return candle(minute, 100.5, 105.2, 100.4, 105.0)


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


# ─────────────────────────────────────────────────────────────────────────────
# T1–T4: правило касаний одной минуты (п.1.3, решение Q1)
# ─────────────────────────────────────────────────────────────────────────────

class TestOneMinuteRule:
    def test_t1_tp1_minute_then_tp2_minute(self):
        """T1 + пример A08 №1: TP1 в 00:01, TP2 в 00:02, опрос 00:05."""
        result = walk(buy_spec(), [
            quiet(0),
            tp1_buy(1),
            candle(2, 105.0, 110.5, 104.9, 110.2),   # касание TP2
            quiet(3),
            quiet(4),
        ], observed_at=T0 + 5 * M)

        assert [e.kind for e in result.events] == ["PARTIAL", "TP2"]
        partial, tp2 = result.events
        # Обе минуты сохранены со своими effective_at (закрытие минуты).
        assert partial.bar_open == T0 + 1 * M and partial.bar_close == T0 + 2 * M
        assert tp2.bar_open == T0 + 2 * M and tp2.bar_close == T0 + 3 * M
        assert partial.effective_at == T0 + 2 * M
        assert tp2.effective_at == T0 + 3 * M
        assert partial.share == 0.5 and tp2.share is None
        assert not partial.ambiguous and not tp2.ambiguous
        # Не OPEN: фаза закрыта, курсор до конца обработанного окна.
        assert result.new_state.phase == "CLOSED"
        assert result.processed_through == T0 + 3 * M
        assert sum(e.share or 0.0 for e in result.events) <= 1.0
        for e in result.events:
            assert e.effective_at <= e.observed_at

    def test_t2_tp1_then_be(self):
        """T2 + пример A08 №2: TP1 в 00:01, BE в 00:02 → PARTIAL → HIT_BE."""
        result = walk(buy_spec(), [
            quiet(0),
            tp1_buy(1),
            candle(2, 104.0, 104.5, 99.5, 100.2),    # задет безубыток
        ])

        assert [e.kind for e in result.events] == ["PARTIAL", "BE"]
        be = result.events[1]
        assert be.price == 100.0                     # виртуальная цена = уровень
        assert not be.ambiguous                      # единственный барьер минуты
        assert result.new_state.phase == "CLOSED"
        assert result.processed_through == T0 + 3 * M

    def test_t3_sl_and_tp1_unknown_order(self):
        """T3: SL и TP1 в одном диапазоне → только SL, ambiguous=true."""
        result = walk(buy_spec(), [
            candle(0, 100.0, 105.5, 94.5, 100.0),
        ])

        assert [e.kind for e in result.events] == ["SL"]
        assert result.events[0].ambiguous is True
        assert not any(e.kind == "PARTIAL" for e in result.events)

    def test_t3_sell_mirror(self):
        """T3: зеркальный SELL."""
        result = walk(sell_spec(), [
            candle(0, 100.0, 105.5, 94.5, 100.0),
        ])

        assert [e.kind for e in result.events] == ["SL"]
        assert result.events[0].ambiguous is True

    def test_t4_two_targets_without_reachable_be(self):
        """T4 первый случай (пример п.1.3): BE недостижим → PARTIAL → TP2."""
        result = walk(buy_spec(), [
            quiet(0),
            candle(1, 103.0, 111.0, 101.0, 108.0),
        ])

        assert [e.kind for e in result.events] == ["PARTIAL", "TP2"]
        assert all(e.ambiguous is False for e in result.events)
        assert result.new_state.phase == "CLOSED"

    def test_t4_with_reachable_be_is_conservative(self):
        """T4 второй случай: диапазон допускает BE после TP1 → BE + флаг."""
        result = walk(buy_spec(), [
            quiet(0),
            candle(1, 103.0, 111.0, 99.0, 108.0),
        ])

        assert [e.kind for e in result.events] == ["PARTIAL", "BE"]
        assert result.events[1].ambiguous is True
        assert result.new_state.phase == "CLOSED"

    def test_t4_sell_mirror_both_cases(self):
        """T4: зеркальные SELL-примеры обязательны (п.1.3)."""
        no_be = walk(sell_spec(), [
            quiet(0),
            candle(1, 97.0, 98.5, 89.0, 92.0),
        ])
        assert [e.kind for e in no_be.events] == ["PARTIAL", "TP2"]
        assert all(e.ambiguous is False for e in no_be.events)

        with_be = walk(sell_spec(), [
            quiet(0),
            candle(1, 97.0, 101.0, 89.0, 92.0),      # high задел BE (100)
        ])
        assert [e.kind for e in with_be.events] == ["PARTIAL", "BE"]
        assert with_be.events[1].ambiguous is True


# ─────────────────────────────────────────────────────────────────────────────
# T5–T6: повтор окна и курсор
# ─────────────────────────────────────────────────────────────────────────────

class TestRepeatAndCursor:
    def test_t5_repeat_window_no_double_partial_no_false_be(self):
        """T5: окно завершилось на TP1 → повтор не фиксирует долю заново
        и старый low не создаёт ложный BE."""
        first = walk(buy_spec(), [
            quiet(0),
            tp1_buy(1),                              # только PARTIAL
        ])
        assert [e.kind for e in first.events] == ["PARTIAL"]
        assert first.new_state.phase == "AFTER_PARTIAL"
        assert first.processed_through == T0 + 2 * M

        # Повтор окна: те же свечи (у TP1-свечи теперь «старый» low ниже
        # entry) плюс новая свеча с BE.
        second = walk(buy_spec(), [
            quiet(0),
            candle(1, 100.5, 105.2, 99.9, 105.0),    # stale low не применяется
            candle(2, 104.0, 104.5, 99.9, 100.5),
        ], state=first.new_state)

        assert [e.kind for e in second.events] == ["BE"]
        assert not any(e.kind == "PARTIAL" for e in second.events)
        assert second.new_state.phase == "CLOSED"
        # Курсор не уменьшается.
        assert second.processed_through >= first.processed_through
        assert second.processed_through == T0 + 3 * M

    def test_t5_partial_emitted_only_once_across_passes(self):
        """T5: PARTIAL бывает не более одного раза для данного плана."""
        spec = buy_spec()
        first = walk(spec, [quiet(0), tp1_buy(1)])
        again = walk(spec, [
            quiet(0),
            tp1_buy(1),
            candle(2, 104.0, 104.5, 99.9, 100.5),
        ], state=first.new_state)
        third = walk(spec, [
            quiet(0), tp1_buy(1),
            candle(2, 104.0, 104.5, 99.9, 100.5),
            candle(3, 100.5, 101.0, 99.8, 100.2),
        ], state=again.new_state)

        partials = ([e for e in first.events if e.kind == "PARTIAL"]
                    + [e for e in again.events if e.kind == "PARTIAL"]
                    + [e for e in third.events if e.kind == "PARTIAL"])
        assert len(partials) == 1

    def test_t6_cursor_stops_at_last_closed_bar(self):
        """T6: окно без касаний, последняя минута ещё открыта → курсор до
        закрытого бара, не до последнего события и не до now."""
        observed = T0 + 5 * M + timedelta(seconds=30)
        result = walk(buy_spec(), [
            quiet(0), quiet(1), quiet(2), quiet(3), quiet(4),
            candle(5, 100.0, 101.0, 99.5, 100.5),    # открыта: close > observed
        ], observed_at=observed)

        assert result.events == []
        assert result.processed_through == T0 + 5 * M   # закрытие свечи 00:04
        assert result.processed_through != observed
        assert result.processed_through < T0 + 6 * M
        assert result.new_state.phase == "OPEN"

    def test_t6_open_bar_never_becomes_processed(self):
        """T6: незакрытая минута не должна стать обработанным баром."""
        observed = T0 + 3 * M + timedelta(seconds=59)
        result = walk(buy_spec(), [
            quiet(0), quiet(1), quiet(2),
            candle(3, 100.0, 111.0, 94.0, 100.0),    # открыт, но с касаниями
        ], observed_at=observed)

        # Касания открытого бара не применяются, курсор — до закрытого бара 00:02.
        assert result.events == []
        assert result.processed_through == T0 + 3 * M


# ─────────────────────────────────────────────────────────────────────────────
# T7: состояния, отключённый partial, симметрия и доли
# ─────────────────────────────────────────────────────────────────────────────

class TestStatesAndShares:
    def test_t7_buy_already_after_partial_closes_on_be(self):
        state = OutcomeState(phase="AFTER_PARTIAL", processed_through=T0)
        result = walk(buy_spec(), [candle(0, 101.0, 101.5, 99.8, 100.5)],
                      state=state)

        assert [e.kind for e in result.events] == ["BE"]
        assert result.events[0].ambiguous is False

    def test_t7_sell_already_after_partial_closes_on_be(self):
        state = OutcomeState(phase="AFTER_PARTIAL", processed_through=T0)
        result = walk(sell_spec(), [candle(0, 99.0, 100.2, 98.5, 99.0)],
                      state=state)

        assert [e.kind for e in result.events] == ["BE"]
        assert result.events[0].ambiguous is False

    def test_t7_partial_disabled_no_partial_events_buy(self):
        """suppress_partial: активный тейк в OPEN — сразу TP2."""
        result = walk(buy_spec(), [
            tp1_buy(0),                              # касание TP1 игнорируется
            candle(1, 105.0, 110.2, 104.5, 110.0),
        ], suppress_partial=True)

        assert [e.kind for e in result.events] == ["TP2"]
        assert not any(e.kind == "PARTIAL" for e in result.events)

    def test_t7_partial_disabled_no_partial_events_sell(self):
        result = walk(sell_spec(), [
            candle(0, 97.0, 98.0, 94.5, 95.0),      # касание TP1 игнорируется
            candle(1, 95.0, 95.5, 89.8, 90.0),
        ], suppress_partial=True)

        assert [e.kind for e in result.events] == ["TP2"]
        assert not any(e.kind == "PARTIAL" for e in result.events)

    def test_t7_partial_share_taken_from_spec(self):
        """Доля фиксации приходит из плана сделки (обе стороны)."""
        buy = walk(buy_spec(share=0.3), [quiet(0), tp1_buy(1)])
        assert buy.events[0].kind == "PARTIAL"
        assert buy.events[0].share == 0.3

        sell = walk(sell_spec(share=0.3),
                    [quiet(0), candle(1, 95.5, 96.0, 94.8, 95.0)])
        assert sell.events[0].kind == "PARTIAL"
        assert sell.events[0].share == 0.3

    def test_t7_tp1_none_means_full_target(self):
        """tp1 не задан → в OPEN цель сразу TP2 (частичного выхода нет)."""
        result = walk(buy_spec(tp1=None), [
            quiet(0),
            tp1_buy(1),                              # TP1 недоступен как цель
        ])
        assert result.events == []

        result2 = walk(buy_spec(tp1=None), [
            quiet(0),
            candle(1, 105.0, 110.5, 104.9, 110.0),
        ])
        assert [e.kind for e in result2.events] == ["TP2"]


# ─────────────────────────────────────────────────────────────────────────────
# T9: пропуски, тикер, вход внутри минуты (чистая часть)
# ─────────────────────────────────────────────────────────────────────────────

class TestDataCompleteness:
    def test_t9_hole_stops_pass_and_records_gap(self):
        """T9: первая дыра останавливает проход, курсор не перескакивает."""
        result = walk(buy_spec(), [
            quiet(0),
            quiet(1),
            tp1_buy(3),                              # минута 00:02 отсутствует
        ])

        assert result.events == []                    # касание после дыры не взято
        assert result.gaps == [(T0 + 2 * M, T0 + 3 * M)]
        assert result.processed_through == T0 + 2 * M  # не дойдя до дыры
        assert result.new_state.resume_from == T0 + 3 * M
        assert "gap" in result.quality_flags

    def test_t9_ticker_only_partial_and_skipped_minute(self):
        """T9: TP1 по тикеру → следующий свечный старт со следующей минуты,
        потерянный фрагмент фиксируется пропуском."""
        tick_at = T0 + 2 * M + timedelta(seconds=30)
        result = walk(buy_spec(), [Observation.ticker(tick_at, 105.5)])

        assert [e.kind for e in result.events] == ["PARTIAL"]
        event = result.events[0]
        assert event.source == "ticker"
        assert event.effective_at == tick_at         # момент тикера
        assert event.effective_at <= event.observed_at
        # Потерянная минута явно отмечена, курсор не объявляет её проверенной.
        assert result.gaps == [(T0 + 2 * M, T0 + 3 * M)]
        assert result.new_state.resume_from == T0 + 3 * M
        assert result.processed_through <= T0 + 2 * M
        assert {"ticker_partial", "gap"} <= result.quality_flags

    def test_t9_ticker_cannot_close_over_hole(self):
        """T9: тикер не доказывает отсутствие касаний в пропуске — после
        принятого пропуска свечи возобновляются с resume_from."""
        first = walk(buy_spec(), [
            quiet(0),
            tp1_buy(2),                              # дыра на 00:01
        ])
        assert first.gaps == [(T0 + 1 * M, T0 + 2 * M)]
        assert first.events == []

        # Повторный проход начинается с resume_from: старые свечи не берутся.
        second = walk(buy_spec(), [
            quiet(0),
            quiet(1),
            tp1_buy(2),
        ], state=first.new_state)
        assert [e.kind for e in second.events] == ["PARTIAL"]
        assert second.events[0].bar_open == T0 + 2 * M

    def test_t9_entry_inside_minute_not_used_for_touches(self):
        """T9: вход внутри минуты — её полный диапазон не применяется,
        непокрытый фрагмент отмечен."""
        entry_at = T0 + timedelta(seconds=30)
        result = walk(buy_spec(entry_at=entry_at), [
            candle(0, 100.0, 106.0, 94.0, 100.0, at=T0),  # SL+TP1 «в минуте входа»
            quiet(1),
            tp1_buy(2),
        ])

        assert [e.kind for e in result.events] == ["PARTIAL"]
        assert result.events[0].bar_open == T0 + 2 * M   # не минута входа
        assert "entry_fragment" in result.quality_flags

    def test_t9_closed_outcome_produces_nothing(self):
        """Инвариант: после CLOSED нет новых событий."""
        state = OutcomeState(phase="CLOSED", processed_through=T0 + 3 * M)
        result = walk(buy_spec(), [
            quiet(0),
            tp1_buy(1),
            candle(2, 104.0, 110.5, 99.9, 110.0),
        ], state=state)

        assert result.events == []
        assert result.processed_through == T0 + 3 * M   # курсор не двигается


# ─────────────────────────────────────────────────────────────────────────────
# T10: TTL и касания (правила п.3.2)
# ─────────────────────────────────────────────────────────────────────────────

class TestTtlOrdering:
    def test_t10_expired_at_boundary_close(self):
        """T10: остаток OPEN на границе → EXPIRED по close этой минуты."""
        ttl = T0 + 3 * M
        result = walk(buy_spec(ttl=ttl), [quiet(0), quiet(1), quiet(2)])

        assert [e.kind for e in result.events] == ["EXPIRED"]
        expired = result.events[0]
        assert expired.effective_at == ttl
        assert expired.price == 101.5                 # close минуты 00:02
        assert expired.reason == "ttl_boundary"
        assert result.new_state.phase == "CLOSED"

    def test_t10_partial_before_ttl_is_kept(self):
        """T10: PARTIAL до TTL не теряется — в пачке оба события."""
        ttl = T0 + 3 * M
        result = walk(buy_spec(ttl=ttl), [
            quiet(0),
            tp1_buy(1),
            quiet(2),
        ])

        assert [e.kind for e in result.events] == ["PARTIAL", "EXPIRED"]
        assert result.events[0].kind == "PARTIAL"
        assert result.events[1].effective_at == ttl

    def test_t10_barrier_of_boundary_minute_first_then_ttl(self):
        """T10: барьер и истечение на одной границе → сначала барьер,
        затем TTL для остатка."""
        ttl = T0 + 3 * M
        result = walk(buy_spec(ttl=ttl), [
            quiet(0),
            quiet(1),
            tp1_buy(2),                              # TP1 в границе TTL
        ])

        assert [e.kind for e in result.events] == ["PARTIAL", "EXPIRED"]
        partial, expired = result.events
        assert partial.effective_at == ttl
        assert expired.effective_at == ttl
        assert partial.seq < expired.seq              # порядок внутри минуты

    def test_t10_later_bars_do_not_improve_expired_position(self):
        """T10: более поздние бары не улучшают результат истёкшей позиции."""
        ttl = T0 + 3 * M
        result = walk(buy_spec(ttl=ttl), [
            quiet(0), quiet(1), quiet(2),
            candle(3, 105.0, 111.0, 104.0, 110.5),    # TP2 уже после TTL
        ])

        assert [e.kind for e in result.events] == ["EXPIRED"]
        assert not any(e.kind == "TP2" for e in result.events)

    def test_t10_barrier_hit_before_deadline_wins(self):
        """T10: закрытие по барьеру до границы TTL — не EXPIRED."""
        ttl = T0 + 5 * M
        result = walk(buy_spec(tp1=None, ttl=ttl), [
            quiet(0),
            candle(1, 105.0, 110.5, 104.9, 110.0),    # TP2 до TTL
            quiet(2), quiet(3), quiet(4),
        ])

        assert [e.kind for e in result.events] == ["TP2"]
        assert result.new_state.phase == "CLOSED"


# ─────────────────────────────────────────────────────────────────────────────
# Инварианты п.1.5
# ─────────────────────────────────────────────────────────────────────────────

class TestInvariants:
    def test_multi_pass_invariants(self):
        """Курсор не уменьшается, PARTIAL ≤ 1, доли ≤ 1, effective ≤ observed,
        после CLOSED событий нет."""
        spec = buy_spec()
        observed = T0 + 30 * M

        p1 = walk(spec, [quiet(0), quiet(1)], observed_at=observed)
        assert p1.events == []
        cursor = p1.processed_through
        assert cursor == T0 + 2 * M

        p2 = walk(spec, [quiet(0), quiet(1), tp1_buy(2)],
                  state=p1.new_state, observed_at=observed)
        assert [e.kind for e in p2.events] == ["PARTIAL"]
        assert p2.processed_through >= cursor
        cursor = p2.processed_through

        p3 = walk(spec, [quiet(0), quiet(1), tp1_buy(2),
                         candle(3, 104.0, 104.5, 99.9, 100.5)],
                  state=p2.new_state, observed_at=observed)
        assert [e.kind for e in p3.events] == ["BE"]
        assert p3.processed_through >= cursor
        cursor = p3.processed_through
        assert p3.new_state.phase == "CLOSED"

        p4 = walk(spec, [quiet(0), quiet(1), tp1_buy(2),
                         candle(3, 104.0, 104.5, 99.9, 100.5),
                         candle(4, 100.5, 110.5, 99.9, 110.0)],
                  state=p3.new_state, observed_at=observed)
        assert p4.events == []                        # после CLOSED — тишина
        assert p4.processed_through == cursor         # курсор не уменьшается

        all_events = p1.events + p2.events + p3.events + p4.events
        partials = [e for e in all_events if e.kind == "PARTIAL"]
        assert len(partials) <= 1
        assert sum(e.share or 0.0 for e in all_events) <= 1.0
        for e in all_events:
            assert e.effective_at <= e.observed_at
            assert e.effective_at >= spec.entry_at


# ─────────────────────────────────────────────────────────────────────────────
# Async-фикстуры: реальный трекер + временная SQLite
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
async def setup_db(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/test_outcome_events.db"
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
    """Сигнал + outcome с созданным ДО всех баров временем created."""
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


# ─────────────────────────────────────────────────────────────────────────────
# T8: атомарное применение пачки (реальная БД)
# ─────────────────────────────────────────────────────────────────────────────

def ev_row(key, kind="SL", effective=None, observed=None, source="candle"):
    return {
        "event_key": key,
        "kind": kind,
        "price": 95.0,
        "share": 0.5 if kind == "PARTIAL" else None,
        "source": source,
        "bar_open": None,
        "bar_close": None,
        "effective_at": effective or T0,
        "observed_at": observed or T0,
        "ambiguous": False,
        "reason": "barrier",
    }


class TestAtomicPersistence:
    @pytest.mark.asyncio
    async def test_t8_exception_before_commit_rolls_back_whole_batch(self):
        """T8: исключение до commit → «либо вся пачка, либо ничего»."""
        _, outcome, _ = await make_signal()
        cursor = outcome.processed_through
        before = await reload_outcome(outcome.id)
        before_checked = before.checked_at

        good = ev_row(f"{outcome.id}:SL:candle:20260601T000200:0")
        bad = ev_row(f"{outcome.id}:SL:candle:20260601T000300:1")
        bad["bogus_column"] = 1                       # ошибка ДО commit

        now = datetime.now(timezone.utc)
        with pytest.raises(TypeError):
            await db.apply_outcome_events(
                outcome.id, [good, bad],
                {"checked_at": now, "processed_through": now},
                expected_status="OPEN",
                expected_has_partial=False,
                expected_processed_through=cursor,
                expected_checked_at=before.checked_at,
                expected_policy_version=before.execution_policy_version,
                expected_quality=before.execution_quality,
            )

        after = await reload_outcome(outcome.id)
        assert after.status == "OPEN"
        assert after.checked_at == before_checked
        assert aware(after.processed_through) == aware(cursor)
        assert await journal(outcome.id) == []        # и первая строка откатилась

    @pytest.mark.asyncio
    async def test_t8_repeat_after_commit_is_rejected(self):
        """T8: повтор уже закоммиченной пачки не создаёт двойных событий
        и не применяет вторые updates."""
        _, outcome, _ = await make_signal()
        cursor = outcome.processed_through
        now = datetime.now(timezone.utc)
        event = ev_row(f"{outcome.id}:PARTIAL:ticker:20260601T000230:0",
                       kind="PARTIAL")

        first = await db.apply_outcome_events(
            outcome.id, [event],
            {"checked_at": now, "processed_through": now,
             "execution_policy_version": EXECUTION_POLICY_VERSION},
            expected_status="OPEN",
            expected_has_partial=False,
            expected_processed_through=cursor,
            expected_checked_at=outcome.checked_at,
            expected_policy_version=outcome.execution_policy_version,
            expected_quality=outcome.execution_quality,
        )
        assert first is True

        # Stale worker: знает новый курсор, но пишет ту же пачку повторно.
        after_first = await reload_outcome(outcome.id)
        later = now + timedelta(minutes=1)
        second = await db.apply_outcome_events(
            outcome.id, [event],
            {"checked_at": later, "processed_through": later},
            expected_status="OPEN",
            expected_has_partial=False,
            expected_processed_through=now,
            expected_checked_at=after_first.checked_at,
            expected_policy_version=after_first.execution_policy_version,
            expected_quality=after_first.execution_quality,
        )
        assert second is False

        row = await reload_outcome(outcome.id)
        assert aware(row.checked_at) == now           # вторые updates не применились
        assert aware(row.processed_through) == now
        assert len(await journal(outcome.id)) == 1    # без двойных событий

    @pytest.mark.asyncio
    async def test_t8_concurrent_calls_apply_once(self):
        """T8: два конкурентных вызова → ровно одна успешная пачка."""
        _, outcome, _ = await make_signal()
        cursor = outcome.processed_through
        event = ev_row(f"{outcome.id}:TP2:candle:20260601T000400:0", kind="TP2")
        t1 = datetime.now(timezone.utc)
        t2 = t1 + timedelta(seconds=1)

        results = await asyncio.gather(
            db.apply_outcome_events(
                outcome.id, [event], {"checked_at": t1},
                expected_status="OPEN", expected_has_partial=False,
                expected_processed_through=cursor,
                expected_checked_at=outcome.checked_at,
                expected_policy_version=outcome.execution_policy_version,
                expected_quality=outcome.execution_quality,
            ),
            db.apply_outcome_events(
                outcome.id, [event], {"checked_at": t2},
                expected_status="OPEN", expected_has_partial=False,
                expected_processed_through=cursor,
                expected_checked_at=outcome.checked_at,
                expected_policy_version=outcome.execution_policy_version,
                expected_quality=outcome.execution_quality,
            ),
        )

        assert sorted(results) == [False, True]
        assert len(await journal(outcome.id)) == 1


# ─────────────────────────────────────────────────────────────────────────────
# T11: миграция старой схемы дважды
# ─────────────────────────────────────────────────────────────────────────────

OLD_OUTCOME_DDL = """
CREATE TABLE signal_outcomes (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER NOT NULL,
    status VARCHAR(20) NOT NULL,
    closed_at DATETIME,
    close_price FLOAT,
    pnl_pct FLOAT,
    risk_pct FLOAT,
    checked_at DATETIME,
    partial_at DATETIME,
    partial_price FLOAT,
    partial_pnl_pct FLOAT,
    partial_share FLOAT,
    FOREIGN KEY(signal_id) REFERENCES signals (id)
)
"""

OLD_ROW = (
    "INSERT INTO signal_outcomes ("
    "id, signal_id, status, closed_at, close_price, pnl_pct, risk_pct, "
    "checked_at, partial_at, partial_price, partial_pnl_pct, partial_share"
    ") VALUES ("
    "1, 1, 'HIT_TP', '2026-06-01 12:00:00.000000', 110.0, 9.8, 1.0, "
    "'2026-06-01 12:00:05.000000', '2026-06-01 08:00:00.000000', "
    "105.0, 2.4, 0.5)"
)

NEW_COLUMNS = [
    "partial_effective_at",
    "closed_effective_at",
    "processed_through",
    "resume_from",
    "execution_policy_version",
    "execution_quality",
    # P0.3: замороженные параметры издержек (аддитивно, без backfill)
    "cost_fee_rate",
    "cost_slippage_rate",
    "cost_funding_rate_8h",
    "cost_market_type",
    "cost_funding_model",
    "costs_frozen_at",
    "gross_pnl_pct",
    "funding_pct",
]


class TestMigrationIdempotency:
    @pytest.mark.asyncio
    async def test_t11_old_schema_migrates_twice_without_backfill(self, tmp_path):
        """T11: аддитивная миграция дважды; значения закрытых строк не
        изменены, новые колонки не заполнены backfill-ом."""
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path}/old_schema.db", echo=False
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE signal_outcomes"))
            await conn.execute(text(OLD_OUTCOME_DDL))
            await conn.execute(text(OLD_ROW))

        fixture_engine, fixture_factory = db._engine, db._session_factory
        db._engine = engine
        db._session_factory = sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        try:
            await db.init()                            # create_all + миграция
            await db.init()                            # повтор → идемпотентно
        finally:
            db._engine = fixture_engine
            db._session_factory = fixture_factory

        async with engine.connect() as conn:
            cols = [row[1] for row in (
                await conn.execute(text("PRAGMA table_info(signal_outcomes)"))
            ).fetchall()]
            for col in NEW_COLUMNS:
                assert col in cols, f"migration did not add {col}"

            row = (await conn.execute(text(
                "SELECT status, closed_at, close_price, pnl_pct, checked_at, "
                "partial_at, partial_price, partial_pnl_pct, partial_share, "
                "partial_effective_at, closed_effective_at, processed_through, "
                "resume_from, execution_policy_version, execution_quality, "
                "cost_fee_rate, cost_slippage_rate, cost_funding_rate_8h, "
                "cost_market_type, cost_funding_model, costs_frozen_at, "
                "gross_pnl_pct, funding_pct "
                "FROM signal_outcomes WHERE id = 1"
            ))).fetchone()

            # Прежние значения закрытой строки не изменились.
            assert row[0] == "HIT_TP"
            assert row[1] == "2026-06-01 12:00:00.000000"
            assert row[2] == 110.0
            assert row[3] == 9.8
            assert row[4] == "2026-06-01 12:00:05.000000"
            assert row[5] == "2026-06-01 08:00:00.000000"
            assert row[6] == 105.0
            assert row[7] == 2.4
            assert row[8] == 0.5
            # Backfill отсутствует: новые поля пусты (п.0.2 плана).
            assert row[9] is None
            assert row[10] is None
            assert row[11] is None
            assert row[12] is None
            assert row[13] is None
            assert row[14] is None
            # P0.3: параметры издержек legacy-строки не выдумываются миграцией.
            assert row[15] is None
            assert row[16] is None
            assert row[17] is None
            assert row[18] is None
            assert row[19] is None
            assert row[20] is None
            assert row[21] is None
            assert row[22] is None

            events_table = (await conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='outcome_events'"
            ))).fetchone()
            assert events_table is not None

        await engine.dispose()


# ─────────────────────────────────────────────────────────────────────────────
# Адаптер: оба примера A08 через реальный async-трекер
# ─────────────────────────────────────────────────────────────────────────────

class TestAdapterA08:
    @pytest.mark.asyncio
    async def test_a08_example1_tp1_then_tp2_in_one_poll(self):
        """A08 №1: первый опрос в 00:05 обрабатывает 00:01 и 00:02 сразу,
        исход не остаётся OPEN (старый дефект)."""
        _, outcome, created = await make_signal()
        window = [
            bar_tuple(0, 100.0, 101.0, 99.5, 100.5, created),
            bar_tuple(1, 100.5, 105.2, 100.4, 105.0, created),
            bar_tuple(2, 105.0, 110.5, 104.9, 110.2, created),
            bar_tuple(3, 110.2, 110.6, 110.0, 110.4, created),
            bar_tuple(4, 110.4, 110.5, 110.1, 110.3, created),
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
        assert row.status == "HIT_TP"                 # не OPEN
        assert row.partial_at is not None             # старая семантика: время обработки
        assert row.closed_at is not None
        assert aware(row.partial_effective_at) == created + 2 * M
        assert aware(row.closed_effective_at) == created + 3 * M
        assert row.close_price == 110.0               # виртуальная цена = барьер
        assert row.execution_policy_version == EXECUTION_POLICY_VERSION
        assert row.pnl_pct > 7.0                      # 50%×5% + 50%×10% ≈ 7.3 net

        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["PARTIAL", "TP2"]
        assert aware(events[0].effective_at) == created + 2 * M
        assert aware(events[1].effective_at) == created + 3 * M
        assert all(not e.ambiguous for e in events)
        assert all(e.source == "candle" for e in events)

    @pytest.mark.asyncio
    async def test_a08_example2_tp1_then_be_in_one_poll(self):
        """A08 №2: TP1 в 00:01, BE в 00:02 → PARTIAL → HIT_BE."""
        _, outcome, created = await make_signal()
        window = [
            bar_tuple(0, 100.0, 101.0, 99.5, 100.5, created),
            bar_tuple(1, 100.5, 105.2, 100.4, 105.0, created),
            bar_tuple(2, 104.0, 104.5, 99.5, 100.2, created),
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
        assert row.status == "HIT_BE"
        assert row.close_price == 100.0               # безубыток = entry
        assert aware(row.partial_effective_at) == created + 2 * M
        assert aware(row.closed_effective_at) == created + 3 * M
        assert row.pnl_pct > 0                        # HIT_BE — win

        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["PARTIAL", "BE"]

    @pytest.mark.asyncio
    async def test_notifications_sent_only_for_committed_events(self):
        """П.1.4 шаг 4: уведомления — только о закоммиченных событиях."""
        _, outcome, created = await make_signal()
        window = [
            bar_tuple(0, 100.0, 101.0, 99.5, 100.5, created),
            bar_tuple(1, 100.5, 105.2, 100.4, 105.0, created),
            bar_tuple(2, 105.0, 110.5, 104.9, 110.2, created),
        ]
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ), patch(
            "scheduler.outcome_tracker._send_partial_notification",
            new_callable=AsyncMock,
        ) as partial_notify, patch(
            "scheduler.outcome_tracker._send_close_notification",
            new_callable=AsyncMock,
        ) as close_notify:
            await check_open_outcomes()
            # Повторный проход: исход закрыт, событий и уведомлений нет.
            await check_open_outcomes()

        assert partial_notify.await_count == 1
        assert close_notify.await_count == 1
        assert [e.kind for e in await journal(outcome.id)] == ["PARTIAL", "TP2"]


# ─────────────────────────────────────────────────────────────────────────────
# Адаптер: crash/restart и повтор окна через реальную БД
# ─────────────────────────────────────────────────────────────────────────────

class TestAdapterRestart:
    @pytest.mark.asyncio
    async def test_restart_after_partial_processes_rest_of_window(self):
        """Crash после PARTIAL: рестарт с тем же (перекрывающимся) окном
        обрабатывает остаток, доля не фиксируется повторно."""
        _, outcome, created = await make_signal()
        first_window = [
            bar_tuple(0, 100.0, 101.0, 99.5, 100.5, created),
            bar_tuple(1, 100.5, 105.2, 100.4, 105.0, created),
        ]
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=first_window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"                   # позиция ещё в рынке
        assert row.partial_at is not None
        assert aware(row.processed_through) == created + 2 * M
        assert [e.kind for e in await journal(outcome.id)] == ["PARTIAL"]

        # «Рестарт»: то же окно целиком + недостающая минута BE.
        full_window = first_window + [
            bar_tuple(2, 104.0, 104.5, 99.5, 100.2, created),
            bar_tuple(3, 100.5, 101.0, 100.0, 100.8, created),
        ]
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=full_window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "HIT_BE"
        events = await journal(outcome.id)
        # Старые свечи не переобработаны: ровно один PARTIAL, один BE.
        assert [e.kind for e in events] == ["PARTIAL", "BE"]
        assert aware(events[0].effective_at) == created + 2 * M
        assert aware(events[1].effective_at) == created + 3 * M
        assert aware(row.processed_through) == created + 3 * M

    @pytest.mark.asyncio
    async def test_window_without_touches_advances_cursor(self):
        """T6 на адаптере: без касаний курсор движется, checked_at тоже."""
        _, outcome, created = await make_signal()
        quiet_window = [
            bar_tuple(i, 100.0, 101.0, 99.5, 100.5, created)
            for i in range(4)
        ]
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=quiet_window,
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"
        assert aware(row.processed_through) == created + 4 * M
        assert row.execution_quality == "ok"
        assert await journal(outcome.id) == []


# ─────────────────────────────────────────────────────────────────────────────
# T9 на адаптере: пропуски, тикер, старое OPEN
# ─────────────────────────────────────────────────────────────────────────────

class TestAdapterDataGaps:
    @pytest.mark.asyncio
    async def test_t9_ticker_partial_writes_gap_and_resume(self):
        """TP1 по тикеру: GAP-строка журнала, resume_from со следующей
        минуты, execution_quality с флагами неполных данных."""
        _, outcome, created = await make_signal()
        now = datetime.now(timezone.utc)
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=[],
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=105.5,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"
        assert row.partial_at is not None
        # Допуск на границу минуты между фиксацией now внутри теста и опросом.
        tick_floor = now.replace(second=0, microsecond=0)
        assert tick_floor + M <= aware(row.resume_from) <= tick_floor + 2 * M
        assert aware(row.processed_through) <= aware(row.resume_from)

        flags = set((row.execution_quality or "").split(","))
        assert {"ticker_partial", "gap", "ticker_event"} <= flags

        events = await journal(outcome.id)
        kinds = [e.kind for e in events]
        assert "PARTIAL" in kinds and "GAP" in kinds
        gap = next(e for e in events if e.kind == "GAP")
        assert aware(gap.bar_close) == aware(row.resume_from)

        # Второй опрос: цена вернулась к entry → остаток закрывается по BE.
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=[],
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=100.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "HIT_BE"
        kinds = [e.kind for e in await journal(outcome.id)]
        assert kinds.count("PARTIAL") == 1            # доля не списана дважды
        assert kinds.count("BE") == 1
        assert "GAP" in kinds

    @pytest.mark.asyncio
    async def test_t9_gap_in_window_stops_and_records_gap(self):
        """T9 на адаптере: дыра в окне → GAP, курсор не перескакивает дыру,
        касание после дыры не применяется."""
        _, outcome, created = await make_signal()
        window = [
            bar_tuple(0, 100.0, 101.0, 99.5, 100.5, created),
            bar_tuple(1, 100.0, 101.0, 99.5, 100.5, created),
            # минута created+2 отсутствует
            bar_tuple(3, 100.5, 105.2, 100.4, 105.0, created),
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
        assert row.status == "OPEN"                   # касание после дыры не взято
        assert aware(row.processed_through) == created + 2 * M
        assert aware(row.resume_from) == created + 3 * M
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["GAP"]
        assert "gap" in set((row.execution_quality or "").split(","))

    @pytest.mark.asyncio
    async def test_t9_legacy_open_initialized_from_checked_at(self):
        """T9: старое OPEN без курсора инициализируется от checked_at
        с округлением вверх и флагом legacy_start (без backfill)."""
        _, outcome, created = await make_signal()
        checked = datetime.now(timezone.utc) - timedelta(minutes=5)
        async with db._session_factory() as session:
            row = (await session.execute(
                select(SignalOutcome).where(SignalOutcome.id == outcome.id)
            )).scalar_one()
            row.processed_through = None               # строка до P0.1
            row.checked_at = checked
            await session.commit()

        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock, return_value=[],
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "OPEN"
        assert row.processed_through is not None
        expected = checked.replace(second=0, microsecond=0)
        if expected != checked:
            expected += M
        assert aware(row.processed_through) == expected
        assert "legacy_start" in set((row.execution_quality or "").split(","))

    @pytest.mark.asyncio
    async def test_t9_window_failure_fallback_marks_degraded(self):
        """T9: нечитаемое окно после лимита retry → явно помеченный режим
        неполных данных, события по тикеру."""
        _, outcome, created = await make_signal()
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock,
            side_effect=ValueError("outcome history unavailable"),
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=112.0,
        ):
            for _ in range(WINDOW_FAILURE_LIMIT):
                await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "HIT_TP"
        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["PARTIAL", "TP2"]
        assert all(e.source == "ticker" for e in events)
        flags = set((row.execution_quality or "").split(","))
        assert {"degraded", "ticker_event"} <= flags


# ─────────────────────────────────────────────────────────────────────────────
# T10 на адаптере: TTL при недоступной истории
# ─────────────────────────────────────────────────────────────────────────────

class TestAdapterTtl:
    @pytest.mark.asyncio
    async def test_t10_expired_by_ticker_when_window_unreadable(self):
        """TTL при недоступной истории: EXPIRED по тикеру с degraded-флагом,
        исход не навсегда занимает слот портфеля."""
        old_created = (datetime.now(timezone.utc) - timedelta(days=8)
                       ).replace(second=0, microsecond=0)
        _, outcome, created = await make_signal(
            tp1=None, created=old_created, symbol="SOL/USDT",
        )
        now = datetime.now(timezone.utc)
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock,
            side_effect=ValueError("outcome history unavailable"),
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=51.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "EXPIRED"
        assert row.partial_at is None
        assert row.pnl_pct is not None
        assert abs((aware(row.closed_effective_at) - now).total_seconds()) < 60
        assert "degraded" in set((row.execution_quality or "").split(","))

        events = await journal(outcome.id)
        assert [e.kind for e in events] == ["EXPIRED"]
        assert events[0].reason == "ttl_fallback_degraded"
        assert events[0].source == "ticker"
        assert abs((aware(events[0].effective_at) - now).total_seconds()) < 60

    @pytest.mark.asyncio
    async def test_t10_partial_kept_when_outcome_expires_later(self):
        """PARTIAL до TTL сохраняется, даже если позиция истекает по TTL."""
        _, outcome, created = await make_signal()
        # Окно: только минута TP1, дальше история «заканчивается».
        window = [
            bar_tuple(0, 100.0, 101.0, 99.5, 100.5, created),
            bar_tuple(1, 100.5, 105.2, 100.4, 105.0, created),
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
        assert row.status == "OPEN"
        assert row.partial_at is not None

        # Исход истёк, история по-прежнему недоступна → EXPIRED, но
        # частичная нога не потеряна и не списана повторно.
        async with db._session_factory() as session:
            sig = (await session.execute(
                select(Signal).where(Signal.id == row.signal_id)
            )).scalar_one()
            sig.created_at = datetime.now(timezone.utc) - timedelta(days=8)
            await session.commit()
        with patch(
            "scheduler.outcome_tracker.load_outcome_window",
            new_callable=AsyncMock,
            side_effect=ValueError("outcome history unavailable"),
        ), patch(
            "scheduler.outcome_tracker.exchange_client.fetch_ticker_price",
            new_callable=AsyncMock, return_value=102.0,
        ):
            await check_open_outcomes()

        row = await reload_outcome(outcome.id)
        assert row.status == "EXPIRED"
        assert row.partial_at is not None              # нога сохранена
        assert row.partial_price == 105.0
        events = await journal(outcome.id)
        kinds = [e.kind for e in events]
        assert kinds.count("PARTIAL") == 1             # без двойного списания
        assert "EXPIRED" in kinds
