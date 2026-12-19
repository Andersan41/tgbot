# STRATEGY_SPEC.md — Price Action / SMC Strategy Specification (v2.4 Ultimate)

## 0. Мета
- **Название стратегии:** PA-SMC Liquidity Sweep + MSS + FVG/OB Retest
- **Рынок:** Криптовалютные фьючерсы (perpetual), кросс-маржа
- **Назначение документа:** Однозначная, детерминированная спецификация логики для генерации и верификации торгового бота. Документ описывает ТОЛЬКО логику сигналов, рыночной структуры и конечного автомата (FSM). Риск-менеджмент, расчёт размера позиции и плечо НЕ входят в данную спецификацию.
- **Стиль:** Чистый Price Action + Smart Money Concepts (ICT). Индикаторы тренда (EMA, SMA, ADX и т.п.) НЕ используются. Единственная допустимая математическая метрика волатильности — ATR.

---

## 1. Таймфреймы, роли и синхронизация данных

| Роль | Таймфрейм | Назначение |
|------|-----------|------------|
| **HTF (контекст)** | `H4` | Определение рыночного режима (`UPTREND` / `DOWNTREND` / `RANGE` / `NO_TRADE`), границ диапазона (`range_high`, `range_low`, `range_eq`) и структурных целей (`TP1`, `TP2`). |
| **LTF (триггер)** | `M15` | Поиск LTF-свингов, обнаружение свипа ликвидности, слома структуры (MSS), поиск зоны FVG/OB, ожидание ретеста и генерация сигнала. |

### Правило синхронизации без заглядывания в будущее (Zero Look-Ahead Bias):
- Логика бота вызывается строго на закрытии каждой свечи LTF (`M15`).
- При обработке свечи `M15` с временем закрытия `T`, бот имеет право использовать только те свечи `H4`, у которых `close_time <= T`. Текущая незакрытая свеча `H4` в расчётах структуры HTF НЕ участвует.

---

## 2. Математические определения (Чистые функции)

### 2.1 Свинг-хай (Swing High) и Свинг-лоу (Swing Low)
Вычисляются отдельно для `H4` (с параметром `swing_strength_htf`) и для `M15` (с параметром `swing_strength_ltf`). Пусть `N = swing_strength`:
- **Swing High (SH):** свеча с индексом `i`, у которой:
  - `high[i] > max(high[i - N : i - 1])` (строго выше `N` свечей слева)
  - `high[i] >= max(high[i + 1 : i + N])` (выше или равен `N` свечам справа)
- **Swing Low (SL):** свеча с индексом `i`, у которой:
  - `low[i] < min(low[i - N : i - 1])` (строго ниже `N` свечей слева)
  - `low[i] <= min(low[i + 1 : i + N])` (ниже или равен `N` свечам справа)
- **Момент подтверждения:** свинг на свече `i` становится видимым для бота ТОЛЬКО после закрытия свечи `i + N`. До этого момента свинга не существует.
- **Жизненный цикл ликвидности свинга (`is_swept`):**
  - При подтверждении на свече `i + N` каждый свинг `M15` получает статус `is_swept = False`.
  - Если свинг был пробит и событие прокола завершилось (возвратом или пробоем) **до свечи `k`** текущего кандидата на свип, свинг имеет `is_swept = True`.
  - **Операционное правило пометки при проколе:** когда свеча `k` впервые прокалывает актуальный свинг (`is_swept == False`), флаг `is_swept = True` выставляется **в момент завершения события прокола** — либо на закрытии свечи возврата (`reclaim_idx`, подтверждающей свип), либо по истечении окна `reclaim_candles > sweep_max_bars` (когда прокол признаётся пробоем без возврата). Повторно начинать новый сценарий от свинга с `is_swept == True` запрещено.

### 2.2 Структура рынка на HTF (H4)
Анализируются последние `structure_lookback_swings` (по умолчанию = `2`) подтверждённых свинг-хаёв (`SH_prev`, `SH_last`) и свинг-лоу (`SL_prev`, `SL_last`) на `H4`:

1. **Проверка достаточности данных (`NO_TRADE`):**
   - Если на `H4` количество подтверждённых `SH` меньше `structure_lookback_swings` ИЛИ количество подтверждённых `SL` меньше `structure_lookback_swings` → режим `NO_TRADE` (поиск новых свипов на LTF заблокирован).
2. **Определение направленного тренда:**
   - **UPTREND:** `SH_last > SH_prev` И `SL_last > SL_prev`, и ни одна свеча `H4` после формирования `SL_last` не закрылась телом ниже `SL_last`.
   - **DOWNTREND:** `SH_last < SH_prev` И `SL_last < SL_prev`, и ни одна свеча `H4` после формирования `SH_last` не закрылась телом выше `SH_last`.
3. **Боковик (`RANGE`) и Close-based Invalidation:**
   - Любое состояние с достаточным числом свингов, не удовлетворяющее условиям `UPTREND` или `DOWNTREND`, переводится в `RANGE` (включая случаи, когда в `UPTREND` свеча `H4` закрылась ниже `SL_last`, или в `DOWNTREND` закрылась выше `SH_last`).
   - **Границы диапазона в `RANGE`:** `range_high = SH_last`, `range_low = SL_last`, `range_eq = (range_high + range_low) / 2`.
   - **Защита от вырожденного диапазона:** если в режиме `RANGE` выполняется `(range_high - range_low) < min_range_width_atr * ATR(atr_period, H4)` (включая случай `range_high <= range_low`), режим принудительно трактуется как `NO_TRADE`.

### 2.3 Свип ликвидности на LTF (Liquidity Sweep)
Ищется ТОЛЬКО на `M15` относительно последнего подтверждённого свинга `M15` со статусом `is_swept == False`:
- **Окно возврата (`sweep_max_bars` / `reclaim_candles`):**
  - Пусть `k` — индекс первой свечи `M15`, пробившей уровень свинга (`low[k] < SL_ltf` для LONG или `high[k] > SH_ltf` для SHORT).
  - Пусть `reclaim_idx` — индекс первой свечи (начиная с `k`), которая закрылась телом обратно за уровень (`close[reclaim_idx] > SL_ltf` для LONG или `close[reclaim_idx] < SH_ltf` для SHORT).
  - Свип считается **подтверждённым на закрытии свечи `reclaim_idx`**, если число дополнительных свечей возврата `reclaim_candles = (reclaim_idx - k) <= sweep_max_bars` (т.е. при `sweep_max_bars = 2` возврат допускается на свечах `k`, `k+1` или `k+2`).
  - Если на свече `k + sweep_max_bars` возврата телом не произошло — прокол признаётся пробоем структуры, свингу присваивается `is_swept = True`, сценарий не запускается.
- **Фиксация параметров свипа (на свече `reclaim_idx`):**
  - На всём участке прокола `[k .. reclaim_idx]` находится самый глубокий экстремум:
    - Для `LONG` (Bullish Sweep): `sweep_extreme = min(low[k .. reclaim_idx])`, `sweep_candle_idx` = индекс свечи с этим минимумом.
    - Для `SHORT` (Bearish Sweep): `sweep_extreme = max(high[k .. reclaim_idx])`, `sweep_candle_idx` = индекс свечи с этим максимумом.
  - Пробитому свингу присваивается `is_swept = True`.
  - **Проверка наличия валидного `mss_level`:** если для текущего свипа не удаётся найти подходящий уровень `mss_level` (согласно п. 2.4), свип отклоняется: свинг помечается `is_swept = True`, сценарий не запускается (остаемся в `IDLE`, пишется лог `NO_MSS_LEVEL`). При наличии валидного `mss_level` автомат переходит в `SWEEP_DETECTED`.
- **Double Sweep и обновление экстремума в состоянии `SWEEP_DETECTED`:**
  - Если в состоянии `SWEEP_DETECTED` (до наступления MSS) новая свеча `c` делает более глубокий фитиль (`low[c] < sweep_extreme` для LONG или `high[c] > sweep_extreme` для SHORT), при этом **НЕ нарушая** условие `SWEEP_BREACHED` (т.е. закрывается телом лучше старого экстремума: `close[c] > sweep_extreme` для LONG или `close[c] < sweep_extreme` для SHORT):
    - `sweep_extreme` принудительно обновляется на новый экстремум (`low[c]` или `high[c]`).
    - `sweep_candle_idx` обновляется на `c`.
    - Таймер ожидания MSS (`bars_since_sweep`) сбрасывается в `0`.

### 2.4 Слом структуры (MSS — Market Structure Shift)
- **Фиксация точки отсчёта `mss_level`:**
  - Выполняется в момент первичного перехода в `SWEEP_DETECTED` (относительно первой свечи прокола `k`):
    - Для `LONG`: цена последнего подтверждённого на момент `k` свинг-хая `M15` (`SH`), чей пик (`index < k`) сформировался строго до начала свипа и имел статус `is_swept == False` на момент `k`.
    - Для `SHORT`: цена последнего подтверждённого на момент `k` свинг-лоу `M15` (`SL`), чей минимум (`index < k`) сформировался строго до начала свипа и имел статус `is_swept == False` на момент `k`.
  - **Иммунитет зафиксированного `mss_level`:** после того как числовое значение `mss_level` записано в состояние `SWEEP_DETECTED`, последующий прокол этого уровня тенью (меняющий `is_swept` у свинга) **НЕ аннулирует** `mss_level`. 
  - **Пересчет `mss_level` при Double Sweep:** пересчитывается по тому же базовому правилу (последний подтверждённый SH/SL с `is_swept == False` на момент нового `sweep_candle_idx`). Если такого свинга нет — сохраняется исходный `mss_level`.
- **Условие подтверждения MSS:**
  - **Bullish MSS (for LONG):** закрытие текущей свечи `m` на `M15` строго выше уровня: `close[m] > mss_level`.
  - **Bearish MSS (for SHORT):** закрытие текущей свечи `m` на `M15` строго ниже уровня: `close[m] < mss_level`.
  - Индекс свечи слома фиксируется как `mss_candle_idx = m`.

### 2.5 Зона входа: Fair Value Gap (FVG) и Order Block (OB)
Поиск зоны входа (`zone_bottom`, `zone_top`) выполняется детерминированно ровно один раз — на закрытии свечи `mss_candle_idx + 1` (когда `bars_since_mss == 1`), чтобы правая свеча потенциальной FVG-тройки с центром на `mss_candle_idx` гарантированно закрылась.

#### 2.5.1 Fair Value Gap (FVG)
Рассматриваются все тройки последовательных свечей `(j-2, j-1, j)`, где центральная свеча `j-1` лежит в диапазоне индексов `[sweep_candle_idx, mss_candle_idx]` включительно (правая свеча `j` имеет максимальный индекс `mss_candle_idx + 1`):
- **Bullish FVG (LONG):** `low[j] > high[j-2]`. Границы: `bottom = high[j-2]`, `top = low[j]`.
- **Bearish FVG (SHORT):** `high[j] < low[j-2]`. Границы: `bottom = high[j]`, `top = low[j-2]`.
- **Проверка валидности каждого FVG:**
  1. Размер зоны: `(top - bottom) >= fvg_min_size_atr * ATR(atr_period, M15)`.
  2. Неперекрытость (Unmitigated): ни одна свеча с индексом от `j + 1` до `mss_candle_idx + 1` не закрылась телом за дальней границей зоны (`close <= bottom` для LONG / `close >= top` для SHORT).
- **Правило выбора при нескольких валидных FVG (`fvg_selection`):**
  - `"last"` (по умолчанию): выбирается последний (ближайший к `mss_candle_idx`) валидный FVG.
  - `"first"`: выбирается первый (ближайший к `sweep_candle_idx`) валидный FVG.
  - `"merge"`: все валидные FVG импульса объединяются в единую зону (`zone_bottom = min(all_bottoms)`, `zone_top = max(all_tops)`).

#### 2.5.2 Order Block (OB)
Алгоритм поиска OB на участке от `mss_candle_idx` вниз до `sweep_candle_idx` (в обратном порядке):
- **Bullish OB (LONG):** первая встреченная при обратном ходе медвежья свеча (`close < open`). Если медвежьих свечей на участке нет — берётся свеча `sweep_candle_idx`.
- **Bearish OB (SHORT):** первая встреченная при обратном ходе бычья свеча (`close > open`). Если бычьих свечей на участке нет — берётся свеча `sweep_candle_idx`.
- **Границы OB:** берутся по полному диапазону свечи с тенями: `zone_bottom = low[OB]`, `zone_top = high[OB]`.
- **Валидность OB:** свеча `mss_candle_idx + 1` не должна закрыться телом за дальней границей OB (`close <= zone_bottom` для LONG / `close >= zone_top` для SHORT).

#### 2.5.3 Логика выбора зоны по `entry_zone_type` (выполняется на `bars_since_mss == 1`)
- `"FVG"`: ищется только валидный FVG. Если не найден → `INVALIDATED` (`NO_VALID_ZONE`).
- `"OB"`: ищется только валидный OB. Если не найден → `INVALIDATED` (`NO_VALID_ZONE`).
- `"FVG_OR_OB"`: сначала ищется валидный FVG. Если он найден — используется он; если не найден — автоматически выбирается валидный OB (fallback).

### 2.6 Ретест зоны входа (`check_retest`)
Проверяется на свечах в состоянии `WAITING_RETEST` (начиная со свечи `mss_candle_idx + 2`):
- **Для LONG:** `low <= zone_top` И `close > zone_bottom` И `close > sweep_extreme`.
- **Для SHORT:** `high >= zone_bottom` И `close < zone_top` И `close < sweep_extreme`.

---

## 3. Архитектура сигнала и Конечный автомат (FSM)

Состояния автомата:
`IDLE → SWEEP_DETECTED → MSS_CONFIRMED → WAITING_RETEST → SIGNAL_READY / INVALIDATED`
(Состояния `SIGNAL_READY` и `INVALIDATED` являются терминальными для текущего цикла: в конце обработки текущей свечи автомат записывает лог/возвращает сигнал и мгновенно сбрасывается в `IDLE`).

### 3.1 Шаг 1 — Контекст HTF и поиск свипа (`IDLE → SWEEP_DETECTED`)
На закрытии свечи `M15`, если состояние `IDLE`:
1. Определить режим `H4`: `UPTREND`, `DOWNTREND`, `RANGE` или `NO_TRADE` (п. 2.2). Если `NO_TRADE` → остаться в `IDLE`.
2. Проверить завершение свипа (`reclaim_idx`) на текущей свече `M15` (п. 2.3):
   - В `UPTREND`: разрешён только `Bullish Sweep` (`LONG`).
   - В `DOWNTREND`: разрешён только `Bearish Sweep` (`SHORT`).
   - В `RANGE`:
     - `Bullish Sweep` (`LONG`) разрешён только если `sweep_extreme <= range_eq`.
     - `Bearish Sweep` (`SHORT`) разрешён только если `sweep_extreme >= range_eq`.
3. Если свип подтверждён (`reclaim_candles <= sweep_max_bars`) и найден валидный `mss_level`:
   - Пометить пробитый свинг M15 флагом `is_swept = True`.
   - Зафиксировать `sweep_extreme`, `sweep_candle_idx`, `mss_level`, установить `bars_since_sweep = 0`.
   - Перевести автомат в `SWEEP_DETECTED`.
4. Если свип подтверждён, но валидный `mss_level` отсутствует:
   - Пометить пробитый свинг M15 флагом `is_swept = True`, остаться в `IDLE`, залогировать причину `NO_MSS_LEVEL`.

### 3.2 Шаг 2 — Ожидание MSS (`SWEEP_DETECTED → MSS_CONFIRMED`)
На каждой следующей свече `M15` увеличивать `bars_since_sweep += 1`. Строгий порядок проверок:
1. **Проверка `SWEEP_BREACHED` (по текущему `sweep_extreme`):**
   - Если текущая свеча закрылась телом за `sweep_extreme` (`close <= sweep_extreme` для LONG / `close >= sweep_extreme` для SHORT) → переход в `INVALIDATED` (`SWEEP_BREACHED`).
2. **Проверка `Double Sweep` (п. 2.3):**
   - Если текущая свеча не нарушила п. 1 (`close` выше старого `sweep_extreme` для LONG / ниже для SHORT), но обновила экстремум тенью (`low < sweep_extreme` для LONG / `high > sweep_extreme` для SHORT) → обновить `sweep_extreme`, `sweep_candle_idx`, пересчитать при необходимости `mss_level` по п. 2.4 и сбросить `bars_since_sweep = 0`.
3. **Проверка таймаута `MSS_TIMEOUT`:**
   - Если `bars_since_sweep > mss_timeout_bars` → переход в `INVALIDATED` (`MSS_TIMEOUT`).
4. **Проверка `MSS` (п. 2.4):**
   - Если `close` пробил зафиксированный `mss_level` (`close > mss_level` для LONG / `close < mss_level` для SHORT) → зафиксировать `mss_candle_idx`, установить `bars_since_mss = 0` и перевести автомат в `MSS_CONFIRMED`.

### 3.3 Шаг 3 — Фиксация зоны входа (`MSS_CONFIRMED → WAITING_RETEST`)
Выполняется на следующей свече после MSS (`bars_since_mss` увеличивается с `0` до `1`; таймер `mss_timeout_bars` в состоянии `MSS_CONFIRMED` НЕ проверяется):
1. Проверить инвалидацию `SWEEP_BREACHED`: если текущая свеча закрылась телом за `sweep_extreme` (`close <= sweep_extreme` для LONG / `close >= sweep_extreme` для SHORT) → `INVALIDATED` (`SWEEP_BREACHED`).
2. Вызвать поиск зоны по правилу `entry_zone_type` (п. 2.5.3).
3. Если валидная зона найдена → сохранить `[zone_bottom, zone_top]` и перевести автомат в `WAITING_RETEST`.
4. Если валидная зона не найдена → перевести автомат в `INVALIDATED` (`NO_VALID_ZONE`).

### 3.4 Шаг 4 — Ожидание ретеста (`WAITING_RETEST → SIGNAL_READY`)
На каждой следующей свече `M15` увеличивать `bars_since_mss += 1`:
1. Проверить условия инвалидации:
   - Закрытие свечи за дальней границей зоны (`close <= zone_bottom` для LONG / `close >= zone_top` для SHORT) → `INVALIDATED` (`ZONE_MITIGATED_THROUGH`).
   - Закрытие свечи за `sweep_extreme` (`close <= sweep_extreme` для LONG / `close >= sweep_extreme` для SHORT) → `INVALIDATED` (`SWEEP_BREACHED`).
   - `bars_since_mss > retest_timeout_bars` → `INVALIDATED` (`RETEST_TIMEOUT`).
2. Проверить ретест (`check_retest`, п. 2.6):
   - Если `True` → зафиксировать `entry_price = close` текущей свечи ретеста и перейти к расчёту SL и TP (Шаги 5 и 6).

### 3.5 Шаг 5 — Расчёт Стоп-лосса (SL)
- `atr_buffer = sweep_sl_buffer_atr_mult * ATR(atr_period, M15)`
- **Для LONG:**
  - `raw_sl = sweep_extreme - atr_buffer`
  - `max_allowed_sl = entry_price * (1.0 - min_sl_distance_pct)`
  - `stop_loss = min(raw_sl, max_allowed_sl)`
- **Для SHORT:**
  - `raw_sl = sweep_extreme + atr_buffer`
  - `min_allowed_sl = entry_price * (1.0 + min_sl_distance_pct)`
  - `stop_loss = max(raw_sl, min_allowed_sl)`

### 3.6 Шаг 6 — Расчёт Цели (Take Profit), каппинг `max_rr_cap` и фильтр `min_rr`
- `risk = abs(entry_price - stop_loss)`
- **Поиск структурных целей на `H4`:**
  - `structural_tp1`: ближайший подтверждённый свинг-хай на `H4` строго выше `entry_price` (для LONG) / ближайший подтверждённый свинг-лоу на `H4` строго ниже `entry_price` (для SHORT).
  - `TP2`: следующий за `structural_tp1` подтверждённый свинг-хай/лоу на `H4` (если существует, иначе `None`). *(Примечание: `TP2` не участвует в каппинге текущей сделки и используется отдельно для реализации внешних модулей частичного закрытия/трейлинга, вне рамок данной стратегии входа).*
- **Проверка минимального потенциала (`min_rr`):**
  - Если `structural_tp1` отсутствует ИЛИ `abs(structural_tp1 - entry_price) / risk < min_rr` → переход в `INVALIDATED` (`INSUFFICIENT_RR`).
- **Ограничение максимальной дальности цели (`max_rr_cap`):**
  - Если `max_rr_cap > 0`:
    - Для `LONG`: `TP1 = min(structural_tp1, entry_price + max_rr_cap * risk)`
    - For `SHORT`: `TP1 = max(structural_tp1, entry_price - max_rr_cap * risk)`
  - Иначе: `TP1 = structural_tp1`.
- Перевести автомат в `SIGNAL_READY`, вернуть `SignalPayload` и сбросить состояние в `IDLE`.

---

## 4. Сводка правил инвалидации сценария (до входа)

Активный сценарий немедленно переходит в `INVALIDATED` (с последующим сбросом в `IDLE`), если ДО момента генерации сигнала происходит любое из событий:
1. **`SWEEP_BREACHED`:** Цена закрывается телом за текущим `sweep_extreme` (`close <= sweep_extreme` для LONG / `close >= sweep_extreme` для SHORT) — проверяется на каждой свече в состояниях `SWEEP_DETECTED`, `MSS_CONFIRMED` и `WAITING_RETEST`.
2. **`MSS_TIMEOUT`:** В состоянии `SWEEP_DETECTED` счётчик `bars_since_sweep > mss_timeout_bars`.
3. **`NO_VALID_ZONE`:** В состоянии `MSS_CONFIRMED` (на свече `bars_since_mss == 1`) не найдена валидная и неперекрытая зона входа согласно `entry_zone_type`.
4. **`ZONE_MITIGATED_THROUGH`:** В состоянии `WAITING_RETEST` зона входа пробита телом свечи насквозь (`close <= zone_bottom` для LONG; `close >= zone_top` для SHORT).
5. **`RETEST_TIMEOUT`:** В состоянии `WAITING_RETEST` счётчик `bars_since_mss > retest_timeout_bars`.
6. **`INSUFFICIENT_RR`:** В момент ретеста отсутствует подходящий структурный уровень `structural_tp1` на `H4` или расстояние до него даёт `RR < min_rr`.

---

## 5. Параметры конфигурации

| Параметр | Описание | Тип | По умолчанию |
|----------|----------|-----|--------------|
| `swing_strength_htf` | Кол-во свечей слева/справа для свинга на H4 | `int` | `3` |
| `swing_strength_ltf` | Кол-во свечей слева/справа для свинга на M15 | `int` | `3` |
| `structure_lookback_swings` | Кол-во последних пар свингов H4 для оценки тренда | `int` | `2` |
| `min_range_width_atr` | Мин. ширина диапазона H4 в единицах ATR(14, H4) для торговли в RANGE | `float` | `1.0` |
| `sweep_max_bars` | Макс. доп. свечей (`reclaim_candles <= sweep_max_bars`) для возврата за уровень | `int` | `2` |
| `mss_timeout_bars` | Макс. свечей M15 от свипа до MSS | `int` | `12` |
| `retest_timeout_bars` | Макс. свечей M15 от MSS до ретеста зоны | `int` | `24` |
| `fvg_min_size_atr` | Мин. размер FVG в единицах ATR(14, M15) | `float` | `0.3` |
| `fvg_selection` | Выбор при нескольких FVG: `"last"` / `"first"` / `"merge"` | `string` | `"last"` |
| `entry_zone_type` | `"FVG"` / `"OB"` / `"FVG_OR_OB"` | `string` | `"FVG_OR_OB"` |
| `sweep_sl_buffer_atr_mult` | Множитель ATR для буфера стопа за свип | `float` | `0.5` |
| `min_sl_distance_pct` | Мин. расстояние от входа до стопа (доля цены, 0.002 = 0.2%) | `float` | `0.002` |
| `min_rr` | Минимальное соотношение Risk/Reward до структурного TP1 | `float` | `2.0` |
| `max_rr_cap` | Максимальный каппинг TP1 в единицах R (согласовано с H-024) | `float` | `2.5` |
| `atr_period` | Период расчёта ATR (метод Уайлдера / RMA) | `int` | `14` |

---

## 6. Требования к реализации (для кодогенератора)

1. **Никакой перерисовки:** все свинги, MSS и FVG подтверждаются только по закрытию свечи. Бот не использует данные будущих свечей. Вход всегда фиксируется по `close` свечи ретеста.
2. **Состояние сценария:** бот хранит конечный автомат: `IDLE → SWEEP_DETECTED → MSS_CONFIRMED → WAITING_RETEST → SIGNAL_READY → INVALIDATED`. Переходы — строго по шагам раздела 3.
3. **Один активный сценарий на инструмент:** новый свип не начинает новый сценарий, пока текущий не перейдёт в `INVALIDATED` или `SIGNAL_READY` (исключение — мутация `Double Sweep` внутри активного состояния `SWEEP_DETECTED`).
4. **Логирование:** каждый переход состояния логируется с таймстампом, ценой и причиной.
5. **Модульность:** определения (раздел 2) реализуются как отдельные чистые функции (`detect_swing`, `detect_sweep`, `detect_mss`, `detect_fvg`, `detect_ob`, `check_retest`), чтобы их можно было тестировать изолированно в unit-тестах.
6. **Без индикаторов тренда:** EMA, MA, ADX и т.п. НЕ используются. Тренд определяется только структурой свингов (п. 2.2).

---

## 7. Вне области спецификации

Следующее НЕ входит в данный документ и реализуется отдельно:
- Расчёт размера позиции и риск-менеджмент.
- Управление плечом и маржой.
- Проверка цены ликвидации.
- Подключение к API биржи и исполнение ордеров.
- Бэктестинг и оптимизация параметров.

---

## 8. Тест-кейсы (обязательны к проверке unit-тестами)

1. **Uptrend + sweep + MSS + FVG retest → LONG-сигнал.** Стоп ниже `sweep_extreme` с ATR-буфером (и не ближе `min_sl_distance_pct`), `TP1` ограничен `max_rr_cap`.
2. **Downtrend + sweep + MSS + FVG retest → SHORT-сигнал.**
3. **RANGE (ширина >= `min_range_width_atr * ATR`), цена в нижней половине (`sweep_extreme <= range_eq`), sweep вниз, MSS вверх → LONG-сигнал** (не блокируется состоянием `RANGE`).
4. **UPTREND, цена закрылась ниже последнего свинг-лоу H4 → состояние переходит в RANGE**, лонги в нижней половине диапазона не блокируются.
5. **Свип есть, MSS не произошёл за `mss_timeout_bars` → сценарий `INVALIDATED` (`MSS_TIMEOUT`)**, сигнала нет.
6. **MSS есть, зона зафиксирована, ретеста нет за `retest_timeout_bars` → сценарий `INVALIDATED` (`RETEST_TIMEOUT`).**
7. **FVG меньше `fvg_min_size_atr * ATR` → сценарий аннулируется** (при `"FVG"`) или автоматический переход на расчёт по `Order Block` (при `"FVG_OR_OB"`).
8. **Double sweep:** второй прокол глубже первого до наступления MSS (при `close > old_sweep_extreme` для LONG) → `sweep_extreme` обновляется на более глубокий, таймер `bars_since_sweep` сбрасывается в `0`.
9. **Фиксация зоны строго на свече `MSS + 1` (`bars_since_mss == 1`):** свеча MSS является центральной свечой FVG → бот переходит в `MSS_CONFIRMED`, а на следующей свече фиксирует валидный FVG и переходит в `WAITING_RETEST`.
10. **Инвалидация пробоем зоны на ретесте:** свеча ретеста касается зоны, но закрывается телом ниже `zone_bottom` (для LONG) → сценарий переходит в `INVALIDATED` (`ZONE_MITIGATED_THROUGH`), сигнал не выдаётся.