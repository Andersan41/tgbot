# Scheduler — Trading Signal Bot

> Расписание и циклы. Актуально для `VERSION = "2.6.0"`.

## Задачи (scheduler/tasks.py)

`AsyncIOScheduler(timezone="UTC")` (`tasks.py:15`).

| Job | Триггер | Описание |
|-----|---------|----------|
| `scan_all_tfs` | `CronTrigger(minute=config.scheduler.scan_minutes)` (`tasks.py:25-32`); default `SCAN_MINUTES=2,17,32,47` | `run_scan_cycle` по всем `primary_timeframes`; `max_instances=1`, `coalesce=True` |
| `daily_report` | 00:05 UTC (`tasks.py:34-42`) | `analytics/daily_report` → summary в Telegram |
| `update_history_cache` | `CronTrigger(minute="*/15")` (`tasks.py:46-54`) | инкрементальное обновление 15m-кэша `ohlcv_cache/` (backtest `--source=local`) |

`_update_history_job` (`tasks.py:96-129`):
- для каждого активного символа → `backtest.cache_ohlcv.update_history()` (+N новых/уточнённых
  свечей). P0.2: ранний return «кэш актуален» убран — докачивается хвост с перекрытием
  `OVERLAP_BARS=6` (`start = max_ts − 5·tf`), новая строка побеждает в перекрытии; запись —
  атомарная, под lock-файлом (гонка с `scripts/repair_ohlcv_cache.py` исключена).
- не роняет scheduler при ошибках; после **3 сбоев подряд** шлёт ERROR в Telegram через
  `bot.notifier.send_error_alert` и сбрасывает счётчик (`_history_failures`).

`_scan_job` (`tasks.py:46-57`):
- `run_scan_cycle(notify_callback, blocked_callback=send_signal_blocked, timeframes)`
- после него → `run_shadow_cycle()` (`scheduler.shadow.py`), активен при `SHADOW_ENABLED=true` (Rec 2).

## Цикл сканирования (scheduler/scanner.py)

### `run_scan_cycle()` — `scanner.py:1542`

```
1. check_recent_losses()                     → circuit breaker
2. is_circuit_breaker_active()?              → пропуск скана
3. get_active_symbols() − disabled_symbols
4. tfs = timeframes or config.trading.primary_timeframes
5. tasks = scan_symbol_v2(symbol, tf, notify, blocked) для каждого symbol×tf
6. asyncio.gather(*tasks, return_exceptions=True)
7. лог: signals_found / total
```

### `scan_symbol_v2()` — `scanner.py:216`

Каноническая воронка гейтов (`storage/trace.py:31-35`):

```
1. cooldown           (db.get_cooldown, effective = max(base, tf×mult))
2. portfolio_risk     (active_count, portfolio_risk_sum)
3. indicators         (_get_indicators)
4. pattern_engine     (ICTSetup; reversal/continuation)
   + direction/symbol filter (config.direction_filter — Rec 3)
   + news filter      (config.risk.news_filter_enabled — Rec 4a, opt-in)
   + confluence-mode  (STRATEGY_MODE == "confluence")
5. structure_alignment
6. sweep_required     (reversal: sweep+MSS; continuation: BOS+sweep)
7. regime_block
8. sl_tp              (SL/TP calc)
9. risk_engine        (RR, портфель, Kelly)
10. dedup
```

Следом — фазовые Фильтры: HTF Bias V2 (`htf_bias_v2=True`), Premium/Discount
(`premium_discount=False` default), min P(TP) (`min_p_tp=0.45` default).

## Shadow-режим (сравнение версий)

`scheduler/shadow.py` — опциональное A/B-сравнение после каждого цикла:

```
SHADOW_ENABLED=true    # включается в .env (default false)
SHADOW_VERSION=shadow-simplified
SHADOW_PRESET=simplified
```

`run_shadow_cycle()` (`shadow.py:30-106`) пропускается при активном circuit breaker,
прогоняет `scan_symbol_v2` с `notify_callback=None` и логирует решения с меткой версии.

## Circuit breaker и outcome tracker

- **Circuit breaker** (`circuit_breaker.py`): 3 consecutive `HIT_SL` →
  пауза `PAUSE_MINUTES=30`, окно `WINDOW_MINUTES=60`; in-memory. `check_recent_losses()`
  вызывается не чаще 1/мин; после паузы учитываются только новые убытки.
  P1.4: это не дневной лимит потерь — отдельно `DAILY_LOSS_LIMIT_PCT`
  (реализованный net PnL за UTC-день, проверка в `save_signal_with_risk`);
  плюс `MAX_DIRECTIONAL_RISK_PCT` ограничивает совокупный риск всех OPEN
  одного направления.
- **Outcome tracker** (`outcome_tracker.py`): `outcome_tracker_loop()` каждые
  `OUTCOME_CHECK_INTERVAL_SECONDS=300`; TTL `OUTCOME_TTL_DAYS=7`; PnL после издержек
  по общей модели `execution/costs.py`: комиссия+slippage ×2 стороны + funding
  (`FUNDING_RATE_8H=0.0001`, continuous по времени удержания). P0.3: параметры
  издержек замораживаются на сделку при создании исхода
  (`signal_outcomes.cost_*`), повторно config между ногами не читается;
  legacy-строки получают параметры один раз и дозаписываются атомарно с пачкой.
  Funding зафиксированной доли считается до её `effective_at` (не до времени
  опроса — поздний опрос не увеличивает издержки); gross/funding сохраняются
  для сверки с минутным паритет-адаптером (`backtest/minute_parity.py`).
  Per-symbol fail count: `SYMBOL_FETCH_FAIL_THRESHOLD=3` → cooldown 600 c.
  Уведомления: ✅ HIT_TP / 🛑 SL / 🟢 HIT_BE (`_send_close_notification`),
  🟡 частичная фиксация (`_send_partial_notification`) — только о
  ДЕЙСТВИТЕЛЬНО новых, закоммиченных событиях.
  Исход записывается в `ScenarioMemory` (`_record_hypothesis_outcome`).
- **Partial TP (двухступенчатое закрытие)**: сигнал несёт `tp1`
  (`strategy/signal_engine.compute_tp1`, гейт `PARTIAL_TP_ENABLED`).
  Ядро — чистый обработчик `execution/exits.py::walk_outcome_events`
  (P0.1, без БД/сети/config): правило касаний одной минуты (п.1.3
  ревизии Astra 1.1) — SL+TP1 в одном диапазоне при неизвестном порядке →
  консервативно SL без PARTIAL (`ambiguous=true`); TP1+TP2 без доступного
  BE → PARTIAL→TP2; с доступным BE → PARTIAL→BE (`ambiguous=true`).
  **Open свечи — первая точка с известным порядком (R2)**: достигнутый на
  открытии уровень применяется раньше последующих high/low, `effective_at`
  такого события — открытие минуты (а не её закрытие), закрытие на open
  не отменяется экстремумом бара. Если на open случился PARTIAL, остаток
  бара продолжает позицию с новыми барьерами: порядок первой точки уже
  доказан, поэтому сама фиксация и одиночный BE после неё не ambiguous
  лишь из-за смены состояния; порядок внутри остатка неизвестен →
  BE против TP2 консервативно + `ambiguous=true`.
  **Валидация входа (R5) — до выпуска событий**: направление BUY/SELL и
  положение барьеров, `0 < partial_share < 1`, `entry_at <= observed_at`,
  строгий порядок/уникальность и минутное выравнивание свечей, полный
  OHLC-набор, тикер единственный и в `[entry_at, observed_at]`, известная
  фаза и выровненные курсоры состояния — любое нарушение → `ValueError`
  без событий и без продвижения курсора (адаптер трактует это как отказ
  окна, а не как «данные проверены»).
  Стадия 0 (`partial_at IS NULL`): барьеры SL исходный / TP1; касание TP1
  пишет `signal_outcomes.partial_*` (`checked_at` = время обработки,
  модельное время — `partial_effective_at`), стоп уходит в безубыток,
  outcome остаётся OPEN. Стадия 1: барьеры entry (BE) / TP2 (`signal.tp`)
  → `HIT_BE` (PnL = прибыль зафиксированной доли минус издержки остатка)
  или `HIT_TP` (суммарно обе доли); TTL → `EXPIRED` с суммарным PnL.
  Сигналы без `tp1` закрываются как раньше (цель сразу TP2).
- **Курсор и журнал событий (P0.1)**: состояние исхода — `processed_through`
  (правая исключающая граница закрытых минут) и `resume_from` (начало
  следующего запроса после принятого пропуска); окно грузится от курсора
  (`load_outcome_window(start_ms=...)`), незакрытая минута не становится
  обработанным баром. **Начальный курсор задаётся при создании исхода
  общим helper `_initial_cursor` (R1)** — в обоих реальных путях
  (`create_outcome` и `save_signal_with_risk`): окно стартует от
  `created_at` (округлённый вверх), а не от `checked_at`, поэтому сбой не
  пропускает минуты. Всё состояние (события + PnL + курсор + `checked_at` +
  качество) пишется **одной транзакцией** `db.apply_outcome_events` —
  отдельных `touch_outcome_checked` перед пачкой нет, сбой до коммита не
  меняет БД, а повторный проход обрабатывает историю от исходного курсора.
  События пишутся журналом `outcome_events` с уникальным `event_key`.
  **Конкурентный допуск — на уровне БД (R3)**: условный UPDATE по
  ПРОЧИТАННЫМ значениям (`status`, `partial_at`, `processed_through`,
  `resume_from`, `execution_policy_version`, `checked_at`,
  `execution_quality`) с проверкой `rowcount == 1`: две разные пачки,
  читающие одно состояние, — применяется ровно одна; устаревшее чтение
  отклоняется. **Проверяется исходный снимок адаптера, а не только чтение
  внутри метода записи**: `expected_checked_at`/`expected_policy_version`/
  `expected_quality` передаются из снимка `get_open_outcomes()`, по
  которому рассчитана пачка (оба вызова — основной и ветка без SL/TP);
  дефолт `None` означает конкретное ожидаемое NULL, а не «пропустить
  проверку». Задержанный проход, читавший состояние до более нового
  применения, получает False и не откатывает `checked_at`/не теряет
  накопленный `degraded`. Легитимный откат курсора на
  минуту (PARTIAL по тикеру намеренно возвращает `processed_through` на
  минуту фиксации, п.1.4) не блокируется — его защищает read-check + CAS,
  а не запрет обратного движения. Дубликат `event_key` — backstop:
  откатывает всю транзакцию. Миграция аддитивная (новые `*_effective_at`,
  `processed_through`, `resume_from`, `execution_policy_version`,
  `execution_quality`), старые `partial_at`/`closed_at`/`checked_at` хранят
  время обработки и не переписываются; журнала событий у старых строк нет.
  Дыры в истории → GAP-строка журнала, курсор не перескакивает пропуск,
  свечи после дыры не применяются до принятия `resume_from`. Нечитаемое
  окно → ограниченный retry (`WINDOW_FAILURE_LIMIT`), затем ticker-only
  оценка с флагом `degraded` в `execution_quality`. **TTL-граница едина
  (R4)**: `ceil(deadline)` и в адаптере, и в walker — интервал «между
  сроком и его минутной границей» не даёт преждевременный EXPIRED, на
  границе сначала барьеры последнего бара, затем `EXPIRED`
  (`ttl_boundary`). TTL при недоступной истории → EXPIRED по тикеру
  (`ttl_fallback_degraded`, degraded-флаг);
  поздний тикер истёкшего исхода в оценке барьеров не участвует.
  `first_touch` трекером больше не используется (оставлен в
  `outcome_window.py` для обратной совместимости): тай-брейк одной минуты
  решает правило п.1.3, а не «SL побеждает всегда».

## Cooldown

- `SIGNAL_COOLDOWN_MINUTES` default 45; effective = `max(base, tf_minutes × SIGNAL_COOLDOWN_TF_MULTIPLIER)`.
- **Persisted в SQLite** (`db.get_cooldown`/`db.set_cooldown`, `storage/database.py:630-642`).
- Устанавливается после успешного сигнала (`scanner.py:1479`).

## Ручной запуск

`/scan` (admin) → `run_scan_cycle()` (bot/admin.py).