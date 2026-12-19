# H-001c — Dealing Range market entry on 4H close (read-only)

- generated: 2026-12-18T11:11:53.121908+00:00
- entry-mode: market_4h_close (сигнал на закрытии 4h-бара i, вход = open первого 15m-бара >= T_i)
- config: Mode A only, swing_window=2, strict=True
- symbols: 35, trades total: 8323, compat: 7106
- sl_raw = граница DR на T_i (с расширением фитилём бара i), tp = противоположная граница DR; 1 позиция на символ
- horizon: 672 x 15m bars (7d); исходы с бара t_0 включительно (SL-приоритет)
- costs: execution/costs.py (cost_params_from_config → position_costs, funding continuous)

### Сводная таблица: market entry на закрытии 4H (Mode A, sw=2, strict=True)

| cohort/stop         | n    | WR%  | medRR | gross avgR | netR   | t-stat | EXPIRED% |
|---------------------|------|------|-------|------------|--------|--------|----------|
| sl_raw              | 8323 | 34.3 | 1.73  | 0.008      | -0.105 | -5.3   | 11.9     |
| sl_live_floor       | 8323 | 38.6 | 1.52  | 0.0        | -0.067 | -4.63  | 12.7     |
| sl_live_compatible  | 7106 | 37.9 | 1.64  | -0.001     | -0.075 | -4.51  | 5.9      |
| FADE compat (floor) | 7106 | 62.1 | 0.61  | 0.014      | -0.051 | -4.01  | 5.9      |

### Диагностика (sl_live_compatible, market_4h_close)

| cut                       | n    | WR%  | medRR | gross avgR | netR   | t-stat | EXPIRED% |
|---------------------------|------|------|-------|------------|--------|--------|----------|
| zone: close_still_in_zone | 5752 | 31.8 | 1.95  | -0.001     | -0.08  | -4.03  | 6.6      |
| zone: close_past_eq       | 1354 | 62.5 | 0.71  | 0.0        | -0.053 | -2.44  | 2.8      |
| trigger: OB               | 2023 | 36.9 | 1.7   | -0.027     | -0.102 | -3.36  | 6.1      |
| trigger: FVG              | 4133 | 36.2 | 1.74  | 0.002      | -0.074 | -3.24  | 6.5      |
| trigger: INTERNAL_SWEEP   | 950  | 46.9 | 1.29  | 0.047      | -0.024 | -0.61  | 2.8      |
| direction: BUY            | 3646 | 37.1 | 1.65  | -0.014     | -0.086 | -3.65  | 6.1      |
| direction: SELL           | 3460 | 38.7 | 1.63  | 0.013      | -0.063 | -2.69  | 5.7      |

### Clustered t по ISO-неделям (compat, market_4h_close)

| stat                                      | value |
|-------------------------------------------|-------|
| n_weeks (ISO)                             | 175   |
| t_weekly_mean (по недельным средним netR) | -2.91 |
| t_weekly_sum (по недельным суммам netR)   | -3.2  |

### Стабильность по символам (compat, market_4h_close)

| stat                                     | value                           |
|------------------------------------------|---------------------------------|
| символов загружено / с сделками          | 35 / 35                         |
| символов с netR > 0                      | 6                               |
| median netR по символу (среднее)         | -0.0616                         |
| median netR по символу (сумма)           | -15.2828                        |
| топ-3 символа (по сумме netR, исключены) | CRV/USDT, APE/USDT, PENDLE/USDT |
| netR без топ-3 символов                  | -0.095                          |
| t_iid без топ-3 символов                 | -5.41                           |
| t_weekly_mean без топ-3 символов         | -3.56                           |

### Хронологический IS/OOS 60/40 по времени входа (compat, market_4h_close)

| segment                         | n    | WR%  | netR   | t_iid | t_weekly_mean | EXPIRED% |
|---------------------------------|------|------|--------|-------|---------------|----------|
| IS (первые 60% по entry_at)     | 4263 | 37.3 | -0.083 | -3.85 | -2.18         | 6.0      |
| OOS (последние 40% по entry_at) | 2843 | 38.8 | -0.063 | -2.41 | -1.88         | 5.7      |

### Вердикт (H-001c)

- IS netR > 0: НЕТ
- OOS netR > 0: НЕТ
- t_weekly_mean >= 1.5: НЕТ
- FADE netR <= 0: да
- netR ex-top3 symbols > 0: НЕТ
- **REJECT**
  - не выполнено: IS netR > 0, OOS netR > 0, t_weekly_mean >= 1.5, netR ex-top3 symbols > 0