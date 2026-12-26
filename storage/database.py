"""
storage/database.py — SQLAlchemy модели и методы работы с БД
"""
import json
import os
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from sqlalchemy import Column, Integer, String, Float, DateTime, Boolean, Text, select, desc, delete, ForeignKey, text, update, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import declarative_base, sessionmaker
from loguru import logger
from config.settings import config

Base = declarative_base()


def _initial_cursor(created: Optional[datetime]) -> Optional[datetime]:
    """Начальный курсор обработки исхода (P0.1, R1).

    Первая минута, доступная для обработки: created_at, округлённый вверх
    до минуты. Общий helper для ВСЕХ реальных путей создания outcome —
    `create_outcome` и `save_signal_with_risk`: окно истории стартует от
    курсора, а не от checked_at, поэтому сбой не может пропустить минуты.
    Строки без курсора (созданные до P0.1) инициализируются в трекере с
    флагом legacy_start — без массового backfill (п.0.2 плана).
    """
    if created is None:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    floored = created.replace(second=0, microsecond=0)
    return floored if floored == created else floored + timedelta(minutes=1)


def frozen_cost_values(params=None) -> dict:
    """Колонки заморозки издержек для создания/дозаписи исхода (P0.3).

    Единый helper: создание исхода (``create_outcome``/
    ``save_signal_with_risk``) и дозапись legacy-строки в трекере используют
    одни и те же имена колонок. По умолчанию параметры берутся из
    config/окружения (``execution.costs.live_cost_params``) — ровно один раз.
    """
    if params is None:
        from execution.costs import live_cost_params
        params = live_cost_params(config)
    return {
        "cost_fee_rate": params.fee_rate,
        "cost_slippage_rate": params.slippage_rate,
        "cost_funding_rate_8h": params.funding_rate_8h,
        "cost_market_type": params.market_type,
        "cost_funding_model": params.funding_model,
        "costs_frozen_at": datetime.now(timezone.utc),
    }


class Signal(Base):
    __tablename__ = "signals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(20), nullable=False, index=True)
    timeframe = Column(String(10), nullable=False)
    signal_type = Column(String(10), nullable=False)  # BUY / SELL
    close_price = Column(Float, nullable=False)
    sl = Column(Float, nullable=True)
    tp = Column(Float, nullable=True)
    tp1 = Column(Float, nullable=True)  # уровень частичной фиксации (Partial TP)
    score = Column(Integer, default=0)
    reasons = Column(Text, nullable=True)
    confirmed = Column(Boolean, default=False)  # Подтверждён на 15M
    factor_fingerprint = Column(String(255), nullable=True, index=True)  # hash of factor combo (Task 6.1)
    confidence_v2_pct = Column(Float, nullable=True)  # abs(total_score) from confidence_v2
    confidence_v2_factors = Column(Text, nullable=True)  # JSON: [{name, weight, raw_score, weighted_score}, ...]
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    sent_at = Column(DateTime, nullable=True)
    entry_candle_open = Column(DateTime, nullable=True)  # Open time of candle when signal was created

    # Execution snapshot fields
    entry_price_source = Column(String(20), nullable=True)  # CLOSE / OPEN / MID / BID / ASK
    entry_open = Column(Float, nullable=True)  # Open price of entry candle
    entry_mid = Column(Float, nullable=True)  # (high + low) / 2 of entry candle
    entry_bid = Column(Float, nullable=True)  # Bid at signal creation
    entry_ask = Column(Float, nullable=True)  # Ask at signal creation
    entry_spread = Column(Float, nullable=True)  # ask - bid
    entry_atr = Column(Float, nullable=True)  # ATR at signal creation
    entry_tick_size = Column(Float, nullable=True)  # Minimum price increment

    # Execution latency
    signal_detected_at = Column(DateTime, nullable=True)  # When pattern was detected
    telegram_sent_at = Column(DateTime, nullable=True)  # When message was sent
    exchange_notified_at = Column(DateTime, nullable=True)  # When exchange received order (placeholder)

    # Excursion tracking
    mfe_pct = Column(Float, nullable=True)  # Maximum Favorable Excursion %
    mae_pct = Column(Float, nullable=True)  # Maximum Adverse Excursion %


class BotSetting(Base):
    __tablename__ = "bot_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class ContextSnapshotModel(Base):
    __tablename__ = "context_snapshots"

    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True)
    signal_id = Column(Integer, ForeignKey("signals.id"), nullable=True)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    verdict = Column(String(20))
    confidence = Column(Float)
    score = Column(Float)
    fear_greed = Column(Integer, nullable=True)
    funding_rate = Column(Float, nullable=True)
    long_short_ratio = Column(Float, nullable=True)
    open_interest_delta = Column(Float, nullable=True)
    news_sentiment = Column(Float, nullable=True)
    raw_json = Column(Text, nullable=True)


class SignalOutcome(Base):
    __tablename__ = "signal_outcomes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(
        Integer, ForeignKey("signals.id"), nullable=False, index=True
    )
    status = Column(String(20), nullable=False, default="OPEN")
    closed_at = Column(DateTime, nullable=True)
    close_price = Column(Float, nullable=True)
    pnl_pct = Column(Float, nullable=True)
    risk_pct = Column(Float, nullable=True)
    checked_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Partial TP: зафиксированная доля — outcome остаётся OPEN до TP2/безубытка
    # partial_at/checked_at/closed_at — СЕМАНТИКА ВРЕМЕНИ ОБРАБОТКИ сохранена
    # (Q2 ревизии 1.1): старые потребители продолжают работать как раньше.
    partial_at = Column(DateTime, nullable=True)
    partial_price = Column(Float, nullable=True)
    partial_pnl_pct = Column(Float, nullable=True)  # net PnL зафиксированной доли
    partial_share = Column(Float, nullable=True)    # доля позиции (0.5 = 50%)

    # ── P0.1 (ревизия Astra 1.1, п.1.4): аддитивные поля исполнения ────────
    # Модельные (рыночные) времена — отделены от времени обработки.
    partial_effective_at = Column(DateTime, nullable=True)  # закрытие минуты TP1
    closed_effective_at = Column(DateTime, nullable=True)   # закрытие минуты выхода
    # Правая исключающая граница обработанных минут (пропуски — в журнале GAP).
    processed_through = Column(DateTime, nullable=True)
    # Начало следующего запроса после принятого пропуска; не подменяет
    # подтверждённое покрытие processed_through.
    resume_from = Column(DateTime, nullable=True)
    execution_policy_version = Column(String(20), nullable=True)
    execution_quality = Column(String(120), nullable=True)  # "ok" / флаги через запятую

    # ── P0.3: замороженные параметры издержек сделки ──────────────────────
    # Доли (не проценты), фиксируются при СОЗДАНИИ исхода: изменившийся
    # config не влияет на уже открытую позицию между ногами (план §3.2,
    # execution/costs.py). NULL у строк, созданных до P0.3, — они получают
    # параметры из config/окружения один раз и дозаписываются первым
    # apply_outcome_events (без массового backfill).
    cost_fee_rate = Column(Float, nullable=True)          # комиссия за сторону
    cost_slippage_rate = Column(Float, nullable=True)     # slippage за сторону
    cost_funding_rate_8h = Column(Float, nullable=True)   # funding за 8h
    cost_market_type = Column(String(20), nullable=True)  # swap/future/spot
    cost_funding_model = Column(String(20), nullable=True)  # continuous/discrete_8h
    costs_frozen_at = Column(DateTime, nullable=True)
    # P0.3: итог сделки в процентах исходного номинала (сверка паритета).
    gross_pnl_pct = Column(Float, nullable=True)   # до издержек
    funding_pct = Column(Float, nullable=True)     # положительное = уплачено


class OutcomeEvent(Base):
    """Журнал событий исполнения исхода (P0.1).

    Одна строка = одно событие с устойчивым ключом: повторная запись той же
    пачки (гонка/рестарт) отсекается уникальностью event_key, а транзакция
    гарантирует «либо вся пачка, либо ничего».
    """
    __tablename__ = "outcome_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    outcome_id = Column(
        Integer, ForeignKey("signal_outcomes.id"), nullable=False, index=True
    )
    event_key = Column(String(160), nullable=False, unique=True)
    kind = Column(String(20), nullable=False)       # PARTIAL/SL/BE/TP2/EXPIRED/GAP
    price = Column(Float, nullable=True)            # уровень барьера (GAP → NULL)
    share = Column(Float, nullable=True)            # доля для PARTIAL
    source = Column(String(10), nullable=False)     # candle | ticker | gap
    bar_open = Column(DateTime, nullable=True)
    bar_close = Column(DateTime, nullable=True)
    effective_at = Column(DateTime, nullable=True)  # модельное время события
    observed_at = Column(DateTime, nullable=False)  # когда данные получены
    ambiguous = Column(Boolean, default=False, nullable=False)
    reason = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class SignalCandidate(Base):
    """Every signal_engine.evaluate() call — pass OR fail.

    Enables feature analysis, walk-forward validation, and probability calibration
    on the full candidate population, not just passed signals.
    """
    __tablename__ = "signal_candidates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(20), nullable=False, index=True)
    timeframe = Column(String(10), nullable=False)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    # Outcome tracking (filled later by outcome_tracker)
    outcome = Column(String(20), nullable=True)  # HIT_TP / HIT_SL / EXPIRED
    pnl_pct = Column(Float, nullable=True)
    outcome_signal_id = Column(Integer, ForeignKey("signals.id"), nullable=True)

    # What the engine decided
    signal_type = Column(String(10), nullable=True)  # BUY / SELL / null (NO_SIGNAL)
    rejection_reason = Column(String(50), nullable=True)  # ENGINE_ADX_FLAT / null (passed)
    score = Column(Integer, nullable=True)

    # All 7 factor strengths (raw, -1.0 to 1.0)
    st_strength = Column(Float, nullable=True)
    ema_strength = Column(Float, nullable=True)
    macd_strength = Column(Float, nullable=True)
    rsi_strength = Column(Float, nullable=True)
    vol_strength = Column(Float, nullable=True)
    adx_strength = Column(Float, nullable=True)
    dmi_strength = Column(Float, nullable=True)

    # Weighted composite
    weighted_score = Column(Float, nullable=True)

    # Raw indicator values
    adx = Column(Float, nullable=True)
    rsi = Column(Float, nullable=True)
    ema_fast = Column(Float, nullable=True)
    ema_slow = Column(Float, nullable=True)
    ema_trend = Column(Float, nullable=True)
    macd_hist = Column(Float, nullable=True)
    dmi_plus = Column(Float, nullable=True)
    dmi_minus = Column(Float, nullable=True)
    atr = Column(Float, nullable=True)
    close_price = Column(Float, nullable=True)
    volume = Column(Float, nullable=True)
    volume_sma = Column(Float, nullable=True)
    supertrend_direction = Column(Integer, nullable=True)

    # Regime context
    regime = Column(String(20), nullable=True)
    regime_confidence = Column(Float, nullable=True)

    # Gate that stopped the candidate (null = passed all gates)
    blocked_gate = Column(String(50), nullable=True, index=True)

    # Metadata
    factor_fingerprint = Column(String(255), nullable=True, index=True)
    confidence_v2_pct = Column(Float, nullable=True)
    has_trigger = Column(Boolean, nullable=True)
    has_leading_trigger = Column(Boolean, nullable=True)
    mtf_aligned = Column(Boolean, nullable=True)


class DecisionTrace(Base):
    """One row per pipeline pass — full funnel decision trace.

    Records pass/fail of every gate for a single candidate evaluation.
    Enables funnel analysis, counterfactual reasoning, and ML training
    on the complete decision space (not just passed signals).
    """
    __tablename__ = "decision_traces"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(20), nullable=False, index=True)
    timeframe = Column(String(10), nullable=False)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    # Gate results (True=PASS, False=BLOCKED, None=NOT_RUN)
    gate_cooldown = Column(Boolean, nullable=True)
    gate_portfolio_risk = Column(Boolean, nullable=True)
    gate_btc_global_trend = Column(Boolean, nullable=True)
    gate_indicators = Column(Boolean, nullable=True)
    gate_confirm_tf = Column(Boolean, nullable=True)
    gate_signal_engine = Column(Boolean, nullable=True)
    gate_distance_filter = Column(Boolean, nullable=True)
    gate_tp_path = Column(Boolean, nullable=True)
    gate_mtf_alignment = Column(Boolean, nullable=True)
    gate_btc_correlation = Column(Boolean, nullable=True)
    gate_eth_correlation = Column(Boolean, nullable=True)
    gate_volatility = Column(Boolean, nullable=True)
    gate_context_timeout = Column(Boolean, nullable=True)
    gate_context_block = Column(Boolean, nullable=True)
    gate_context_min_verdict = Column(Boolean, nullable=True)
    gate_news = Column(Boolean, nullable=True)
    gate_sl_distance = Column(Boolean, nullable=True)
    gate_rr_guard = Column(Boolean, nullable=True)
    gate_no_trade_zones = Column(Boolean, nullable=True)
    gate_dynamic_risk = Column(Boolean, nullable=True)
    gate_confidence_v2 = Column(Boolean, nullable=True)
    gate_dedup = Column(Boolean, nullable=True)
    gate_compression_block = Column(Boolean, nullable=True)
    # Structural gates (Scenario Forensics)
    gate_structure_alignment = Column(Boolean, nullable=True)
    gate_sweep_required = Column(Boolean, nullable=True)
    gate_regime_block = Column(Boolean, nullable=True)

    # Pipeline outcome
    final_stage = Column(String(50), nullable=True)  # last gate reached
    blocked_reason = Column(String(200), nullable=True)
    signal_generated = Column(Boolean, default=False)

    # Signal details (only when signal_generated=True)
    signal_type = Column(String(10), nullable=True)  # BUY / SELL
    score = Column(Integer, nullable=True)
    close_price = Column(Float, nullable=True)
    sl = Column(Float, nullable=True)
    tp = Column(Float, nullable=True)

    # ── Feature Snapshot (25 fields) ─────────────────────────────────
    # Raw indicator values at signal time
    adx = Column(Float, nullable=True)
    rsi = Column(Float, nullable=True)
    ema_short = Column(Float, nullable=True)     # ema_fast
    ema_long = Column(Float, nullable=True)      # ema_slow
    ema_spread_pct = Column(Float, nullable=True) # (ema_fast - ema_slow) / ema_slow * 100
    macd_hist = Column(Float, nullable=True)
    supertrend_direction = Column(Integer, nullable=True)
    volume_ratio = Column(Float, nullable=True)   # volume / volume_sma

    # Factor strengths (raw -1.0 to 1.0)
    dmi_strength = Column(Float, nullable=True)
    ema_strength = Column(Float, nullable=True)

    # Score / confidence
    signal_score = Column(Integer, nullable=True)
    confidence = Column(Float, nullable=True)     # confidence_v2 confidence_pct

    # Market context
    regime = Column(String(20), nullable=True)
    direction = Column(String(10), nullable=True)  # BUY / SELL

    # SL/TP metrics
    sl_source = Column(String(20), nullable=True)  # bos / atr / structural
    tp_distance_pct = Column(Float, nullable=True)  # (tp - entry) / entry * 100
    sl_distance_pct = Column(Float, nullable=True)  # (entry - sl) / entry * 100
    rr_ratio = Column(Float, nullable=True)         # reward / risk

    # Structure / liquidity
    has_bos = Column(Boolean, nullable=True)
    has_sweep = Column(Boolean, nullable=True)
    has_ob = Column(Boolean, nullable=True)
    ob_distance_pct = Column(Float, nullable=True)  # distance to nearest OB %

    # Context / multi-timeframe
    context_score = Column(Float, nullable=True)
    btc_trend_strength = Column(Float, nullable=True)  # btc_price / btc_ema200
    mtf_alignment_score = Column(Float, nullable=True)  # aligned_htf / required

    # ── Normalized features (v2.4.0 — Decision Intelligence) ────────
    atr_pct = Column(Float, nullable=True)              # atr / close * 100
    ema_slope_3 = Column(Float, nullable=True)           # EMA % change over 3 bars
    ema_slope_5 = Column(Float, nullable=True)           # EMA % change over 5 bars
    nearest_support_pct = Column(Float, nullable=True)   # distance to nearest support %
    nearest_resistance_pct = Column(Float, nullable=True) # distance to nearest resistance %
    regime_confidence = Column(Float, nullable=True)     # regime detection confidence
    gate_path = Column(Text, nullable=True)              # JSON: ordered gate outcome sequence

    # ── Strategy version + config snapshot ───────────────────────────
    strategy_version = Column(String(20), nullable=True)
    config_snapshot = Column(Text, nullable=True)  # JSON: key params

    # ── P1.5: наблюдаемость сетапа/окружения (A11) ───────────────────
    # Причинные ID/времена/уровни из SetupContract (P1.1/P1.2) плоскими
    # колонками для срезов + полный JSON-снимок контракта.
    causal_kind = Column(String(20), nullable=True)     # sweep | bos
    causal_ref = Column(String(160), nullable=True)     # стабильный ID уровня
    causal_level = Column(Float, nullable=True)
    causal_age_bars = Column(Integer, nullable=True)
    trigger_kind = Column(String(20), nullable=True)
    trigger_ref = Column(String(160), nullable=True)
    trigger_age_bars = Column(Integer, nullable=True)
    trigger_fresh = Column(Boolean, nullable=True)
    zone_kind = Column(String(10), nullable=True)       # ob | fvg
    zone_ref = Column(String(160), nullable=True)
    zone_top = Column(Float, nullable=True)
    zone_bottom = Column(Float, nullable=True)
    contract_version = Column(String(20), nullable=True)
    contract_complete = Column(Boolean, nullable=True)
    setup_contract = Column(Text, nullable=True)        # JSON-снимок контракта
    config_hash = Column(String(64), nullable=True)     # sha256 конфиг-снимка
    htf_direction = Column(String(20), nullable=True)   # bullish/bearish/neutral
    causal_sl = Column(Float, nullable=True)            # фактический SL плана

    # Linked signal for outcome tracking
    signal_id = Column(Integer, ForeignKey("signals.id"), nullable=True, index=True)
    candidate_id = Column(Integer, ForeignKey("signal_candidates.id"), nullable=True, index=True)

    # Outcome tracking (filled later)
    outcome = Column(String(20), nullable=True)  # HIT_TP / HIT_SL / EXPIRED
    pnl_pct = Column(Float, nullable=True)

    # Execution snapshot (JSON)
    execution_snapshot = Column(Text, nullable=True)  # JSON: ExecutionSnapshot data

    # Hypothesis snapshot (JSON) — for ScenarioMemory tracking
    hypothesis_snapshot = Column(Text, nullable=True)

    # B-011: Full feature snapshot (JSON) — preserves all V2 features
    feature_snapshot = Column(Text, nullable=True)  # JSON: Hypothesis data


class SweptLevel(Base):
    """is_swept (spec v2.4) — персистентный дедуп сбитых уровней.

    Once a sweep at a given level produced a signal, that level is "dead"
    for ``swept_level_ttl_bars`` — a later sweep of the SAME level must not
    re-enter. Survives restarts (unlike the in-cycle LiquidityLevel.swept flag).
    """
    __tablename__ = "swept_levels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(20), nullable=False, index=True)
    timeframe = Column(String(10), nullable=False)
    level_price = Column(Float, nullable=False)
    direction = Column(String(10), nullable=False)  # bullish / bearish (sweep type)
    swept_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    expires_at = Column(DateTime, nullable=False, index=True)


class Database:
    def __init__(self):
        os.makedirs("data", exist_ok=True)
        self._engine = create_async_engine(
            config.database_url,
            echo=False,
        )
        self._session_factory = sessionmaker(
            self._engine, class_=AsyncSession, expire_on_commit=False
        )

    async def init(self):
        """Создаём таблицы при первом запуске + миграции"""
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await self._migrate()
        logger.info("Database initialized")

    async def _migrate(self):
        """Добавляем отсутствующие колонки в существующие таблицы."""
        # PRAGMA is SQLite-specific; skip for PostgreSQL/other engines
        if self._engine.name != "sqlite":
            logger.debug(f"Skipping PRAGMA migrations for engine: {self._engine.name}")
            return
        async with self._engine.connect() as conn:
            # signals.factor_fingerprint (Task 6.1)
            result = await conn.execute(
                text("PRAGMA table_info(signals)")
            )
            columns = [row[1] for row in result.fetchall()]
            if "factor_fingerprint" not in columns:
                await conn.execute(
                    text("ALTER TABLE signals ADD COLUMN factor_fingerprint VARCHAR(255)")
                )
                await conn.commit()
                logger.info("Migration: added signals.factor_fingerprint")

            # signal_outcomes.risk_pct (portfolio risk gate)
            result = await conn.execute(
                text("PRAGMA table_info(signal_outcomes)")
            )
            outcome_columns = [row[1] for row in result.fetchall()]
            if "risk_pct" not in outcome_columns:
                await conn.execute(
                    text("ALTER TABLE signal_outcomes ADD COLUMN risk_pct FLOAT")
                )
                await conn.commit()
                logger.info("Migration: added signal_outcomes.risk_pct")

            # Partial TP: signals.tp1 + состояние частичной фиксации в outcome
            result = await conn.execute(
                text("PRAGMA table_info(signals)")
            )
            sig_ptp_columns = [row[1] for row in result.fetchall()]
            if "tp1" not in sig_ptp_columns:
                await conn.execute(
                    text("ALTER TABLE signals ADD COLUMN tp1 FLOAT")
                )
                await conn.commit()
                logger.info("Migration: added signals.tp1")
            result = await conn.execute(
                text("PRAGMA table_info(signal_outcomes)")
            )
            ptp_columns = [row[1] for row in result.fetchall()]
            for col_name, col_type in {
                "partial_at": "DATETIME",
                "partial_price": "FLOAT",
                "partial_pnl_pct": "FLOAT",
                "partial_share": "FLOAT",
            }.items():
                if col_name not in ptp_columns:
                    await conn.execute(
                        text(f"ALTER TABLE signal_outcomes ADD COLUMN {col_name} {col_type}")
                    )
                    await conn.commit()
                    logger.info(f"Migration: added signal_outcomes.{col_name}")

            # ── P0.1: аддитивные поля исполнения (ревизия Astra 1.1) ───────
            # Только ADD COLUMN, без UPDATE/backfill старых строк (п.0.2 плана).
            result = await conn.execute(
                text("PRAGMA table_info(signal_outcomes)")
            )
            p01_columns = [row[1] for row in result.fetchall()]
            for col_name, col_type in {
                "partial_effective_at": "DATETIME",
                "closed_effective_at": "DATETIME",
                "processed_through": "DATETIME",
                "resume_from": "DATETIME",
                "execution_policy_version": "VARCHAR(20)",
                "execution_quality": "VARCHAR(120)",
            }.items():
                if col_name not in p01_columns:
                    await conn.execute(
                        text(f"ALTER TABLE signal_outcomes ADD COLUMN {col_name} {col_type}")
                    )
                    await conn.commit()
                    logger.info(f"Migration: added signal_outcomes.{col_name}")

            # ── P0.3: замороженные параметры издержек (аддитивно) ─────────
            # Только ADD COLUMN, без backfill: legacy-строки получают
            # параметры из config при первом проходе и дозаписываются.
            result = await conn.execute(
                text("PRAGMA table_info(signal_outcomes)")
            )
            p03_columns = [row[1] for row in result.fetchall()]
            for col_name, col_type in {
                "cost_fee_rate": "FLOAT",
                "cost_slippage_rate": "FLOAT",
                "cost_funding_rate_8h": "FLOAT",
                "cost_market_type": "VARCHAR(20)",
                "cost_funding_model": "VARCHAR(20)",
                "costs_frozen_at": "DATETIME",
                "gross_pnl_pct": "FLOAT",
                "funding_pct": "FLOAT",
            }.items():
                if col_name not in p03_columns:
                    await conn.execute(
                        text(f"ALTER TABLE signal_outcomes ADD COLUMN {col_name} {col_type}")
                    )
                    await conn.commit()
                    logger.info(f"Migration: added signal_outcomes.{col_name}")

            # signals.confidence_v2_pct + confidence_v2_factors
            result = await conn.execute(
                text("PRAGMA table_info(signals)")
            )
            sig_columns = [row[1] for row in result.fetchall()]
            if "confidence_v2_pct" not in sig_columns:
                await conn.execute(
                    text("ALTER TABLE signals ADD COLUMN confidence_v2_pct FLOAT")
                )
                await conn.commit()
                logger.info("Migration: added signals.confidence_v2_pct")
            if "confidence_v2_factors" not in sig_columns:
                await conn.execute(
                    text("ALTER TABLE signals ADD COLUMN confidence_v2_factors TEXT")
                )
                await conn.commit()
                logger.info("Migration: added signals.confidence_v2_factors")

            # signal_candidates.outcome_signal_id → already exists via save_candidate
            # decision_traces table created by create_all above

            # ── Decision trace feature snapshot columns (v2.4.0) ───
            result = await conn.execute(
                text("PRAGMA table_info(decision_traces)")
            )
            trace_columns = [row[1] for row in result.fetchall()]
            trace_migrations = {
                "adx": "FLOAT", "rsi": "FLOAT", "ema_short": "FLOAT",
                "ema_long": "FLOAT", "ema_spread_pct": "FLOAT",
                "macd_hist": "FLOAT", "supertrend_direction": "INTEGER",
                "volume_ratio": "FLOAT", "dmi_strength": "FLOAT",
                "ema_strength": "FLOAT", "signal_score": "INTEGER",
                "confidence": "FLOAT", "regime": "VARCHAR(20)",
                "direction": "VARCHAR(10)", "sl_source": "VARCHAR(20)",
                "tp_distance_pct": "FLOAT", "sl_distance_pct": "FLOAT",
                "rr_ratio": "FLOAT", "has_bos": "BOOLEAN",
                "has_sweep": "BOOLEAN", "has_ob": "BOOLEAN",
                "ob_distance_pct": "FLOAT", "context_score": "FLOAT",
                "btc_trend_strength": "FLOAT", "mtf_alignment_score": "FLOAT",
                "strategy_version": "VARCHAR(20)", "config_snapshot": "TEXT",
                # P1.5: причинные ID/уровни сетапа + config hash
                "causal_kind": "VARCHAR(20)", "causal_ref": "VARCHAR(160)",
                "causal_level": "FLOAT", "causal_age_bars": "INTEGER",
                "trigger_kind": "VARCHAR(20)", "trigger_ref": "VARCHAR(160)",
                "trigger_age_bars": "INTEGER", "trigger_fresh": "BOOLEAN",
                "zone_kind": "VARCHAR(10)", "zone_ref": "VARCHAR(160)",
                "zone_top": "FLOAT", "zone_bottom": "FLOAT",
                "contract_version": "VARCHAR(20)", "contract_complete": "BOOLEAN",
                "setup_contract": "TEXT", "config_hash": "VARCHAR(64)",
                "htf_direction": "VARCHAR(20)", "causal_sl": "FLOAT",
                # Decision Intelligence (v2.4.0)
                "atr_pct": "FLOAT", "ema_slope_3": "FLOAT", "ema_slope_5": "FLOAT",
                "nearest_support_pct": "FLOAT", "nearest_resistance_pct": "FLOAT",
                "regime_confidence": "FLOAT", "gate_path": "TEXT",
                # Structural gates (Scenario Forensics)
                "gate_structure_alignment": "BOOLEAN",
                "gate_sweep_required": "BOOLEAN",
                "gate_regime_block": "BOOLEAN",
                # B-011: Full feature snapshot
                "feature_snapshot": "TEXT",
                "hypothesis_snapshot": "TEXT",
            }
            for col_name, col_type in trace_migrations.items():
                if col_name not in trace_columns:
                    await conn.execute(
                        text(f"ALTER TABLE decision_traces ADD COLUMN {col_name} {col_type}")
                    )
                    await conn.commit()
                    logger.info(f"Migration: added decision_traces.{col_name}")

    async def save_signal(
        self,
        symbol: str,
        timeframe: str,
        signal_type: str,
        close_price: float,
        sl: Optional[float],
        tp: Optional[float],
        score: int,
        reasons: List[str],
        confirmed: bool = False,
        factor_fingerprint: Optional[str] = None,
        confidence_v2_pct: Optional[float] = None,
        confidence_v2_factors: Optional[list] = None,
        entry_candle_open: Optional[datetime] = None,
        # Execution snapshot fields
        entry_price_source: Optional[str] = None,
        entry_open: Optional[float] = None,
        entry_mid: Optional[float] = None,
        entry_bid: Optional[float] = None,
        entry_ask: Optional[float] = None,
        entry_spread: Optional[float] = None,
        entry_atr: Optional[float] = None,
        entry_tick_size: Optional[float] = None,
        signal_detected_at: Optional[datetime] = None,
        telegram_sent_at: Optional[datetime] = None,
        exchange_notified_at: Optional[datetime] = None,
        tp1: Optional[float] = None,
    ) -> Signal:
        async with self._session_factory() as session:
            factors_json = json.dumps(confidence_v2_factors) if confidence_v2_factors else None
            sig = Signal(
                symbol=symbol,
                timeframe=timeframe,
                signal_type=signal_type,
                close_price=close_price,
                sl=sl,
                tp=tp,
                tp1=tp1,
                score=score,
                reasons="\n".join(reasons),
                confirmed=confirmed,
                factor_fingerprint=factor_fingerprint,
                confidence_v2_pct=confidence_v2_pct,
                confidence_v2_factors=factors_json,
                sent_at=datetime.now(timezone.utc),
                entry_candle_open=entry_candle_open,
                entry_price_source=entry_price_source,
                entry_open=entry_open,
                entry_mid=entry_mid,
                entry_bid=entry_bid,
                entry_ask=entry_ask,
                entry_spread=entry_spread,
                entry_atr=entry_atr,
                entry_tick_size=entry_tick_size,
                signal_detected_at=signal_detected_at,
                telegram_sent_at=telegram_sent_at,
                exchange_notified_at=exchange_notified_at,
            )
            session.add(sig)
            await session.commit()
            await session.refresh(sig)
            return sig

    async def save_signal_with_risk(
        self, *, risk_pct: float, **signal_values
    ) -> tuple[Optional[Signal], Optional[str]]:
        """Check current limits and persist signal, outcome, cooldown in one transaction."""
        import math
        from strategy.signal_evaluator import get_cooldown_minutes

        if not math.isfinite(risk_pct) or risk_pct <= 0:
            return None, "invalid new risk"
        symbol = signal_values["symbol"]
        timeframe = signal_values["timeframe"]
        async with self._session_factory() as session:
            # A read-only asyncio lock is insufficient: writers must be serialized.
            if self._engine.dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            elif self._engine.dialect.name == "postgresql":
                await session.execute(text(
                    "LOCK TABLE signal_outcomes IN SHARE ROW EXCLUSIVE MODE"
                ))
            else:
                raise RuntimeError("Atomic portfolio gate supports SQLite/PostgreSQL only")

            rows = list((await session.execute(
                select(SignalOutcome, Signal.symbol)
                .outerjoin(Signal, SignalOutcome.signal_id == Signal.id)
                .where(SignalOutcome.status == "OPEN")
            )).all())
            if any(active_symbol is None for _, active_symbol in rows):
                return None, "orphan_open_outcome: reconcile OPEN outcomes before admission"
            same_symbol = sum(1 for _, active_symbol in rows if active_symbol == symbol)
            if same_symbol >= config.max_active_signals_per_symbol:
                return None, f"symbol_limit: {same_symbol}/{config.max_active_signals_per_symbol}"
            if len(rows) >= config.max_active_signals:
                return None, f"active_limit: {len(rows)}/{config.max_active_signals}"
            if any(row.risk_pct is None or not math.isfinite(row.risk_pct) or row.risk_pct <= 0
                   for row, _ in rows):
                return None, "unknown_open_risk: reconcile OPEN outcomes before admission"
            current_risk = sum(row.risk_pct for row, _ in rows)
            if round(current_risk + risk_pct, 10) > config.max_portfolio_risk_pct:
                return None, (f"risk_budget: {current_risk:.4f}+{risk_pct:.4f}"
                              f">{config.max_portfolio_risk_pct:.4f}")

            now = datetime.now(timezone.utc)

            # ── P1.4: совокупный направленный риск и дневной лимит потерь ──
            # Набор связанных крипто-рисков: сумма риска всех OPEN одного
            # направления не превышает max_directional_risk_pct. Проверка
            # внутри той же транзакции, что и допуск (race-safe).
            direction = (
                "BUY" if str(signal_values.get("signal_type", "")).upper() == "BUY"
                else "SELL"
            )
            dir_rows = (await session.execute(
                select(SignalOutcome.risk_pct, Signal.signal_type)
                .join(Signal, SignalOutcome.signal_id == Signal.id)
                .where(SignalOutcome.status == "OPEN")
            )).all()
            same_direction_risk = sum(
                float(row_risk or 0.0)
                for row_risk, row_type in dir_rows
                if str(row_type).upper() == direction
            )
            dir_cap = config.risk_engine.max_directional_risk_pct
            if dir_cap > 0 and same_direction_risk + risk_pct > dir_cap + 1e-9:
                return None, (
                    f"directional_risk: {same_direction_risk:.4f}+{risk_pct:.4f}"
                    f">{dir_cap:.4f} ({direction})"
                )

            daily_cap = config.risk_engine.daily_loss_limit_pct
            if daily_cap > 0:
                day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                realized = float((await session.execute(
                    select(func.coalesce(func.sum(SignalOutcome.pnl_pct), 0.0))
                    .where(
                        SignalOutcome.status != "OPEN",
                        SignalOutcome.closed_at.is_not(None),
                        SignalOutcome.closed_at >= day_start,
                    )
                )).scalar_one() or 0.0)
                if realized <= -daily_cap:
                    return None, (
                        f"daily_loss_limit: realized {realized:.2f}% "
                        f"<= -{daily_cap:.2f}% (UTC day)"
                    )

            key = f"cooldown:{symbol}:{timeframe}"
            cooldown = await session.get(BotSetting, key)
            if cooldown is not None:
                try:
                    last = datetime.fromisoformat(cooldown.value)
                except (TypeError, ValueError):
                    return None, "invalid_persisted_cooldown"
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                minutes = get_cooldown_minutes(
                    timeframe, config.signal_cooldown_minutes,
                    config.signal_cooldown_tf_multiplier,
                )
                if (now - last).total_seconds() < minutes * 60:
                    return None, f"cooldown: {minutes}m"

            values = dict(signal_values)
            values["reasons"] = "\n".join(values["reasons"])
            factors = values.get("confidence_v2_factors")
            values["confidence_v2_factors"] = json.dumps(factors) if factors else None
            values["sent_at"] = now
            signal = Signal(**values)
            session.add(signal)
            await session.flush()
            # R1: production-путь создания тоже инициализирует курсор — иначе
            # даже новый live-сигнал первый проход идёт как legacy от
            # checked_at и история после сбоя теряется (общий helper).
            session.add(SignalOutcome(
                signal_id=signal.id, status="OPEN", risk_pct=risk_pct,
                processed_through=_initial_cursor(signal.created_at or now),
                **frozen_cost_values(),
            ))
            if cooldown is None:
                session.add(BotSetting(key=key, value=now.isoformat(), updated_at=now))
            else:
                cooldown.value = now.isoformat()
                cooldown.updated_at = now
            await session.commit()
            return signal, None

    async def save_candidate(
        self,
        symbol: str,
        timeframe: str,
        *,
        signal_type: Optional[str] = None,
        rejection_reason: Optional[str] = None,
        score: Optional[int] = None,
        # Factor strengths
        st_strength: Optional[float] = None,
        ema_strength: Optional[float] = None,
        macd_strength: Optional[float] = None,
        rsi_strength: Optional[float] = None,
        vol_strength: Optional[float] = None,
        adx_strength: Optional[float] = None,
        dmi_strength: Optional[float] = None,
        weighted_score: Optional[float] = None,
        # Raw indicators
        adx: Optional[float] = None,
        rsi: Optional[float] = None,
        ema_fast: Optional[float] = None,
        ema_slow: Optional[float] = None,
        ema_trend: Optional[float] = None,
        macd_hist: Optional[float] = None,
        dmi_plus: Optional[float] = None,
        dmi_minus: Optional[float] = None,
        atr: Optional[float] = None,
        close_price: Optional[float] = None,
        volume: Optional[float] = None,
        volume_sma: Optional[float] = None,
        supertrend_direction: Optional[int] = None,
        # Regime
        regime: Optional[str] = None,
        regime_confidence: Optional[float] = None,
        # Gate / metadata
        blocked_gate: Optional[str] = None,
        factor_fingerprint: Optional[str] = None,
        confidence_v2_pct: Optional[float] = None,
        has_trigger: Optional[bool] = None,
        has_leading_trigger: Optional[bool] = None,
        mtf_aligned: Optional[bool] = None,
    ) -> SignalCandidate:
        """Log every evaluate() call — pass or fail."""
        async with self._session_factory() as session:
            cand = SignalCandidate(
                symbol=symbol,
                timeframe=timeframe,
                signal_type=signal_type,
                rejection_reason=rejection_reason,
                score=score,
                st_strength=st_strength,
                ema_strength=ema_strength,
                macd_strength=macd_strength,
                rsi_strength=rsi_strength,
                vol_strength=vol_strength,
                adx_strength=adx_strength,
                dmi_strength=dmi_strength,
                weighted_score=weighted_score,
                adx=adx,
                rsi=rsi,
                ema_fast=ema_fast,
                ema_slow=ema_slow,
                ema_trend=ema_trend,
                macd_hist=macd_hist,
                dmi_plus=dmi_plus,
                dmi_minus=dmi_minus,
                atr=atr,
                close_price=close_price,
                volume=volume,
                volume_sma=volume_sma,
                supertrend_direction=supertrend_direction,
                regime=regime,
                regime_confidence=regime_confidence,
                blocked_gate=blocked_gate,
                factor_fingerprint=factor_fingerprint,
                confidence_v2_pct=confidence_v2_pct,
                has_trigger=has_trigger,
                has_leading_trigger=has_leading_trigger,
                mtf_aligned=mtf_aligned,
            )
            session.add(cand)
            await session.commit()
            await session.refresh(cand)
            return cand

    async def update_candidate_outcome(
        self, candidate_id: int, outcome: str, pnl_pct: float, signal_id: Optional[int] = None
    ) -> None:
        """Link an outcome (HIT_TP/HIT_SL/EXPIRED) to a candidate row."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalCandidate).where(SignalCandidate.id == candidate_id)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.outcome = outcome
                row.pnl_pct = pnl_pct
                row.outcome_signal_id = signal_id
                await session.commit()

    async def link_latest_candidate(
        self, symbol: str, timeframe: str, signal_id: int, factor_fingerprint: str
    ) -> None:
        """Link the most recent candidate (no signal_id yet) to a saved signal.

        Called after save_signal() in scanner to connect the candidate row
        with its outcome tracking.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalCandidate)
                .where(
                    SignalCandidate.symbol == symbol,
                    SignalCandidate.timeframe == timeframe,
                    SignalCandidate.outcome_signal_id.is_(None),
                    SignalCandidate.signal_type.isnot(None),
                )
                .order_by(SignalCandidate.timestamp.desc())
                .limit(1)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.outcome_signal_id = signal_id
                row.factor_fingerprint = factor_fingerprint
                await session.commit()

    async def update_candidate_outcome_by_signal(
        self, signal_id: int, outcome: str, pnl_pct: float
    ) -> None:
        """Update candidate outcome by linked signal_id (called by outcome_tracker)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalCandidate).where(SignalCandidate.outcome_signal_id == signal_id)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.outcome = outcome
                row.pnl_pct = pnl_pct
                await session.commit()

    async def get_last_signal(self, symbol: str, timeframe: str) -> Optional[Signal]:
        """Последний сигнал по символу и таймфрейму"""
        async with self._session_factory() as session:
            result = await session.execute(
                select(Signal)
                .where(Signal.symbol == symbol, Signal.timeframe == timeframe)
                .order_by(desc(Signal.created_at))
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def get_recent_signals(self, limit: int = 10) -> List[Signal]:
        """Последние N сигналов"""
        async with self._session_factory() as session:
            result = await session.execute(
                select(Signal).order_by(desc(Signal.created_at)).limit(limit)
            )
            return list(result.scalars().all())

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self._session_factory() as session:
            result = await session.execute(
                select(BotSetting).where(BotSetting.key == key)
            )
            row = result.scalar_one_or_none()
            return row.value if row else default

    async def set_setting(self, key: str, value: str):
        async with self._session_factory() as session:
            result = await session.execute(
                select(BotSetting).where(BotSetting.key == key)
            )
            row = result.scalar_one_or_none()
            if row:
                row.value = value
                row.updated_at = datetime.now(timezone.utc)
            else:
                session.add(BotSetting(key=key, value=value))
            await session.commit()

    async def get_cooldown(
        self, symbol: str, timeframe: str
    ) -> Optional[datetime]:
        key = f"cooldown:{symbol}:{timeframe}"
        val = await self.get_setting(key, "")
        if not val:
            return None
        try:
            return datetime.fromisoformat(val)
        except ValueError:
            return None

    async def set_cooldown(
        self, symbol: str, timeframe: str, ts: datetime
    ) -> None:
        key = f"cooldown:{symbol}:{timeframe}"
        await self.set_setting(key, ts.isoformat())

    # ── is_swept: персистентный дедуп сбитых уровней (spec v2.4) ───────
    async def mark_level_swept(
        self,
        symbol: str,
        timeframe: str,
        level_price: float,
        direction: str,
        ttl_minutes: int,
    ) -> None:
        """Record that ``level_price`` was swept and produced a signal.

        The level is dead for ``ttl_minutes`` — later sweeps of the same
        level are blocked by ``already_swept``.
        """
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=ttl_minutes)
        async with self._session_factory() as session:
            session.add(SweptLevel(
                symbol=symbol,
                timeframe=timeframe,
                level_price=level_price,
                direction=direction,
                swept_at=now,
                expires_at=expires,
            ))
            await session.commit()

    async def is_level_swept(
        self,
        symbol: str,
        timeframe: str,
        level_price: float,
        direction: str,
        tolerance_pct: float,
    ) -> bool:
        """True if a sweep of the SAME level already produced a signal.

        Matches on symbol+timeframe+direction and level within
        ``tolerance_pct`` (percent of level_price), among non-expired records.
        """
        now = datetime.now(timezone.utc)
        lo = level_price * (1 - tolerance_pct / 100.0)
        hi = level_price * (1 + tolerance_pct / 100.0)
        async with self._session_factory() as session:
            result = await session.execute(
                select(SweptLevel).where(
                    SweptLevel.symbol == symbol,
                    SweptLevel.timeframe == timeframe,
                    SweptLevel.direction == direction,
                    SweptLevel.level_price >= lo,
                    SweptLevel.level_price <= hi,
                    SweptLevel.expires_at > now,
                ).limit(1)
            )
            return result.scalar_one_or_none() is not None

    async def cleanup_expired_swept(self) -> int:
        """Delete expired swept levels (housekeeping). Returns rows deleted."""
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            result = await session.execute(
                delete(SweptLevel).where(SweptLevel.expires_at <= now)
            )
            await session.commit()
            return result.rowcount or 0

    async def get_dynamic_symbols(self) -> Optional[list[str]]:
        """None — динамический список не задан, использовать env SYMBOLS."""
        val = await self.get_setting("dynamic_symbols", "")
        if not val:
            return None
        return [s.strip() for s in val.split(",") if s.strip()]

    async def set_dynamic_symbols(self, symbols: list[str]) -> None:
        await self.set_setting("dynamic_symbols", ",".join(symbols))

    async def get_disabled_symbols(self) -> Optional[list[str]]:
        """None — список отключённых символов не задан."""
        val = await self.get_setting("disabled_symbols", "")
        if not val:
            return None
        return [s.strip() for s in val.split(",") if s.strip()]

    async def set_disabled_symbols(self, symbols: list[str]) -> None:
        await self.set_setting("disabled_symbols", ",".join(symbols))

    async def save_context_snapshot(
        self,
        symbol: str,
        signal_id: Optional[int],
        verdict: str,
        confidence: float,
        score: float,
        fear_greed: Optional[int] = None,
        funding_rate: Optional[float] = None,
        long_short_ratio: Optional[float] = None,
        open_interest_delta: Optional[float] = None,
        news_sentiment: Optional[float] = None,
        raw_json: Optional[str] = None,
    ) -> ContextSnapshotModel:
        async with self._session_factory() as session:
            snap = ContextSnapshotModel(
                symbol=symbol,
                signal_id=signal_id,
                verdict=verdict,
                confidence=confidence,
                score=score,
                fear_greed=fear_greed,
                funding_rate=funding_rate,
                long_short_ratio=long_short_ratio,
                open_interest_delta=open_interest_delta,
                news_sentiment=news_sentiment,
                raw_json=raw_json,
            )
            session.add(snap)
            await session.commit()
            await session.refresh(snap)
            return snap

    async def save_decision_trace(
        self,
        symbol: str,
        timeframe: str,
        *,
        gate_results: dict[str, Optional[bool]],
        final_stage: Optional[str] = None,
        blocked_reason: Optional[str] = None,
        signal_generated: bool = False,
        signal_type: Optional[str] = None,
        score: Optional[int] = None,
        close_price: Optional[float] = None,
        sl: Optional[float] = None,
        tp: Optional[float] = None,
        signal_id: Optional[int] = None,
        candidate_id: Optional[int] = None,
        # Feature snapshot
        features: Optional[dict] = None,
        strategy_version: Optional[str] = None,
        config_snapshot: Optional[str] = None,
        gate_path: Optional[str] = None,
        # Execution snapshot
        execution_snapshot: Optional[dict] = None,
        # Hypothesis snapshot
        hypothesis_snapshot: Optional[dict] = None,
        # P1.5: наблюдаемость сетапа/окружения
        config_hash: Optional[str] = None,
        setup_context: Optional[dict] = None,
    ) -> DecisionTrace:
        """Save a complete decision trace for one pipeline pass."""
        f = features or {}
        c = setup_context or {}
        async with self._session_factory() as session:
            trace = DecisionTrace(
                symbol=symbol,
                timeframe=timeframe,
                gate_cooldown=gate_results.get("cooldown"),
                gate_portfolio_risk=gate_results.get("portfolio_risk"),
                gate_btc_global_trend=gate_results.get("btc_global_trend"),
                gate_indicators=gate_results.get("indicators"),
                gate_confirm_tf=gate_results.get("confirm_tf"),
                gate_signal_engine=gate_results.get("signal_engine"),
                gate_distance_filter=gate_results.get("distance_filter"),
                gate_tp_path=gate_results.get("tp_path"),
                gate_mtf_alignment=gate_results.get("mtf_alignment"),
                gate_btc_correlation=gate_results.get("btc_correlation"),
                gate_eth_correlation=gate_results.get("eth_correlation"),
                gate_volatility=gate_results.get("volatility"),
                gate_context_timeout=gate_results.get("context_timeout"),
                gate_context_block=gate_results.get("context_block"),
                gate_context_min_verdict=gate_results.get("context_min_verdict"),
                gate_news=gate_results.get("news"),
                gate_sl_distance=gate_results.get("sl_distance"),
                gate_rr_guard=gate_results.get("rr_guard"),
                gate_no_trade_zones=gate_results.get("no_trade_zones"),
                gate_dynamic_risk=gate_results.get("dynamic_risk"),
                gate_confidence_v2=gate_results.get("confidence_v2"),
                gate_dedup=gate_results.get("dedup"),
                gate_compression_block=gate_results.get("compression_block"),
                # Structural gates (Scenario Forensics)
                gate_structure_alignment=gate_results.get("structure_alignment"),
                gate_sweep_required=gate_results.get("sweep_required"),
                gate_regime_block=gate_results.get("regime_block"),
                final_stage=final_stage,
                blocked_reason=blocked_reason,
                signal_generated=signal_generated,
                signal_type=signal_type,
                score=score,
                close_price=close_price,
                sl=sl,
                tp=tp,
                signal_id=signal_id,
                candidate_id=candidate_id,
                # Feature snapshot
                adx=f.get("adx"),
                rsi=f.get("rsi"),
                ema_short=f.get("ema_short"),
                ema_long=f.get("ema_long"),
                ema_spread_pct=f.get("ema_spread_pct"),
                macd_hist=f.get("macd_hist"),
                supertrend_direction=f.get("supertrend_direction"),
                volume_ratio=f.get("volume_ratio"),
                dmi_strength=f.get("dmi_strength"),
                ema_strength=f.get("ema_strength"),
                signal_score=f.get("signal_score"),
                confidence=f.get("confidence"),
                regime=f.get("regime"),
                direction=f.get("direction"),
                sl_source=f.get("sl_source"),
                tp_distance_pct=f.get("tp_distance_pct"),
                sl_distance_pct=f.get("sl_distance_pct"),
                rr_ratio=f.get("rr_ratio"),
                has_bos=f.get("has_bos"),
                has_sweep=f.get("has_sweep"),
                has_ob=f.get("has_ob"),
                ob_distance_pct=f.get("ob_distance_pct"),
                context_score=f.get("context_score"),
                btc_trend_strength=f.get("btc_trend_strength"),
                mtf_alignment_score=f.get("mtf_alignment_score"),
                # Decision Intelligence features
                atr_pct=f.get("atr_pct"),
                ema_slope_3=f.get("ema_slope_3"),
                ema_slope_5=f.get("ema_slope_5"),
                nearest_support_pct=f.get("nearest_support_pct"),
                nearest_resistance_pct=f.get("nearest_resistance_pct"),
                regime_confidence=f.get("regime_confidence"),
                gate_path=gate_path or f.get("gate_path"),
                # Strategy version + config
                strategy_version=strategy_version,
                config_snapshot=config_snapshot,
                # P1.5: причинные ID/уровни и config hash
                config_hash=config_hash or f.get("config_hash"),
                causal_kind=c.get("causal_kind"),
                causal_ref=c.get("causal_ref"),
                causal_level=c.get("causal_level"),
                causal_age_bars=c.get("causal_age_bars"),
                trigger_kind=c.get("trigger_kind"),
                trigger_ref=c.get("trigger_ref"),
                trigger_age_bars=c.get("trigger_age_bars"),
                trigger_fresh=c.get("trigger_fresh"),
                zone_kind=c.get("zone_kind"),
                zone_ref=c.get("zone_ref"),
                zone_top=c.get("zone_top"),
                zone_bottom=c.get("zone_bottom"),
                contract_version=c.get("contract_version"),
                contract_complete=c.get("contract_complete"),
                setup_contract=c.get("setup_contract"),
                htf_direction=c.get("htf_direction"),
                causal_sl=c.get("causal_sl"),
                # Execution snapshot
                execution_snapshot=json.dumps(execution_snapshot) if execution_snapshot else None,
                # Hypothesis snapshot
                hypothesis_snapshot=json.dumps(hypothesis_snapshot) if hypothesis_snapshot else None,
                # B-011: Full feature snapshot
                feature_snapshot=json.dumps(f, default=str) if f else None,
            )
            session.add(trace)
            await session.commit()
            await session.refresh(trace)
            return trace

    async def link_trace_to_signal(
        self, trace_id: int, signal_id: int
    ) -> None:
        """Link a decision trace to a saved signal (replaces link_latest_candidate)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(DecisionTrace).where(DecisionTrace.id == trace_id)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.signal_id = signal_id
                await session.commit()

    async def link_trace_to_candidate(
        self, trace_id: int, candidate_id: int
    ) -> None:
        """Link a decision trace to a saved candidate."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(DecisionTrace).where(DecisionTrace.id == trace_id)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.candidate_id = candidate_id
                await session.commit()

    async def update_trace_outcome(
        self, trace_id: int, outcome: str, pnl_pct: float
    ) -> None:
        """Update outcome for a decision trace (called by outcome_tracker)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(DecisionTrace).where(DecisionTrace.id == trace_id)
            )
            row = result.scalar_one_or_none()
            if row is not None:
                row.outcome = outcome
                row.pnl_pct = pnl_pct
                await session.commit()

    async def get_trace_by_signal_id(self, signal_id: int) -> Optional[DecisionTrace]:
        """Get decision trace by signal_id (for ScenarioMemory tracking)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(DecisionTrace).where(DecisionTrace.signal_id == signal_id)
            )
            return result.scalar_one_or_none()

    async def get_trace_stats(self, symbol: Optional[str] = None) -> list[dict]:
        """Aggregate recorded gates; skipped legacy gates do not veto v2 outcomes."""
        import math
        async with self._session_factory() as session:
            query = select(DecisionTrace)
            if symbol:
                query = query.where(DecisionTrace.symbol == symbol)
            traces = list((await session.execute(query.order_by(DecisionTrace.id))).scalars().all())

        columns = [column.name for column in DecisionTrace.__table__.columns
                   if column.name.startswith("gate_") and column.name != "gate_path"]
        parsed = []
        order = []
        for trace in traces:
            gates = {}
            if trace.gate_path:
                try:
                    path = json.loads(trace.gate_path)
                    if isinstance(path, list):
                        for item in path:
                            if not isinstance(item, str):
                                continue
                            parts = item.split(":", 2)
                            if len(parts) >= 2 and parts[1] in ("PASS", "BLOCK"):
                                gates[parts[0]] = parts[1] == "PASS"
                except (ValueError, TypeError):
                    pass
            for column in columns:
                value = getattr(trace, column, None)
                if value is not None:
                    gates.setdefault(column[5:], bool(value))
            if not trace.signal_generated and trace.final_stage:
                gates[trace.final_stage] = False
            for gate in gates:
                if gate not in order:
                    order.append(gate)
            parsed.append((trace, gates))

        stats = []
        for gate in order:
            entered = [(trace, gates[gate]) for trace, gates in parsed if gate in gates]
            downstream = [trace for trace, passed in entered if passed and trace.signal_generated]
            closed = [trace for trace in downstream
                      if trace.outcome in ("HIT_TP", "HIT_SL", "HIT_BE", "MANUAL_CLOSE", "EXPIRED")
                      and trace.pnl_pct is not None and math.isfinite(trace.pnl_pct)]
            wins = sum(trace.pnl_pct > 0 for trace in closed)
            pnls = [trace.pnl_pct for trace in closed]
            profit = sum(pnl for pnl in pnls if pnl > 0)
            loss = -sum(pnl for pnl in pnls if pnl < 0)
            passed = sum(bool(value) for _, value in entered)
            stats.append({
                "gate": gate, "entered": len(entered), "passed": passed,
                "dropped": len(entered) - passed,
                "wr_downstream": round(wins / len(closed) * 100, 1) if closed else None,
                "pf_downstream": round(profit / loss, 2) if loss > 0 else None,
            })
        return stats

    async def get_counterfactual(
        self, disable_gate: str, symbol: Optional[str] = None
    ) -> dict:
        """Counterfactual: how many signals would we get if we disabled a gate?

        Returns: {original_count, would_add, new_total, wr_change, pf_change}
        """
        gate_col_map = {
            "cooldown": "gate_cooldown",
            "portfolio_risk": "gate_portfolio_risk",
            "btc_global_trend": "gate_btc_global_trend",
            "indicators": "gate_indicators",
            "confirm_tf": "gate_confirm_tf",
            "signal_engine": "gate_signal_engine",
            "distance_filter": "gate_distance_filter",
            "tp_path": "gate_tp_path",
            "mtf_alignment": "gate_mtf_alignment",
            "btc_correlation": "gate_btc_correlation",
            "eth_correlation": "gate_eth_correlation",
            "volatility": "gate_volatility",
            "context_timeout": "gate_context_timeout",
            "context_block": "gate_context_block",
            "context_min_verdict": "gate_context_min_verdict",
            "news": "gate_news",
            "sl_distance": "gate_sl_distance",
            "rr_guard": "gate_rr_guard",
            "no_trade_zones": "gate_no_trade_zones",
            "dynamic_risk": "gate_dynamic_risk",
            "confidence_v2": "gate_confidence_v2",
            "dedup": "gate_dedup",
        }
        gate_order = list(gate_col_map.keys())

        if disable_gate not in gate_col_map:
            return {"error": f"Unknown gate: {disable_gate}"}

        disable_col = gate_col_map[disable_gate]
        disable_idx = gate_order.index(disable_gate)

        async with self._session_factory() as session:
            base_query = select(DecisionTrace)
            if symbol:
                base_query = base_query.where(DecisionTrace.symbol == symbol)
            result = await session.execute(base_query)
            traces = list(result.scalars().all())

        if not traces:
            return {"error": "no data"}

        # Current signals: those that passed ALL gates
        current_signals = []
        would_add = []

        for t in traces:
            # Check if the candidate would have passed if this gate was removed
            would_pass_without_gate = True
            blocked_by_disabled_gate = False

            for i, gate in enumerate(gate_order):
                col = gate_col_map[gate]
                val = getattr(t, col, None)
                if gate == disable_gate:
                    if val is False:
                        blocked_by_disabled_gate = True
                    continue  # skip the disabled gate
                if val is False:
                    would_pass_without_gate = False
                    break

            if t.signal_generated:
                current_signals.append(t)
            elif blocked_by_disabled_gate and would_pass_without_gate:
                would_add.append(t)

        # Stats
        current_wins = sum(1 for t in current_signals if t.outcome == "HIT_TP")
        current_losses = sum(1 for t in current_signals if t.outcome == "HIT_SL")
        current_pnls = [t.pnl_pct for t in current_signals if t.pnl_pct is not None]

        add_wins = sum(1 for t in would_add if t.outcome == "HIT_TP")
        add_losses = sum(1 for t in would_add if t.outcome == "HIT_SL")
        add_pnls = [t.pnl_pct for t in would_add if t.pnl_pct is not None]

        # Projected totals
        total_wins = current_wins + add_wins
        total_losses = current_losses + add_losses
        total_closed = total_wins + total_losses
        new_wr = round(total_wins / total_closed * 100, 1) if total_closed > 0 else None

        all_pnls = current_pnls + add_pnls
        gross_profit = sum(p for p in all_pnls if p > 0)
        gross_loss = abs(sum(p for p in all_pnls if p < 0))
        new_pf = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None

        cur_wr = None
        if current_signals:
            cur_closed = current_wins + current_losses
            cur_wr = round(current_wins / cur_closed * 100, 1) if cur_closed > 0 else None

        return {
            "gate_disabled": disable_gate,
            "original_count": len(current_signals),
            "would_add": len(would_add),
            "new_total": len(current_signals) + len(would_add),
            "wr_original": cur_wr,
            "wr_new": new_wr,
            "wr_change": round(new_wr - cur_wr, 1) if new_wr is not None and cur_wr is not None else None,
            "pf_new": new_pf,
        }

    async def get_signal(self, signal_id: int) -> Optional[Signal]:
        """Получить сигнал по ID (нужен outcome_tracker)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(Signal).where(Signal.id == signal_id)
            )
            return result.scalar_one_or_none()

    async def create_outcome(self, signal_id: int, risk_pct: float = 0.0) -> "SignalOutcome":
        """Создать исход с начальным курсором обработки (P0.1).

        Курсор считает общий helper `_initial_cursor` (см. также
        save_signal_with_risk, R1): окно истории стартует от курсора, а не
        от checked_at, поэтому касания/сбои не пропускают минуты. Строки
        без курсора (созданные до P0.1) инициализируются в трекере с флагом
        legacy_start — без массового backfill (п.0.2 плана).
        """
        signal = await self.get_signal(signal_id)
        cursor = _initial_cursor(signal.created_at if signal is not None else None)
        async with self._session_factory() as session:
            outcome = SignalOutcome(
                signal_id=signal_id, status="OPEN", risk_pct=risk_pct,
                processed_through=cursor,
                **frozen_cost_values(),
            )
            session.add(outcome)
            await session.commit()
            await session.refresh(outcome)
            return outcome

    async def get_open_outcomes(self) -> list["SignalOutcome"]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome).where(SignalOutcome.status == "OPEN")
            )
            return list(result.scalars().all())

    async def get_active_signals_count(self) -> int:
        """Количество активных (незакрытых) сигналов."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome).where(SignalOutcome.status == "OPEN")
            )
            return len(list(result.scalars().all()))

    async def get_active_signals_count_by_symbol(self, symbol: str) -> int:
        """Количество активных сигналов по конкретному символу."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome)
                .join(Signal, SignalOutcome.signal_id == Signal.id)
                .where(SignalOutcome.status == "OPEN", Signal.symbol == symbol)
            )
            return len(list(result.scalars().all()))

    async def get_portfolio_risk_sum(self) -> float:
        """Суммарный risk_pct всех активных позиций."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome).where(SignalOutcome.status == "OPEN")
            )
            outcomes = list(result.scalars().all())
            return sum(o.risk_pct or 0.0 for o in outcomes)

    async def get_open_risk_by_direction(self) -> dict[str, float]:
        """Суммарный risk_pct OPEN-позиций по направлению (P1.4).

        Набор связанных крипто-рисков: все BUY (или все SELL) суммируются
        отдельно, чтобы ограничить совокупный направленный риск.
        """
        async with self._session_factory() as session:
            rows = (await session.execute(
                select(SignalOutcome.risk_pct, Signal.signal_type)
                .join(Signal, SignalOutcome.signal_id == Signal.id)
                .where(SignalOutcome.status == "OPEN")
            )).all()
        totals = {"buy": 0.0, "sell": 0.0}
        for row_risk, row_type in rows:
            key = "buy" if str(row_type).upper() == "BUY" else "sell"
            totals[key] += float(row_risk or 0.0)
        return totals

    async def get_realized_pnl_today(
        self,
        day_start: Optional[datetime] = None,
        now: Optional[datetime] = None,
    ) -> float:
        """Сумма pnl_pct закрытых за UTC-день исходов (P1.4 дневной лимит)."""
        if now is None:
            now = datetime.now(timezone.utc)
        if day_start is None:
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        async with self._session_factory() as session:
            value = (await session.execute(
                select(func.coalesce(func.sum(SignalOutcome.pnl_pct), 0.0))
                .where(
                    SignalOutcome.status != "OPEN",
                    SignalOutcome.closed_at.is_not(None),
                    SignalOutcome.closed_at >= day_start,
                )
            )).scalar_one()
        return float(value or 0.0)

    async def get_outcomes_since(self, since: datetime) -> list["SignalOutcome"]:
        """Get all closed outcomes since a given time, ordered by closed_at desc."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome)
                .where(
                    SignalOutcome.status != "OPEN",
                    SignalOutcome.closed_at >= since,
                )
                .order_by(SignalOutcome.closed_at.desc())
            )
            return list(result.scalars().all())

    async def close_outcome(
        self, outcome_id: int, status: str, close_price: float, pnl_pct: float
    ) -> None:
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome).where(SignalOutcome.id == outcome_id)
            )
            row = result.scalar_one()
            row.status = status
            row.close_price = close_price
            row.pnl_pct = pnl_pct
            row.closed_at = datetime.now(timezone.utc)
            row.checked_at = datetime.now(timezone.utc)
            await session.commit()

    async def record_partial(
        self,
        outcome_id: int,
        price: float,
        pnl_pct: float,
        share: float,
        checked_at: Optional[datetime] = None,
    ) -> None:
        """TP1: доля позиции зафиксирована, стоп уходит в безубыток.

        Outcome остаётся OPEN (остаток ещё в рынке), но checked_at
        продвигается: следующая проверка должна начинаться ПОСЛЕ TP1,
        иначе старые бары ошибочно сработают как касание безубытка.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome).where(SignalOutcome.id == outcome_id)
            )
            row = result.scalar_one()
            if row.status != "OPEN" or row.partial_at is not None:
                return
            now = datetime.now(timezone.utc)
            row.partial_at = now
            row.partial_price = price
            row.partial_pnl_pct = pnl_pct
            row.partial_share = share
            observed = checked_at if checked_at is not None else now
            row.checked_at = observed if observed.tzinfo else observed.replace(tzinfo=timezone.utc)
            await session.commit()

    async def apply_outcome_events(
        self,
        outcome_id: int,
        events: List[dict],
        updates: dict,
        *,
        expected_status: str = "OPEN",
        expected_has_partial: bool = False,
        expected_processed_through: Optional[datetime] = None,
        expected_resume_from: Optional[datetime] = None,
        expected_checked_at: Optional[datetime] = None,
        expected_policy_version: Optional[str] = None,
        expected_quality: Optional[str] = None,
    ) -> bool:
        """Атомарно применить пачку событий исполнения (P0.1, п.1.4 шаг 3).

        Конкурентный допуск на уровне БД (R3): последовательность
        «прочитать состояние → проверить → записать» защищена условным
        UPDATE по ПРОЧИТАННЫМ значениям (status, partial_at,
        processed_through, resume_from, версия политики, checked_at,
        execution_quality) с проверкой rowcount=1. Пока одна пачка не
        закоммичена, вторая не может ни пройти проверку, ни записать
        изменения: SQLite сериализует писателей через блокировку
        транзакции, PostgreSQL — через row lock.

        Связь со СНИМКОМ АДАПТЕРА (R3, P2): расчёт пачки начинается с
        `get_open_outcomes()` в трекере, поэтому все expected_* значения
        передаются из ЭТОГО исходного снимка, а не берутся заново из
        внутреннего чтения. Предпроверки сверяют текущее состояние БД со
        снимком (включая checked_at/версию политики/качество), затем SQL
        CAS повторяет те же поля в WHERE: устаревшая пачка получает False
        и не перезаписывает результат более нового прохода (например, не
        откатывает checked_at и не теряет накопленный degraded). Дефолт
        None — это конкретное ожидаемое NULL, а не «пропустить проверку».

        Уже известный конкурентный результат (False) остаётся для дубликата
        event_key: он откатывает ВСЮ транзакцию («либо вся пачка, либо
        ничего»). Откат processed_through на минуту (PARTIAL по тикеру
        осознанно возвращает курсор на минуту фиксации, п.1.4) — легитимное
        состояние именно ЭТОЙ пачки: его защищает read-check + CAS, а не
        запрет обратного движения.

        events — строки журнала OutcomeEvent (без outcome_id);
        updates — колонки signal_outcomes, которые выставляются в этой же
        транзакции (status/close_price/pnl/курсор/качество и т.д.).

        Возвращает True только если эта пачка записана именно этим вызовом;
        False — состояние изменилось с момента снимка (гонка) или ключи
        повторились.
        """

        def _aware(value: Optional[datetime]) -> Optional[datetime]:
            if value is None:
                return None
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        def _eq(column, value):
            # Условие сравнивает значение «как оно прочитано из БД».
            return column.is_(None) if value is None else column == value

        async with self._session_factory() as session:
            try:
                result = await session.execute(
                    select(SignalOutcome).where(SignalOutcome.id == outcome_id)
                )
                row = result.scalar_one_or_none()
                if row is None or row.status != expected_status:
                    return False
                if (row.partial_at is not None) != expected_has_partial:
                    return False
                if _aware(row.processed_through) != _aware(expected_processed_through):
                    return False
                if _aware(row.resume_from) != _aware(expected_resume_from):
                    return False
                # Снимок адаптера: пачка рассчитана по ним — если другой
                # проход уже изменил эти поля, расчёт устарел (R3, P2).
                if _aware(row.checked_at) != _aware(expected_checked_at):
                    return False
                if row.execution_policy_version != expected_policy_version:
                    return False
                if row.execution_quality != expected_quality:
                    return False
                guarded = await session.execute(
                    update(SignalOutcome)
                    .where(
                        SignalOutcome.id == outcome_id,
                        _eq(SignalOutcome.status, row.status),
                        _eq(SignalOutcome.partial_at, row.partial_at),
                        _eq(SignalOutcome.processed_through, row.processed_through),
                        _eq(SignalOutcome.resume_from, row.resume_from),
                        _eq(SignalOutcome.execution_policy_version,
                            row.execution_policy_version),
                        _eq(SignalOutcome.checked_at, row.checked_at),
                        _eq(SignalOutcome.execution_quality,
                            row.execution_quality),
                    )
                    .values(**updates)
                    .execution_options(synchronize_session=False)
                )
                if guarded.rowcount != 1:
                    await session.rollback()
                    logger.warning(
                        f"apply_outcome_events: concurrent state change for "
                        f"outcome {outcome_id} — batch rejected"
                    )
                    return False
                for ev in events:
                    session.add(OutcomeEvent(outcome_id=outcome_id, **ev))
                await session.commit()
                return True
            except IntegrityError:
                await session.rollback()
                logger.warning(
                    f"apply_outcome_events: duplicate event key for outcome "
                    f"{outcome_id} — batch rolled back"
                )
                return False
            except Exception:
                await session.rollback()
                raise

    async def update_signal_excursion(
        self, signal_id: int, mfe_pct: float, mae_pct: float
    ) -> None:
        """Update MFE/MAE for a signal after closure."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(Signal).where(Signal.id == signal_id)
            )
            row = result.scalar_one()
            row.mfe_pct = mfe_pct
            row.mae_pct = mae_pct
            await session.commit()

    async def update_signal_execution_latency(
        self,
        signal_id: int,
        telegram_sent_at: Optional[datetime] = None,
        exchange_notified_at: Optional[datetime] = None,
    ) -> None:
        """Update execution latency timestamps."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(Signal).where(Signal.id == signal_id)
            )
            row = result.scalar_one()
            if telegram_sent_at is not None:
                row.telegram_sent_at = telegram_sent_at
            if exchange_notified_at is not None:
                row.exchange_notified_at = exchange_notified_at
            await session.commit()

    async def touch_outcome_checked(
        self, outcome_id: int, checked_at: Optional[datetime] = None,
    ) -> None:
        """Persist the observation cutoff, not the later network completion time."""
        observed_at = checked_at if checked_at is not None else datetime.now(timezone.utc)
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        else:
            observed_at = observed_at.astimezone(timezone.utc)
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome).where(SignalOutcome.id == outcome_id)
            )
            row = result.scalar_one()
            if row.status != "OPEN":
                return
            row.checked_at = observed_at
            await session.commit()

    async def get_outcome_stats(self) -> dict:
        import math

        # P1.5: единое определение win (net > 0) и отдельные события выхода.
        from analytics.outcome_definitions import (
            OUTCOME_DEFINITION_VERSION,
            count_classes,
            event_class,
        )

        async with self._session_factory() as session:
            result = await session.execute(select(SignalOutcome))
            rows = list(result.scalars().all())
        closed_rows = [r for r in rows if r.status != "OPEN"]
        pnls = [
            float(r.pnl_pct) for r in closed_rows
            if r.pnl_pct is not None and math.isfinite(float(r.pnl_pct))
        ]
        wins = sum(p > 0 for p in pnls)
        losses = sum(p < 0 for p in pnls)
        zero = sum(p == 0 for p in pnls)
        gross_profit = sum(p for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p < 0)
        event_counts: dict[str, int] = {}
        for row in closed_rows:
            key = event_class(row.status)
            event_counts[key] = event_counts.get(key, 0) + 1
        return {
            "closed": len(closed_rows),
            "open": sum(r.status == "OPEN" for r in rows),
            "observed": len(pnls),
            "unknown_pnl": len(closed_rows) - len(pnls),
            "wins": wins,
            "losses": losses,
            "zero_pnl": zero,
            "tp_events": sum(r.status == "HIT_TP" for r in closed_rows),
            "winrate_observed_pct": 100.0 * wins / len(pnls) if pnls else None,
            "winrate_nonzero_pct": 100.0 * wins / (wins + losses) if wins + losses else None,
            "price_pnl_profit_factor": gross_profit / gross_loss if gross_loss else None,
            "price_pnl_sum_pp": sum(pnls),
            "avg_pnl": sum(pnls) / len(pnls) if pnls else 0.0,
            "best_pnl": max(pnls) if pnls else 0.0,
            "worst_pnl": min(pnls) if pnls else 0.0,
            # P1.5 (аддитивно): классы исходов и события выхода раздельно.
            "outcome_classes": count_classes((r.status, r.pnl_pct) for r in rows),
            "event_counts": event_counts,
            "definition_version": OUTCOME_DEFINITION_VERSION,
        }

    async def get_open_trades_with_signals(self) -> list[dict]:
        """Get all open outcomes joined with signal details for the web dashboard."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(SignalOutcome, Signal)
                .join(Signal, SignalOutcome.signal_id == Signal.id)
                .where(SignalOutcome.status == "OPEN")
                .order_by(Signal.created_at.desc())
            )
            rows = result.all()
            trades = []
            for outcome, signal in rows:
                trades.append({
                    "id": signal.id,
                    "symbol": signal.symbol,
                    "timeframe": signal.timeframe,
                    "signal_type": signal.signal_type,
                    "entry": signal.close_price,
                    "sl": signal.sl,
                    "tp": signal.tp,
                    "sent_at": (signal.sent_at or signal.created_at).isoformat() if (signal.sent_at or signal.created_at) else None,
                    "outcome_id": outcome.id,
                })
            return trades

    async def get_historical_winrate(
        self, factor_fingerprint: str, min_samples: int = 5
    ) -> Optional[float]:
        """Return historical winrate (0-100) for a given factor fingerprint.

        Returns None if not enough samples (less than min_samples).
        Winrate = HIT_TP / (HIT_TP + HIT_SL) * 100
        """
        async with self._session_factory() as session:
            # Find all signals with this fingerprint that have closed outcomes
            result = await session.execute(
                select(Signal.id, Signal.signal_type)
                .where(Signal.factor_fingerprint == factor_fingerprint)
            )
            signal_rows = result.all()
            if not signal_rows:
                return None

            signal_ids = [row[0] for row in signal_rows]
            outcomes = await session.execute(
                select(SignalOutcome)
                .where(
                    SignalOutcome.signal_id.in_(signal_ids),
                    SignalOutcome.status.in_(["HIT_TP", "HIT_SL", "HIT_BE"]),
                )
            )
            closed = list(outcomes.scalars().all())

            if len(closed) < min_samples:
                return None

            # HIT_BE = безубыток после частичной фиксации: TP не достигнут,
            # но PnL сделки положительный → считается победой.
            wins = sum(1 for o in closed if o.status in ("HIT_TP", "HIT_BE"))
            return round(wins / len(closed) * 100, 1)


db = Database()
