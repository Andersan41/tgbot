"""
analytics/outcome_definitions.py — единые определения исходов (P1.5, A11).

Аудит A11: событие TP2 (`status == "HIT_TP"`) и положительный PnL — разные
вещи; отчёты должны считать win одинаково. Здесь каноническое определение:

  * ``win``  — ``net_pnl_pct > 0`` ПОСЛЕ издержек (единая метрика);
  * ``loss`` — ``net_pnl_pct < 0``;
  * ``breakeven`` — ровно 0 (в т.ч. HIT_BE с нулевым net);
  * ``open`` — исход ещё не закрыт;
  * ``censored`` — техническое закрытие (eob/конец данных), не TP/TTL;
  * ``unknown`` — закрыт, но PnL отсутствует/нечисловой.

Событие выхода (``event_class``) хранится отдельно: ``tp``/``be``/``sl``/
``expired``; TP-событие не равно win. Версия определения фиксируется, чтобы
срезы разных версий не смешивались.

Модуль чистый: без БД/сети/config.
"""
from __future__ import annotations

import math
from typing import Iterable, Optional

OUTCOME_DEFINITION_VERSION = "astra-p1.5"

WIN = "win"
LOSS = "loss"
BREAKEVEN = "breakeven"
OPEN = "open"
CENSORED = "censored"
UNKNOWN = "unknown"
OUTCOME_CLASSES = (WIN, LOSS, BREAKEVEN, OPEN, CENSORED, UNKNOWN)

EVENT_TP = "tp"
EVENT_BE = "be"
EVENT_SL = "sl"
EVENT_EXPIRED = "expired"
EVENT_OPEN = "open"
EVENT_CENSORED = "censored"
EVENT_UNKNOWN = "unknown"
EVENT_CLASSES = (
    EVENT_TP, EVENT_BE, EVENT_SL, EVENT_EXPIRED,
    EVENT_OPEN, EVENT_CENSORED, EVENT_UNKNOWN,
)

_EVENT_BY_STATUS = {
    "HIT_TP": EVENT_TP,
    "HIT_BE": EVENT_BE,
    "HIT_SL": EVENT_SL,
    "EXPIRED": EVENT_EXPIRED,
    "OPEN": EVENT_OPEN,
    "EOB": EVENT_CENSORED,
}


def event_class(status: Optional[str]) -> str:
    """Класс события выхода (TP/BE/SL/TTL), отдельно от прибыльности."""
    if status is None:
        return EVENT_UNKNOWN
    return _EVENT_BY_STATUS.get(str(status).upper(), EVENT_UNKNOWN)


def classify_outcome(
    status: Optional[str],
    net_pnl_pct: Optional[float],
    *,
    censored: bool = False,
) -> str:
    """Единый класс исхода: прибыльность определяется по net PnL."""
    if censored:
        return CENSORED
    if status is None:
        return UNKNOWN
    normalized = str(status).upper()
    if normalized in ("OPEN", "EOB"):
        return OPEN if normalized == "OPEN" else CENSORED
    if net_pnl_pct is None:
        return UNKNOWN
    try:
        value = float(net_pnl_pct)
    except (TypeError, ValueError):
        return UNKNOWN
    if not math.isfinite(value):
        return UNKNOWN
    if value > 0:
        return WIN
    if value < 0:
        return LOSS
    return BREAKEVEN


def is_win(
    status: Optional[str],
    net_pnl_pct: Optional[float],
    *,
    censored: bool = False,
) -> bool:
    """Единое определение win: net PnL строго больше нуля."""
    return classify_outcome(status, net_pnl_pct, censored=censored) == WIN


def count_classes(
    outcomes: Iterable[tuple[Optional[str], Optional[float]]],
) -> dict[str, int]:
    """Счётчики классов для отчётов (все классы всегда присутствуют)."""
    counts = {name: 0 for name in OUTCOME_CLASSES}
    for status, pnl in outcomes:
        counts[classify_outcome(status, pnl)] += 1
    return counts
