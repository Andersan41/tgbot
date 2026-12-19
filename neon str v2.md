# TASK: H-001 — Dealing Range Strategy (Phase 1: Pure Module + Read-Only Replay)

## Context & Goal
Реализовать детерминированный алгоритм стратегии **Dealing Range (DR)** на закрытых `4h` свечах (с опциональным подтверждением на `1h`) в виде изолированного чистого модуля и прогнать **read-only replay** на локальном кэше `ohlcv_cache/` для оценки реального матожидания (`netR`).

**ВАЖНО (Hard Constraints):**
- **ЗАПРЕЩЕНО** изменять боевые модули: `scheduler/scanner.py`, `strategy/pattern_engine.py`, `strategy/trade_engine.py`, `execution/costs.py`, `execution/exits.py`, `bot/`, `config/settings.py`, `.env`.
- Бот **не перезапускать**.
- Создать `docs/hypotheses.md` и завести первую запись **`H-001`**.

---

## 1. Подготовка данных в реплее (`backtest/resampler.py`)

В `ohlcv_cache/` хранятся только `15m` parquet-файлы. В скрипте реплея:
1. Загружай все доступные `15m` parquet-файлы из `ohlcv_cache/`.
2. Строй `4h` и `1h` строго через `backtest.resampler.resample_ohlcv(df_15m, "4h")` и `resample_ohlcv(df_15m, "1h")` (функция гарантирует UTC `DatetimeIndex` и отбрасывает неполные/битые бакеты). Можно использовать готовую обёртку `resample_to_all_tfs(df_15m)`.
3. **Zero Lookahead:** на каждом шаге симуляции `T_i` (время закрытия `4h` бара = `bar_open_ts + 4h`) в движок передаются только закрытые `4h` бары с `close_ts <= T_i` и только закрытые `1h` бары с `close_ts <= T_i`.

---

## 2. Спецификация алгоритма (`strategy/dealing_range.py`)

Создай чистый модуль `strategy/dealing_range.py` (без I/O, без сайд-эффектов, без чтения глобального `config` внутри расчётных функций).

### 2.1. Переиспользование примитивов проекта
- **Свинги:** переиспользуй `market_structure.structure._find_swing_points(df, lookback=..., swing_window=swing_window)`. **Обязательно передавай `lookback=len(df)`** (по умолчанию `lookback=50` — иначе свинги в начале истории теряются). В `DR`-модуле `swing_window=2` по умолчанию (соответствует `left=2, right=2` из стратегии), но параметр конфигурируемый (в реплее сравнить `swing_window=2` и `swing_window=5`). Свинг на `candle_index` считается наблюдаемым строго начиная с бара `candle_index + swing_window` (как в `_find_close_break`, `market_structure/structure.py:313`). Учти, что сама `_find_swing_points` не возвращает свинги, у которых справа меньше `swing_window` баров (цикл до `len(data) - swing_window`) — это уже корректное поведение на срезе `<= T_i`.
- **FVG / OB / Sweep / ATR:** **известно, что `liquidity/fvg.py`, `liquidity/order_blocks.py`, `liquidity/sweep.py` читают глобальный `config.settings.config`** (импорт на уровне модуля), т.е. их контракты не чистые. Поэтому:
  1) в `strategy/dealing_range.py` сначала попробуй переиспользовать их только если детектор гарантированно не зависит от `config` на нужном пути вызова;
  2) иначе напиши **чистые детекторы-помощники прямо внутри `strategy/dealing_range.py`** (без чтения `config`, без I/O) и покрой их тестом на отсутствие lookahead — дублирование здесь осознанное и допустимо;
  3) ATR считай через `indicators/engine.py`, если его контракт чист; иначе ATR-хелпер тоже внутри `dealing_range.py`.

### 2.2. State Machine цикла и границ Dealing Range
Хранить `DRState`:
- `cycle`: `"BULLISH" | "BEARISH" | "FLAT"`
- `dr_low: float | None`, `dr_high: float | None`
- `eq: float | None` (`(dr_low + dr_high) / 2`)
- `created_ts`, `last_updated_ts`, `bos_bar_idx`
- `active_triggers: list[TriggerZone]`

**Правила переходов (на закрытии каждого `4h` бара `bar`):**
1. **Определение цикла (только телом свечи):**
   - `BULLISH`: закрепление телом (`bar.close > prev_confirmed_swing_high`).
   - `BEARISH`: закрепление телом (`bar.close < prev_confirmed_swing_low`).
   - `FLAT`: нет валидного активного диапазона с перебитием телом → **торговля запрещена**.

2. **Построение границ DR (на примере `BULLISH`, для `BEARISH` зеркально):**
   - Базовая 4-шаговая последовательность:
     1) Импульс вверх с формированием FVG;
     2) Откат (ребаланс) в FVG;
     3) Свип (снятие локального минимума на откате) — кандидат на `dr_low`;
     4) Перебитие телом (`bar.close > prev_high`) — подтверждение диапазона `[dr_low, dr_high]`.
   - **Fallback (без ребаланса):** цена ушла вверх без отката и сразу перебила `prev_high` телом → `dr_low` ставится за минимум свечи начала импульса/FVG.
   - **Left-Side Interaction:** минимум `dr_low` (и максимум `dr_high` при фиксации) должен иметь взаимодействие слева хотя бы с одним элементом: снятие предыдущего фрактала ИЛИ тест активного FVG. Вынеси флаг `strict_left_interaction: bool = True` (в реплее сравнить `True` vs `False`).

3. **Правило «Фитиль расширяет, тело ломает» (на примере `BULLISH`, для `BEARISH` зеркально):**
   - `bar.low < dr_low` и `bar.close >= dr_low` → **Expansion**: диапазон жив, `dr_low = bar.low`, пересчитать `eq`.
   - `bar.close < dr_low` → **Invalidation**: гипотеза сломана, цикл меняется на `BEARISH`, старый DR закрывается, новый DR строится от последнего взаимодействия, приведшего к слому.
   - `bar.close > dr_high` → **Continuation BOS**: фиксируется новый `BULLISH` DR от последнего валидного свипа/взаимодействия до нового максимума.

### 2.3. Зоны входа и триггеры
- Для `BULLISH`: вход **только в Discount** (`entry_price < eq`).
- Для `BEARISH`: вход **только в Premium** (`entry_price > eq`).
- Входы на/за `eq` (`0.5`) запрещены.
- **Типы триггеров внутри зоны интереса (маркировать в логе):**
  - `OB` (ордер-блок внутри Discount/Premium)
  - `FVG` (незакрытый имбаланс внутри Discount/Premium)
  - `INTERNAL_SWEEP` (снятие внутреннего локального фрактала внутри зоны)

### 2.4. Два режима входа (парное сравнение в реплее)
- **Mode A — Limit at HTF Trigger (`4h`):**
  - Вход на тесте границы триггера на `4h` (внутри Discount/Premium).
  - `sl_raw`: за границу DR (`dr_low` для лонга, `dr_high` для шорта).
  - `tp`: противоположная граница DR (`dr_high` для лонга, `dr_low` для шорта).
- **Mode B — LTF Confirm (`1h`, `x - 1`):**
  - После касания `4h` триггера внутри Discount/Premium переходим на закрытые `1h` свечи строго при `close_ts <= T_i`.
  - Ждём на `1h` локальный мини-цикл в сторону старшего DR: **1H Sweep + 1H Body-Close BOS** с формированием `1h` OB или `1h` FVG.
  - Вход на ретесте `1h` OB/FVG (без lookahead).
  - `sl_raw`: за локальный `1h` свип.
  - `tp`: противоположная граница `4h` DR.

### 2.5. Варианты стоп-лосса (сравнение с боевым полом бота)
Для каждой сделки в реплее оцени два варианта стопа:
1. `sl_raw` — чистый структурный стоп по алгоритму видео.
2. `sl_live_floor` — **боевой пол бота**: `sl_dist = max(abs(entry - sl_raw), 0.01 * entry, 1.0 * atr_4h)` (соответствует `MIN_SL_DISTANCE_PCT=1.0%` и `MIN_SL_ATR=1.0×ATR` из `config/settings.py`, формула `strategy/invalidation.py:65-67`).

**Боевой ATR-кап (обязательный разрез):** живой бот дополнительно отбрасывает планы со `sl_dist > max_sl_atr × atr` (`max_sl_atr = 3.0`, `strategy/invalidation.py:43,63`). В реплее помечай такие сделки флагом `sl_over_atr_cap = (sl_dist > 3.0 * atr_4h)` и добавляй когорту/cut «отклонено боевым капом» — итоговый вердикт `PROMOTE_TO_SHADOW` оценивай и на выборке без этих сделок.

---

## 3. Read-Only Replay Script (`scripts/measure_dealing_range.py`)

Создай скрипт `scripts/measure_dealing_range.py`.

### Жёсткие стандарты симуляции:
1. **Zero Lookahead:** на шаге `T_i` видны только закрытые бары `<= T_i`.
2. **No Off-By-One:** исключать бар входа из проверки first-touch исхода (проверка начинается со следующего бара).
3. **Outcome Engine:** горизонт **7 дней** (`OUTCOME_TTL_DAYS=7`, `168` баров `1h` или `42` бара `4h`), терминальные статусы `HIT_TP`, `HIT_SL`, `EXPIRED` (как в `execution/exits.py`). При одновременном касании TP и SL в одном баре — **строгий приоритет SL** (`HIT_SL`).
4. **Издержки через `execution/costs.py` (обязательно):**
   - Получи замороженные параметры через `cost_params_from_config(config, funding_model="continuous")` (где `fee_rate`, `slippage_rate`, `funding_rate_8h` берутся из конфига проекта).
   - Для каждой закрытой сделки (`HIT_TP`, `HIT_SL`, `EXPIRED` по цене закрытия на границе TTL) вызывай `position_costs(params, direction="BUY"|"SELL", entry_price=..., entry_at=..., legs=[ExitLeg(exit_price=..., exit_at=..., share=1.0)])`.
   - Считай:
     - `risk_pct = abs(entry_price - sl_price) / entry_price * 100.0`
     - `grossR = pos_cost.gross_pct / risk_pct`
     - `netR = pos_cost.net_pct / risk_pct`
5. **Обязательные разрезы и контроли (таблицы в stdout + сохранение отчёта):**
   - Парное сравнение: **Mode A (4H Limit)** vs **Mode B (1H Confirm)**;
   - Разрез по стопу: `sl_raw` vs `sl_live_floor (max(1.0%, 1.0*ATR_4h))`;
   - Разрез по ATR-капу: `sl_dist <= 3.0*ATR_4h` vs отклонено боевым капом (`sl_over_atr_cap`);
   - Бакет микро-стопов (осмыслен в первую очередь для `sl_raw`, т.к. `sl_live_floor` поднимает всё <1% до 1%): `sl% < 0.6%` vs `0.6% <= sl% < 1.0%` vs `sl% >= 1.0%`;
   - Разрез по окну свингов: `swing_window=2` vs `swing_window=5`;
   - Разрез по типам триггеров: `OB` vs `FVG` vs `INTERNAL_SWEEP`;
   - Разрез по глубине зоны: глубокий Discount/Premium (`0–25%` / `75–100%`) vs верхняя часть (`25–50%` / `50–75%`);
   - Разрез по `strict_left_interaction`: `True` vs `False`;
   - **Mirror Control (`FADE`):** инвертированные сделки (TP и SL меняются местами) — проверка на отсутствие скрытого смещения симулятора;
   - Метрики для каждой когорты: `n`, `WR%`, `medRR`, `gross avgR`, `netR`, `t-stat` (по `netR`), `EXPIRED%`.

---

## 4. Тесты (`tests/test_dealing_range.py`)

Напиши unit-тесты на синтетических свечах, покрывающие:
1. `FLAT` (нет перебития телом) → сигналов нет.
2. Прокол `dr_low` фитилём с закрытием телом внутри → `Expansion`, граница сдвигается, `eq` пересчитывается.
3. Закрытие телом за `dr_low` → `Invalidation`, старый DR уничтожается.
4. Fallback без ребаланса → `dr_low` ставится за начало импульса/FVG.
5. Блокировка входа на `eq` (`0.5`) и в неверной зоне (покупка в Premium / продажа в Discount).
6. Отсутствие lookahead: результат на срезе `df[:k]` идентичен результату на полном `df` в момент `T_k`.
7. Корректность расчёта `sl_live_floor` и интеграции с `execution.costs.position_costs` (включая `fee_pct`, `funding_pct`, `net_pct` → `netR`).

---

## 5. Документация (`docs/hypotheses.md`)

Создай `docs/hypotheses.md` и добавь запись **`H-001: Dealing Range (4H/1H)`**, включив:
- краткое описание правил Dealing Range;
- **Явное отличие от ранее отклонённого `market_structure/premium_discount.py` (PF 1.28 → 0.91):** старый модуль использовал статический диапазон с порогами `0.3/0.7` и мягким скор-множителем (`0.6–1.3`), тогда как Dealing Range строит динамический диапазон от подтверждённого телом BOS + свипа/имбаланса с правилом «фитиль расширяет, тело ломает» и жёстким гейтом входа относительно `eq=0.5`;
- полные таблицы когорт из реплея (`n`, `WR%`, `medRR`, `gross avgR`, `netR`, `t-stat`, бакеты `sl%`, `FADE` control);
- чёткий вердикт: `PROMOTE_TO_SHADOW` (если `netR > 0`, `t-stat >= 1.5`, достаточный `n`, положительный результат сохраняется на `sl_live_floor` **и на выборке без сделок с `sl_over_atr_cap`**) либо `REJECT` / `MORE_DATA`.

---

## Acceptance Criteria
- [ ] `pytest tests/test_dealing_range.py` — 100% pass.
- [ ] `python scripts/measure_dealing_range.py` отрабатывает на данных из `ohlcv_cache/` без ошибок и печатает все требуемые когорты + `FADE` контроль.
- [ ] `git status` подтверждает, что `scheduler/scanner.py`, `strategy/pattern_engine.py`, `strategy/trade_engine.py`, `execution/`, `bot/`, `config/settings.py` не изменены.
- [ ] Создан `docs/hypotheses.md` с полной записью `H-001`.
- [ ] Бот **не перезапускался**.