"""
scheduler/outcome_tracker.py — Фоновый трекинг закрытия сигналов (SL/TP/TTL).

P0.1 (ревизия Astra 1.1): события вычисляет чистый обработчик
`execution.exits.walk_outcome_events`, адаптер применяет их ОДНОЙ транзакцией
(db.apply_outcome_events). Курсор processed_through отделён от времени
события (effective_at) и от времени обработки (checked_at/partial_at/closed_at
— их прежняя семантика сохранена, Q2).

PnL is calculated AFTER costs:
- Exchange commission (taker fee, both sides)
- Slippage (both sides)
- Estimated funding cost for perpetuals (0.01% per 8h, scaled by hold time)

Reliability rules:
- TTL is evaluated even when the OHLCV window cannot be loaded (ticker fallback
  after WINDOW_FAILURE_LIMIT bad loads) — an unreadable outcome must never stay
  OPEN forever, it blocks the portfolio risk budget.
"""
import asyncio
import html
import os
from datetime import datetime, timezone, timedelta
from loguru import logger
from data.exchange_client import exchange_client
from storage.database import db
from config.settings import config
from scheduler.outcome_window import load_outcome_window
from execution.exits import (
    EXECUTION_POLICY_VERSION,
    KIND_BE,
    KIND_EXPIRED,
    KIND_GAP,
    KIND_PARTIAL,
    KIND_SL,
    KIND_TP2,
    TERMINAL_KINDS,
    Observation,
    OutcomeState,
    TradeSpec,
    WalkEvent,
    WalkPolicy,
    as_utc,
    ceil_to_minute,
    walk_outcome_events,
)


OUTCOME_CHECK_INTERVAL_SECONDS = int(
    os.getenv("OUTCOME_CHECK_INTERVAL_SECONDS", "300")
)
# Single source of truth: config.settings (also used by backtest/engine.py to
# give backtest trades the same lifetime as a live signal).
OUTCOME_TTL_DAYS = config.outcome_ttl_days

# Funding rate estimate for perpetuals (default 0.01% per 8h)
FUNDING_RATE_8H = float(os.getenv("FUNDING_RATE_8H", "0.0001"))

# Per-symbol failure tracking: after SYMBOL_FETCH_FAIL_THRESHOLD consecutive
# failures, skip the symbol for SYMBOL_FETCH_COOLDOWN_SECONDS.
SYMBOL_FETCH_FAIL_THRESHOLD = 3
SYMBOL_FETCH_COOLDOWN_SECONDS = 600  # 10 min cooldown
_symbol_fail_count: dict[str, int] = {}
_symbol_cooldown_until: dict[str, datetime] = {}
# Per-outcome failure counter for load_outcome_window: an unreadable window
# must not keep an outcome OPEN forever (an OPEN outcome eats portfolio risk
# budget). After WINDOW_FAILURE_LIMIT bad loads we evaluate on the ticker only
# and advance checked_at so the window stops growing.
_window_failures: dict[int, int] = {}
WINDOW_FAILURE_LIMIT = int(os.getenv("OUTCOME_WINDOW_FAILURE_LIMIT", "3"))
# Lock to protect _symbol_fail_count and _symbol_cooldown_until from
# concurrent async access (race condition between check_open_outcomes
# and parallel scanner tasks).
_symbol_tracker_lock = asyncio.Lock()

# kind события → публичный статус (явный маппинг, п.3.3 ревизии)
_STATUS_BY_KIND = {
    KIND_SL: "HIT_SL",
    KIND_BE: "HIT_BE",
    KIND_TP2: "HIT_TP",
    KIND_EXPIRED: "EXPIRED",
}


def _aware(value) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _send_close_notification(
    signal, status: str, current_price: float, net_pnl: float
) -> None:
    """Отправить уведомление в Telegram о закрытии сделки (TP/SL/BE/TTL)."""
    if not config.telegram.channel_id:
        return
    try:
        from bot.notifier import get_bot
        from telegram.constants import ParseMode

        bot = get_bot()
        if status == "HIT_TP":
            emoji, action = "✅", "Тейк Профит"
        elif status == "HIT_SL":
            emoji, action = "🛑", "Стоп Лосс"
        elif status == "HIT_BE":
            emoji, action = "🟢", "Безубыток (после частичной фиксации)"
        else:  # EXPIRED
            emoji, action = "⌛", "Сделка закрыта по TTL"
        pnl_sign = "+" if net_pnl >= 0 else ""
        pnl_cls = "green" if net_pnl >= 0 else "red"

        text = (
            f"{emoji} <b>Сделка закрыта — {action}</b>\n\n"
            f"📊 {html.escape(signal.signal_type)} {html.escape(signal.symbol)} {html.escape(signal.timeframe)}\n"
            f"💰 Entry: <code>{signal.close_price}</code>\n"
            f"📍 Закрытие: <code>{current_price}</code>\n"
            f"📈 PnL: <b>{pnl_sign}{net_pnl:.2f}%</b>"
        )

        await bot.send_message(
            chat_id=config.telegram.channel_id,
            text=text,
            parse_mode=ParseMode.HTML,
        )
        logger.info(f"Close notification sent: {signal.symbol} {status}")
    except Exception as e:
        logger.warning(f"Failed to send close notification: {e}")


async def _send_partial_notification(
    signal, tp1_price: float, partial_pnl: float, entry_price: float
) -> None:
    """TP1 достигнут: 50% зафиксированы, стоп переносится в безубыток."""
    if not config.telegram.channel_id:
        return
    try:
        from bot.notifier import get_bot
        from telegram.constants import ParseMode

        bot = get_bot()
        share_pct = int(round(config.trading.partial_tp_share * 100))
        remain_pct = 100 - share_pct
        pnl_sign = "+" if partial_pnl >= 0 else ""

        text = (
            f"🟡 <b>Частичная фиксация {share_pct}%</b>\n\n"
            f"📊 {html.escape(signal.signal_type)} {html.escape(signal.symbol)} {html.escape(signal.timeframe)}\n"
            f"💰 Entry: <code>{entry_price}</code>\n"
            f"🎯 TP1 достигнут: <code>{tp1_price}</code>\n"
            f"📈 Закрыто {share_pct}%: PnL <b>{pnl_sign}{partial_pnl:.2f}%</b>\n"
            f"📍 Стоп перенесён в безубыток: <code>{entry_price}</code>\n"
            f"🎯 Остаётся {remain_pct}% → TP2: <code>{signal.tp}</code>"
        )

        await bot.send_message(
            chat_id=config.telegram.channel_id,
            text=text,
            parse_mode=ParseMode.HTML,
        )
        logger.info(f"Partial TP notification sent: {signal.symbol} at {tp1_price}")
    except Exception as e:
        logger.warning(f"Failed to send partial notification: {e}")


def _calculate_net_pnl(
    signal_type: str,
    entry_price: float,
    exit_price: float,
    created_at: datetime,
    resolved_at: datetime,
) -> tuple[float, float]:
    """Calculate net PnL after costs.

    Costs deducted:
    - Exchange commission (both sides)
    - Slippage (both sides)
    - Estimated funding for perpetuals

    Returns:
        (gross_pnl_pct, net_pnl_pct)
    """
    fee_pct = config.trading.exchange_fee_pct
    slippage_pct = config.trading.slippage_pct

    # Gross PnL (before costs)
    if signal_type == "BUY":
        gross_pnl = (exit_price - entry_price) / entry_price * 100
    else:
        gross_pnl = (entry_price - exit_price) / entry_price * 100

    # Total round-trip cost: commission(2x) + slippage(2x)
    round_trip_cost_pct = (fee_pct + slippage_pct) * 2

    # Funding cost for perpetuals (estimated)
    funding_cost_pct = 0.0
    if config.exchange.market_type in ("swap", "future"):
        hold_hours = (resolved_at - created_at).total_seconds() / 3600
        n_funding_periods = hold_hours / 8.0  # funding every 8h
        funding_cost_pct = n_funding_periods * FUNDING_RATE_8H * 100

    net_pnl = gross_pnl - round_trip_cost_pct - funding_cost_pct
    return gross_pnl, net_pnl


def _combined_pnl(
    signal,
    outcome,
    exit_price: float,
    partial_share: float,
    resolved_at: datetime,
    created_at: datetime,
    batch_partial: tuple | None = None,
) -> tuple[float, float]:
    """(gross, net) по всей позиции: доля, зафиксированная на TP1, + остаток.

    До частичной фиксации (partial_at is None) — ровно то же, что
    _calculate_net_pnl для полной позиции.

    batch_partial=(price, share, effective_at) — PARTIAL произошёл в ЭТОМ же
    батче (A08: TP1 и последующий выход внутри одного окна): нога берётся из
    него, а не из ещё не обновлённой строки outcome.
    """
    # resolved_at приходит из SQLite как naive — нормализуем к aware UTC.
    resolved_at = _aware(resolved_at)
    created_at = _aware(created_at)
    gross_rem, net_rem = _calculate_net_pnl(
        signal.signal_type, signal.close_price, exit_price, created_at, resolved_at,
    )
    if batch_partial is not None:
        p_price, p_share, p_effective = batch_partial
        gross_fix, net_fix = _calculate_net_pnl(
            signal.signal_type, signal.close_price, p_price, created_at,
            _aware(p_effective),
        )
        return (
            gross_fix * p_share + gross_rem * (1.0 - p_share),
            net_fix * p_share + net_rem * (1.0 - p_share),
        )
    if outcome.partial_at is None or outcome.partial_price is None:
        return gross_rem, net_rem
    partial_at = _aware(outcome.partial_at)
    gross_fix, _ = _calculate_net_pnl(
        signal.signal_type, signal.close_price, outcome.partial_price,
        created_at, partial_at,
    )
    return (
        gross_fix * partial_share + gross_rem * (1.0 - partial_share),
        (outcome.partial_pnl_pct or 0.0) + net_rem * (1.0 - partial_share),
    )


def _calculate_excursion(
    signal_type: str,
    entry_price: float,
    high: float,
    low: float,
) -> tuple[float, float]:
    """Calculate Maximum Favorable Excursion (MFE) and Maximum Adverse Excursion (MAE).

    Returns:
        (mfe_pct, mae_pct) — both as percentages
    """
    if signal_type == "BUY":
        # For BUY: favorable = price goes up, adverse = price goes down
        mfe_pct = ((high - entry_price) / entry_price) * 100 if entry_price > 0 else 0
        mae_pct = ((entry_price - low) / entry_price) * 100 if entry_price > 0 else 0
    else:  # SELL
        # For SELL: favorable = price goes down, adverse = price goes up
        mfe_pct = ((entry_price - low) / entry_price) * 100 if entry_price > 0 else 0
        mae_pct = ((high - entry_price) / entry_price) * 100 if entry_price > 0 else 0
    return mfe_pct, mae_pct


# ─────────────────────────────────────────────────────────────────────────────
# P0.1: сборка входных данных обработчика и пост-закрытие
# ─────────────────────────────────────────────────────────────────────────────

def _build_trade_spec(signal, outcome, created: datetime,
                      deadline: datetime) -> TradeSpec:
    tp1 = float(signal.tp1) if signal.tp1 is not None else None
    share = (outcome.partial_share if outcome.partial_share is not None
             else config.trading.partial_tp_share)
    return TradeSpec(
        direction=signal.signal_type,
        entry=float(signal.close_price),
        entry_at=created,
        sl=float(signal.sl),
        tp2=float(signal.tp),
        tp1=tp1,
        partial_share=float(share),
        ttl_deadline=deadline,
    )


def _state_from_outcome(outcome, created: datetime) -> tuple[OutcomeState, bool]:
    """Фаза + курсор исхода. Возвращает (state, legacy_init).

    Строка без processed_through (создана до P0.1) инициализируется от
    checked_at с округлением вверх и флагом legacy_start (п.1.4); пропущенный
    ранее интервал не объявляется восстановленным.
    """
    phase = "AFTER_PARTIAL" if outcome.partial_at is not None else "OPEN"
    processed_through = _aware(outcome.processed_through)
    legacy = False
    if processed_through is None:
        anchor = _aware(outcome.checked_at) if outcome.checked_at else created
        processed_through = ceil_to_minute(anchor)
        legacy = True
    state = OutcomeState(
        phase=phase,
        processed_through=processed_through,
        resume_from=_aware(outcome.resume_from),
        policy_version=outcome.execution_policy_version,
    )
    return state, legacy


def _build_observations(bars, now: datetime, current_price: float,
                        include_ticker: bool = True) -> list:
    observations = []
    for opened, row in bars:
        try:
            observations.append(Observation.candle(
                as_utc(opened),
                float(row["open"]), float(row["high"]),
                float(row["low"]), float(row["close"]),
            ))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"malformed outcome bar at {opened}: {exc}") from exc
    # Тикер — точечное наблюдение ПОСЛЕ всех свечей (не перетирает их).
    # Для истёкшего исхода поздний тикер не участвует в оценке барьеров:
    # «более поздние бары/наблюдения не улучшают результат истёкшей
    # позиции» (п.3.2) — закрытие идёт по EXPIRED-фолбэку (п.1.4).
    if include_ticker:
        observations.append(Observation.ticker(now, float(current_price)))
    return observations


def _merge_quality(existing: str | None, flags) -> str:
    parts: set[str] = set()
    if existing:
        parts.update(p for p in existing.split(",") if p and p != "ok")
    parts.update(f for f in flags if f)
    return ",".join(sorted(parts)) if parts else "ok"


def _gap_row(gap: tuple, outcome_id: int, observed_at: datetime) -> dict:
    start, end = gap
    return {
        "event_key": f"{outcome_id}:{KIND_GAP}:"
                     f"{start.strftime('%Y%m%dT%H%M')}:{end.strftime('%Y%m%dT%H%M')}",
        "kind": KIND_GAP,
        "price": None,
        "share": None,
        "source": "gap",
        "bar_open": start,
        "bar_close": end,
        "effective_at": start,
        "observed_at": observed_at,
        "ambiguous": False,
        "reason": "missing_minutes",
    }


def _event_row(ev: WalkEvent, outcome_id: int) -> dict:
    return {
        "event_key": f"{outcome_id}:{ev.event_key()}",
        "kind": ev.kind,
        "price": ev.price,
        "share": ev.share,
        "source": ev.source,
        "bar_open": ev.bar_open,
        "bar_close": ev.bar_close,
        "effective_at": ev.effective_at,
        "observed_at": ev.observed_at,
        "ambiguous": ev.ambiguous,
        "reason": ev.reason,
    }


async def _finalize_closed_signal(signal, status: str, net_pnl: float,
                                  mfe_pct: float, mae_pct: float) -> None:
    """Побочные обновления после закрытия: excursion, candidate, trace.

    Decision trace обновляются для всех строк сигнала (прежние HIT_TP/HIT_SL
    брали scalar_one_or_none и терпели ошибку при нескольких трассировках).
    """
    await db.update_signal_excursion(signal.id, mfe_pct, mae_pct)
    try:
        await db.update_candidate_outcome_by_signal(signal.id, status, net_pnl)
    except Exception:
        pass
    try:
        from storage.database import DecisionTrace
        from sqlalchemy import select
        async with db._session_factory() as session:
            result = await session.execute(
                select(DecisionTrace).where(DecisionTrace.signal_id == signal.id)
            )
            rows = result.scalars().all()
            for row in rows:
                row.outcome = status
                row.pnl_pct = net_pnl
            await session.commit()
    except Exception:
        pass


async def check_open_outcomes() -> None:
    outcomes = await db.get_open_outcomes()
    if not outcomes:
        return
    logger.info(f"Checking {len(outcomes)} open outcomes")
    now = datetime.now(timezone.utc)
    for outcome in outcomes:
        signal = await db.get_signal(outcome.signal_id)
        if signal is None:
            continue

        # Skip symbols on cooldown after repeated fetch failures
        async with _symbol_tracker_lock:
            cooldown_until = _symbol_cooldown_until.get(signal.symbol)
        if cooldown_until and now < cooldown_until:
            continue

        # Expiry is decided BEFORE the window load: an unreadable window must
        # never keep an expired outcome OPEN — OPEN outcomes eat portfolio
        # risk budget (62% of all scan blocks come from that budget).
        #
        # R4: одна effective TTL boundary на адаптер и walker — deadline,
        # округлённый вверх до минуты (ceil_to_minute, как в walker). Раньше
        # здесь было now > deadline, и интервал между сроком и его минутной
        # границей превращал незавершённое окно в преждевременный
        # degraded-EXPIRED; последняя минута обязана дождаться закрытия.
        created = _aware(signal.created_at)
        deadline = created + timedelta(days=OUTCOME_TTL_DAYS)
        ttl_boundary = ceil_to_minute(deadline)
        is_expired = now >= ttl_boundary

        # Текущая цена через ticker (real-time, не свеча)
        current_price = await exchange_client.fetch_ticker_price(signal.symbol)
        if current_price is None:
            async with _symbol_tracker_lock:
                _symbol_fail_count[signal.symbol] = _symbol_fail_count.get(signal.symbol, 0) + 1
                if _symbol_fail_count[signal.symbol] >= SYMBOL_FETCH_FAIL_THRESHOLD:
                    _symbol_cooldown_until[signal.symbol] = now + timedelta(seconds=SYMBOL_FETCH_COOLDOWN_SECONDS)
                    logger.warning(
                        f"Symbol {signal.symbol} hit {SYMBOL_FETCH_FAIL_THRESHOLD} consecutive "
                        f"fetch failures — skipping for {SYMBOL_FETCH_COOLDOWN_SECONDS}s"
                    )
            continue
        # Success — reset failure tracking
        async with _symbol_tracker_lock:
            _symbol_fail_count.pop(signal.symbol, None)

        if signal.sl is None or signal.tp is None:
            # Нет полного набора барьеров — исход не оцениваем, ждём TTL.
            # checked_at пишется в ОДНОЙ транзакции с остальным состоянием
            # (R1): отдельный коммит времени обработки до пачки позволял
            # сбою увести курсор/checked_at вразрез с уже применёнными
            # данными.
            await db.apply_outcome_events(
                outcome.id, [], {"checked_at": now},
                expected_status="OPEN",
                expected_has_partial=outcome.partial_at is not None,
                expected_processed_through=_aware(outcome.processed_through),
                expected_resume_from=_aware(outcome.resume_from),
                expected_checked_at=outcome.checked_at,
                expected_policy_version=outcome.execution_policy_version,
                expected_quality=outcome.execution_quality,
            )
            continue

        entry_price = signal.close_price
        spec = _build_trade_spec(signal, outcome, created, deadline)
        state, legacy_init = _state_from_outcome(outcome, created)
        # suppress_partial НЕ ставим от is_expired: свечи этого прохода
        # ограничены границей TTL, и PARTIAL до неё обязан сохраниться
        # (п.3.2 «обработать все закрытые минуты до этой границы», T10).
        # Поздний тикер исключён из наблюдений ниже — от него новых PARTIAL
        # не бывает.
        policy = WalkPolicy(observed_at=now)
        # Окно стартует от КУРСОРА (не от checked_at): касания и сбои не
        # пропускают минуты (A08, п.1.4).
        start_dt = max(state.coverage_base, ceil_to_minute(created))

        failures = _window_failures.get(outcome.id, 0)
        walk_result = None
        window_ok = False
        window_error = None
        try:
            bars = await load_outcome_window(
                exchange_client, signal, outcome, now,
                start_ms=int(start_dt.timestamp() * 1000),
            )
        except (ValueError, TypeError, OverflowError) as exc:
            window_error = exc

        if window_error is None:
            try:
                walk_result = walk_outcome_events(
                    spec, state,
                    _build_observations(bars, now, current_price,
                                        include_ticker=not is_expired),
                    policy,
                )
                window_ok = True
            except (ValueError, TypeError, OverflowError) as exc:
                # Невалидные данные окна — не «проверенные данные».
                window_error = exc

        if window_error is None and walk_result is not None:
            _window_failures.pop(outcome.id, None)
        else:
            failures += 1
            _window_failures[outcome.id] = failures
            if not is_expired and failures < WINDOW_FAILURE_LIMIT:
                logger.warning(
                    f"Outcome history incomplete: signal={signal.id}: {window_error}"
                )
                continue
            # Ticker-only fallback: the current price is still authoritative
            # for SL/TP, so we only lose the intrabar path (MFE/MAE precision).
            logger.warning(
                f"Outcome {outcome.id}: ticker-only evaluation "
                f"(window failed {failures}x, expired={is_expired})"
            )
            # R1: checked_at/курсор/качество/события сохраняются ОДНОЙ
            # транзакцией в apply_outcome_events ниже — отдельный touch до
            # пачки при сбое оставлял продвинутый checked_at без событий, и
            # после рестарта часть истории объявлялась обработанной.
            try:
                # Истёкший исход закрывается только EXPIRED-фолбэком ниже:
                # поздний тикер не участвует в оценке барьеров (п.3.2).
                fallback_observations = (
                    [] if is_expired
                    else [Observation.ticker(now, float(current_price))]
                )
                walk_result = walk_outcome_events(
                    spec, state, fallback_observations, policy,
                )
            except (ValueError, TypeError, OverflowError) as exc:
                logger.warning(
                    f"Outcome {outcome.id}: ticker-only evaluation failed: {exc}"
                )
                continue

        events = list(walk_result.events)

        # TTL fallback: покрытия границы не было (дыра/нечитаемое окно), а
        # срок вышел — закрываем по доступному тикеру с degraded-флагом
        # (п.1.4), иначе исход навсегда занимает слот портфеля.
        ttl_fallback = False
        if walk_result.new_state.phase != "CLOSED" and is_expired:
            ttl_fallback = True
            events.append(WalkEvent(
                kind=KIND_EXPIRED, price=float(current_price), share=None,
                source="ticker", bar_open=None, bar_close=None,
                effective_at=now, observed_at=now, ambiguous=False,
                reason="ttl_fallback_degraded", seq=len(events),
            ))

        # ── PnL: нога PARTIAL (в т.ч. из этого батча) + остаток ────────────
        batch_partial = None
        partial_pnl_value = None
        terminal_ev = None
        for ev in events:
            if ev.kind == KIND_PARTIAL:
                _, leg_net = _calculate_net_pnl(
                    spec.direction, entry_price, ev.price, created, ev.effective_at,
                )
                partial_pnl_value = leg_net * ev.share
                batch_partial = (ev.price, ev.share, ev.effective_at)
            elif ev.kind in TERMINAL_KINDS:
                terminal_ev = ev

        share_for_combined = (outcome.partial_share
                              if outcome.partial_share is not None
                              else config.trading.partial_tp_share)
        gross_pnl = net_pnl = None
        if terminal_ev is not None:
            gross_pnl, net_pnl = _combined_pnl(
                signal, outcome, terminal_ev.price, share_for_combined,
                terminal_ev.effective_at, created,
                batch_partial=batch_partial,
            )

        # ── Качество данных (кумулятивно, п.1.4) ───────────────────────────
        new_flags = set(walk_result.quality_flags)
        # EXPIRED по фолбэку — граница TTL не покрыта свечами: явно
        # помеченный режим неполных данных (п.1.4, п.3.2).
        if not window_ok or ttl_fallback:
            new_flags.add("degraded")
        if legacy_init:
            new_flags.add("legacy_start")
        if any(ev.source == "ticker" for ev in events):
            new_flags.add("ticker_event")
        quality = _merge_quality(outcome.execution_quality, new_flags)

        event_rows = [_gap_row(g, outcome.id, now) for g in walk_result.gaps]
        event_rows += [_event_row(ev, outcome.id) for ev in events]

        updates = {
            # checked_at/partial_at/closed_at — прежняя семантика «время
            # обработки»; модельные времена — в *_effective_at (Q2).
            "checked_at": now,
            "processed_through": walk_result.processed_through,
            "resume_from": walk_result.new_state.resume_from,
            "execution_policy_version": policy.version,
            "execution_quality": quality,
        }
        if batch_partial is not None:
            b_price, b_share, b_effective = batch_partial
            updates.update({
                "partial_at": now,
                "partial_price": b_price,
                "partial_pnl_pct": partial_pnl_value,
                "partial_share": b_share,
                "partial_effective_at": b_effective,
            })
        if terminal_ev is not None:
            updates.update({
                "status": _STATUS_BY_KIND[terminal_ev.kind],
                "close_price": terminal_ev.price,
                "pnl_pct": net_pnl,
                "closed_at": now,
                "closed_effective_at": terminal_ev.effective_at,
            })

        # ── Атомарное применение пачки (п.1.4 шаг 3) ───────────────────────
        # Ожидаемые checked_at/версия/качество берутся из ИСХОДНОГО снимка
        # (get_open_outcomes), по которому рассчитана пачка (R3, P2):
        # задержанный проход не перезаписывает результат более нового
        # (например, checked_at и degraded из этого прохода).
        applied = await db.apply_outcome_events(
            outcome.id, event_rows, updates,
            expected_status="OPEN",
            expected_has_partial=outcome.partial_at is not None,
            expected_processed_through=_aware(outcome.processed_through),
            expected_resume_from=_aware(outcome.resume_from),
            expected_checked_at=outcome.checked_at,
            expected_policy_version=outcome.execution_policy_version,
            expected_quality=outcome.execution_quality,
        )
        if not applied:
            logger.warning(
                f"Outcome {outcome.id}: execution batch skipped — state changed "
                f"concurrently or events already recorded"
            )
            continue

        # Уведомления только о ДЕЙСТВИТЕЛЬНО новых закоммиченных событиях.
        # Ошибка Telegram не откатывает торговое состояние (п.1.4 шаг 4).
        for ev in events:
            if ev.kind == KIND_PARTIAL:
                logger.info(
                    f"Partial TP: {signal.symbol} {signal.signal_type} -> fixed "
                    f"{ev.share:.0%} at {ev.price} net={partial_pnl_value:+.2f}% "
                    f"(entry={entry_price}, SL -> breakeven {entry_price}, "
                    f"TP2={signal.tp})"
                )
                await _send_partial_notification(
                    signal, ev.price, partial_pnl_value, entry_price,
                )

        if terminal_ev is not None:
            status = _STATUS_BY_KIND[terminal_ev.kind]
            high = (walk_result.candle_high if walk_result.candle_high is not None
                    else float(current_price))
            low = (walk_result.candle_low if walk_result.candle_low is not None
                   else float(current_price))
            mfe_pct, mae_pct = _calculate_excursion(
                spec.direction, entry_price, high, low,
            )
            await _finalize_closed_signal(signal, status, net_pnl, mfe_pct, mae_pct)
            if status == "EXPIRED":
                logger.info(
                    f"Outcome EXPIRED: signal={signal.id} price={terminal_ev.price} "
                    f"net={net_pnl:+.2f}% mfe={mfe_pct:.2f}% mae={mae_pct:.2f}% "
                    f"(entry={signal.close_price}, SL={signal.sl}, TP={signal.tp})"
                )
            else:
                logger.info(
                    f"Outcome RESOLVED: {signal.symbol} {signal.signal_type} -> {status} "
                    f"at {terminal_ev.price} gross={gross_pnl:+.2f}% net={net_pnl:+.2f}% "
                    f"(entry={signal.close_price}, SL={signal.sl}, TP={signal.tp}, "
                    f"partial={batch_partial is not None or outcome.partial_at is not None})"
                )
            await _send_close_notification(signal, status, terminal_ev.price, net_pnl)


async def outcome_tracker_loop() -> None:
    while True:
        try:
            await check_open_outcomes()
        except Exception as e:
            logger.warning(f"Outcome tracker error: {e}")
        await asyncio.sleep(OUTCOME_CHECK_INTERVAL_SECONDS)
