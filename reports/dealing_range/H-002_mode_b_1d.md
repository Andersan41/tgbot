# H-002 — Dealing Range Mode B (4H → 1H Confirm) + 1D Filter (read-only)

- generated: 2026-12-18T15:13:06.113640+00:00
- схема: 4H DR триггер (касание) → 1H confirm (Sweep → Body-Close BOS → OB/FVG) → исполнение на 15m
- config: Mode B, swing_window=2, strict=True; confirm: <= 24×1h ожидание, свип→BOS окно <= 12×1h, лимитка 12h (48×15m)
- tracks: no_1d, 1d_not_opposed, 1d_aligned × entry-modes: limit_15m, market_1h_close (6 независимых симуляций, слот на символ в каждой)
- symbols: 35, trades total: 20864
- sl_raw = экстремум 1H-свипа, tp = противоположная граница 4H DR; издержки: execution/costs.py (funding continuous)
- horizon: 672 × 15m (7d); zero lookahead на 1d/4h/1h

### Воронка сигналов (трек × режим входа)

| stage                          | no_1d × limit_15m | no_1d × market_1h_close | 1d_not_opposed × limit_15m | 1d_not_opposed × market_1h_close | 1d_aligned × limit_15m | 1d_aligned × market_1h_close |
|--------------------------------|-------------------|-------------------------|----------------------------|----------------------------------|------------------------|------------------------------|
| armed                          | 14565             | 14114                   | 9710                       | 9378                             | 8880                   | 8554                         |
| d1_blocked                     | 0                 | 0                       | 75272                      | 75318                            | 87565                  | 87588                        |
| confirm_timeout                | 4440              | 4188                    | 3050                       | 2871                             | 2811                   | 2626                         |
| htf_invalidated_before_confirm | 3456              | 3497                    | 2116                       | 2138                             | 1900                   | 1919                         |
| tp_hit_before_confirm          | 1159              | 1154                    | 693                        | 691                              | 637                    | 634                          |
| confirmed                      | 5500              | 5268                    | 3841                       | 3671                             | 3522                   | 3368                         |
| bad_geometry                   | 0                 | 6                       | 0                          | 2                                | 0                      | 0                            |
| limit_filled                   | 3649              | 0                       | 2562                       | 0                                | 2354                   | 0                            |
| limit_expired_or_invalidated   | 1851              | 0                       | 1279                       | 0                                | 1168                   | 0                            |
| % > 3.0×ATR_4h (среди входов)  | 0.1               | 0.3                     | 0.2                        | 0.4                              | 0.2                    | 0.4                          |
| % > 3.0×ATR_1h (среди входов)  | 3.0               | 15.7                    | 2.9                        | 15.5                             | 3.0                    | 15.4                         |

### 1d-таймлайн (zero lookahead: open_ts + 1d <= T)

| stat                                        | value |
|---------------------------------------------|-------|
| закрытых 1d-баров (сумма по символам)       | 41343 |
| доля d1_cycle == FLAT (средняя по символам) | 0.055 |
| символов с данными 1d                       | 35    |

### Сводная таблица: стопы × когорты (Mode B, sw=2, strict=True)

| ячейка (трек × режим)            | outcome mode      | cohort/stop           | n    | WR%  | medRR | gross avgR | netR   | t-stat | EXPIRED% | same_bar_SL% |
|----------------------------------|-------------------|-----------------------|------|------|-------|------------|--------|--------|----------|--------------|
| no_1d × limit_15m                | same_15m_sl_first | sl_raw                | 3649 | 15.1 | 5.79  | 0.061      | -0.126 | -2.58  | 4.2      | 16.2         |
| no_1d × limit_15m                | same_15m_sl_first | sl_live_floor_4h      | 3649 | 23.2 | 3.47  | 0.051      | -0.046 | -1.44  | 7.5      | 0.5          |
| no_1d × limit_15m                | same_15m_sl_first | sl_live_compatible_4h | 3644 | 23.2 | 3.47  | 0.05       | -0.047 | -1.46  | 7.5      | 0.5          |
| no_1d × limit_15m                | same_15m_sl_first | sl_live_compatible_1h | 3541 | 17.7 | 5.44  | 0.089      | -0.053 | -1.22  | 4.7      | 1.3          |
| no_1d × limit_15m                | same_15m_sl_first | FADE compat_4h        | 3644 | 76.8 | 0.29  | 0.001      | -0.032 | -3.23  | 7.5      | 0.0          |
| no_1d × limit_15m                | same_15m_sl_first | FADE compat_1h        | 3541 | 82.3 | 0.18  | -0.005     | -0.037 | -4.34  | 4.7      | 0.0          |
| no_1d × limit_15m                | next_15m_bar      | sl_raw                | 3649 | 15.4 | 5.79  | 0.064      | -0.123 | -2.51  | 4.2      | 0.0          |
| no_1d × limit_15m                | next_15m_bar      | sl_live_floor_4h      | 3649 | 23.3 | 3.47  | 0.053      | -0.044 | -1.38  | 7.5      | 0.0          |
| no_1d × limit_15m                | next_15m_bar      | sl_live_compatible_4h | 3644 | 23.2 | 3.47  | 0.052      | -0.045 | -1.4   | 7.5      | 0.0          |
| no_1d × limit_15m                | next_15m_bar      | sl_live_compatible_1h | 3541 | 17.7 | 5.44  | 0.091      | -0.051 | -1.17  | 4.7      | 0.0          |
| no_1d × limit_15m                | next_15m_bar      | FADE compat_4h        | 3644 | 76.8 | 0.29  | 0.001      | -0.032 | -3.23  | 7.5      | 0.0          |
| no_1d × limit_15m                | next_15m_bar      | FADE compat_1h        | 3541 | 82.3 | 0.18  | -0.005     | -0.037 | -4.34  | 4.7      | 0.0          |
| no_1d × market_1h_close          | market_1h_close   | sl_raw                | 5262 | 27.3 | 3.25  | 0.018      | -0.102 | -3.65  | 6.3      | 0.6          |
| no_1d × market_1h_close          | market_1h_close   | sl_live_floor_4h      | 5262 | 30.7 | 2.57  | 0.014      | -0.072 | -3.13  | 7.2      | 0.0          |
| no_1d × market_1h_close          | market_1h_close   | sl_live_compatible_4h | 5244 | 30.6 | 2.58  | 0.014      | -0.072 | -3.12  | 7.2      | 0.0          |
| no_1d × market_1h_close          | market_1h_close   | sl_live_compatible_1h | 4436 | 25.6 | 3.57  | 0.029      | -0.083 | -2.75  | 5.7      | 0.1          |
| no_1d × market_1h_close          | market_1h_close   | FADE compat_4h        | 5244 | 69.3 | 0.39  | 0.013      | -0.037 | -3.03  | 7.2      | 0.8          |
| no_1d × market_1h_close          | market_1h_close   | FADE compat_1h        | 4436 | 74.3 | 0.28  | -0.001     | -0.047 | -4.56  | 5.7      | 0.6          |
| 1d_not_opposed × limit_15m       | same_15m_sl_first | sl_raw                | 2562 | 14.7 | 6.17  | 0.07       | -0.113 | -1.86  | 4.4      | 15.7         |
| 1d_not_opposed × limit_15m       | same_15m_sl_first | sl_live_floor_4h      | 2562 | 22.4 | 3.65  | 0.036      | -0.059 | -1.54  | 7.6      | 0.5          |
| 1d_not_opposed × limit_15m       | same_15m_sl_first | sl_live_compatible_4h | 2558 | 22.3 | 3.66  | 0.035      | -0.06  | -1.56  | 7.6      | 0.5          |
| 1d_not_opposed × limit_15m       | same_15m_sl_first | sl_live_compatible_1h | 2487 | 17.2 | 5.78  | 0.086      | -0.053 | -1.01  | 4.8      | 1.2          |
| 1d_not_opposed × limit_15m       | same_15m_sl_first | FADE compat_4h        | 2558 | 77.7 | 0.27  | -0.001     | -0.033 | -2.87  | 7.6      | 0.0          |
| 1d_not_opposed × limit_15m       | same_15m_sl_first | FADE compat_1h        | 2487 | 82.8 | 0.17  | -0.009     | -0.039 | -3.92  | 4.8      | 0.0          |
| 1d_not_opposed × limit_15m       | next_15m_bar      | sl_raw                | 2562 | 15.0 | 6.17  | 0.075      | -0.108 | -1.78  | 4.4      | 0.0          |
| 1d_not_opposed × limit_15m       | next_15m_bar      | sl_live_floor_4h      | 2562 | 22.4 | 3.65  | 0.038      | -0.057 | -1.47  | 7.6      | 0.0          |
| 1d_not_opposed × limit_15m       | next_15m_bar      | sl_live_compatible_4h | 2558 | 22.3 | 3.66  | 0.038      | -0.058 | -1.49  | 7.6      | 0.0          |
| 1d_not_opposed × limit_15m       | next_15m_bar      | sl_live_compatible_1h | 2487 | 17.2 | 5.78  | 0.089      | -0.05  | -0.94  | 4.8      | 0.0          |
| 1d_not_opposed × limit_15m       | next_15m_bar      | FADE compat_4h        | 2558 | 77.7 | 0.27  | -0.001     | -0.033 | -2.87  | 7.6      | 0.0          |
| 1d_not_opposed × limit_15m       | next_15m_bar      | FADE compat_1h        | 2487 | 82.8 | 0.17  | -0.009     | -0.039 | -3.92  | 4.8      | 0.0          |
| 1d_not_opposed × market_1h_close | market_1h_close   | sl_raw                | 3669 | 26.3 | 3.42  | 0.014      | -0.102 | -2.98  | 6.7      | 0.5          |
| 1d_not_opposed × market_1h_close | market_1h_close   | sl_live_floor_4h      | 3669 | 29.7 | 2.73  | 0.002      | -0.082 | -2.99  | 7.7      | 0.0          |
| 1d_not_opposed × market_1h_close | market_1h_close   | sl_live_compatible_4h | 3654 | 29.6 | 2.74  | 0.002      | -0.083 | -2.99  | 7.7      | 0.0          |
| 1d_not_opposed × market_1h_close | market_1h_close   | sl_live_compatible_1h | 3101 | 24.7 | 3.76  | 0.031      | -0.078 | -2.11  | 6.2      | 0.1          |
| 1d_not_opposed × market_1h_close | market_1h_close   | FADE compat_4h        | 3654 | 70.4 | 0.36  | -0.001     | -0.046 | -3.57  | 7.7      | 0.7          |
| 1d_not_opposed × market_1h_close | market_1h_close   | FADE compat_1h        | 3101 | 75.3 | 0.27  | -0.01      | -0.052 | -4.4   | 6.2      | 0.6          |
| 1d_aligned × limit_15m           | same_15m_sl_first | sl_raw                | 2354 | 13.9 | 6.24  | 0.054      | -0.126 | -1.98  | 4.7      | 15.6         |
| 1d_aligned × limit_15m           | same_15m_sl_first | sl_live_floor_4h      | 2354 | 21.5 | 3.69  | 0.028      | -0.067 | -1.65  | 8.0      | 0.4          |
| 1d_aligned × limit_15m           | same_15m_sl_first | sl_live_compatible_4h | 2350 | 21.4 | 3.69  | 0.027      | -0.068 | -1.67  | 8.0      | 0.4          |
| 1d_aligned × limit_15m           | same_15m_sl_first | sl_live_compatible_1h | 2283 | 16.4 | 5.88  | 0.077      | -0.062 | -1.12  | 5.2      | 1.1          |
| 1d_aligned × limit_15m           | same_15m_sl_first | FADE compat_4h        | 2350 | 78.6 | 0.27  | 0.007      | -0.024 | -2.07  | 8.0      | 0.0          |
| 1d_aligned × limit_15m           | same_15m_sl_first | FADE compat_1h        | 2283 | 83.6 | 0.17  | -0.001     | -0.031 | -3.01  | 5.2      | 0.0          |
| 1d_aligned × limit_15m           | next_15m_bar      | sl_raw                | 2354 | 14.3 | 6.24  | 0.06       | -0.121 | -1.9   | 4.7      | 0.0          |
| 1d_aligned × limit_15m           | next_15m_bar      | sl_live_floor_4h      | 2354 | 21.5 | 3.69  | 0.031      | -0.064 | -1.58  | 8.0      | 0.0          |
| 1d_aligned × limit_15m           | next_15m_bar      | sl_live_compatible_4h | 2350 | 21.4 | 3.69  | 0.03       | -0.065 | -1.6   | 8.0      | 0.0          |
| 1d_aligned × limit_15m           | next_15m_bar      | sl_live_compatible_1h | 2283 | 16.4 | 5.88  | 0.078      | -0.061 | -1.1   | 5.2      | 0.0          |
| 1d_aligned × limit_15m           | next_15m_bar      | FADE compat_4h        | 2350 | 78.6 | 0.27  | 0.007      | -0.024 | -2.07  | 8.0      | 0.0          |
| 1d_aligned × limit_15m           | next_15m_bar      | FADE compat_1h        | 2283 | 83.6 | 0.17  | -0.001     | -0.031 | -3.01  | 5.2      | 0.0          |
| 1d_aligned × market_1h_close     | market_1h_close   | sl_raw                | 3368 | 25.5 | 3.48  | 0.001      | -0.113 | -3.17  | 7.1      | 0.4          |
| 1d_aligned × market_1h_close     | market_1h_close   | sl_live_floor_4h      | 3368 | 28.9 | 2.76  | -0.01      | -0.094 | -3.26  | 8.1      | 0.0          |
| 1d_aligned × market_1h_close     | market_1h_close   | sl_live_compatible_4h | 3354 | 28.7 | 2.77  | -0.01      | -0.094 | -3.26  | 8.1      | 0.0          |
| 1d_aligned × market_1h_close     | market_1h_close   | sl_live_compatible_1h | 2850 | 24.0 | 3.82  | 0.019      | -0.09  | -2.32  | 6.5      | 0.1          |
| 1d_aligned × market_1h_close     | market_1h_close   | FADE compat_4h        | 3354 | 71.3 | 0.36  | 0.009      | -0.036 | -2.69  | 8.1      | 0.8          |
| 1d_aligned × market_1h_close     | market_1h_close   | FADE compat_1h        | 2850 | 76.0 | 0.26  | -0.002     | -0.043 | -3.58  | 6.5      | 0.6          |

### Диагностика (sl_live_compatible_4h + main-режим исхода)

| ячейка                           | cut                         | n    | WR%  | medRR | gross avgR | netR   | t-stat | EXPIRED% | same_bar_SL% |
|----------------------------------|-----------------------------|------|------|-------|------------|--------|--------|----------|--------------|
| no_1d × limit_15m                | htf_trigger: OB             | 2187 | 19.9 | 4.25  | 0.086      | -0.013 | -0.29  | 9.2      | 0.3          |
| no_1d × limit_15m                | htf_trigger: FVG            | 1032 | 26.1 | 2.76  | -0.046     | -0.138 | -2.7   | 5.3      | 0.7          |
| no_1d × limit_15m                | htf_trigger: INTERNAL_SWEEP | 425  | 31.8 | 2.64  | 0.098      | -0.002 | -0.02  | 3.8      | 0.7          |
| no_1d × limit_15m                | ltf_confirm: 1H_OB          | 0    | —    | —     | —          | —      | —      | —        | —            |
| no_1d × limit_15m                | ltf_confirm: 1H_FVG         | 3644 | 23.2 | 3.47  | 0.05       | -0.047 | -1.46  | 7.5      | 0.5          |
| no_1d × limit_15m                | htf_zone: deep              | 733  | 23.9 | 3.72  | 0.131      | 0.033  | 0.43   | 8.2      | 0.3          |
| no_1d × limit_15m                | htf_zone: upper             | 2911 | 23.0 | 3.4   | 0.03       | -0.067 | -1.89  | 7.3      | 0.5          |
| no_1d × limit_15m                | direction: BUY              | 1824 | 24.2 | 3.29  | -0.012     | -0.105 | -2.4   | 5.0      | 0.3          |
| no_1d × limit_15m                | direction: SELL             | 1820 | 22.1 | 3.69  | 0.113      | 0.011  | 0.23   | 10.0     | 0.7          |
| no_1d × limit_15m                | medRR: < 1.5                | 482  | 49.8 | 1.13  | 0.021      | -0.061 | -1.27  | 0.0      | 0.6          |
| no_1d × limit_15m                | medRR: 1.5–2.0              | 368  | 32.2 | 1.75  | -0.113     | -0.199 | -2.98  | 0.5      | 0.8          |
| no_1d × limit_15m                | medRR: >= 2.0               | 2794 | 16.8 | 4.36  | 0.077      | -0.025 | -0.61  | 9.7      | 0.4          |
| no_1d × limit_15m                | sl_raw%: < 0.6%             | 785  | 20.1 | 4.04  | -0.0       | -0.117 | -1.67  | 7.4      | 0.6          |
| no_1d × limit_15m                | sl_raw%: 0.6–1.0%           | 411  | 24.0 | 3.57  | 0.08       | -0.048 | -0.48  | 5.8      | 0.5          |
| no_1d × limit_15m                | sl_raw%: >= 1.0%            | 2448 | 24.0 | 3.29  | 0.062      | -0.025 | -0.63  | 7.8      | 0.4          |
| no_1d × market_1h_close          | htf_trigger: OB             | 3238 | 27.0 | 3.26  | 0.027      | -0.061 | -1.95  | 8.8      | 0.0          |
| no_1d × market_1h_close          | htf_trigger: FVG            | 1372 | 34.9 | 1.96  | -0.028     | -0.11  | -2.71  | 4.2      | 0.1          |
| no_1d × market_1h_close          | htf_trigger: INTERNAL_SWEEP | 634  | 39.4 | 1.86  | 0.039      | -0.047 | -0.83  | 5.2      | 0.0          |
| no_1d × market_1h_close          | ltf_confirm: 1H_OB          | 0    | —    | —     | —          | —      | —      | —        | —            |
| no_1d × market_1h_close          | ltf_confirm: 1H_FVG         | 5244 | 30.6 | 2.58  | 0.014      | -0.072 | -3.12  | 7.2      | 0.0          |
| no_1d × market_1h_close          | htf_zone: deep              | 1142 | 28.7 | 3.02  | 0.056      | -0.032 | -0.59  | 8.5      | 0.0          |
| no_1d × market_1h_close          | htf_zone: upper             | 4102 | 31.2 | 2.47  | 0.003      | -0.083 | -3.26  | 6.8      | 0.0          |
| no_1d × market_1h_close          | direction: BUY              | 2593 | 31.6 | 2.44  | -0.02      | -0.103 | -3.16  | 4.6      | 0.0          |
| no_1d × market_1h_close          | direction: SELL             | 2651 | 29.6 | 2.71  | 0.048      | -0.042 | -1.27  | 9.6      | 0.0          |
| no_1d × market_1h_close          | medRR: < 1.5                | 1479 | 54.7 | 0.89  | -0.038     | -0.108 | -4.49  | 0.3      | 0.0          |
| no_1d × market_1h_close          | medRR: 1.5–2.0              | 586  | 35.0 | 1.74  | -0.033     | -0.116 | -2.16  | 2.0      | 0.0          |
| no_1d × market_1h_close          | medRR: >= 2.0               | 3179 | 17.2 | 4.16  | 0.048      | -0.047 | -1.35  | 11.3     | 0.0          |
| no_1d × market_1h_close          | sl_raw%: < 0.6%             | 158  | 19.3 | 3.5   | -0.232     | -0.384 | -3.11  | 5.1      | 0.6          |
| no_1d × market_1h_close          | sl_raw%: 0.6–1.0%           | 343  | 23.8 | 3.52  | -0.102     | -0.244 | -2.72  | 4.4      | 0.0          |
| no_1d × market_1h_close          | sl_raw%: >= 1.0%            | 4743 | 31.5 | 2.5   | 0.031      | -0.049 | -2.02  | 7.4      | 0.0          |
| 1d_not_opposed × limit_15m       | htf_trigger: OB             | 1546 | 19.2 | 4.54  | 0.067      | -0.03  | -0.55  | 8.7      | 0.4          |
| 1d_not_opposed × limit_15m       | htf_trigger: FVG            | 706  | 25.6 | 2.89  | -0.03      | -0.121 | -1.92  | 6.5      | 0.8          |
| 1d_not_opposed × limit_15m       | htf_trigger: INTERNAL_SWEEP | 306  | 29.8 | 2.78  | 0.025      | -0.074 | -0.8   | 4.6      | 0.3          |
| 1d_not_opposed × limit_15m       | ltf_confirm: 1H_OB          | 0    | —    | —     | —          | —      | —      | —        | —            |
| 1d_not_opposed × limit_15m       | ltf_confirm: 1H_FVG         | 2558 | 22.3 | 3.66  | 0.035      | -0.06  | -1.56  | 7.6      | 0.5          |
| 1d_not_opposed × limit_15m       | htf_zone: deep              | 507  | 24.6 | 3.75  | 0.121      | 0.026  | 0.29   | 6.9      | 0.4          |
| 1d_not_opposed × limit_15m       | htf_zone: upper             | 2051 | 21.7 | 3.61  | 0.014      | -0.082 | -1.9   | 7.8      | 0.5          |
| 1d_not_opposed × limit_15m       | direction: BUY              | 1366 | 23.8 | 3.4   | -0.008     | -0.097 | -1.91  | 4.9      | 0.1          |
| 1d_not_opposed × limit_15m       | direction: SELL             | 1192 | 20.5 | 3.98  | 0.084      | -0.018 | -0.31  | 10.7     | 0.9          |
| 1d_not_opposed × limit_15m       | medRR: < 1.5                | 310  | 51.3 | 1.15  | 0.049      | -0.031 | -0.52  | 0.0      | 1.0          |
| 1d_not_opposed × limit_15m       | medRR: 1.5–2.0              | 242  | 34.4 | 1.75  | -0.054     | -0.136 | -1.62  | 0.4      | 0.8          |
| 1d_not_opposed × limit_15m       | medRR: >= 2.0               | 2006 | 15.7 | 4.54  | 0.044      | -0.056 | -1.18  | 9.6      | 0.4          |
| 1d_not_opposed × limit_15m       | sl_raw%: < 0.6%             | 534  | 19.6 | 4.13  | -0.047     | -0.159 | -1.99  | 7.3      | 0.7          |
| 1d_not_opposed × limit_15m       | sl_raw%: 0.6–1.0%           | 269  | 21.1 | 3.84  | 0.06       | -0.065 | -0.5   | 6.7      | 0.4          |
| 1d_not_opposed × limit_15m       | sl_raw%: >= 1.0%            | 1755 | 23.3 | 3.47  | 0.056      | -0.03  | -0.63  | 7.8      | 0.5          |
| 1d_not_opposed × limit_15m       | d1_zone_aligned: True       | 953  | 17.9 | 5.28  | 0.134      | 0.036  | 0.5    | 11.4     | 0.3          |
| 1d_not_opposed × limit_15m       | d1_zone_aligned: False      | 1605 | 24.7 | 3.09  | -0.024     | -0.117 | -2.61  | 5.3      | 0.6          |
| 1d_not_opposed × market_1h_close | htf_trigger: OB             | 2271 | 25.9 | 3.44  | 0.009      | -0.077 | -2.09  | 9.3      | 0.0          |
| 1d_not_opposed × market_1h_close | htf_trigger: FVG            | 934  | 34.6 | 2.07  | -0.004     | -0.085 | -1.67  | 4.8      | 0.1          |
| 1d_not_opposed × market_1h_close | htf_trigger: INTERNAL_SWEEP | 449  | 36.9 | 1.99  | -0.021     | -0.105 | -1.62  | 5.3      | 0.0          |
| 1d_not_opposed × market_1h_close | ltf_confirm: 1H_OB          | 0    | —    | —     | —          | —      | —      | —        | —            |
| 1d_not_opposed × market_1h_close | ltf_confirm: 1H_FVG         | 3654 | 29.6 | 2.74  | 0.002      | -0.083 | -2.99  | 7.7      | 0.0          |
| 1d_not_opposed × market_1h_close | htf_zone: deep              | 775  | 28.8 | 3.1   | 0.041      | -0.043 | -0.69  | 8.6      | 0.0          |
| 1d_not_opposed × market_1h_close | htf_zone: upper             | 2879 | 29.8 | 2.67  | -0.009     | -0.093 | -3.03  | 7.4      | 0.0          |
| 1d_not_opposed × market_1h_close | direction: BUY              | 1922 | 31.0 | 2.57  | -0.02      | -0.099 | -2.63  | 5.0      | 0.1          |
| 1d_not_opposed × market_1h_close | direction: SELL             | 1732 | 27.9 | 2.98  | 0.026      | -0.064 | -1.59  | 10.7     | 0.0          |
| 1d_not_opposed × market_1h_close | medRR: < 1.5                | 963  | 55.7 | 0.9   | -0.013     | -0.079 | -2.65  | 0.4      | 0.0          |
| 1d_not_opposed × market_1h_close | medRR: 1.5–2.0              | 389  | 34.6 | 1.73  | -0.045     | -0.123 | -1.88  | 2.1      | 0.0          |
| 1d_not_opposed × market_1h_close | medRR: >= 2.0               | 2302 | 16.3 | 4.26  | 0.016      | -0.077 | -1.9   | 11.7     | 0.0          |
| 1d_not_opposed × market_1h_close | sl_raw%: < 0.6%             | 97   | 25.3 | 3.79  | -0.004     | -0.154 | -0.9   | 6.2      | 1.0          |
| 1d_not_opposed × market_1h_close | sl_raw%: 0.6–1.0%           | 228  | 22.4 | 3.85  | -0.194     | -0.332 | -3.2   | 3.9      | 0.0          |
| 1d_not_opposed × market_1h_close | sl_raw%: >= 1.0%            | 3329 | 30.2 | 2.66  | 0.015      | -0.063 | -2.19  | 8.0      | 0.0          |
| 1d_not_opposed × market_1h_close | d1_zone_aligned: True       | 1323 | 23.2 | 4.3   | 0.078      | -0.009 | -0.18  | 12.3     | 0.0          |
| 1d_not_opposed × market_1h_close | d1_zone_aligned: False      | 2331 | 32.9 | 2.24  | -0.041     | -0.124 | -3.86  | 5.1      | 0.0          |
| 1d_aligned × limit_15m           | htf_trigger: OB             | 1420 | 18.3 | 4.67  | 0.077      | -0.02  | -0.34  | 9.3      | 0.4          |
| 1d_aligned × limit_15m           | htf_trigger: FVG            | 654  | 24.4 | 2.93  | -0.067     | -0.158 | -2.44  | 6.6      | 0.6          |
| 1d_aligned × limit_15m           | htf_trigger: INTERNAL_SWEEP | 276  | 29.3 | 2.72  | -0.008     | -0.106 | -1.12  | 4.7      | 0.0          |
| 1d_aligned × limit_15m           | ltf_confirm: 1H_OB          | 0    | —    | —     | —          | —      | —      | —        | —            |
| 1d_aligned × limit_15m           | ltf_confirm: 1H_FVG         | 2350 | 21.4 | 3.69  | 0.027      | -0.068 | -1.67  | 8.0      | 0.4          |
| 1d_aligned × limit_15m           | htf_zone: deep              | 461  | 22.8 | 3.8   | 0.094      | -0.001 | -0.01  | 7.6      | 0.4          |
| 1d_aligned × limit_15m           | htf_zone: upper             | 1889 | 21.0 | 3.66  | 0.01       | -0.085 | -1.88  | 8.1      | 0.4          |
| 1d_aligned × limit_15m           | direction: BUY              | 1259 | 23.4 | 3.4   | -0.004     | -0.093 | -1.74  | 5.1      | 0.2          |
| 1d_aligned × limit_15m           | direction: SELL             | 1091 | 18.8 | 4.17  | 0.062      | -0.04  | -0.64  | 11.4     | 0.6          |
| 1d_aligned × limit_15m           | medRR: < 1.5                | 279  | 50.5 | 1.15  | 0.027      | -0.052 | -0.83  | 0.0      | 0.7          |
| 1d_aligned × limit_15m           | medRR: 1.5–2.0              | 222  | 33.5 | 1.76  | -0.079     | -0.161 | -1.84  | 0.5      | 0.5          |
| 1d_aligned × limit_15m           | medRR: >= 2.0               | 1849 | 14.9 | 4.64  | 0.039      | -0.06  | -1.2   | 10.1     | 0.3          |
| 1d_aligned × limit_15m           | sl_raw%: < 0.6%             | 494  | 19.5 | 4.19  | -0.027     | -0.139 | -1.65  | 7.7      | 0.6          |
| 1d_aligned × limit_15m           | sl_raw%: 0.6–1.0%           | 241  | 19.7 | 3.89  | 0.054      | -0.071 | -0.5   | 7.5      | 0.0          |
| 1d_aligned × limit_15m           | sl_raw%: >= 1.0%            | 1615 | 22.2 | 3.53  | 0.039      | -0.046 | -0.94  | 8.2      | 0.4          |
| 1d_aligned × limit_15m           | d1_zone_aligned: True       | 953  | 17.9 | 5.28  | 0.134      | 0.036  | 0.5    | 11.4     | 0.3          |
| 1d_aligned × limit_15m           | d1_zone_aligned: False      | 1397 | 23.6 | 3.09  | -0.046     | -0.139 | -2.87  | 5.7      | 0.4          |
| 1d_aligned × market_1h_close     | htf_trigger: OB             | 2084 | 24.9 | 3.58  | 0.005      | -0.08  | -2.06  | 10.0     | 0.0          |
| 1d_aligned × market_1h_close     | htf_trigger: FVG            | 863  | 34.1 | 2.11  | -0.018     | -0.098 | -1.84  | 4.6      | 0.1          |
| 1d_aligned × market_1h_close     | htf_trigger: INTERNAL_SWEEP | 407  | 35.9 | 1.91  | -0.076     | -0.158 | -2.43  | 5.7      | 0.0          |
| 1d_aligned × market_1h_close     | ltf_confirm: 1H_OB          | 0    | —    | —     | —          | —      | —      | —        | —            |
| 1d_aligned × market_1h_close     | ltf_confirm: 1H_FVG         | 3354 | 28.7 | 2.77  | -0.01      | -0.094 | -3.26  | 8.1      | 0.0          |
| 1d_aligned × market_1h_close     | htf_zone: deep              | 711  | 27.4 | 3.16  | 0.011      | -0.073 | -1.12  | 9.0      | 0.0          |
| 1d_aligned × market_1h_close     | htf_zone: upper             | 2643 | 29.1 | 2.7   | -0.016     | -0.1   | -3.1   | 7.8      | 0.0          |
| 1d_aligned × market_1h_close     | direction: BUY              | 1772 | 30.7 | 2.56  | -0.024     | -0.103 | -2.61  | 5.2      | 0.1          |
| 1d_aligned × market_1h_close     | direction: SELL             | 1582 | 26.4 | 3.14  | 0.005      | -0.084 | -1.99  | 11.3     | 0.0          |
| 1d_aligned × market_1h_close     | medRR: < 1.5                | 872  | 55.1 | 0.89  | -0.037     | -0.103 | -3.3   | 0.5      | 0.0          |
| 1d_aligned × market_1h_close     | medRR: 1.5–2.0              | 347  | 33.2 | 1.72  | -0.086     | -0.162 | -2.35  | 2.0      | 0.0          |
| 1d_aligned × market_1h_close     | medRR: >= 2.0               | 2135 | 15.7 | 4.34  | 0.013      | -0.079 | -1.89  | 12.2     | 0.0          |
| 1d_aligned × market_1h_close     | sl_raw%: < 0.6%             | 83   | 24.7 | 4.19  | 0.013      | -0.14  | -0.74  | 7.2      | 1.2          |
| 1d_aligned × market_1h_close     | sl_raw%: 0.6–1.0%           | 202  | 20.7 | 3.91  | -0.221     | -0.358 | -3.25  | 4.5      | 0.0          |
| 1d_aligned × market_1h_close     | sl_raw%: >= 1.0%            | 3069 | 29.4 | 2.69  | 0.003      | -0.075 | -2.49  | 8.3      | 0.0          |
| 1d_aligned × market_1h_close     | d1_zone_aligned: True       | 1325 | 23.3 | 4.3   | 0.081      | -0.006 | -0.11  | 12.3     | 0.0          |
| 1d_aligned × market_1h_close     | d1_zone_aligned: False      | 2029 | 32.0 | 2.22  | -0.07      | -0.152 | -4.43  | 5.3      | 0.0          |

### Clustered t по ISO-неделям (compat_4h, main-режим)

| ячейка                           | n_weeks | t_weekly_mean | t_weekly_sum |
|----------------------------------|---------|---------------|--------------|
| no_1d × limit_15m                | 174     | -0.28         | -0.76        |
| no_1d × market_1h_close          | 174     | -1.37         | -1.69        |
| 1d_not_opposed × limit_15m       | 174     | -0.29         | -0.82        |
| 1d_not_opposed × market_1h_close | 174     | -1.23         | -1.69        |
| 1d_aligned × limit_15m           | 173     | -0.4          | -0.86        |
| 1d_aligned × market_1h_close     | 173     | -1.42         | -1.82        |

### Стабильность по символам (compat_4h, main-режим)

| ячейка                           | симв. >0 | median netR | топ-3 (исключены)                  | netR ex-top3 | t_weekly_mean ex-top3 |
|----------------------------------|----------|-------------|------------------------------------|--------------|-----------------------|
| no_1d × limit_15m                | 14/35    | -0.0174     | ATOM/USDT, 1000PEPE/USDT, WIF/USDT | -0.07        | -0.74                 |
| no_1d × market_1h_close          | 10/35    | -0.0471     | PENDLE/USDT, ATOM/USDT, NEAR/USDT  | -0.094       | -1.89                 |
| 1d_not_opposed × limit_15m       | 14/35    | -0.0645     | 1000PEPE/USDT, ATOM/USDT, APE/USDT | -0.099       | -1.21                 |
| 1d_not_opposed × market_1h_close | 12/35    | -0.0431     | PENDLE/USDT, SUI/USDT, ATOM/USDT   | -0.108       | -1.62                 |
| 1d_aligned × limit_15m           | 14/35    | -0.1027     | SUI/USDT, APE/USDT, 1000PEPE/USDT  | -0.1         | -1.02                 |
| 1d_aligned × market_1h_close     | 10/35    | -0.0839     | PENDLE/USDT, SUI/USDT, DOT/USDT    | -0.12        | -1.73                 |

### Хронологический IS/OOS 60/40 (compat_4h, main-режим)

| ячейка                           | segment | n    | WR%  | netR   | t_iid | t_weekly_mean | EXPIRED% |
|----------------------------------|---------|------|------|--------|-------|---------------|----------|
| no_1d × limit_15m                | IS 60%  | 2186 | 22.5 | -0.113 | -2.8  | -1.77         | 6.4      |
| no_1d × limit_15m                | OOS 40% | 1458 | 24.2 | 0.052  | 0.99  | 1.01          | 9.1      |
| no_1d × market_1h_close          | IS 60%  | 3146 | 30.9 | -0.078 | -2.59 | -1.13         | 6.5      |
| no_1d × market_1h_close          | OOS 40% | 2098 | 30.3 | -0.064 | -1.76 | -0.68         | 8.1      |
| 1d_not_opposed × limit_15m       | IS 60%  | 1534 | 21.5 | -0.147 | -3.1  | -1.71         | 6.2      |
| 1d_not_opposed × limit_15m       | OOS 40% | 1024 | 23.5 | 0.07   | 1.08  | 0.93          | 9.7      |
| 1d_not_opposed × market_1h_close | IS 60%  | 2192 | 29.7 | -0.095 | -2.67 | -1.2          | 7.0      |
| 1d_not_opposed × market_1h_close | OOS 40% | 1462 | 29.4 | -0.064 | -1.47 | -0.55         | 8.7      |
| 1d_aligned × limit_15m           | IS 60%  | 1410 | 20.0 | -0.186 | -3.76 | -2.38         | 6.4      |
| 1d_aligned × limit_15m           | OOS 40% | 940  | 23.5 | 0.109  | 1.56  | 1.4           | 10.4     |
| 1d_aligned × market_1h_close     | IS 60%  | 2012 | 28.5 | -0.121 | -3.26 | -1.66         | 7.3      |
| 1d_aligned × market_1h_close     | OOS 40% | 1342 | 29.1 | -0.054 | -1.17 | -0.39         | 9.3      |

### Расхождение слотов стопа (compat_4h vs compat_1h)

| проверка               | результат                                                                    |
|------------------------|------------------------------------------------------------------------------|
| compat_4h vs compat_1h | нет — оба профиля дают одинаковый результат во всех ячейках (вердикт REJECT) |

### Условия GO по ячейкам (compat_4h, main-режим)

| ячейка                           | n    | n>=300 | IS>0 | OOS>0 | t_weekly>=1.5 | FADE<=0 | ex-top3>0 |
|----------------------------------|------|--------|------|-------|---------------|---------|-----------|
| no_1d × limit_15m                | 3644 | да     | НЕТ  | да    | НЕТ           | да      | НЕТ       |
| no_1d × market_1h_close          | 5244 | да     | НЕТ  | НЕТ   | НЕТ           | да      | НЕТ       |
| 1d_not_opposed × limit_15m       | 2558 | да     | НЕТ  | да    | НЕТ           | да      | НЕТ       |
| 1d_not_opposed × market_1h_close | 3654 | да     | НЕТ  | НЕТ   | НЕТ           | да      | НЕТ       |
| 1d_aligned × limit_15m           | 2350 | да     | НЕТ  | да    | НЕТ           | да      | НЕТ       |
| 1d_aligned × market_1h_close     | 3354 | да     | НЕТ  | НЕТ   | НЕТ           | да      | НЕТ       |

### Вердикт (H-002)

- **REJECT**
- ни одна из 6 ячеек не проходит критерии; лучшая no_1d × limit_15m: не выполнено — IS netR > 0, t_weekly_mean >= 1.5, netR ex-top3 > 0
- расхождение compat_4h vs compat_1h: нет — оба профиля дают одинаковый результат во всех ячейках (вердикт REJECT)