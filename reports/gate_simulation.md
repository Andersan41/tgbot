# Gate Simulation Report

Generated: 2026-10-18 10:11 UTC

Trades analyzed: 65

Baseline: WR=6.2% | PF=0.26 | E=-0.696R | Avg PnL=-1.000%

## Single Filter Impact

Sorted by delta expectancy (best filters first).

| Filter | Trades | WR | PF | Expectancy | Delta E | Diagnosis |
|--------|--------|----|----|------------|---------|-----------|
| bos_age_3 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| bos_age_5 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| bos_age_10 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| ob_dist_1atr | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| ob_dist_2atr | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| ob_dist_3atr | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| rr_1.5 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| rr_2 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| rr_2.5 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| rr_3 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| mtf_aligned | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| mtf_strong | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| structure_aligned | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| sweep_present | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| ob_present | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| fvg_present | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| has_bos | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| high_confidence | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| strong_scenario | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| fresh_scenario | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| btc_supportive | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| volume_above_avg | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| volume_strong | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| trend_regime | 8/65 | 0.1% | 0.65 | -0.304R | ++0.391R | TOO_FEW_TRADES: positive but insufficient sample |
| adx_30 | 26/65 | 0.1% | 0.51 | -0.432R | ++0.264R | IMPROVES_EDGE: filter adds positive expectancy |
| no_range | 11/65 | 0.1% | 0.46 | -0.494R | ++0.202R | IMPROVES_EDGE: filter adds positive expectancy |
| adx_25 | 34/65 | 0.1% | 0.38 | -0.566R | ++0.130R | IMPROVES_EDGE: filter adds positive expectancy |
| adx_18 | 50/65 | 0.1% | 0.34 | -0.604R | ++0.091R | IMPROVES_EDGE: filter adds positive expectancy |
| moderate_vol | 53/65 | 0.1% | 0.32 | -0.627R | ++0.069R | IMPROVES_EDGE: filter adds positive expectancy |
| no_extreme_vol | 64/65 | 0.1% | 0.26 | -0.691R | ++0.005R | IMPROVES_EDGE: filter adds positive expectancy |
| no_compression | 65/65 | 0.1% | 0.26 | -0.696R | +0.000R | NEUTRAL: minor impact on expectancy |
| counter_trend | 65/65 | 0.1% | 0.26 | -0.696R | +0.000R | NEUTRAL: minor impact on expectancy |
| expansion_regime | 3/65 | 0.0% | 0.00 | -1.000R | -0.304R | DESTROYS_EDGE: filter reduces expectancy |

## DB Gate Columns (Pipeline Gates)

These are actual gates from the production pipeline.

| Gate | Trades | WR | PF | Expectancy | Delta E | Diagnosis |
|------|--------|----|----|------------|---------|-----------|
| db:cooldown | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:portfolio_risk | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:btc_global_trend | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:indicators | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:confirm_tf | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:signal_engine | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:distance_filter | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:tp_path | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:mtf_alignment | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:btc_correlation | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:eth_correlation | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:volatility | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:context_timeout | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:context_block | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:context_min_verdict | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:news | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:sl_distance | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:rr_guard | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:no_trade_zones | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:dynamic_risk | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:confidence_v2 | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:dedup | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:compression_block | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:structure_alignment | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:sweep_required | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |
| db:regime_block | 0/65 | 0.0% | 0.00 | +0.000R | ++0.696R | TOO_FEW_TRADES: positive but insufficient sample |

## Best Filter Combinations

Top combinations that improve expectancy with sufficient sample size.

| Filters | Trades | WR | PF | Expectancy | Delta E |
|---------|--------|----|----|------------|---------|
| adx_30 AND moderate_vol | 25/65 | 0.1% | 0.53 | -0.409R | ++0.286R |
| adx_30 AND adx_25 AND moderate_vol | 25/65 | 0.1% | 0.53 | -0.409R | ++0.286R |
| adx_30 AND adx_18 AND moderate_vol | 25/65 | 0.1% | 0.53 | -0.409R | ++0.286R |
| adx_30 | 26/65 | 0.1% | 0.51 | -0.432R | ++0.264R |
| adx_30 AND adx_25 | 26/65 | 0.1% | 0.51 | -0.432R | ++0.264R |
| adx_30 AND adx_18 | 26/65 | 0.1% | 0.51 | -0.432R | ++0.264R |
| adx_30 AND no_extreme_vol | 26/65 | 0.1% | 0.51 | -0.432R | ++0.264R |
| adx_30 AND adx_25 AND adx_18 | 26/65 | 0.1% | 0.51 | -0.432R | ++0.264R |
| no_range AND adx_25 | 10/65 | 0.1% | 0.51 | -0.443R | ++0.252R |
| no_range AND adx_25 AND adx_18 | 10/65 | 0.1% | 0.51 | -0.443R | ++0.252R |
| no_range | 11/65 | 0.1% | 0.46 | -0.494R | ++0.202R |
| no_range AND adx_18 | 11/65 | 0.1% | 0.46 | -0.494R | ++0.202R |
| no_range AND no_extreme_vol | 11/65 | 0.1% | 0.46 | -0.494R | ++0.202R |
| adx_25 AND moderate_vol | 31/65 | 0.1% | 0.42 | -0.524R | ++0.172R |
| adx_25 AND adx_18 AND moderate_vol | 31/65 | 0.1% | 0.42 | -0.524R | ++0.172R |
| adx_18 AND moderate_vol | 44/65 | 0.1% | 0.39 | -0.550R | ++0.145R |
| adx_25 | 34/65 | 0.1% | 0.38 | -0.566R | ++0.130R |
| adx_25 AND adx_18 | 34/65 | 0.1% | 0.38 | -0.566R | ++0.130R |
| adx_25 AND no_extreme_vol | 34/65 | 0.1% | 0.38 | -0.566R | ++0.130R |
| adx_18 | 50/65 | 0.1% | 0.34 | -0.604R | ++0.091R |

## Summary

### Filters that IMPROVE expectancy (6):

- **adx_30**: +0.264R (26 trades, WR 0.1%)
- **no_range**: +0.202R (11 trades, WR 0.1%)
- **adx_25**: +0.130R (34 trades, WR 0.1%)
- **adx_18**: +0.091R (50 trades, WR 0.1%)
- **moderate_vol**: +0.069R (53 trades, WR 0.1%)
- **no_extreme_vol**: +0.005R (64 trades, WR 0.1%)

### Filters that DESTROY expectancy (1):

- **expansion_regime**: -0.304R (3 trades, WR 0.0%)

### Recommendation

Best single filter: **adx_30** (++0.264R, 26 trades)

Best combination: **adx_30 AND moderate_vol** (++0.286R, 25 trades)
