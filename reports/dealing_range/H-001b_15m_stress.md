# H-001b — Dealing Range 15m stress-test (read-only)

- generated: 2026-12-18T07:35:20.549012+00:00
- config: Mode A only, swing_window=2, strict=True
- symbols: 35, trades total: 8534, compat: 7426
- fill: limit [T_i, T_i+4h), 16x15m, entry = min/max(open, L), 1 position per symbol
- horizon: 672 x 15m bars (7d); modes: same_15m_sl_first (main) / next_15m_bar (diagnostic)
- costs: execution/costs.py (cost_params_from_config → position_costs, funding continuous)

### 15m parity: same_15m_sl_first vs next_15m_bar & FADE (Mode A, sw=2, strict=True)

| outcome mode      | cohort/stop              | n    | WR%  | netR   | t-stat | EXPIRED% | same_bar_SL% |
|-------------------|--------------------------|------|------|--------|--------|----------|--------------|
| same_15m_sl_first | sl_raw                   | 8534 | 29.1 | -0.172 | -6.34  | 11.3     | 5.9          |
| same_15m_sl_first | sl_live_floor            | 8534 | 35.3 | -0.057 | -3.87  | 12.4     | 1.1          |
| same_15m_sl_first | sl_live_compatible       | 7426 | 35.2 | -0.064 | -3.83  | 5.6      | 1.2          |
| same_15m_sl_first | FADE compat (floor stop) | 7426 | 64.2 | -0.053 | -5.97  | 5.6      | 0.4          |
| same_15m_sl_first | FADE compat (raw stop)   | 7426 | 70.6 | -0.051 | -6.4   | 4.4      | 0.4          |
| next_15m_bar      | sl_raw                   | 8534 | 29.7 | -0.137 | -4.84  | 11.4     | 0.0          |
| next_15m_bar      | sl_live_floor            | 8534 | 35.7 | -0.047 | -3.14  | 12.4     | 0.0          |
| next_15m_bar      | sl_live_compatible       | 7426 | 35.6 | -0.051 | -3.08  | 5.6      | 0.0          |
| next_15m_bar      | FADE compat (floor stop) | 7426 | 64.4 | -0.05  | -5.69  | 5.6      | 0.0          |
| next_15m_bar      | FADE compat (raw stop)   | 7426 | 70.8 | -0.048 | -6.06  | 4.4      | 0.0          |

Доля мгновенных стопов на баре входа (same_15m_sl_first): sl_live_floor — 1.1%, sl_live_compatible — 1.2% (в next_15m_bar — 0% по построению).


### Live-compatible cuts (sl_live_compatible, same_15m_sl_first)

| cut                     | n    | WR%  | netR   | t-stat | EXPIRED% | same_bar_SL% |
|-------------------------|------|------|--------|--------|----------|--------------|
| zone depth: deep        | 2690 | 23.8 | -0.075 | -2.19  | 6.9      | 1.4          |
| zone depth: upper       | 4736 | 41.5 | -0.057 | -3.29  | 4.8      | 1.1          |
| trigger: OB             | 2735 | 32.2 | -0.061 | -2.09  | 6.3      | 1.2          |
| trigger: FVG            | 2582 | 37.2 | -0.08  | -3.08  | 5.3      | 1.3          |
| trigger: INTERNAL_SWEEP | 2109 | 36.6 | -0.047 | -1.51  | 5.0      | 1.2          |
| direction: BUY          | 3861 | 34.7 | -0.057 | -2.41  | 5.9      | 1.9          |
| direction: SELL         | 3565 | 35.8 | -0.071 | -3.04  | 5.2      | 0.6          |

### Clustered t по ISO-неделям (compat, same_15m_sl_first)

| stat                                      | value |
|-------------------------------------------|-------|
| n_weeks (ISO)                             | 175   |
| t_weekly_mean (по недельным средним netR) | -1.96 |
| t_weekly_sum (по недельным суммам netR)   | -2.61 |

### Стабильность по символам (compat, same_15m_sl_first)

| stat                                     | value                           |
|------------------------------------------|---------------------------------|
| символов загружено / с сделками          | 35 / 35                         |
| символов с netR > 0                      | 8                               |
| median netR по символу (среднее)         | -0.0652                         |
| median netR по символу (сумма)           | -14.1257                        |
| топ-3 символа (по сумме netR, исключены) | CRV/USDT, PENDLE/USDT, APE/USDT |
| netR без топ-3 символов                  | -0.085                          |
| t_iid без топ-3 символов                 | -4.88                           |
| t_weekly_mean без топ-3 символов         | -2.8                            |

### Хронологический IS/OOS 60/40 по времени входа (compat, same_15m_sl_first)

| segment                         | n    | WR%  | netR   | t_iid | t_weekly_mean | EXPIRED% |
|---------------------------------|------|------|--------|-------|---------------|----------|
| IS (первые 60% по entry_at)     | 4455 | 34.5 | -0.077 | -3.6  | -1.47         | 5.7      |
| OOS (последние 40% по entry_at) | 2971 | 36.3 | -0.043 | -1.65 | -1.32         | 5.4      |

### Вердикт (H-001b)

- IS netR > 0: НЕТ
- OOS netR > 0: НЕТ
- t_weekly_mean >= 1.5: НЕТ
- FADE netR <= 0: да
- netR ex-top3 symbols > 0: НЕТ
- концентрация в одном сегменте: нет
- **REJECT**
  - причина: условия GO не выполнены (см. таблицу условий)