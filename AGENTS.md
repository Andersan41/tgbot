# AGENTS.md — Trading Signal Bot

## Quick start

```bash
cp .env.example .env # fill in required vars
python -m venv .venv && source .venv/bin/activate # .venv\Scripts\activate on Windows
pip install -r requirements.txt
python main.py
```

Docker: `docker-compose build && docker-compose up -d`

## Tests

```bash
pytest -v # all
pytest tests/test_signal.py -v # one file
```

No `pip install -e .` — every test file does `sys.path.insert(0, root)`. `asyncio_mode = auto`
in `pytest.ini`; use `@pytest.mark.asyncio` on async tests.

## Plan & architecture

`plan/00index.md` is the entry point — full module tree, singletons, and pipeline live in
`plan/01-architecture.md`, `plan/07-scheduler.md`, `plan/11-pipeline.md`. Environment reference
is `plan/14-env-config.md`. Update those files when behavior changes, not this one.

## Signal logic (new pipeline — scan_symbol_v2)

**Architecture:** Pattern Engine → Scanner gates → Probability (`estimate_p_tp`) → Risk Engine

- **Layer 1 — Pattern Engine** (`strategy/pattern_engine.py`): Pure ICT pattern detection.
  Setup = trigger (BOS or sweep) + confirmation (OB or FVG). No indicators, no scoring.
  Rejection reasons from all merge classes are joined (`"; ".join`).
- **Layer 2 — Scanner gates** (`scheduler/scanner.py`): indicators, compression/regime,
  HTF bias, classification (bos/sweep/displacement), POI entry, dedup, portfolio risk.
  Trade plan built by `strategy/trade_engine.build_trade_plan()` (ICT SL/TP + liquidity map).
  Gate names are catalogued in `monitoring/gate_taxonomy.py` (LIVE_GATES, MARKER_GATES,
  BACKTEST_STEPS + cross-maps) — funnel/drift/trace all read it.
- **Layer 3 — Probability** (`strategy/signal_evaluator.py::estimate_p_tp`): returns
  `(p_tp, confidence)`, rules-based, context score [-1, 1] as an input component;
  `confidence = min(0.85, p_tp)`. **Note:** the old `strategy/feature_builder.py` and
  `strategy/probability_engine.py` modules were deleted (commit 03cc5b0) — docs/plans
  referring to a "Feature Builder" / "Probability Engine" layer are stale.
- **Layer 4 — Risk Engine** (`risk/engine.py`): Capital protection only. Hard gates:
  R:R minimum, SL absolute limits, portfolio risk, max active signals. Position sizing
  via Kelly criterion: vol/MSS/SL multipliers, then final clamp to
  `base_risk_pct`/`max_risk_pct` (Kelly never exceeds the base cap; confidence
  multiplier `kelly *= confidence` is an f·p haircut, not a cap).

**Spec v2.4 gates (PA-SMC), added 20.10** — adopted selectively from
`ict_strategy_spec_v2.4.md`; pure-SMC-no-indicators and full FSM rewrite were rejected:

- **is_swept** (`SWEPT_LEVEL_DEDUP=true`): a level that already produced a signal is
  "dead" for `SWEPT_LEVEL_TTL_BARS`; later sweeps of the same level are dropped in
  `_filter_swept_levels` (soft pre-filter, fail-open; honest "no sweep" rejection falls
  to pattern_engine). Levels marked in SQLite `swept_levels` via `_mark_swept_levels`
  after a signal is saved. Fixes post-cooldown re-entry on the same dead level.
- **RANGE half-gate** (`RANGE_HALF_GATE=false`): in RANGE (HTF neutral) no buy from the
  upper half (fib>=0.5), no sell from the lower half. Independent of the OFF
  `premium_discount` analytic module. A/B-test before enabling.
- **HTF RANGE blocks continuation** (`HTF_RANGE_BLOCK_CONTINUATION=false`): in RANGE
  (HTF neutral) there is no trend to continue → continuation setups blocked (reversal
  kept). Applied in both htf_bias v2 and v1 neutral branches.
- **Double Sweep** (`DOUBLE_SWEEP_ENABLED=true`): `SweepEvent.sweep_count` counts sweeps
  of the same level within `DOUBLE_SWEEP_WINDOW_BARS`; count>=2 gives an additive
  `DOUBLE_SWEEP_BOOST_P_TP` boost to P(TP) (still capped at 0.85). A booster, not a gate.
- Not adopted: FSM rewrite, is_swept-as-hard-gate, dropping indicator filters, hard H4
  structural TP (liquidity-map TP is richer). See the audit trail for the reasoning.

**Old pipeline** (`scan_symbol`) still exists for backward compatibility.
`run_scan_cycle()` calls `scan_symbol_v2()`.

- Cooldown per `symbol_timeframe` is `SIGNAL_COOLDOWN_MINUTES` (default 45), effective cooldown =
  `max(base, tf_minutes × multiplier)` (`SIGNAL_COOLDOWN_TF_MULTIPLIER`, default 2.0). Persisted in
  SQLite — read via `db.get_cooldown`, **written atomically inside
  `db.save_signal_with_risk()`** together with the signal/outcome (scanner no longer
  calls `db.set_cooldown`; `_set_cooldown` in scanner is dead code).
- Context never blocks: `ContextScore` provides a score [-1, 1] for the Probability Engine.
- BTC/ETH correlation removed as gates — become secondary features.
- 15m confirmation TF removed entirely.
- **HTF Bias V2** is ON by default (`config.htf_bias_v2 = True`). A/B validated:
  PF 1.10→1.28, WR 29.6%→31.1%, PnL x2.1 on 90d/1h BTC+ETH.
  Blocks buy continuations against bearish HTF bias (W1→D1→H4→H1 EMA).
- **Premium/Discount zones** are OFF (`config.premium_discount = False`). A/B showed
  they hurt performance (PF 1.28→0.91). Revisit after 500+ live trades with v2.
- **Per-FVG dedup** prevents re-entry on the same FVG (type+top+bottom). Once an FVG
  has produced a trade, it is blocked for the rest of the backtest. This eliminates
  duplicate entries at the same phantom price.
- **Max-duration exit** (`MAX_TRADE_DURATION_BARS`, default 72): trades that neither
  hit SL nor TP within this many bars are closed at the current close price. Prevents
  stale trades from dragging down win rate. Set to 0 to disable.
- **Backtest TTL exit**: the backtest also force-closes trades older than
  `OUTCOME_TTL_DAYS` (default 7, converted to bars) with `exit_reason="expired"` at the
  current close — the same rule the live outcome tracker applies, so holding periods
  stay comparable.
- **TP scoring** uses power-scaled RR factor: `min(1.0, (rr/3.0)^0.6)` instead of
  linear cap. This rewards higher-RR targets (RR=3→0.72, RR=5→0.86, RR=10→1.0)
  instead of the old behavior where RR>=3 all scored equally.

## Scheduler

- `scan_all_tfs` (cron `SCAN_MINUTES`, default `:02, :17, :32, :47` via `config.scheduler`) →
  `run_scan_cycle()` over all `primary_timeframes`.
- Каждые 15 минут сканируются все таймфреймы (1h, 4h).
- Cooldown 45 мин защищает от дублей (persisted in SQLite).
- `cmd_scan` (admin `/scan`) → `run_scan_cycle()` over all `primary_timeframes`.
- Symbols that the exchange no longer lists (delisted/perp removed) are dropped from the
  cycle once per run by `exchange_client.filter_available_symbols()` — no `.env` edit needed.

## Project-specific gotchas

- **Telegram HTML**: `parse_mode=ParseMode.HTML` requires `html.escape()` on every dynamic
  substring — bare `<` (e.g. `ADX < 20`) crashes Telegram's parser. `_do_full_analysis` re-escapes
  on `BadRequest`.
- **pandas-ta columns**: Supertrend → `SUPERT_…` / `SUPERTd_…`; ADX → `ADX_…`, `DMP_…`, `DMN_…`.
  `indicators/engine.py` resolves them dynamically; verify prefixes on pandas-ta upgrades.
- **`exchange_client.fetch_ohlcv` drops the last candle** (`df.iloc[:-1]`) to avoid signalling
  off an open bar.
- **Context fetcher singleton state**: `_fng_cache`, `_trending_cache`, `_rss_cache`,
  `_last_oi[symbol]`. Tests should instantiate a fresh `ContextFetcher` / `ContextEngine`
  rather than reuse the module-level singletons.
- **`main.py` adds project root to `sys.path`** — running submodules without it will fail
  sibling imports.

## Required `.env`

See `plan/14-env-config.md` for the full list. Minimum:

```env
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHANNEL_ID=
SYMBOLS=BTC/USDT,ETH/USDT
PRIMARY_TIMEFRAMES=1h,4h
EXCHANGE_API_KEY=
EXCHANGE_API_SECRET=
MARKET_TYPE=swap
```
