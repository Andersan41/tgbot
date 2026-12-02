"""
risk/trade_economics.py — полная стоимость риска и ожидание сделки (P1.3).

Аудит A04: Kelly в `risk/engine.py` использовал геометрический
``reward_dist / risk_dist`` без издержек и без учёта частичного выхода.
Здесь — чистая экономика сделки в единицах начального риска (R):

  * ``cost_r = round_trip_rate × entry / risk_distance`` — оборот
    комиссии+slippage обеих сторон, выраженный в R (0.20% оборота при стопе
    0.5% = 0.4R; при стопе 0.0706% ≈ 2.83R — пример A06);
  * ``payout_r`` — выплата выигрышной ветки с частичным выходом:
    ``share × rr_tp1 + (1 − share) × rr_tp2`` (до издержек). При 0.5/0.5 и
    TP1 на середине пути до TP2 это 0.75 × заявленного RR (A07);
  * ``expected_net_r`` — упрощённая (документированная) модель ожидания:
    ``p × payout_r − (1 − p) × 1 − cost_r``. Все выигрышные траектории идут
    до TP2; ветка TP1→BE отдельной вероятностью не моделируется (её нет в
    estimator), поэтому оценка консервативна. Для точного расчёта при
    наличии ``p_tp1`` есть ``expected_net_r_with_be``;
  * ``net_kelly_fraction`` — доля капитала по Kelly с издержками:
    ``b = payout_r − cost_r``, ``loss = 1 + cost_r`` (стоимость платится в
    любом исходе). При отрицательном ожидании возвращает 0.

Модуль чистый: без config/БД/сети; ставки — доли номинала (см.
``execution/costs.py``).
"""
from __future__ import annotations

import math

MAX_KELLY_FRACTION = 0.20  # half-Kelly cap (совместимо с risk/engine.py)


def execution_cost_r(entry_price: float, risk_distance: float,
                     round_trip_rate: float) -> float:
    """Оборот (обе стороны) в единицах начального риска R."""
    if not math.isfinite(entry_price) or entry_price <= 0:
        raise ValueError(f"entry_price must be > 0, got {entry_price!r}")
    if not math.isfinite(risk_distance) or risk_distance <= 0:
        raise ValueError(f"risk_distance must be > 0, got {risk_distance!r}")
    if not math.isfinite(round_trip_rate) or round_trip_rate < 0:
        raise ValueError(f"round_trip_rate must be >= 0, got {round_trip_rate!r}")
    return float(round_trip_rate) * float(entry_price) / float(risk_distance)


def partial_payout_r(rr_tp2: float, rr_tp1: float | None = None,
                     partial_share: float = 0.0) -> float:
    """Выплата выигрышной ветки до издержек (доли позиции).

    Без частичного выхода — ``rr_tp2`` как есть. С частичным выходом —
    взвешенная сумма: зафиксированная доля идёт до TP1, остаток до TP2.
    """
    if not math.isfinite(rr_tp2) or rr_tp2 <= 0:
        raise ValueError(f"rr_tp2 must be > 0, got {rr_tp2!r}")
    if rr_tp1 is None:
        return float(rr_tp2)
    if not (0.0 < partial_share < 1.0):
        raise ValueError(f"partial_share must be in (0, 1), got {partial_share!r}")
    if not math.isfinite(rr_tp1) or rr_tp1 <= 0 or rr_tp1 > rr_tp2:
        raise ValueError(f"rr_tp1 must be in (0, rr_tp2], got {rr_tp1!r}")
    return partial_share * float(rr_tp1) + (1.0 - partial_share) * float(rr_tp2)


def expected_net_r(p_tp: float, payout_r: float, cost_r: float) -> float:
    """Ожидание сделки в R после издержек (упрощённая модель, см. docstring)."""
    for name, value in (("p_tp", p_tp), ("payout_r", payout_r), ("cost_r", cost_r)):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
    if not 0.0 <= p_tp <= 1.0:
        raise ValueError(f"p_tp must be in [0, 1], got {p_tp!r}")
    if payout_r <= 0:
        raise ValueError(f"payout_r must be > 0, got {payout_r!r}")
    if cost_r < 0:
        raise ValueError(f"cost_r must be >= 0, got {cost_r!r}")
    return p_tp * payout_r - (1.0 - p_tp) - cost_r


def expected_net_r_with_be(
    p_tp2: float,
    p_tp1: float,
    payout_tp2_r: float,
    payout_tp1_r: float,
    cost_r: float,
) -> float:
    """Ожидание с отдельной веткой TP1→BE (если оценка P(TP1) доступна).

    ``payout_tp1_r`` — выплата при фиксации доли на TP1 и закрытии остатка
    в безубытке (обычно ``share × rr_tp1``).
    """
    if not (0.0 <= p_tp2 <= p_tp1 <= 1.0):
        raise ValueError(
            f"probabilities must satisfy 0 <= p_tp2 <= p_tp1 <= 1, "
            f"got p_tp2={p_tp2!r}, p_tp1={p_tp1!r}"
        )
    p_be = p_tp1 - p_tp2
    p_sl = 1.0 - p_tp1
    return (
        p_tp2 * payout_tp2_r
        + p_be * payout_tp1_r
        - p_sl
        - cost_r
    )


def net_kelly_fraction(p_tp: float, payout_r: float, cost_r: float,
                       cap: float = MAX_KELLY_FRACTION) -> float:
    """Доля капитала по Kelly с издержками; 0 при отрицательном ожидании.

    ``b = payout_r − cost_r`` (чистая выплата), ``loss = 1 + cost_r``
    (стоимость платится и в убытке): ``f = (p·b − q·loss) / b``.
    """
    if not (0.0 <= p_tp <= 1.0):
        raise ValueError(f"p_tp must be in [0, 1], got {p_tp!r}")
    if payout_r <= 0:
        raise ValueError(f"payout_r must be > 0, got {payout_r!r}")
    if cost_r < 0:
        raise ValueError(f"cost_r must be >= 0, got {cost_r!r}")
    b = payout_r - cost_r
    if b <= 0:
        return 0.0
    loss = 1.0 + cost_r
    fraction = (p_tp * b - (1.0 - p_tp) * loss) / b
    if not math.isfinite(fraction) or fraction <= 0:
        return 0.0
    return min(fraction, cap)
