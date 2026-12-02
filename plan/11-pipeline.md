# Signal Pipeline — Complete Reference

> Актуальный справочник production-пайплайна `scan_symbol_v2()`.
> Date: 2026-08-14. Версия: `VERSION = "2.6.0"` (`config/settings.py:15`).

---

## 0. ARCHITECTURE

**Production pipeline:** `scan_symbol_v2()` in `scheduler/scanner.py:216`.
Old `scan_symbol()` retained for backward compatibility.

```
Pattern Engine → Feature Builder → Probability Engine → Risk Engine → Telegram
```

### Layer 1: Pattern Engine (`strategy/pattern_engine.py`)
- Pure ICT pattern detection — no indicators, no scoring.
- Setup = trigger (BOS or sweep) + confirmation (OB or FVG).
- Reversal: Sweep → Displacement → MSS → OB/FVG.
- Continuation: Trend → Pullback → BOS → retrace (вход в OB).
- `ICTSetup` dataclass: direction, setup_type, has_bos/has_sweep/has_mss/has_ob/has_fvg,
  entry_armed, mss_score, sl/tp_distance_pct, atr_pct, overall_setup_quality.

### Layer 2: Feature Builder (`strategy/feature_builder.py`)
- ~35 raw features в плоский вектор (`to_vector()`).
- Категории: ICT pattern, market structure, volume, indicators, MTF, context, risk.
- `to_reasoning()` — человекочитаемые факторы.
- Нет скоринга и блокировок — только данные.

### Layer 3: Probability Engine (`strategy/probability_engine.py`)
- `TradeProbability(p_tp, expected_rr, profit_factor, confidence, model_type)`.
- `quality_label`: strong ≥0.65 / moderate ≥0.50 / weak.
- Rules fallback (`_predict_rules`) — калиброванные таблицы PD×setup 2D.
- ML (XGBoost/RandomForest) заменяет правила после `PROBABILITY_MIN_SAMPLES_FOR_ML` (default 100) исходов.
- `estimate_scenario()` + `weight_manager.adjust()` (Rec 4b).

### Layer 4: Risk Engine (`risk/engine.py`)
- Hard gates: R:R ≥ 1.2, SL 0.25–5.0%, portfolio ≤3%, ≤3 active signals.
- Soft: Kelly sizing, volatility, SL distance.
- P1.3: издержки входят в риск до стопа — `risk/trade_economics.py`:
  `cost_r = оборот × entry / риск`, выплата с частичным выходом
  `share·RR1 + (1−share)·RR2`; Kelly считается по чистым `b = payout − cost_r`,
  `loss = 1 + cost_r` (отрицательное ожидание → отказ). Границы SL —
  явная политика `risk/sl_policy.py` (`RISK_SL_BOUNDS_MODE`), исключение
  `structural_max` объявлено и тестируется; гейт
  `RISK_REQUIRE_POSITIVE_NET_EV` выключен до A/B.
- `RiskDecision`: should_trade, risk_pct, rr_ratio, rejection_reason.

---

## 1. ВОРОНКА ГЕЙТОВ (10 гейтов)

Канонический порядок — `storage/trace.py:31-35` и `scheduler/scanner.py:70-74`:

| # | Gate | Что проверяет | Fail → |
|---|------|---------------|--------|
| 1 | cooldown | `db.get_cooldown(symbol, tf)`; effective = max(base, tf×mult) | block |
| 2 | portfolio_risk | active_count ≤ max, portfolio_risk ≤ max | block |
| 3 | indicators | `_get_indicators` (EMA/RSI/MACD/ADX/ATR/Supertrend/volume) | block |
| 4 | pattern_engine | `pattern_engine.detect()` → ICTSetup.detected | block |
| 5 | structure_alignment | структура vs направление | block |
| 6 | sweep_required | reversal: sweep+MSS; continuation: BOS+sweep | block |
| 7 | regime_block | `_detect_regime` + блок compression-режима | block |
| 8 | sl_tp | SL/TP расчёт | block |
| 9 | risk_engine | `risk_engine.evaluate()` (RR, портфель, Kelly) | block |
| 10 | dedup | `get_last_signal` + cooldown | block |

Фазовые фильтры внутри `scan_symbol_v2`:

| Фильтр | Где | Условие |
|--------|-----|---------|
| direction/symbol | scanner.py ~373 | `config.direction_filter` (Rec 3) |
| news | scanner.py ~399 | `config.risk.news_filter_enabled` (Rec 4a, opt-in) |
| confluence-mode | scanner.py ~409 | `STRATEGY_MODE == "confluence"` |
| symbol overrides | `strategy/signal_evaluator.py` → `apply_symbol_overrides()` | `config.trading.symbol_overrides` (adx/sl/atr/quality/blocked types); real fields (`trade_plan.sl_distance_pct`, `setup.overall_quality`) |
| entry zone | scanner.py ~554 | `config.require_entry_zone` (opt-in) |
| HTF Bias V2 | scanner.py ~598 + `strategy/signal_evaluator.py` → `htf_opposition()` | `htf_bias_v2=True`; continuation против bias → block/penalty; penalty применяется к P(TP) |
| Premium/Discount | scanner.py ~744 | `premium_discount=False` default (A/B: PF 1.28→0.91) |
| min P(TP) | scanner.py ~1257 | `min_p_tp=0.45` default (Probability selector) |

> **Shared evaluation (live ⇄ backtest parity):** `strategy/signal_evaluator.py` — единый
> источник для `estimate_p_tp()` (Phase 3), `apply_symbol_overrides()` (Phase 1.46),
> `htf_opposition()` (Phase 1.45), `get_cooldown_minutes()` и `dedup_block_window()`
> (Phase 6 dedup). Используется и live-сканером, и `backtest/engine.py`
> (включая penalty P(TP), HTF-выравнивание +0.05 и per-symbol overrides).
> Бэктест не хранит копий — это исключает расхождение типа BUG-19.
> `trades_log` в API сортируется по `entry_index` (движок отдаёт в порядке выхода).
>
> **HTF Hard Gate:** `config.htf_hard_gate` по умолчанию **True** (env `HTF_HARD_GATE=true`)
> — блокирует buy-continuation против bearish HTF bias (W1→D1→H4→H1 EMA), A/B PF 1.10→1.28.

---

## 5. БЭКТЕСТ-ПАРИТЕТ (обновления 2026-08-17)

- **Мульти-позиционность:** `backtest/engine.py` держит `open_trades: list[BacktestTrade]` —
  до `config.max_active_signals` одновременных позиций; входной гейт
  `sum(risk_pct) < config.max_portfolio_risk_pct`. SL/TP проверяются по каждой открытой
  позиции (порядок входа), в конце данных все закрываются по close с `exit_reason="eob"`.
  `PortfolioState` заполняется реальными `active_count`/`total_risk_pct`.
- **Funding (swap):** модель списания за каждый 8h-интервал удержания —
  `derivatives.funding_rate_pct_8h` (env `FUNDING_RATE_PCT_8H`, default 0.01%), консервативно
  всегда платим. Складывается в `trade.funding_pct` и входит в `net_pnl_pct`.
- **Честные метрики:** `max_drawdown` считается по NET PnL; `max_drawdown_sized` — по
  sizing-aware equity (риск `risk_pct`% от эквити на сделку); `sharpe_annualized` — per-trade
  net Sharpe × √(trades_per_year); `avg_mfe_pct`/`avg_mae_pct` — средняя лучшая/худшая
  экскурсия по открытым позициям.
- **Окно анализа = `candles_limit` (паритет + скорость):** на каждой свече бэктест анализирует
  `df.iloc[max(0, i - candle_limit + 1): i + 1]` — ровно как live-сканер (`fetch_ohlcv`
  `limit=candles_limit`). Раньше окно росло до всей истории: бэктест «видел» больше, чем live
  (расхождение паритета), и это давало O(n²). Теперь O(n × candles_limit).
- **Скорость (numpy в детекторах):** `detect_order_blocks`/`detect_sweeps`/`detect_fvg`
  (liquidity/*) и `_find_swing_points` (market_structure/structure.py) переписаны на numpy-массивы
  вместо per-row pandas-доступа (`data.iloc[i]`, `iterrows`, `fast_xs`) — поведение идентично
  (обёртки `_check_bos_*`/`_calc_*`/`_is_fvg_filled` сохранены для тестов). Прогон SOL/USDT 1h
  2026-01→08 (5472 свечи): >240с → **33.5с**, результаты бит-в-бит те же (trades идентичны).

---

## 2. SCAN CYCLE

### `run_scan_cycle()` — scanner.py:1542
```
1. check_recent_losses()                       # circuit breaker
2. is_circuit_breaker_active()? → skip
3. symbols = get_active_symbols() − disabled
4. tfs = timeframes or config.trading.primary_timeframes
5. tasks = scan_symbol_v2(symbol, tf, notify, blocked) for each
6. asyncio.gather(*tasks, return_exceptions=True)
7. log signals_found / total
```

### `scan_symbol_v2()` — scanner.py:216
Фазы:
- Phase 1.1: cooldown → portfolio_risk → indicators
- Phase 1.2: pattern_engine.detect(). P1.2: BOS/CHoCH несут три времени
  (level_time экстремума, break_time бара-пробоя, observed_at момента
  известности) и конкретный `broken_level`; continuation требует формального
  правила — ЗАКРЫТЫЙ бар закрылся за прежним уровнем
  (`PATTERN_REQUIRE_BOS_CLOSE_CONFIRM=true`), возраст BOS считается от
  подтверждения, а не от вершины свинга.
- Phase 1.35: direction/symbol filter → news filter → confluence-mode
- Phase 1.4: setup-specific gates (reversal/continuation) + symbol overrides
- Phase 1.44: SMT divergence (soft)
- Phase 1.45: HTF Bias V2 + Premium/Discount
- Phase 1.5: SL/TP (invalidation.py, risk/dynamic_risk.py structural). P1.1: Trade
  Engine прикрепляет к TradePlan `setup_contract` (`strategy/setup_contract.py`) —
  причинный sweep/BOS (тот же `select_causal_sweep`, что в Pattern Engine),
  свежий триггер с возрастом/fresh, конкретная зона OB/FVG подтверждения и
  основание отмены из `Invalidation`; стабильные `ref`-ID для trace (P1.5).
  Полнота контракта (`contract_complete`) фиксируется, но гейтом пока не является
  (жёсткость — решение P2 после A/B).
- Phase 1.6: Hypothesis Engine (decision_engine, 12 narrative types)
- Phase 1.65: Scenario Engine (shadow) + weight_manager.adjust (Rec 4b)
- Phase 2: Feature Builder
- Phase 3: Probability Engine (predict)
- Phase 3.5: min P(TP) selector (opt-in)
- Phase 4: Risk Engine
- Phase 5: save_signal → create_outcome → set_cooldown → notify → metrics.
  Допуск атомарен в `save_signal_with_risk`: портфельный бюджет, **P1.4**
  совокупный направленный риск (`MAX_DIRECTIONAL_RISK_PCT`) и дневной лимит
  потерь (`DAILY_LOSS_LIMIT_PCT`); P1.5 — trace несёт причинные ID сетапа,
  `config_hash` и code SHA.

---

## 3. ДАННЫЕ

- `data/exchange_client.py` — ccxt (sync в run_in_executor); `_symbol_map`:
  `BTC/USDT` → `BTC/USDT:USDT` для `market_type == "swap"`; `fetch_ohlcv` **дроп последней свечи**.
  `fetch_ohlcv(symbol, tf, limit, drop_last, end_time)` — `end_time` (→ `endTime` в params) для
  загрузки истории; `since` передаётся kwarg'ом ccxt (→ `startTime`).
- **Исторический кэш (backtest `--source=local`)**: `backtest/cache_ohlcv.py` хранит unified-свечи
  в `ohlcv_cache/{SYMBOL}_{market}_{tf}.parquet` (zstd, колонки
  `[timestamp(UTC), open, high, low, close, volume]`). Базовый на диске — 15m; 1h/2h/4h/1d/1w
  строятся ресемплингом; настоящая 1m-загрузка (`fetch_full_history(timeframe="1m")`,
  по умолчанию ~30 дней) — для P0.3.
  - **Граница записи (P0.2 §2.2 п.1)** — общая нормализация `normalize_ohlcv` для `save_unified`
    и legacy `save_cached`/`save_cached_max`: индекс → UTC, проверки сетки `timeframe`,
    уникальности, конечности OHLCV, геометрии (high ≥ max(o,c), low ≤ min(o,c)), `volume ≥ 0`;
    пишутся только **закрытые** бары (`open_time + tf_ms <= as_of_utc`, `as_of` фиксируется
    на границе). Дубликаты: идентичные схлопываются, противоречивые — приоритет времени
    получения (keep-last; порядок строк = получение) с warning-ом.
  - **Manifest** `*.manifest.json` рядом с parquet (P0.2 §2.2 п.4): биржа, market_type, символ,
    вид цены (`price_kind=last`), TF, UTC-диапазон, объявленные gaps, момент записи, параметры
    проверки, `sha256`+размер файла. Имя файла биржи не содержит — источники разводятся в
    manifest; `range`/`gaps` — объявленное покрытие (пустая страница ≠ «данных нет»).
  - **Безопасная запись (P0.2 §2.2 п.3)**: временный файл рядом + `os.replace` под межпроцессным
    lock-файлом (`O_CREAT|O_EXCL`, stale 600 c, timeout 60 c) — сбой не уничтожает прежний
    файл, `repair_ohlcv_cache.py` и scheduler не пишут один файл одновременно. `.done` —
    маркер **завершения скачивания**, НЕ сертификат проверки.
  - **Строгая проверка чтения** `verify_unified_file` (read-only): дубликаты, off-grid,
    несортированность, нефинит/геометрия/volume, «незакрытая свеча» (позже `manifest.as_of_utc`),
    расхождение с `manifest.range/gaps` и `sha256` («файл изменён без manifest»), неполное
    покрытие запрошенного диапазона (pre-listing/unfetched = missing) — **ошибки**;
    «устаревший хвост» (последний бар закрыт давно) — отдельный **warning**, не ошибка.
    `load_unified(..., verify=True)` включает строгую проверку перед чтением.
  - **Backward-пагинация через `endTime`** (`_fetch_backward`): каждый батч запрашивается с
    `endTime`, следующий идёт строго до самой старой свечи предыдущего (минус 1ms). `since`
    не используется для истории: **BingX игнорирует `since` и хранит 15m только ~6 мес**;
    Binance отдаёт 3+ года. Стопы: пустой батч / `len < page_size` (история закончилась) /
    самая старая свеча ≤ `start_ms` (цель достигнута) / `endTime` не продвинулся назад.
  - `fetch_full_history(years=None)` — полная загрузка: `years=None` → 3 года для 15m+,
    30 дней для 1m (`ONE_MINUTE_DEFAULT_DAYS`); скачивает запрошенный TF как есть (не подменяет
    на 15m). Ретраи только на `ccxt.NetworkError`/`RateLimitExceeded` (backoff 1,2,4,8 c,
    макс 5 попыток). `.done` ставится только после успешной записи файла+manifest; пустая
    выгрузка → ни файла, ни маркера.
  - `update_history()` — долив с **перекрытием хвоста K=6** (`OVERLAP_BARS`,
    `start = max_ts − (K−1)·tf`): ранний return «кэш актуален» и фильтр `new > max_ts` убраны —
    хвост всегда перепроверяется; дубликаты перекрытия разрешаются в пользу **новой** строки
    во всех слоях (keep-last); замена валидируется до записи, запись атомарная под lock.
    Нет файла/пуст/нет `.done` → полная `fetch_full_history` (само-лечит частичные файлы).
  - `_history_is_complete()` (CLI) — полный, если есть маркер `.done` **и** свежайшая свеча
    не старше 3 дней (глубина не проверяется: для BingX полный файл ~6 мес, а не 3 года).
    `.done` не подтверждает качество — см. `--verify`.
  - `backtest/resampler.py` — `resample_ohlcv` 15m→`1h/2h/4h/1D/W-MON` (pandas 3: `'h'`, недели
    по понедельникам); частичные/неполные бакеты отбрасываются (counts == expected).
  - **Ремонт** `scripts/repair_ohlcv_cache.py` (P0.2 §2.3, Q5): `--from --to --symbols
    --timeframe --market-type --output-dir`; dry-run (default) показывает расхождения с
    заранее объявленным допуском float (abs=1e-6, rel=1e-6; volume-расхождения публикуются
    отдельно, не скрываются), `--apply` — атомарная замена диапазона (всё вне диапазона
    сохраняется), `--verify` — read-only строгая проверка. Пустая страница/неполное покрытие →
    exit 1; повторный `--apply` идемпотентен.
  - CLI: `python -m backtest.download_history --symbols ... --years 3` (semaphore 2,
    пропускает завершённые файлы).
  - Крон: `update_history_cache` каждые 15 мин (`scheduler/tasks.py`), ERROR в Telegram после 3 сбоев.
  - `BacktestEngine(--source local)` читает кэш и ресемплит; нет файла → fallback на live.
- `indicators/engine.py` — pandas-ta: `SUPERT_…`/`SUPERTd_…`, `ADX_…`/`DMP_…`/`DMN_…`.
- `market_structure/structure.py` — MSS: sweep ≤5 свечей + displacement ≥1 ATR + reclaim ≤2.
- `market_structure/htf_bias_v2.py` — W1→D1→H4→H1, `get_tf_bias` ≥55 баров, EMA21/55.
- `context/scorer.py` — ContextScore [-1,1], никогда не блокирует (фича для Probability Engine).

---

## 4. КОНТЕКСТ (не блокирует)

- `ContextVerdict` (legacy) — может BLOCKED.
- `ContextScore` (новый) — score, feeds Probability Engine.
- Кэш: TTL 30 мин; timeout 10 c; `context_enabled=true`.

---

## 5. ИСПОЛНЕНИЕ И ИСХОДЫ

- `save_signal` → execution snapshot (entry_price_source CLOSE, spread, atr, tick_size).
- `outcome_tracker.py`: SL/TP/EXPIRED; PnL после издержек. P0.3: общая модель
  `execution/costs.py` — ставки в долях (fee+slippage за сторону, funding за 8h),
  стоимость каждой ноги от исходного entry до её `effective_at` × её доля
  (сумма долей закрытой позиции = 1, вход не начисляется дважды, funding не
  продолжается на закрытую долю); funding-модель названа явно (`continuous` —
  live, дробные 8h-периоды; `discrete_8h` — legacy backtest floor). Параметры
  фиксируются на сделку/прогон (`CostParams`/`ParityProfile`), проценты config →
  доли конвертируются один раз (`cost_params_from_config`). Live-адаптер
  (`outcome_tracker._calculate_net_pnl`/`_combined_pnl`) вызывает только общий
  модуль; параметры замораживаются при создании исхода в аддитивных колонках
  `signal_outcomes.cost_*` (legacy-строки — из config один раз и дозаписываются
  первым `apply_outcome_events`, без backfill миграцией).
  Ядро — чистый обработчик `execution/exits.py::walk_outcome_events` (P0.1):
  последовательно TP1→BE/TP2 без остановки на PARTIAL, правило касаний
  одной минуты (п.1.3 Astra 1.1), open свечи — первая точка с известным
  временем (R2), строгая валидация входа до выпуска событий (R5), курсор
  `processed_through`/`resume_from`, события в журнале `outcome_events`,
  пачка применяется атомарно условным UPDATE с `rowcount=1` (R3),
  TTL-граница единая `ceil(deadline)` (R4).
- Partial TP: `tp1 = entry + (tp-entry) × PARTIAL_TP_LEVEL` → касание TP1 фиксирует
  `PARTIAL_TP_SHARE` позиции и переносит стоп в безубыток; дальше `HIT_BE` (безубыток)
  или `HIT_TP` (TP2, суммарный PnL обеих долей). Сигналы без `tp1` — без изменений.
- **Минутный паритет (P0.3)** — `backtest/minute_parity.py`: тот же
  `walk_outcome_events` и `execution/costs.py`, что в live; источник — только
  реальные 1m-бары P0.2 (strict-verify, без молчаливой подмены 15m), профиль
  `ParityProfile` (`MAX_TRADE_DURATION_BARS=0`, TTL `ceil`-минута, continuous
  funding). `eob` — цензурированное техническое закрытие (не TP/TTL); агрегаты
  по суммарному net PnL (win — только по net), реализованный net R = net /
  дистанция SL. Паритет-тесты сверяют live-трекер и минутный адаптер на одних
  наблюдениях (фикстуры TP1→TP2 / TP1→BE / SL / Q1 / partial-off / обе стороны /
  TTL у границы / разбиение на опросы и рестарт / eob). Funding зафиксированной
  доли считается до её `effective_at`, а не до времени опроса — поздний опрос
  не увеличивает издержки. Генерация live-входов и bar-level исследовательские
  прогоны (`engine.py`, с `MAX_TRADE_DURATION_BARS=72`) паритетом не называются.
- **Наблюдаемость (P1.5, A11)** — `decision_traces` несёт причинные
  ID/уровни сетапа (`causal_kind/ref/level/age_bars`, `trigger_*`, `zone_*`,
  `contract_version/complete` + JSON `setup_contract`), `htf_direction`,
  `causal_sl`, а также `config_hash` (sha256 конфиг-снимка) и
  `strategy_version` у КАЖДОЙ трассировки, включая ранние отказы.
  `feature_snapshot` всегда содержит `git_sha` (env `BOT_GIT_SHA`/`GIT_SHA` →
  `git rev-parse` → `"unknown"`) и `config_hash`. Единые определения исходов —
  `analytics/outcome_definitions.py`: `win = net_pnl > 0` после издержек,
  событие выхода (TP/BE/SL/TTL) хранится отдельно, eob/конец данных —
  `censored`; `get_outcome_stats` аддитивно отдаёт `outcome_classes`,
  `event_counts`, `definition_version`.
- **Проверка вариантов (P2)** — `backtest/variant_runner.py`: заранее
  зафиксированный список вариантов (`PREDECLARED_VARIANTS`: контроль,
  continuation-с-зоной, require_entry_zone, HTF-hard, 2R/3R, SL 2 ATR),
  неизменный контроль, overrides конфига с восстановлением, net-метрики
  (win по net, PF, sum/avg net R, max DD в R) на in-sample и
  out-of-sample (хронологический split по индексу свечей) и «цена отказа»
  (потерянные/добавленные сделки и их нетто-R). CLI читает проверенный
  15m-кэш P0.2. Прогон на реальных данных — условие приёмки, unit-тесты
  проверяют только протокол/арифметику.
- `scenario_memory.record_outcome` — ожидаемое vs наблюдаемое для ML/weight_manager.
- `circuit_breaker.py`: 3 HIT_SL → пауза 30 мин.