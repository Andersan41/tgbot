# BOT_AUDIT_REPORT — Полный технический и алгоритмический аудит

**Дата аудита:** 2026-10-18
**Рабочая ветка:** `tgbot-claude` (HEAD `7d2cc53`, есть незакоммиченные изменения в 22 файлах)
**Ветка `feat/htf-bias-v2-premium-discount`:** её tip — `e6e311a`, merge-base с `tgbot-claude` = `e6e311a`,
т.е. ветка **полностью влита** в текущую (уникальных коммитов нет, `tgbot-claude..feat/…` пуст).
Весь код HTF Bias V2 + Premium/Discount присутствует в рабочем дереве и проанализирован ниже.
**Тесты:** `python -m pytest -q` → **1098 passed, 0 failed (31.4 s)**.
**Секреты:** токены/ключи не воспроизводятся, маскируются `***`.

---

## 1. Архитектура и карта проекта

### 1.1 Стек технологий

| Слой | Технология |
|---|---|
| Язык / async | Python 3.12, `asyncio` (+ `WindowsSelectorEventLoopPolicy` на win32) |
| Telegram | **python-telegram-bot v20.7** (`Application` + `HTTPXRequest(pool=32)`), polling; отдельный второй `telegram.Bot` в `bot/notifier.py` |
| Биржа | **ccxt в СИНХРОННОМ режиме** (`import ccxt as ccxt_sync`), всё через `run_in_executor`; глобальный `asyncio.Semaphore(1)` + ccxt `enableRateLimit` (`data/exchange_client.py:10,76,115`) |
| Планировщик | **APScheduler `AsyncIOScheduler`**, cron, UTC (`scheduler/tasks.py:16`) |
| Web-дашборд | **aiohttp** (`AppRunner` + WS `/ws`), порт 3001 (`web/server.py:636-657`) |
| БД | **SQLite** через SQLAlchemy async (`sqlite+aiosqlite`), `data/signals.db` (`storage/database.py`) |
| Индикаторы | **pandas-ta** (`indicators/engine.py:8`) |
| Логи | **loguru** (`config/logger.py`), 3 sink'а: stdout, `logs/bot.log` (10MB/14д), `logs/logs.txt` (только `BLOCKED`/`signal_block`) |
| Метрики | Prometheus (opt-in, `METRICS_ENABLED`) |

### 1.2 Дерево ключевых модулей

```
main.py                      Точка входа: lock-файл, DB init, ccxt connect, PTB app, scheduler, outcome-tracker loop
config/
  settings.py                ~1126 строк, синглтон config, все дефолты + hot-reload + DB-оверрайды
  logger.py                  loguru setup + ERROR→Telegram sink
data/
  exchange_client.py         ccxt sync в executor, fetch_ohlcv (drop_last), ticker, filter_available_symbols
scheduler/
  scanner.py                 ★ ЯДРО: scan_symbol_v2 — вся воронка из ~26 гейтов (1285 строк)
  tasks.py                   cron-джобы: scan (2,17,32,47), daily_report 00:05, history */15m, cache */6h
  outcome_tracker.py         жизненный цикл исхода: TP1-партиал → breakeven → HIT_TP/HIT_SL/EXPIRED
  outcome_window.py          интрабарная модель first_touch по 1m-свечам (SL побеждает при равенстве)
  circuit_breaker.py         3 подряд HIT_SL → пауза 30 мин (in-memory)
strategy/
  pattern_engine.py          ★ ICT-сетапы: reversal / continuation / poi_entry + quality 0-100
  trade_engine.py            ★ build_trade_plan(): Entry/SL/TP/RR
  trade_plan.py              dataclass TradePlan + формула скоринга целей
  signal_evaluator.py        estimate_p_tp(), cooldown, dedup, symbol_overrides, htf_opposition
  invalidation.py            приоритетная цепочка SL-уровней
  signal_engine.py           SignalResult, format_message (HTML), compute_tp1, legacy _calculate_sl_tp
  levels.py                  swing levels / clustering / S-R
market_structure/
  htf_bias_v2.py             ★ W1+D1+H4 majority vote (EMA21/55)
  htf_bias.py                legacy v1: priority ladder D1→H4 (structure > EMA slope)
  premium_discount.py        fib-зоны 0.3/0.7 + множитель качества входа
  structure.py               ★ swing/BOS/CHoCH/MSS, MTF alignment, HTF scores (731 строка)
  tp_path.py, distance_filter.py   — в проде НЕ вызываются (только тесты)
liquidity/
  sweep.py, order_blocks.py, fvg.py, pool.py, equal_levels.py, external.py,
  candle_quality.py, ob_state.py  детекторы ликвидности и OB/FVG состояний
risk/
  engine.py                  ★ Layer 4: hard gates + Kelly sizing
  market_regime.py           compression/range/expansion/trend
  dynamic_risk.py, no_trade_zones.py, volatility_regime.py — legacy, не в v2-пути
context/
  fetcher.py                 F&G, CoinGecko, funding, OI, L/S, CryptoPanic, RSS (aiohttp + ccxt executor)
  scorer.py                  ContextScore [-1,1] + verdict CONFIRMED/WEAK/CONFLICTED/BLOCKED
  analyzer.py                ContextSnapshot, gather 6-8 fetch'ей
monitoring/
  gate_taxonomy.py           каталог имён гейтов LIVE_GATES/MARKER_GATES/BACKTEST_STEPS
  metrics.py                 Prometheus
storage/
  database.py                схема (signals, signal_outcomes, bot_settings, decision_traces…) + атомарный admission
  trace.py                   DecisionTraceBuilder (gate_path JSON)
scoring/confidence_v2.py     весовой confidence-engine — в live v2-пайплайне НЕ подключён
web/, bot/, analytics/, backtest/, scripts/, tests/   — дашборд, команды, отчёты, бэктесты, 1098 тестов
```

### 1.3 Pipeline (поток данных)

```
[APScheduler cron :02 :17 :32 :47 UTC]
   └─ tasks._scan_job → scanner.run_scan_cycle(dual_notify, blocked_callback)
        ├─ circuit_breaker.check_recent_losses()  → при 3×HIT_SL цикл ПРОПУСКАЕТСЯ
        ├─ symbols = get_active_symbols() (env + DB) − disabled_symbols − delisted
        ├─ asyncio.gather( 34 символа × 2 TF = 68 задач )
        │     └─ semaphore(10) → scan_symbol_v2(symbol, tf)
        │           Phase 0: cooldown → portfolio_risk(under asyncio.Lock)
        │                    → OHLCV+индикаторы → regime → compression_regime
        │           Phase 1: early HTF fetch (1d,4h) → structure/sweeps/OBs/FVGs
        │                    → pattern_engine.detect()  [reversal → continuation → poi_entry]
        │           Phase 1.3-1.5: direction/symbol/confluence/sweep/mss/bos/poi гейты
        │                    → trade_engine.build_trade_plan() → live-ticker rebuild
        │                    → direction_check → symbol_overrides → entry_zone → smt (record-only)
        │           Phase 1.45: HTF Bias V2 (W1,D1,H4,H1 fetch) → hard block/penalty
        │                    → Premium/Discount (только если PREMIUM_DISCOUNT=true)
        │           Phase 2 analytics: MTF alignment, Context (wait_for 10s), estimate_p_tp
        │           Phase 4: portfolio_risk_recheck → risk_engine.evaluate (Kelly)
        │           Phase 6: dedup_block_window
        │           Phase 7: db.save_signal_with_risk()  ← АТОМАРНАЯ транзакция admission
        │           Phase 8: notify_callback → dual_notify
        │                    = Telegram send_signal + WS broadcast (gather, return_exceptions)
        └─ [FUNNEL SUMMARY] aggregated per cycle

[каждые 300 с]  outcome_tracker_loop → по 1m-окнам проверяет OPEN-исходы
                → record_partial(TP1, SL→entry) / HIT_TP / HIT_BE / HIT_SL / EXPIRED → Telegram-уведомление

[*/15 min]      update_history_job → инкремент 15m OHLCV-кэша (последовательный цикл по символам)
[*/6 h]         update_ohlcv_cache → полный офлайн-синк
[00:05]         daily_report → HTML-сводка в канал
[10:00–∞]       outcome tracker + web-server + PTB polling работают параллельно в одном event loop
```

Асинхронность: весь I/O биржи сериализован глобальным `Semaphore(1)` (ccxt не thread-safe),
`gather` параллелит только CPU-часть (pandas). Retry/backoff спит **внутри executor-потока**.

---

## 2. Торговая стратегия и математическая логика (ядро)

### 2.1 HTF Bias V2 (`market_structure/htf_bias_v2.py`)

**Вот какие ТФ участвуют:** в голосовании участвуют **W1, D1, H4**; **H1 измеряется, но в голос не идёт**
(`htf_bias_v2.py:99-104`). Заголовок в `scanner.py:740` «W1 → D1 → H4 → H1» — H1 там только для
классификации зоны/дисплея.

**Per-TF bias — чистое выравнивание EMA21/EMA55** (`htf_bias_v2.py:58-75`):

```python
if df is None or len(df) < 55:            return 'unknown', 0.0
ema21 = df['close'].ewm(span=21).mean().iloc[-1]
ema55 = df['close'].ewm(span=55).mean().iloc[-1]
price = df['close'].iloc[-1]
if   price > ema21 > ema55: direction = 'bullish'
elif price < ema21 < ema55: direction = 'bearish'
else:                      direction = 'neutral'
confidence = min(abs(ema21 - ema55) / price * 100 * 10, 100)   # спред EMA в % ×10, cap 100
# structure boost (×1.2) при совпадающем BOS — влияет ТОЛЬКО на confidence (он и так мёртвый)
```

**Мажоритарное голосование** (`:106-142`), `unknown` исключается из подсчёта:

| Условие | Результат | Strength |
|---|---|---|
| нет известных bias | neutral | NEUTRAL |
| `bullish_count >= 3` / `bearish_count >= 3` | bullish/bearish | **STRONG** |
| `count >= 2` | majority | MODERATE |
| парные ветки (w1==d1, w1==h4, d1==h4) | пара | WEAK |
| иначе | neutral | NEUTRAL |

**Override'ы (`:144-157`) не меняют направление, только strength:**
- `W1 != direction` при `D1 == H4 == direction` → strength = MODERATE, reason `bullish_override_w1_bearish`;
- `H4 != direction` при `W1 == D1 == direction` → MODERATE, reason `pullback_*_vs_htf_*` (детект pullback'а).

**Важно:** per-TF `confidence` вычисляется (`:101-104`), но **нигде не используется** — в итоговый
`direction`/`strength` он не входит (мертвый код).

**Гейт в сканере** (`scheduler/scanner.py:739-808`) — блокировка живёт не в htf_bias_v2, а здесь:

```python
if _bias_enum != HTFBias.NEUTRAL:
    if setup.setup_type == "continuation" and setup_bias != _bias_enum:
        if config.htf_hard_gate:                       # default True (settings.py:714)
            reason = f"HTF bias gate: continuation {setup.direction} vs HTF {htf_bias_str}"
            return None                                 # ЖЁСТКИЙ БЛОК
        _htf_bias_penalty = 0.85                        # иначе штраф в P(TP)
    elif setup.setup_type == "reversal" and setup_bias != _bias_enum:
        _htf_bias_penalty = 0.85                        # reversal НИКОГДА не блокируется
else:
    ... "HTF neutral — no bias applied"                 # PASS
```

**HTF Bias V1** (`htf_bias.py`) — другая архитектура: приоритетная лестница
`1D-структура (bos_age<20) → 1D EMA → 4H структура (age<12) → 4H EMA → NEUTRAL`,
EMA-правило дополнительно требует **склона EMA21 ≥ ±0.05% за 5 баров** (`htf_bias.py:82-100`).
V1 используется только при `HTF_BIAS_V2=false` (у нас `true`).

### 2.2 Premium / Discount (`market_structure/premium_discount.py`)

Свинг-границы **не считаются внутри модуля** — их передаёт сканер (`scanner.py:876-892`):

```python
if structure and structure.recent_highs and structure.recent_lows:
    _swing_high = max(structure.recent_highs)   # последние ≤15 подтверждённых swing highs
    _swing_low  = min(structure.recent_lows)
if _swing_high is None or _swing_low is None or _swing_high <= _swing_low:
    _swing_high = float(df['high'].tail(min(50,len(df))).max())   # фолбэк: 50-барный экстремум
    _swing_low  = float(df['low'].tail(min(50,len(df))).min())
```

Обнаружение свингов — фрактал с окном 5 (`structure.py:185-227`): бар `i` — swing high, если
`high[i] == max(high[i-5 : i+6])`; цикл идёт `range(5, len(data)-5)`, т.е. **последние 5 баров не могут
быть свингом** (лаг подтверждения, без репейнта).

**Equilibrium и границы зон** (`premium_discount.py:46-82`):

```python
range_size = swing_high - swing_low
if range_size <= 0:  return ZoneResult(EQUILIBRIUM, ..., fib_level=0.5)   # защита от деления на 0
fib_level = (price - swing_low) / range_size        # price = close[-1]
if   fib_level <= 0.30: zone = DISCOUNT
elif fib_level >= 0.70: zone = PREMIUM
else:                   zone = EQUILIBRIUM          # открытая полоса (0.3, 0.7)
```

Границы **0.30 / 0.70, а не каноничные ICT 0.25 / 0.75**. Equilibrium = open band `(0.3, 0.7)`.
`htf_bias` — параметр в сигнатуре `classify_zone` (`:34`), но **в теле не используется**.

**Влияние на направление — это НЕ гейт, а мягкий множитель** (`:85-109`, `get_entry_zone_quality`):

| bias \ зона | DISCOUNT | PREMIUM | EQUILIBRIUM |
|---|---|---|---|
| bullish | **1.3** (reversal) / **1.1** (continuation) | **0.6** | 1.0 |
| bearish | **0.6** | **1.3** / **1.1** | 1.0 |

Т.е. BUY в Premium штрафуется ×0.6, SELL в Discount — тоже ×0.6; BUY в Discount при bullish bias
бонусируется ×1.3. Однако:

- `config.premium_discount = False` по умолчанию (`settings.py:722`) — **зоны выключены**
  (A/B: PF 1.28 → 0.91);
- даже при `true` множитель в живом пайплайне **только сохраняется в сигнал** (`scanner.py:1052`,
  `signal_engine.py:206-208`) и **не передаётся в `estimate_p_tp`** (`scanner.py:952-958`) — т.е. в live
  это дисплей-only; в бэктест-скрипте `scripts/ab_test_htf_v2.py:493-497` он **применяется к P(TP)**
  → **расхождение live/backtest**.

Есть вторая, параллельная реализация — `structure.calc_premium_discount_score` (`:676-731`), которая
работает по `tail(200)` диапазону без свингов и с полосами 0.3/0.4/0.6/0.7; используется только в
backtest/analytics.

### 2.3 Поиск сетапов: Pattern Engine (`strategy/pattern_engine.py`)

Три пути, проверяются **по порядку, берётся первый успешный** (`detect()`, `:168-297`):

**A. REVERSAL** — триггер = *sweep*, подтверждение = *MSS (strong CHoCH)* (`_try_reversal`, `:299-424`):
1. `structure.last_mss` должен существовать → иначе `"reversal: no MSS (strong CHoCH)"`;
2. каузальный sweep: `select_causal_sweep` (`structure.py:122-132`) — **тот же тип** что и CHoCH,
   строго до него, `0 < Δindex <= 5` баров, reclaim уже завершён, выбирается самый поздний;
3. каузальность: `mss.candle_index <= sweep.candle_index` → иначе `"MSS before sweep (causality violated)"`;
4. направление: MSS bullish→buy / bearish→sell; тип sweep обязан совпадать (`sweep type 'X' != 'bullish' for buy`).

**MSS-классификация** (`structure.py:135-182`):
```python
causality = exp(-0.693 * bars_since_sweep / 3.0)          # полураспад 3 бара
displacement_atr = max(|close-open| over [sweep.idx, choch.idx]) / ATR
if displacement_atr >= 1.0 and reclaim_bars <= 2: strength = "mss"          # ← настоящий MSS
elif displacement_atr >= 0.5: strength = "normal"; mss_score *= 0.6
else:                         strength = "weak"
```

**B. CONTINUATION** — триггер = *BOS* + тренд (`_try_continuation`, `:426-539`):
- `trend == "ranging"` → отказ; `structure.last_bos` обязателен;
- выравнивание: `(buy & bullish) or (sell & bearish)`, иначе `"continuation: BOS {bos_type} vs trend {trend}"`;
- контр-тренд sweep **опционален** (soft), с каузальностью `0 < bars_between <= max_sweep_age_bars = 40`.

**C. POI ENTRY** — цена возле OB/FVG, выровненного с трендом (`_try_poi_entry`, `:541-620`),
только если A и B не сработали и `poi_entry_enabled=True`:
- OB: `is_valid` + направление + `|price - ob.midpoint|/price*100 <= ob_proximity_pct (2.0%)`,
  асимметрия: для buy пропускается если `price > ob.midpoint * 1.01`, для sell если `price < midpoint * 0.99`;
- FVG: `is_active` + направление + возраст `len(df)-1-f.index <= max_fvg_age_candles (4)` + proximity 2.0%.

**Детекторы:**
- **Sweep** (`liquidity/sweep.py:113-168`): bearish — `high[i] > swing_high` **и** `close[i+1] < swing_high`
  (нужна подтверждающая свеча); validity: `volume_ratio >= 1.8` И `reclaim_candles <= 2`
  (`settings.py:274,276`); `volume_ratio = vol[i] / SMA20(vol)[i]`, при `avg==0 → 1.0`.
- **Order Block** (`liquidity/order_blocks.py:121-160`): медвежья свеча, за которой
  `(close[i+1]-low[i])/low[i]*100 >= 2.5%` (displacement_pct), + `require_bos=True` (BOS ищется
  **вперёд до 20 баров**), validity: `has_bos && disp_atr >= 1.5 && volume_ratio >= 1.8`,
  возраст ≤ 35 баров.
- **FVG** (`liquidity/fvg.py:73-93`): 3-свечный гэп, `low3 > high1` (bullish), размер
  `(low3-high1)/high1*100 >= 0.4%`; fill = любой бар после 3-го, касающийся зоны **wick'ом**.
- **Displacement-свеча** (`candle_quality.py:104`): `body > ATR * 1.5`; «слабая» если `body/range < 0.6`
  или противоположный фитиль `> 0.3`.

**Quality scoring 0-100** (`_compute_quality_scores`, `:1034-1083`):
```
reversal:     MSS 0.40 + sweep 0.25 + displacement min(disp_atr/2,1)×100 0.15
continuation: BOS 0.50 (+ sweep, если есть)
entry zone:   OB/FVG 0.15
overall = Σ(score_i × w_i) / Σw
setup_confidence = min(всех confidence компонент)        # MIN, не среднее
```
Подкомпоненты: sweep — `min(wbr/4,1)×25 + min(max(vol-1,0)/3,1)×25 + reclaim-лестница(≤1→25…>5→0) + min(disp/2,1)×15 + delta 10`;
BOS — displacement `min(disp_ratio/2,1)×30 + swing count×25 + trend 25 + alignment 20`;
OB — состояние 40/25/10 + disp 25 + volume 20 + BOS 15. **FVG-скор максимум = 90, никогда не 100.**

`entry_armed` (`:1168-1191`) — «мягкий»: `|price - ob/fvg_midpoint| <= 2.0%`, логируется, но
**засчитывается как компонент** `EntryArmed` в `components_count` → попадает в `estimate_p_tp`.

Отказы всех трёх путей склеиваются: `"; ".join(reasons)` (`:240-245`) — ровно то, что видно в логах
(`reversal: no MSS (strong CHoCH); continuation: BOS bullish vs trend bearish; poi_entry: no aligned OB/FVG`).

### 2.4 Расчёт параметров сделки (`strategy/trade_engine.py`, `invalidation.py`, `trade_plan.py`)

**Entry** (`:57-85`):
```python
entry = entry_override if >0 else ind.close                 # live rebuild подставляет цену тикера
atr   = ind.atr if >0 else entry * 2.0/100                  # ATR_FALLBACK_PCT = 2.0
# limit-режим: первый активный FVG направления с медианой в 5.0% → entry = (top+bottom)/2
entry_zone = (entry - atr*0.3, entry + atr*0.3)
```

**SL — приоритетная цепочка инвалидации** (`invalidation.py:34-123`), дистанции сверяются с `max_dist = atr*3.0`:
1. `sweep_extreme` — ближайший валидный sweep за entry (`dist >= 0.5%`), причина
   «sweep low — if price breaks here, liquidity was NOT swept»;
2. `ob_boundary` — ближайший OB low;
3. `swing_point` — ближайший фрактальный swing low;
4. `structure_break` — уровень последнего BOS;
5. фолбэк `entry - atr*1.5` (если `atr == 0` → план невалиден).

```python
sl_buffer = atr * 0.15
sl = level - sl_buffer                      # BUY (SELL: +)
# wick-safety против close[-1]: если SL оказался внутри свечи → sl = candle_low - (0.01% + tick + 0.05*atr)
if final_sl_distance > atr * 3.0 (MAX_SL_ATR):  plan.is_valid = False
   reason = "final SL distance {d} exceeds MAX_SL_ATR=3.0 ({cap})"
```
SL **никогда не поджимается** внутрь к лимиту — только отклоняется целиком (`trade_engine.py:213-232`).
Это даёт массовые отказы в логах (см. §4).

**TP** (`_find_targets`, `:328-442`):
```python
type_bonus  = {old_high/old_low: 2.0, equal_high/low: 1.8, ob: 1.5, fvg: 1.2, swept_*: 0.5}
min_distance = atr * 0.5
rr_denominator = max(|entry - invalidation|, atr * 0.5)      # защита от /0
max_rr = MAX_TP_RR = 6.0
# кандидат отбрасывается, если dist < 0.5*atr, rr > 6.0, или путь перекрыт встречным OB/FVG (strength>0.5)
score = strength * rr_factor * path_factor
rr_factor   = min(1.0, ln(1+rr) / ln(6))                     # trade_plan.py:39
path_factor = 1.0 if path_clear else 0.5
# фолбэк: tp = entry ± atr * 3.0 (ATR_MULTIPLIER_TP), strength 0.3
best = max(targets, key=score); rr = |tp-entry| / |entry-sl|
if rr > 6.0:  tp обрезается до 6R
if rr < MIN_RR (1.5 в коде, 2.0 в .env): rejection-строка, НО is_valid остаётся True
   → фактический мин-RR применяет Risk Engine
```

**⚠ Расхождение документации:** `AGENTS.md` утверждает `min(1.0, (rr/3.0)^0.6)` (RR=3→0.72, RR=5→0.86),
фактический код — **логарифмическая формула** `ln(1+rr)/ln6` (RR=3→0.77, RR=5→1.0). Док-строка в
`trade_plan.py:33-35` описывает код верно; AGENTS.md устарел.

**TP1/TP2 (новое, в незакоммиченных изменениях):**
```python
# strategy/signal_engine.py:25-36
tp1 = entry + (tp - entry) * clamp(PARTIAL_TP_LEVEL=0.5, 0.05, 0.95)   # 50% пути
share = PARTIAL_TP_SHARE = 0.5
# outcome_tracker: до TP1 — барьеры (SL, TP1); после частичного исполнения — SL = entry (breakeven), цель TP2
```

### 2.5 Risk Engine (`risk/engine.py`) — Layer 4

**Hard gates** (`evaluate`, `:81-265`, в порядке):
1. NaN/inf-проверки; `p_tp, confidence ∈ [0,1]`;
2. `active_count >= max_active_signals`;
3. `entry/sl/tp <= 0` → «invalid price data»;
4. геометрия: BUY `sl < entry < tp`, SELL `tp < entry < sl`;
5. `risk_dist <= 0` → «zero risk distance»;
6. **минимальный R:R**: `rr = |tp-entry|/|entry-sl| < min_rr_ratio` → блок (в `.env` = **2.0**, в коде 1.5);
7. Kelly ≤ 0 или `confidence <= 0` → блок;
8. `round(total_risk_pct + risk_pct, 10) > max_portfolio_risk_pct` → блок.

**Мягкие (log-only) проверки SL** (`:178-188`): `sl% < 0.4`, `sl% > 1.5` (не-структурный источник),
`sl% < 1.5×ATR%` — логируются, **не блокируют**. Жёсткий контроль даёт только `MAX_SL_ATR` в trade engine.

**Kelly-sizing** (`:194-242`):
```python
p, q, b = p_tp, 1 - p_tp, rr_ratio
kelly = (p*b - q) / b                    # классический f
if kelly <= 0: REJECT "non-positive Kelly allocation"
kelly = min(kelly, 0.20)                 # half-Kelly cap
kelly *= confidence                      # f·p haircut (confidence ≡ p_tp)
risk_pct = min(kelly * 100, base_risk_pct=0.6)

vol_adj = 0.5 if atr_pct > 4.0 else 0.75 if atr_pct > 2.5 else 1.0
mss_adj = clamp(0.8 + (mss_quality/100)*0.3, 0.8, 1.1)
risk_pct *= vol_adj * mss_adj
risk_pct *= 1.1  if sl_distance_pct < 1.0        # tight-SL bonus
risk_pct *= 0.8  if sl_distance_pct > 3.0        # wide-SL penalty
risk_pct = round(max(0.1, min(risk_pct, 0.6, 2.0)), 4)      # итоговый кламп к base/max
```
Бонусы качества могут поднять размер **только до `base_risk_pct` (0.6%)**, но не выше — 16 слотов ×
0.6% ≈ 9.6% ≈ бюджет `MAX_PORTFOLIO_RISK_PCT=10%`.

**Фактически действующие параметры из `.env`** (непрозрачные значения; секреты маскированы):

| Параметр | `.env` (prod) | Дефолт кода / AGENTS.md |
|---|---|---|
| `SYMBOLS` | 34 пары (BTC…POL) | 3 (BTC,ETH,SOL) |
| `PRIMARY_TIMEFRAMES` | `1h,4h` | `1h,4h` |
| `MIN_RR_THRESHOLD` | **2.0** | 1.5 |
| `MAX_ACTIVE_SIGNALS` | **16** | 5 |
| `MAX_ACTIVE_SIGNALS_PER_SYMBOL` | 1 | 1 |
| `MAX_PORTFOLIO_RISK_PCT` | **10.0** | 3.0 |
| `SIGNAL_COOLDOWN_MINUTES` | **60** | 45 |
| `SIGNAL_COOLDOWN_TF_MULTIPLIER` | **1.0** | 2.0 |
| `MAX_SL_ATR` | 3.0 | 3.0 |
| `RISK_ENGINE_BASE_RISK_PCT` | 0.6 | 0.6 |
| `TELEGRAM_BOT_TOKEN` | `***` | — |
| `TELEGRAM_CHANNEL_ID` | `***` | — |

→ эффективный кулдаун: 1h = `max(60, 60×1.0) = 60 мин`, 4h = `max(60, 240×1.0) = 240 мин`
(в логах подтверждается `cooldown: BLOCKED (required 240m)`).

---

## 3. Система фильтрации и отсева (воронка)

### 3.1 Пре-фильтры уровня сканера — **их фактически НЕТ**

`run_scan_cycle` (`scanner.py:1253-1262`) делает ровно три вещи:
1. `get_active_symbols()` — env `SYMBOLS` + динамические символы из DB;
2. минус `disabled_symbols` из DB (черный список `/disablesymbol`);
3. `exchange_client.filter_available_symbols()` — делистинг (fail-open, если markets не загружены).

**Проверено чтением `config/settings.py` целиком: полей `min_daily_volume` и `max_spread` не существует.**
Фильтра по минимальному суточному объёму, спреду или волатильности на уровне отбора тикеров — нет.
`SWEEP_MIN_VOLUME_RATIO=1.8` / `OB_MIN_VOLUME_RATIO=1.8` — это пороги *качества паттерна* внутри
детекторов ликвидности, а не пре-фильтры рынка. Спред вообще нигде не гейтится (только пишется в
execution snapshot). Единственный «чёрный список направлений» — `BLOCKED_SYMBOL_DIRECTIONS`
(дефолт `{"WIF/USDT": "buy"}`).

### 3.2 Порядок гейтов (по `monitoring/gate_taxonomy.py:34-60` и коду)

| # | Gate | Фаза | Условие блокировки |
|---|---|---|---|
| 1 | `cooldown` | 0.1 | `now - last_cooldown < max(base, tf_min × mult)` |
| 2 | `portfolio_risk` | 0.2 | per-symbol ≥1 **или** global ≥16 **или** risk-sum ≥10% (под `asyncio.Lock`) |
| 3 | `indicators` | 0.3 | OHLCV/индикаторы недоступны |
| 4 | `compression_regime` | 0.4 | ATR-percentile < 20 **или** range+ADX≥26+диапазон 20 баров <1.5%+цена в 0.3% от середины |
| 5 | `pattern_engine` | 1 | `setup.detected == False` (все причины склеены) |
| 6 | `direction_filter` | 1.35 | `BLOCK_ALL_SELL` (default false) |
| 7 | `symbol_filter` | 1.35 | `BLOCKED_SYMBOL_DIRECTIONS` |
| 8 | `confluence_mode` | 1.35 | только при `STRATEGY_MODE=confluence` |
| 9 | `sweep_required` | 1.4 | reversal без sweep |
| 10-13 | `displacement_gate`(PASS-only), `mss_gate`, `bos_gate`, `sweep_continuation` | 1.4 | reversal без MSS / continuation без BOS |
| 14 | `poi_gate` | 1.4 | poi_entry без OB и FVG |
| 15 | `sl_tp` | 1.5 | `build_trade_plan()` невалиден |
| 16 | `sl_tp_rebuild` | 1.51 | пересбор под live-цену дала невалидный план |
| 17 | `direction_check` | 1.51 | BUY entry > live×1.001 / SELL entry < live×0.999 |
| 18 | `symbol_overrides` | 1.46 | `max_sl_pct`, `adx_min`, `max_atr_pct`, `min_quality`, `block_setup_types` |
| 19 | `entry_zone` | 1.5 | только при `REQUIRE_ENTRY_ZONE=true` (default false); иначе PASS-маркер `entry_armed` |
| 20 | `smt_divergence` | 1.44 | **record-only, никогда не блокирует** |
| 21 | `htf_bias` | 1.45 | continuation против не-neutral HTF при `HTF_HARD_GATE=true` |
| — | premium/discount | 1.45 | **не гейт** (и выключен `PREMIUM_DISCOUNT=false`) |
| 22 | `portfolio_risk_recheck` | 4 | повторный снапшот лимитов (без лока) |
| 23 | `risk_engine` | 4 | Kelly ≤0, R:R < 2.0, геометрия, бюджет |
| 24 | `dedup` | 6 | то же направление внутри cooldown; противоположное — внутри `cooldown/2` |
| 25 | `portfolio_admission` | 7 | `db.save_signal_with_risk()` вернул reason (атомарный SQL) |
| 26 | notify | 8 | `notify_callback` (Telegram + WS) |

### 3.3 Что блокирует слабый сигнал (сводка условий)

- **Конфликт с HTF Bias** → `HTF bias gate: continuation buy vs HTF bearish` (hard), reversal — только ×0.85 в P(TP).
- **Невыгодная зона** → де-факто **не блокируется** (множитель 0.6 выключен и в live не применяется).
- **Плохой R:R** → risk engine, `rr < 2.0` (в проде) → `Risk hard gate: RR=x < 2.0 (BLOCKED)`.
- **Слишком длинный SL** → `MAX_SL_ATR=3.0` (частая причина, см. §4).
- **Лимиты портфеля** → `max active signals (16/16)`, `max active signals for X (1/1)`.
- **Кулдаун/dedup** → `required 240m` / `dedup`.
- **Пер-символьные оверрайды** → `symbol SL 4.0% > 3.0%`.
- ATR/RSI/Volume как отдельных гейтов в v2-пути **нет**; объём влияет только через инвалидность
  sweep/OB (`volume_ratio ≥ 1.8`) и regime (compression).

### 3.4 Система скоринга

**а) `estimate_p_tp` (`strategy/signal_evaluator.py:108-144`) — точная формула:**
```python
p_tp = 0.45
if components >= 4: p_tp += 0.15
elif components >= 3: p_tp += 0.08
p_tp += clamp(context_score * 0.1, -0.10, +0.10)          # ContextScore [-1,1]
if HTF-bias совпал с направлением:      p_tp += 0.05
if mtf_aligned:                          p_tp += 0.03
if setup.mss_score > 70:                 p_tp += 0.05
p_tp *= htf_penalty                      # 0.85 при не-хард-гейте
p_tp = clamp(p_tp, 0.15, 0.85)
confidence = min(0.85, p_tp)             # confidence ≡ p_tp
```
Максимум теоретически `0.45+0.15+0.10+0.05+0.03+0.05 = 0.83`.
`components` считает `components_count` Pattern Engine, **включая `EntryArmed`/OB/FVG**.

**б) Context verdict (`context/scorer.py:178-187`):** веса F&G 0.15, Funding 0.25, L/S 0.20, OI 0.15,
News 0.05, PriceTrend 0.10; отсутствующие компоненты **перенормируются** (`sum/total_weight`);
пороги: `≥0.4 → CONFIRMED`, `≥0.05 → WEAK`, `≥-0.1 → CONFLICTED`, `<-0.1 → BLOCKED`.
В v2-сканере контекст **не блокирует** — идёт только в P(TP) (`scanner.py:934-945`).

**в) Setup quality (0-100)** — см. §2.3; в live гейты `min_overall_quality`/`min_setup_confidence`
заданы 0 (отключены), кроме пер-символьных `symbol_overrides.min_quality`.

**г) `scoring/confidence_v2.py`** (HTF 20, Structure 15, Liquidity 20, Volume 5, BTC-corr 15,
Funding 5, OI 5, RSI 5, MACD 5, ADX 5) — **в `scan_symbol_v2` не подключён**; в логах виден
заглушечный `confidence_pct = min(85.0, p_tp*100)` (`scanner.py:1056-1061`).

### 3.5 Ключевые сниппеты гейтов

```python
# HTF hard gate — scheduler/scanner.py:760-775
if setup.setup_type == "continuation" and setup_bias != _bias_enum and config.htf_hard_gate:
    reason = f"HTF bias gate: continuation {setup.direction} vs HTF {htf_bias_str}"
    _funnel.log_gate(symbol, timeframe, "htf_bias", "BLOCKED", reason); return None

# MAX_SL_ATR — strategy/trade_engine.py:213-232
if final_sl_distance > max_sl_distance or not isfinite(sl):
    plan.is_valid = False
    plan.rejection_reason = f"final SL distance {final_sl_distance} exceeds MAX_SL_ATR={max_sl_atr} ({max_sl_distance})"

# атомарный admission — storage/database.py:508-571
BEGIN IMMEDIATE → orphan_open_outcome? → symbol_limit? → active_limit? → unknown_open_risk?
                → risk_budget? → cooldown? → INSERT signal + outcome(OPEN) + upsert cooldown → COMMIT

# cooldown — strategy/signal_evaluator.py:35-42
return max(base_minutes, int(tf_minutes * multiplier))     # 60 / 1.0 → 1h=60m, 4h=240m
```

---

## 4. Анализ последних логов (Runtime Diagnostics)

*Источники: `logs/bot.log` (2.86 MB, последняя запись 2026-10-17 20:11:20), `logs/logs.txt` (только BLOCKED).*

### 4.1 Статус работы

- Последний активный цикл: **`2026-10-17 20:02:00 → 20:03:36`** (96 с), до этого `19:47:00 → 19:48:44` (104 с).
- Каждый цикл: **`Starting scan: 34 symbols → ['1h', '4h']`** = **68 пар** (`scanner.py:1264`).
- Cron: `SCAN_MINUTES = 2,17,32,47` (подтверждено `Scheduler triggered: starting scan (tfs=None)` каждые 15 мин).
- Фоновые задачи живы: `Scheduler: updating 15m OHLCV history for 34 symbols` (20:00:00),
  `Checking 14-16 open outcomes` каждые ~5 мин.
- **`2026-10-17 19:02 / 19:17 / 19:32` — три цикла пропущены из-за circuit breaker** (см. §4.3).
- 15.10–17.10 сканировались ещё `15m`-ТФ (в логах старые циклы `34 symbols → ['15m']`), сейчас только 1h/4h.

### 4.2 Статистика фильтрации

**Последние 20 `FUNNEL SUMMARY` (все `entered=68`):**

| Цикл | sent | portfolio_risk | pattern_engine | cooldown | sl_tp(+rebuild) | htf_bias | risk_engine | recheck | symbol_overrides | admission |
|---|---|---|---|---|---|---|---|---|---|---|
| 20:03 | 3 | 33 | 10 | 4 | 4+3 | 3 | 1 | 6 | 1 | 0 |
| 19:48 | 3 | 43 | 6 | 1 | 1+1 | 2 | 2 | 7 | 1 | 1 |
| 18:33 | 1 | 50 | 3 | 1 | 1+1 | 1 | 0 | 8 | 2 | 0 |
| 17:02–18:47 (7 циклов) | 0 | 65-68 | — | 1-3 | — | — | — | — | — | — |
| 06:47–12:47 (~23 цикла) | 0 | **67-68** | 0 | — | — | — | — | — | — | — |

**Агрегат блокировок за последние 8000 строк лога (все `[FUNNEL] … BLOCKED`):**

| Гейт | Кол-во | Доля |
|---|---|---|
| `portfolio_risk` | **3307** | **95.6%** |
| `portfolio_risk_recheck` | 44 | 1.3% |
| `cooldown` | 35 | 1.0% |
| `pattern_engine` | 32 | 0.9% |
| `symbol_overrides` | 10 | 0.3% |
| `htf_bias` | 9 | 0.3% |
| `sl_tp` | 8 | 0.2% |
| `sl_tp_rebuild` | 7 | 0.2% |
| `risk_engine` | 5 | 0.1% |
| `portfolio_admission` | 1 | 0.03% |

Официальный daily-отчёт за 2026-10-16 (`reports/daily/2026-10-16.md`) даёт ту же картину:
`Прошло кандидатов: 74, заблокировано: 1876` → portfolio_risk 70.7%, pattern_engine 10.6%, cooldown 9.8%.

**Последние сгенерированные сигналы:**
```
19:47:50 SELL ATOM/USDT 4h  P(TP)=59.1% RR=2.69 risk=0.34%
19:47:51 SELL  LTC/USDT 4h  P(TP)=47.0% RR=2.91 risk=0.48%
19:48:05 SELL APT/USDT  4h  P(TP)=50.8% RR=4.89 risk=0.36%
20:03:03 SELL ADA/USDT  4h  P(TP)=45.0% RR=2.34 risk=0.48%
20:03:09 BUY  AVAX/USDT 1h  P(TP)=45.0% RR=4.97 risk=0.60%
20:03:14 SELL 1000PEPE/USDT 4h P(TP)=55.5% RR=2.32 risk=0.33%
```
Доминирующие причины отсева кандидатов (по убыванию):
`max active signals (16/16)` → `max active signals for X (1/1)` → `reversal: no MSS (strong CHoCH);
continuation: BOS … vs trend …; poi_entry: no aligned OB/FVG` → `cooldown: BLOCKED (required 240m)` →
`final SL distance … exceeds MAX_SL_ATR=3.0` → `HTF bias gate: continuation buy vs HTF bearish` →
`RR 1.82 < min 2.0` → `symbol SL 4.0% > 3.0%`.

**Исходы (последние 60 `Outcome RESOLVED`, 16-17.10):** `HIT_SL = 49`, `HIT_BE = 7`, `HIT_TP = 4`
→ винрейт по TP **6.7%**, с учётом безубытков **18.3%**.

**Daily-отчёт 2026-10-16 (всё время на момент отчёта):** закрыто 58, WIN 6, LOSS 52,
**винрейт 10.3%, PF 0.09, суммарно −64.59R**; по setup-типам: continuation 47 сделок / WR 8.5% / PF 0.07,
reversal 10 / WR 20% / PF 0.29, poi_entry 1 / 0%.

### 4.3 Ошибки и узкие места (точные цитаты)

**Circuit breaker сработал трижды подряд:**
```
2026-10-17 19:02:00 | WARNING | scheduler.circuit_breaker:81 - Circuit breaker ACTIVATED: 3 consecutive
                             losses. Scanning paused for 30 minutes (until 16:32:00)
2026-10-17 19:02:00 | WARNING | scheduler.scanner:1250 - Scan skipped - circuit breaker active (too many recent losses)
2026-10-17 19:17:00 | WARNING | scheduler.circuit_breaker:81 - ... (until 16:47:00)
2026-10-17 19:32:00 | WARNING | scheduler.scanner:1250 - Scan skipped - circuit breaker active
```
⚠ Лог времени локальный (MSK), а `until 16:32:00` — UTC: строка выглядит «в прошлом» (19:02 → «до 16:32»).

**Сетевые ошибки / ретраи (2026-10-17):**
```
06:02:20 | ERROR | data.exchange_client:226 - Network error fetching ETH/USDT 4h after 3 attempts: binance GET https://fapi.binance.com/fapi/v1/klines?interval=4h&limit=200&symbol=ETHUSDT
07:27:14 / 07:27:33 / 07:27:53 / 07:28:41 | ERROR | ... ETH/USDT 4h after 3 attempts ...   (5 раз за 2 мин)
06:02:26 | WARNING | data.exchange_client:281 - Failed to fetch ticker for BTC/USDT: binance GET .../fapi/v1/ticker/24hr?symbol=BTCUSDT
07:28:12 | WARNING | Failed to fetch ticker for ATOM/FET/UNI/ZEC/BTC/BNB/ADA/LINK/AVAX/DOT/NEAR/LTC/BCH/APT/SOL/SUI  (массово, 16 шт за 1 с)
06:02:05 | ERROR | data.exchange_client:226 - Network error fetching APT/USDT 15m after 3 attempts
```
Rate-limit / `DDoSGuard`-тип ошибок не виден явно (ccxt-сообщения приходят как network error);
массовый отказ тикеров в 07:28:12 = один сетевой сбой, ударивший по всей очереди (все запросы идут через
один `Semaphore(1)` — см. §5-P3).

**Outcome-tracker:**
```
08:26:05 | WARNING | data.exchange_client:356 - No data for ATOM/USDT 1m
08:26:05 | WARNING | scheduler.outcome_tracker:292 - Outcome history incomplete: signal=6: outcome history unavailable
11:10:03 | WARNING | ... signal=12 ... (тот же FET/USDT 1m)
16:23:03 | WARNING | ... signal=6 ...
```
(повторяется 3× для одного и того же исхода — попадает в ticker-only fallback, `WINDOW_FAILURE_LIMIT=3`).

**Traceback / крахи цикла:** в последних 300+ строках `Traceback` нет; `asyncio.gather(...,
return_exceptions=True)` изолирует падение одной монеты (ошибка не видна в логе — риск «тихой» потери символа).

**Прочее:** `20:02:25 | [FUNNEL] ETH/USDT 4h → symbol_overrides: BLOCKED (symbol SL 4.0% > 3.0%)` —
пер-символьный оверрайд работает; `Live price alignment: … offset=… (2.05%)` — максимальный
рассинхрон close vs тикера за смену 2.05% (19:00-бара), при этом порог предупреждения 0.1%.

---

## 5. Выявленные баги и потенциальные уязвимости

### 5.1 Логические ошибки в расчётах

| ID | Сер. | Где | Суть |
|---|---|---|---|
| **B-01** | **P1** | `market_structure/htf_bias.py:48,60,115` + `structure.py:206` | В V1 `bos_age_candles = bos.candle_index` — это **абсолютный индекс**, а не возраст, и он сравнивается с `age < 20`. Индекс растёт к правому краю, поэтому **свежий BOS (index ~N-1) отвергается, а древний (index 0) принимается** — семантика инвертирована (нужно `len(df) - index < 20`). Актуально только при `HTF_BIAS_V2=false` (у нас true), + `scanner.py:812` переиспользует структуру **первичного** ТФ как «1D» |
| **B-02** | P2 | `market_structure/structure.py:296-336` | В одной итерации цикла могут быть и higher-high, и lower-low; вторая ветка (`lower low`) **перезаписывает** CHoCH, назначенный первой → последнее событие теряется |
| **B-03** | P2 | `scheduler/scanner.py:201-206` vs `:197` | `_detect_regime` строит `atr_history` из **сырых** `high-low`, а `current_atr` подаёт сглаженный Wilder ATR → percentile считает гладкое значение внутри распределения сырых → **систематический сдвиг в сторону `compression`** ( лишние блокировки гейтом 4). Плюс `volume_history = tail(20)` жёстко, а ATR — `regime_atr_lookback` (100) |
| **B-04** | P2 | `strategy/pattern_engine.py:339` | `disp_atr = candle_quality.body_pct * (current_price/100) / atr` — бессмысленная формула (body_pct — доля 0..1, умножается на цену). Спасает только то, что строка 341 тут же перезаписывает значение через `body_atr_ratio` |
| **B-05** | P3 | `market_structure/diagnostic.py:195-202, 353-360` vs `structure.py:123-129` | Диагностический funnel требует **противоположного** типа sweep к CHoCH, продакшен — **того же** → офлайн-диагностика меряет не то, что работает в live |
| **B-06** | P3 | `market_structure/premium_discount.py:79-80` | `distance_to_premium/discount_pct` может быть отрицательным (fib вне [0,1] не клампится) — сейчас display-only |
| **B-07** | P3 | `strategy/trade_plan.py:39` vs `AGENTS.md` | Документ утверждает `(rr/3.0)^0.6`, код — `ln(1+rr)/ln6` → любые A/B-сверки по докам некорректны |
| **B-08** | P3 | `context/scorer.py:110-116` (`confidence_v2`) | При подаче `historical_wr` blended-total подменяется положительным числом → **знак направления теряется** (модуль сейчас не в live-пути) |

**Look-ahead bias — общий вердикт:** в live-пути закрыт корректно: `fetch_ohlcv` отбрасывает формирующуюся
свечу (`exchange_client.py:186-191, 452`), свинги не могут формироваться на последних 5 барах
(`structure.py:199`), MSS/displacement считаются строго по прошлому. **Остаточные риски:**
- `trade_engine.py:177` и `candle_quality.py:311` читают `df.iloc[-1]` — безопасно **только** при
  гарантированном `drop_last=True`; любой новый источник данных (webhook, ручной df) откроет утечку;
- `order_blocks.py:222-335` сканирует **вперёд до 20-30 баров** (BOS/retest) — корректно лишь потому,
  что все вызовы обрезают df (`window`, `df.iloc[:i+1]`); «ас-оф» безопасности в самом детекторе нет;
- `liquidity/sweep.py:122,149` требует `close[i+1]`, но пишет `candle_index = i` → событие узнаваемо
  на бар позже, а индекс «раньше» → `sweep_to_mss`/causality считаются со сдвигом в 1 бар;
- `pattern_engine.py:1158` возраст FVG = `len(df)-1-f.index` — валидно только если df тот же, что и в `detect_fvg`.

### 5.2 Производительность и блокирующие вызовы в async

| ID | Сер. | Где | Суть |
|---|---|---|---|
| **P-01** | **P1** | `data/exchange_client.py:115, 198-229, 346` | Один глобальный `Semaphore(1)` на все HTTP + `time.sleep(5→20s)` внутри executor при rate-limit → **один троттлинговый символ блокирует ВСЮ биржевую очередь до ~35 с**; массовый отказ тикеров в логах 07:28:12 — прямое следствие |
| **P-02** | **P1** | `scheduler/scanner.py` (N+1) | На каждый symbol×TF — **8-12 HTTP-запросов**: primary OHLCV, 1d, 4h (early), 1w, 1h (HTF v2), **повторный** 1d/4h/1h внутри `check_mtf_alignment` (кэша нет), ticker (×2 при ошибке), SMT (BTC 4h + alt 4h), context snapshot. Один и тот же symbol на 1h и 4h перезапрашивает идентичные 1d/4h/1w/1h **дважды за цикл**. Семафор-1 превращает это в ~700 последовательных round-trips на цикл |
| **P-03** | P2 | `context/fetcher.py:167-169, 198-200, 214-218` | funding/OI через ccxt в executor **в обход** `Semaphore(1)` — прямо нарушает комментарий `exchange_client.py:114` «ccxt rate limiter is not thread-safe» → гонка с OHLCV-fetch'ами |
| **P-04** | P3 | `context/fetcher.py:368` | `feedparser.parse(text)` (CPU) выполняется **на event loop** |
| **P-05** | P3 | `bot/admin.py:232, 239-240` | `/exportdb` делает `shutil.copy` + `os.path.getsize` синхронно внутри async-handler (блокирует loop на больших БД) |
| **P-06** | P3 | `scheduler/tasks.py:129-148` | `update_history_job` — полностью последовательный цикл по 34 символам (в логах 20:00:00→20:00:48 = 48 с) |
| **P-07** | P3 | `exchange_client.py:88, 127, 258…` | устаревший `asyncio.get_event_loop()` внутри корутин (DeprecationWarning на 3.12+) |

### 5.3 Краевые случаи, гонки и обработка ошибок

| ID | Сер. | Где | Суть |
|---|---|---|---|
| **E-01** | **P1** | `scheduler/scanner.py:279-307` | `_portfolio_lock` сериализует только **чтение** счётчиков, резервирования нет: два конкурентных скана могут пройти gate 2 с одними значениями и упереться в `portfolio_admission` в конце — вся воронка (HTF, context, risk) **выполнена зря**. Реальную гарантию даёт только SQL-транзакция. В логах это видно как `portfolio_admission=1` после 40+ пройденных гейтов |
| **E-02** | P2 | `scheduler/scanner.py:340-343` | Compression-гейт делит на `_recent["low"].min()` и `_mid` **без проверки на 0 и без try/except** → `ZeroDivisionError` убьёт scan этого символа молча (гасится `return_exceptions=True`, decision-trace не сохраняется) |
| **E-03** | P2 | `scheduler/scanner.py` (общее) | Во многих фазах нет try/except; исключение выше по стеку = потеря trace + «тихий» пропуск монеты. Лога об этом нет |
| **E-04** | P2 | `risk/engine.py:163-188` | «Hard gates» SL-лимитов (`sl_absolute_min/max_pct`) фактически **log-only**; жёсткость даёт только `MAX_SL_ATR`, причём SL **никогда не поджимается** — валидные по структуре сетапы массово отбрасываются (`sl_tp + sl_tp_rebuild = 7-8 из 68` за цикл) |
| **E-05** | P2 | `main.py:170` | `asyncio.create_task(outcome_tracker_loop())` **без сохранения ссылки** — CPython может GC'нуть task (документированное предупреждение); задача также не отменяется в `finally` (`main.py:233-249`) |
| **E-06** | P2 | `scheduler/circuit_breaker.py:14-22` | Состояние только in-memory: **рестарт процесса обходит breaker**; константы (3/30/60 мин) не конфигурируются; пауза останавливает скан, но **не** outcome-tracker; время в сообщении выводится в UTC при локальных логах |
| **E-07** | P3 | `strategy/entry_trigger.py:100-113` | Модуль **мёртвый** (нигде не импортируется), но содержит latent `UnboundLocalError`: `spread_pct` читается на строке 113, если `bid>0 and ask<=0`; плюс не импортированный `Hypothesis` (спасает только `from __future__ import annotations`) |
| **E-08** | P3 | `bot/rate_limit.py:10`, `context/fetcher.py:45` | `_limiters` / `_last_oi` — без ограничения роста (unbounded dict) |
| **E-09** | P3 | `outcome_tracker.py:347-364, 392-409, 427-443` | backfill исхода в `signal_candidates`/`decision_traces` обёрнут в `except: pass` → **молчаливый дрейф** данных между таблицами |
| **E-10** | P3 | `liquidity/pool.py:165,176` | `strength = displacement_atr/3.0` и `size_pct/2.0` **без клампа** → скоры цели >1.0, искажая `TargetScore.score` |

### 5.4 Мёртвый код / рассогласование конфигурации (правки-ловушки)

| ID | Что | Эффект |
|---|---|---|
| **D-01** | `blocked_callback` прокидывается через `tasks.py:78`, `handlers.py:131`, `scanner.py:1246→1273→245`, но **внутри `scan_symbol_v2` не вызывается ни разу** (grep: 0 call sites) | `SIGNAL_BLOCK_NOTIFY=true` **не работает**: уведомления о блокировках никогда не отправляются; связанная latent-ошибка `_format_blocked_message` (`bot/notifier.py:152-159`) не экранирует `reason`, а причины содержат `<`/`>` (`scanner.py:663,670,1085`) → при включении упадёт на `ParseMode.HTML` |
| **D-02** | `scheduler/scanner.py:253` — `from strategy.signal_engine import _calculate_sl_tp` | импорт не используется; в репозитории сосуществуют **две разные реализации SL/TP** (legacy OB-first в `signal_engine._calculate_sl_tp:214-431` и sweep-first в `invalidation.py`) |
| **D-03** | `pattern_engine.py:1218-1232` — `_create_pattern_engine()` не пробрасывает `max_fvg_age_candles` | env `PATTERN_MAX_FVG_AGE_CANDLES` **не действует** на синглтон (совпадает с дефолтом 4, ломается только при переопределении). `poi_min_quality` и `PATTERN_REQUIRE_BOS_OR_SWEEP` объявлены, но не читаются логикой |
| **D-04** | `MIN_P_TP` — читается только в backtest/funnel, **не в `scan_symbol_v2`** (env-файл прямо это предупреждает) | live-селектор по минимальному P(TP) отсутствует |
| **D-05** | `REVERSAL_REQUIRE_DISPLACEMENT=true` применяется **только в `backtest/replay_dataset.py:319`** | **live/backtest parity gap**: бэктест требует displacement-свечу, live — нет → метрики бэктеста неприменимы к live 1:1 |
| **D-06** | Зонный множитель применяется в `ab_test_htf_v2.py`, но **не** в live `estimate_p_tp` | ещё один parity gap по Premium/Discount |
| **D-07** | `market_structure/tp_path.py`, `distance_filter.py` — вызываются только из тестов | в доках/ожиданиях их как гейтов быть не должно |
| **D-08** | `scoring/confidence_v2.py`, `risk/dynamic_risk.py`, `risk/no_trade_zones.py`, `risk/volatility_regime.py`, `blocked_callback`, `db.set_cooldown`, `scanner._set_cooldown` | не подключены к v2-пути (заявлено в AGENTS.md частично) |
| **D-09** | `scanner.py:246` docstring: «Pattern Engine → Feature Builder → Probability Engine → Risk Engine»; `/help` в `handlers.py:59` тоже | Feature Builder/Probability Engine **удалены** (commit 03cc5b0) — документация вводит в заблуждение |
| **D-10** | `.env` против дефолтов кода/AGENTS.md: `MAX_ACTIVE_SIGNALS 16 vs 5`, `MAX_PORTFOLIO_RISK_PCT 10.0 vs 3.0`, `MIN_RR 2.0 vs 1.5`, `cooldown 60/1.0 vs 45/2.0` | AGENTS.md и `.env.example` описывают **не тот** риск-профиль, который работает в проде; «5 × 0.6% = 3.0%» в доке не соответствует фактическим 16 × 0.6% ≈ 9.6% |
| **D-11** | `config.context_block_on_blocked=true` (`settings.py:776`) | в v2-сканере контекст **никогда не блокирует** — настройка иллюзорна |

### 5.5 Telegram / безопасность

| ID | Сер. | Где | Суть |
|---|---|---|---|
| **T-01** | P2 | `bot/handlers.py:127,135` | `f"❌ Ошибка: {e}"` с `ParseMode=HTML` **без `html.escape`** — сообщение биржи/Telegram с `<` уронит отправку (доступно только админам) |
| **T-02** | P2 | `bot/notifier.py:152-159` | `_format_blocked_message` не экранирует `reason` (см. D-01 — сейчас мертво) |
| **T-03** | P3 | `bot/admin.py:23` | логирует `admin_ids` на уровне WARNING на **каждой** админ-команде |
| **T-04** | P3 | `config/logger.py:66` | ERROR-записи транслируются в Telegram-канал as-is — если в будущем замешать ключ в log-строку, он уйдёт наружу (сейчас пересечений не найдено) |
| **T-05** | P3 | `bot/notifier.py:14-21` | второй `telegram.Bot` без `initialize()`/`close()`, не делит пул с PTB Application; `send_signal` после 3 ретраев **молча выбрасывает** сигнал (нет фолбэка к админам); `dual_notify` с `return_exceptions=True` скрывает ошибки отправки от сканера |
| **T-06** | OK | `.env` | не в git (`git log --all -- .env` пуст), в `.gitignore`; в `.env.example` пустые значения. Токен/ключи в отчёт не вынесены |

### 5.6 Резюме приоритетов

1. **P0 (бизнес):** PF 0.09 / WR 10.3% и постоянный `portfolio_risk (16/16)` — воронка отрабатывает
   корректно, но качество сигналов низкое: 49/60 последних исходов = HIT_SL, circuit breaker
   активировался 17.10. Нужен разбор кластера `continuation + PF 0.07` (47 из 58 сделок).
2. **P1:** P-01 (единый HTTP-семафор + sleep-backoff), P-02 (N+1 без кэша ТФ), E-01 (нет резервирования
   в portfolio-локе), E-05 (GC риска outcome-tracker task), D-01 (мёртвый `blocked_callback`).
3. **P2:** B-01/B-02/B-03, E-02/E-03/E-04/E-06, D-05/D-06 (parity live↔backtest), T-01/T-02, D-10 (свести
   `.env` ↔ AGENTS.md ↔ `.env.example` к одной истине).
4. **P3:** мёртвый код (D-02/D-07/D-08), docstring `/help` (D-09), клампы `strength` (E-10),
   unbounded-словари (E-08), T-03…T-05.

**Проверки:** `pytest -q` → 1098 passed; секреты в отчёт не вынесены; тяжёлые директории
(`.git`, `.venv`, `__pycache__`, `*.db`, `*.csv`, `*.parquet`) при сканировании не читались,
логи анализировались через `tail`/`Select-String`.

---

## 6. Часовой/сессионный разбор (добавлено 20.10.2026)

**Данные:** 83 закрытых сделки `signals` + `signal_outcomes` (статусы HIT_TP/HIT_SL/HIT_BE/EXPIRED),
все открыты 15–17.10.2026 — период **старого** пайплайна (до коммита `89db801`). Сигналы от
20.10 (новые гейты) на момент разбора ещё OPEN (5 шт.), статистики по ним нет.

### 6.1 Таймфрейм

| TF | Сделок | WR | PnL | PF | avg/сделку |
|---|---|---|---|---|---|
| **15m** | 64 | 6.2% | **−38.79%** | 0.42 | −0.61% |
| 1h | 10 | 10.0% | −13.16% | **0.29** | −1.32% |
| 4h | 9 | **0.0%** | −14.51% | 0.32 | **−1.61%** |

15m — крупнейший абсолютный ущерб (58% всех потерь, частотность). Худшее качество ошибки —
у 1h (PF 0.29), нулевой винрейт — у 4h.

### 6.2 Таймфрейм × направление (главная находка)

| Разрез | Сделок | WR | PnL | PF |
|---|---|---|---|---|
| **15m BUY** | 37 | 2.7% | **−32.60%** | **0.11** |
| 15m SELL | 27 | 11.1% | −6.19% | 0.79 |
| **1h BUY** | 9 | 0.0% | −18.57% | **0.00** |
| 4h BUY | 3 | 0.0% | −6.07% | 0.20 |
| 4h SELL | 6 | 0.0% | −8.44% | 0.38 |
| 1h SELL | 1 | 100% | +5.40% | inf |

**BUY убыточен на всех трёх интервалах.** Среди включённых на тот момент 1h/4h крупнейшая
ячейка — `1h BUY`: −18.57% при WR 0% (0 из 9). SELL теряет меньше на всех ТФ.

### 6.3 Час суток (UTC) — эпицентр убытка

| Час UTC | МСК | Сделок | WR | PnL |
|---|---|---|---|---|
| 15:00 | 18:00 | 10 | 0% | −9.30% |
| **16:00** | **19:00** | **28** | 3.6% | **−23.85%** |
| 17:00 | 20:00 | 2 | 0% | −9.10% |
| 18:00 | 21:00 | 10 | 0% | −11.32% |

Окно **15:00–18:00 UTC (18:00–21:00 МСК)** = 50 сделок и **−53.6%, т.е. 76% всех потерь**.
Пик — час 16:00 UTC: треть всех сделок, WR 3.6%. Это вечерняя американская сессия (NYSE open
13:30 UTC + 2.5 ч) — типичный ликвидностный фейк-аут: пробой уровней и разворот, бот входит
в штопку. Единственные слабо плюсовые часы — 13:00, 19:00, 23:00 UTC (малые выборки).

Символы с нулевым WR и максимальным ущербом — альты (1000PEPE −10.4%, AVAX −9.1%,
ADA −8.2%, ATOM, OP, ARB, APT, NEAR); BTC отдал только −2.1%.

### 6.4 Принятые решения

1. **15m исключён** из `PRIMARY_TIMEFRAMES` (ранее) — убирает ~58% исторического убытка.
2. **1h приглушён 20.10.2026:** `.env` → `PRIMARY_TIMEFRAMES=4h`. Основание: нулевой винрейт
   BUY (0/9) и PF 0.29 на включённом 1h при неспособности текущих гейтов эту ногу починить.
   **Откат:** вернуть `1h,4h` в `.env` + перезапуск (без правки кода). Пересмотреть после
   48ч статистики по 4h с новыми гейтами.
3. **Каталог по символам** пока не трогаем (мало сделок на монету) — вернёмся, когда будет
   ≥500 исходов.

### 6.5 Черновик time-of-day фильтра (блок BUY 15–18 UTC) — ещё не реализован

Следующий дешёвый шаг после приглушения 1h: не давать боту входить в BUY в токсичном окне.

**Конфиг** (`TradingConfig` / `.env`):

```env
# Токсичное вечернее окно (UTC): 76% исторических потерь, в основном BUY-фейки
TOD_BUY_BLOCK_ENABLED=true
TOD_BUY_BLOCK_START_UTC=15
TOD_BUY_BLOCK_END_UTC=18     # интервал полуоткрытый [15; 18) — в 18:00 UTC снова можно
```

**Размещение в пайплайне:** `scheduler/scanner.py`, сразу после `pattern_engine.detect()`
(после Phase 1, до Phase 1.35 direction filter) — как ещё один entry-gate с тегом
`time_of_day` в `monitoring/gate_taxonomy.py` (LIVE_GATES), чтобы попадал в воронку и
`[FUNNEL]`-лог:

```python
# scanner.py, после setup.detected проверки
if (setup.direction == "buy" and config.trading.tod_buy_block_enabled):
    _h = datetime.now(timezone.utc).hour
    s, e = config.trading.tod_buy_block_start_utc, config.trading.tod_buy_block_end_utc
    in_window = (s <= _h < e) if s <= e else (_h >= s or _h < e)  # поддержка окна через полночь
    if in_window:
        _funnel.log_gate(symbol, timeframe, "time_of_day", "BLOCKED",
                         f"BUY blocked {s:02d}-{e:02d} UTC")
        continue  # или reject_stats, как у прочих гейтов
```

**Что НЕ фильтровать:** SELL в этом окне исторически не хуже среднего — блокируем только BUY.
POI-entry тоже обрезаем (он идёт тем же `setup.direction`).

**Критерий проверки через 48ч+7д:** на когорте новых сделок сравнить долю BUY-входов в окне
и их PF с историей (−32.6% по 15m BUY); если блок оставит <20% ежедневных сигналов —
расширить окно до 14–19 UTC или перейти на per-TF (блокировать только 1h-BUY, если 1h вернут).
Если за 7 дней в окне не было бы ни одного прибыльного BUY — блок подтверждается статистикой
и остаётся permanently.
