# Environment Config — Trading Signal Bot

> Справочник переменных окружения (`.env`). Актуально для `VERSION = "2.6.0"`.
> Все ключи считываются в `config/settings.py` при старте / `reload_config()`.

## Минимальный набор

```env
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHANNEL_ID=
SYMBOLS=BTC/USDT,ETH/USDT
PRIMARY_TIMEFRAMES=1h,4h
EXCHANGE_API_KEY=
EXCHANGE_API_SECRET=
MARKET_TYPE=swap
```

## Биржа (ExchangeConfig, settings.py:46-58)

| Ключ | Default | Описание |
|------|---------|----------|
| `EXCHANGE` | `bingx` | ccxt-ид биржи. Для `--years 3` истории 15m ставьте `binance` (BingX хранит 15m только ~6 мес; Binance отдаёт 3+ года). Свечи с обеих бирж консистентны |
| `EXCHANGE_API_KEY` / `BINANCE_API_KEY` | — | ключ (читается универсальный или бирже-специфичный) |
| `EXCHANGE_API_SECRET` / `BINANCE_API_SECRET` | — | секрет |
| `USE_TESTNET` | `false` | тестнет |
| `MARKET_TYPE` | `swap` | `spot` / `swap` / `future` |
| `EXCHANGE_FEE_PCT` | `0.05` | комиссия за сторону |
| `SLIPPAGE_PCT` | `0.05` | проскальзывание за сторону |

## Стратегия и режимы

| Ключ | Default | Описание |
|------|---------|----------|
| `STRATEGY_MODE` | `v2.5` | `v2.5` / `confluence` / `hybrid` |
| `HTF_HARD_GATE` | `true` | continuation против HTF-bias → block |
| `HTF_BIAS_CONTINUATION_PENALTY` | `0.85` | множитель P(TP) при `HTF_HARD_GATE=false` |
| `REVERSAL_REQUIRE_DISPLACEMENT` | `false` | требовать displacement на reversal |
| `REQUIRE_ENTRY_ZONE` | `false` | сигнал только при входе в OB/FVG-зону |
| `MIN_P_TP` | `0.45` | Probability-селектор (P(TP) флор; 0.0 = off) |
| `EXECUTION_MODEL` | `median_immediate` | цена входа в бэктесте: `median_immediate` (фантомная медиана FVG) / `close` (close бара, зеркалит live-P&L) / `limit_pending` (лимитка на медиане, филл при касании) |
| `EXECUTION_PENDING_MAX_BARS` | `50` | макс. свечей жизни pending-ордера для `EXECUTION_MODEL=limit_pending` |

> **Важно (2026-08-18, см. `docs/decisions/execution_model.md`):** `median_immediate`
> даёт фантомные филлы и завышенные метрики (risk-гейт считает RR от нереалистичной
> цены). Любая публикуемая метрика бэктеста обязана сопровождаться пометкой, какой
> `EXECUTION_MODEL` использован. Продуктовое решение (исполнять ли ордера) ещё не
> принято.

## Фильтры направления/символа (Rec 3 — config/direction_filter)

| Ключ | Default | Описание |
|------|---------|----------|
| `BLOCK_ALL_SELL` | `true` | блок всех SELL-сигналов |
| `BLOCK_ALL_SELL_REASON` | `SELL blocked: WR 33.7%...` | причина для лога |
| `BLOCKED_SYMBOL_DIRECTIONS` | `{"WIF/USDT": "buy"}` | JSON `{SYMBOL: "buy"/"sell"}` |
| `DIRECTION_FILTER_STATS` | `{"SELL": {...}, "WIF/USDT:buy": {...}}` | справочная статистика |

## News Filter (Rec 4a — opt-in)

| Ключ | Default | Описание |
|------|---------|----------|
| `NEWS_FILTER_ENABLED` | `false` | включить фильтр новостей |
| `NEWS_EVENTS_FILE` | `config/macro_events.json` | локальный JSON событий |
| `NEWS_BLOCK_BEFORE_MINUTES` | `60` | окно до события |
| `NEWS_BLOCK_AFTER_MINUTES` | `30` | окно после события |

## Торговля (TradingConfig)

| Ключ | Default |
|------|---------|
| `SYMBOLS` | `BTC/USDT,ETH/USDT,SOL/USDT` |
| `PRIMARY_TIMEFRAMES` | `1h,4h` |
| `CONFIRM_TIMEFRAME` | `15m` |
| `CONFIRM_TF_ENABLED` | `true` |
| `EMA_FAST/SLOW/TREND` | `8/21/55` |
| `RSI_PERIOD` | `10` |
| `MACD_FAST/SLOW/SIGNAL` | `8/21/5` |
| `ADX_PERIOD` | `14` |
| `ATR_MULTIPLIER_SL/TP` | `1.5/3.0` |
| `MIN_RR_THRESHOLD` | `1.5` |
| `MAX_TP_RR` | `6.0` | верхняя граница RR цели (0 = без ограничения) |
| `MIN_SL_ATR` | `1.0` | пол дистанции SL в ATR для структурных уровней (OB/swing/BOS) и ATR-fallback в `invalidation.py`; floor = max(`MIN_SL_DISTANCE_PCT`%, `MIN_SL_ATR`×ATR). Уровень ближе floor → берётся следующий, ничего не подошло → отказ плана. `sweep_extreme` — свой старый floor `min_distance_pct=0.5` |
| `CANDLES_LIMIT` | `200` |
| `SYMBOL_OVERRIDES` | `{}` (JSON) |
| `SIGNAL_COOLDOWN_MINUTES` | `45` |
| `SIGNAL_COOLDOWN_TF_MULTIPLIER` | `2.0` |
| `PARTIAL_TP_ENABLED` | `true` | false = один TP (сигналы с `tp1=NULL` работают и так) |
| `PARTIAL_TP_LEVEL` | `0.5` | TP1 на 50% дистанции entry→TP (кламп 0.05–0.95) |
| `PARTIAL_TP_SHARE` | `0.5` | доля позиции, фиксируемая на TP1 |

## Риск (RiskConfig / RiskEngineConfig)

| Ключ | Default | Описание |
|------|---------|----------|
| `RISK_STRONG_PCT` | `1.0` | риск на strong |
| `RISK_MODERATE_PCT` | `0.5` | риск на moderate |
| `RISK_WEAK_TRADE` | `false` | разрешить weak |
| `RISK_WEAK_PCT` | `0.25` | риск на weak |
| `NO_TRADE_MIN_ATR_PCT` | `0.6` | no-trade при низком ATR |
| `VOLATILITY_LOW_THRESHOLD` | `0.8` | low-vol (% ATR) |
| `VOLATILITY_HIGH_THRESHOLD` | `6.0` | high-vol |
| `MIN_RR_THRESHOLD` (trading) | `1.5` | общий RR-gate: trade_engine + Risk Engine + funnel (сам ключ `RISK_ENGINE_MIN_RR` удалён — был мёртвым) |
| `RISK_ENGINE_SL_MIN_PCT` / `SL_MAX_PCT` | `0.4` / `1.5` | SL абс. лимиты. P1.3: явная политика `risk/sl_policy.py` — `RISK_SL_BOUNDS_MODE=soft` (вердикт+лог) или `hard` (блокировка); структурные источники выше MAX — объявленное исключение `structural_max` (финальный потолок = `MAX_SL_ATR`); MIN применяется ко всем источникам (micro-stop) |
| `RISK_SL_BOUNDS_MODE` | `soft` | P1.3: режим границ SL (`soft`/`hard`); `hard` включать только после A/B |
| `RISK_SL_MIN_ATR_MULTIPLIER` | `1.5` | ATR-пол для НЕструктурных SL (в множителях ATR) |
| `MAX_DIRECTIONAL_RISK_PCT` | `1.8` | P1.4: сумма риска всех OPEN одного направления (все BUY или все SELL) — набор связанных крипто-рисков; проверка атомарна в `save_signal_with_risk` (`directional_risk: ...`), `0` = выкл |
| `DAILY_LOSS_LIMIT_PCT` | `2.0` | P1.4: дневной лимит реализованных потерь (UTC-день); при `realized ≤ −limit` новые сигналы не допускаются до следующих суток (`daily_loss_limit: ...`), `0` = выкл. Дополняет circuit breaker (серия SL), не заменяет его |
| `RISK_COST_AWARE_SIZING` | `true` | P1.3: Kelly учитывает оборот комиссии+slippage (`cost_r = оборот × entry / риск`) и частичный выход (`payout = share·RR1 + (1−share)·RR2`); `false` — легаси-геометрический Kelly (только A/B) |
| `RISK_REQUIRE_POSITIVE_NET_EV` | `false` | P1.3: жёсткий отказ при отрицательном ожидании после издержек (`p·payout − (1−p) − cost_r ≤ 0`); default off до A/B |
| `RISK_ENGINE_BASE_RISK_PCT` | `0.6` | жёсткий потолок риска на сделку — применяется **после** vol/MSS/SL-множителей (иначе бонусы давали до ~0.8% и 5 × base не влезало в 3.0%). Kelly: `f = min(net_kelly(p, payout, cost), 0.20) × confidence`; `confidence ≡ p_tp` из `estimate_p_tp` — это задокументированный консервативный haircut f·p, не двойной счёт по ошибке. `confidence` вне [0, 1] → reject (`probability/confidence outside [0, 1]`) |
| `MAX_ACTIVE_SIGNALS` | `5` | макс активных (слоты под бюджет 5 × 0.6%) |
| `MAX_PORTFOLIO_RISK_PCT` | `3.0` | макс портфельный риск |
| `DYNAMIC_RISK_ENABLED` | `true` | dynamic risk |
| `VOLATILITY_FILTER_ENABLED` | `true` | volatility gate |

## Структура / MTF (MarketStructureConfig)

| Ключ | Default |
|------|---------|
| `DISTANCE_FILTER_MIN_PCT` | `1.2` |
| `MTF_ENABLED` | `true` |
| `MTF_REQUIRED_ALIGNMENT` | `2` |
| `TP_PATH_ENABLED` | `false` |
| `STRUCTURE_LOOKBACK` | `50` |
| `PATTERN_MAX_BOS_AGE_BARS` | `10` | макс возраст последнего BOS (бары) для continuation в `PatternEngineConfig`. P1.2: возраст считается от МОМЕНТА ПОДТВЕРЖДЕНИЯ (закрытый бар, закрытие за прежним уровнем), а не от вершины свинга; старый BOS → `continuation: BOS too old`. `0` = выкл; при `df=None` проверка пропускается |
| `PATTERN_REQUIRE_BOS_CLOSE_CONFIRM` | `true` | P1.2: формальное правило пробоя — BOS/CHoCH является триггером только если ЗАКРЫТЫЙ бар закрылся за конкретным прежним уровнем (`broken_level`). `false` — легаси-режим «нового экстремума» (только изолированные тесты/A-B; паритетом не называется) |
| `PATTERN_CONTINUATION_REQUIRE_ZONE` | `false` | P2-кандидат: continuation допускается только при активной OB/FVG-зоне нужного направления (причинный POI). Включать как вариант A/B (`backtest/variant_runner.py`), не как текущее правило |

## Деривативы (DerivativesConfig)

| Ключ | Default |
|------|---------|
| `FUNDING_STRONG_THRESHOLD` | `0.0003` |
| `OI_STRONG_THRESHOLD` | `2.0` |
| `BTC_CORRELATION_ENABLED` | `true` |
| `ETH_CORRELATION_ENABLED` | `true` |
| `SMT_ENABLED` | `true` |

## Контекст

| Ключ | Default |
|------|---------|
| `CONTEXT_ENABLED` | `true` |
| `CONTEXT_MIN_VERDICT` | `WEAK` |
| `CONTEXT_FETCH_TIMEOUT` | `10` |
| `CONTEXT_CACHE_TTL_SECONDS` | `1800` |
| `CRYPTOPANIC_API_KEY` | — |
| `COINGECKO_SYMBOL_MAP` | `BTC/USDT:bitcoin,ETH/USDT:ethereum` |

## Скоринг / Probability / Weight Manager

| Ключ | Default |
|------|---------|
| `QUALITY_STRONG_THRESHOLD` | `65` |
| `QUALITY_MODERATE_THRESHOLD` | `30` |
| `PROBABILITY_MODEL_PATH` | `models/probability_model.pkl` |
| `PROBABILITY_MIN_SAMPLES_FOR_ML` | `100` |
| `WEIGHT_MANAGER_MIN_SCENARIOS` | `30` (Rec 4b) |

## Планировщик / Web / Метрики / Rate-limit

| Ключ | Default |
|------|---------|
| `SCAN_MINUTES` | `2,17,32,47` |
| `OUTCOME_CHECK_INTERVAL_SECONDS` | `300` |
| `OUTCOME_TTL_DAYS` | `7` |
| `FUNDING_RATE_8H` | `0.0001` (доля за 8h; замораживается на сделку при создании исхода — изменение влияет только на новые сделки) |
| `CIRCUIT_BREAKER_LOSS_THRESHOLD` | `3` |
| `WEB_ENABLED` | `true` |
| `WEB_PORT` | `3001` |
| `METRICS_ENABLED` | `false` |
| `METRICS_PORT` | `9090` |
| `RATE_LIMIT_MAX_RATE` | `5` |
| `RATE_LIMIT_TIME_PERIOD` | `10` |

## Прочее

| Ключ | Default |
|------|---------|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/signals.db` |
| `LOG_LEVEL` | `INFO` |
| `LOG_FILE` | `logs/bot.log` |
| `SHADOW_ENABLED` | `false` |
| `SHADOW_PRESET` | `simplified` |
| `HTF_BIAS_V2` | `true` |
| `PREMIUM_DISCOUNT` | `false` |
| `SIGNAL_BLOCK_NOTIFY` | `true` |

> Полный список — в `config/settings.py`. Ключи, не описанные здесь,
> см. по именам классов: `ExchangeConfig`, `TradingConfig`, `MarketStructureConfig`,
> `LiquidityConfig`, `DerivativesConfig`, `RiskConfig`, `ScoringConfig`, `SchedulerConfig`,
> `RateLimitConfig`, `NotifierConfig`, `SupportResistanceConfig`, `WebConfig`,
> `PatternEngineConfig`, `ProbabilityConfig`, `RiskEngineConfig`, `DirectionFilterConfig`.

## Исторический кэш OHLCV (backtest --source=local)

Новых env-ключей нет. Параметры — константы `backtest/cache_ohlcv.py`:
`OHLCV_CACHE_DIR=ohlcv_cache/`, `BASE_TIMEFRAME=15m`, `PARQUET_COMPRESSION=zstd`,
`HISTORY_PAGE_SIZE=998`, `HISTORY_RETRY_ATTEMPTS=5`, `HISTORY_RETRY_BACKOFF=[1,2,4,8]`.
Глубина по умолчанию — 3 года (флаг `--years` CLI).