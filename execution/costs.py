"""
execution/costs.py — общая модель издержек исполнения (P0.3, план §3.2).

Чистые функции без обращений к БД/сети/Telegram/глобальному config: все
параметры передаются явно и фиксируются на сделку/прогон (``CostParams`` —
frozen), чтобы изменившийся config не влиял на уже открытую сделку между
ногами.

Единицы нормализуются ОДИН раз на границе (0.0001 доли = 0.01%):
  * ``fee_rate`` / ``slippage_rate`` — доли номинала ЗА СТОРОНУ
    (0.0005 = 0.05%; обе стороны полного оборота = 0.20%);
  * ``funding_rate_8h`` — доля номинала за 8 часов удержания
    (0.0001 = 0.01%);
  * ``share`` — доля ИСХОДНОГО номинала; для закрытой позиции сумма
    долей = 1 (проверяется);
  * ``gross_pct`` / ``fee_pct`` / ``funding_pct`` / ``net_pct`` — проценты
    ИСХОДНОГО номинала (как ``pnl_pct`` в live); положительные издержки =
    уплачено.

Правила (§3.2 «Стоимость»):
  * у каждой ноги стоимость считается от исходного entry до её ``exit_at``
    и умножается на её долю: комиссия+slip за вход и выход (по одной
    стороне на каждую) + funding за время удержания ДО закрытия именно
    этой доли;
  * нельзя дважды начислить полную комиссию входа и нельзя продолжать
    funding на уже закрытую долю — это следствие суммирования по долям
    с суммой 1;
  * funding — ОДНА явно обозначенная модель: ``continuous`` (live:
    дробное число 8h-периодов по времени удержания) либо ``discrete_8h``
    (legacy backtest: ``floor(duration/8h)``); модель фиксируется в
    профиле, а не выбирается неявно. Реальные исторические funding rates
    вне P0 — это оценка по объявленной ставке.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Iterable

from execution.exits import as_utc

FUNDING_MODEL_CONTINUOUS = "continuous"
FUNDING_MODEL_DISCRETE_8H = "discrete_8h"
FUNDING_MODELS = (FUNDING_MODEL_CONTINUOUS, FUNDING_MODEL_DISCRETE_8H)

FUNDING_HOURS = 8.0
# Funding платится только по деривативам с perpetual-механикой.
FUNDING_MARKET_TYPES = frozenset({"swap", "future"})
DIRECTIONS = frozenset({"BUY", "SELL"})

# Допуск на сумму долей закрытой позиции (float-арифметика 0.5 + 0.5).
SHARE_SUM_TOL = 1e-9


def _check_rate(name: str, value: float) -> float:
    value = float(value)
    if not isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a finite non-negative fraction, got {value!r}")
    return value


@dataclass(frozen=True)
class CostParams:
    """Замороженные параметры издержек сделки/прогона.

    Все ставки — доли номинала (см. docstring модуля), не проценты:
    конвертация процентов config/окружения выполняется один раз в
    ``cost_params_from_config``, а не между ногами.
    """

    fee_rate: float = 0.0          # комиссия за сторону, доля номинала
    slippage_rate: float = 0.0     # slippage за сторону, доля номинала
    funding_rate_8h: float = 0.0   # funding за 8h удержания, доля номинала
    market_type: str = "swap"
    funding_model: str = FUNDING_MODEL_CONTINUOUS

    def __post_init__(self) -> None:
        object.__setattr__(self, "fee_rate", _check_rate("fee_rate", self.fee_rate))
        object.__setattr__(
            self, "slippage_rate", _check_rate("slippage_rate", self.slippage_rate)
        )
        object.__setattr__(
            self, "funding_rate_8h", _check_rate("funding_rate_8h", self.funding_rate_8h)
        )
        if self.funding_model not in FUNDING_MODELS:
            raise ValueError(
                f"unknown funding_model {self.funding_model!r}; "
                f"choose one of {FUNDING_MODELS}"
            )

    @property
    def fee_and_slippage_per_side(self) -> float:
        """Комиссия+slippage за одну сторону, доля номинала."""
        return self.fee_rate + self.slippage_rate

    @property
    def round_trip_rate(self) -> float:
        """Обе стороны полного оборота (вход+выход), доля номинала."""
        return 2.0 * self.fee_and_slippage_per_side

    @property
    def funding_applies(self) -> bool:
        """Funding начисляется только по swap/future и при ненулевой ставке."""
        return (
            self.market_type in FUNDING_MARKET_TYPES
            and self.funding_rate_8h > 0.0
        )

    def to_dict(self) -> dict:
        """Снимок параметров для отчёта/БД (зафиксированы на прогон)."""
        return {
            "fee_rate": self.fee_rate,
            "slippage_rate": self.slippage_rate,
            "funding_rate_8h": self.funding_rate_8h,
            "market_type": self.market_type,
            "funding_model": self.funding_model,
        }


def cost_params_from_config(
    cfg,
    *,
    market_type: str | None = None,
    funding_model: str = FUNDING_MODEL_CONTINUOUS,
    funding_rate_8h: float | None = None,
) -> CostParams:
    """Один раз нормализовать проценты config в доли.

    config хранит проценты (``exchange_fee_pct=0.05``, ``slippage_pct=0.05``,
    ``funding_rate_pct_8h=0.01``), live — доли; здесь единственная точка
    конвертации. Результат обязан быть заморожен на сделку/прогон.

    *funding_rate_8h* — явное переопределение ставки уже в долях (контракт
    окружения ``FUNDING_RATE_8H``), чтобы live-заморозка не меняла поведение
    существующих установок.
    """
    if funding_rate_8h is None:
        rate = float(
            getattr(cfg.derivatives, "funding_rate_pct_8h", 0.0) or 0.0
        ) / 100.0
    else:
        rate = float(funding_rate_8h)
    return CostParams(
        fee_rate=float(cfg.trading.exchange_fee_pct) / 100.0,
        slippage_rate=float(cfg.trading.slippage_pct) / 100.0,
        funding_rate_8h=rate,
        market_type=market_type or str(cfg.exchange.market_type),
        funding_model=funding_model,
    )


def live_cost_params(cfg, *, environ=None) -> CostParams:
    """Live-совместимые параметры сделки (один раз, при её создании).

    В live исторически действовал контракт ``FUNDING_RATE_8H`` (доля за 8h;
    plan/14-env-config.md), а ``config.derivatives.funding_rate_pct_8h`` —
    те же 0.01% в процентах. Приоритет у явного ``FUNDING_RATE_8H``: иначе
    заморозка молча изменила бы PnL существующих установок.

    Функция — адаптер (читает config/окружение); математика издержек
    остаётся в чистых ``leg_cost``/``position_costs``.
    """
    env = os.environ if environ is None else environ
    raw = env.get("FUNDING_RATE_8H")
    override = float(raw) if raw not in (None, "") else None
    return cost_params_from_config(cfg, funding_rate_8h=override)


def gross_pct(direction: str, entry_price: float, exit_price: float) -> float:
    """Gross PnL в процентах исходного номинала (до издержек)."""
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be BUY or SELL, got {direction!r}")
    if not isfinite(entry_price) or entry_price <= 0.0:
        raise ValueError(f"entry_price must be finite and > 0, got {entry_price!r}")
    if not isfinite(exit_price) or exit_price <= 0.0:
        raise ValueError(f"exit_price must be finite and > 0, got {exit_price!r}")
    delta = exit_price - entry_price
    if direction == "SELL":
        delta = -delta
    return delta / entry_price * 100.0


def funding_periods(
    entry_at: datetime,
    exit_at: datetime,
    model: str = FUNDING_MODEL_CONTINUOUS,
) -> float:
    """Число 8h-периодов удержания по выбранной модели.

    ``continuous`` — дробное время удержания (live-модель);
    ``discrete_8h`` — целые пересечённые интервалы (legacy backtest).
    """
    if model not in FUNDING_MODELS:
        raise ValueError(f"unknown funding model {model!r}")
    start, end = as_utc(entry_at), as_utc(exit_at)
    if end < start:
        raise ValueError(f"exit_at {end.isoformat()} earlier than entry_at {start.isoformat()}")
    hours = (end - start).total_seconds() / 3600.0
    if model == FUNDING_MODEL_DISCRETE_8H:
        return float(int(hours // FUNDING_HOURS))
    return hours / FUNDING_HOURS


@dataclass(frozen=True)
class ExitLeg:
    """Одна нога выхода: цена, модельное время и доля исходного номинала."""

    exit_price: float
    exit_at: datetime
    share: float


@dataclass(frozen=True)
class LegCost:
    """Издержки и PnL одной ноги, в процентах исходного номинала."""

    share: float
    exit_price: float
    exit_at: datetime
    gross_pct: float    # gross ноги (доля × движение цены)
    fee_pct: float      # комиссия+slippage ноги (обе стороны × доля)
    funding_pct: float  # funding ноги (доля × время до её закрытия)
    net_pct: float      # gross - fee - funding
    duration_hours: float
    funding_periods: float


@dataclass(frozen=True)
class PositionCost:
    """Итог по закрытой позиции: сумма ног, без двойного счёта входа."""

    direction: str
    entry_price: float
    entry_at: datetime
    legs: tuple[LegCost, ...]
    gross_pct: float
    fee_pct: float
    funding_pct: float
    net_pct: float

    @property
    def share_total(self) -> float:
        return sum(leg.share for leg in self.legs)

    @property
    def is_fully_closed(self) -> bool:
        return abs(self.share_total - 1.0) <= SHARE_SUM_TOL

    @property
    def max_duration_hours(self) -> float:
        return max((leg.duration_hours for leg in self.legs), default=0.0)


def _validate_leg(params: CostParams, direction: str, entry_price: float,
                  entry_at: datetime, leg: ExitLeg) -> None:
    if not isfinite(leg.share) or not (0.0 < leg.share <= 1.0):
        raise ValueError(f"leg share must be in (0, 1], got {leg.share!r}")
    gross_pct(direction, entry_price, leg.exit_price)  # валидация цен/направления
    funding_periods(entry_at, leg.exit_at, params.funding_model)  # валидация времён


def leg_cost(
    params: CostParams,
    *,
    direction: str,
    entry_price: float,
    entry_at: datetime,
    leg: ExitLeg,
) -> LegCost:
    """Стоимость одной ноги: от исходного entry до её ``exit_at`` × доля."""
    _validate_leg(params, direction, entry_price, entry_at, leg)
    direction_pct = gross_pct(direction, entry_price, leg.exit_price)
    periods = funding_periods(entry_at, leg.exit_at, params.funding_model)
    funding_rate = params.funding_rate_8h * periods if params.funding_applies else 0.0
    fee_rate = params.round_trip_rate * leg.share
    funding_leg = funding_rate * leg.share
    gross_leg = direction_pct * leg.share
    return LegCost(
        share=leg.share,
        exit_price=leg.exit_price,
        exit_at=as_utc(leg.exit_at),
        gross_pct=gross_leg,
        fee_pct=fee_rate * 100.0,
        funding_pct=funding_leg * 100.0,
        net_pct=gross_leg - fee_rate * 100.0 - funding_leg * 100.0,
        duration_hours=(as_utc(leg.exit_at) - as_utc(entry_at)).total_seconds() / 3600.0,
        funding_periods=periods,
    )


def position_costs(
    params: CostParams,
    *,
    direction: str,
    entry_price: float,
    entry_at: datetime,
    legs: Iterable[ExitLeg],
) -> PositionCost:
    """Суммарная стоимость ЗАКРЫТОЙ позиции по её ногам.

    Сумма долей обязана равняться 1 (допуск ``SHARE_SUM_TOL``): это гарантия
    того, что комиссия входа начислена ровно один раз, а funding не
    продолжается на уже закрытую долю. Незакрытая позиция оценивается
    адаптером отдельно (eob/остаток) и не выдаётся за закрытую.
    """
    legs = tuple(legs)
    if not legs:
        raise ValueError("position_costs requires at least one exit leg")
    costs = tuple(
        leg_cost(
            params,
            direction=direction,
            entry_price=entry_price,
            entry_at=entry_at,
            leg=leg,
        )
        for leg in legs
    )
    share_total = sum(leg.share for leg in legs)
    if abs(share_total - 1.0) > SHARE_SUM_TOL:
        raise ValueError(
            f"leg shares must sum to 1 for a closed position, got {share_total!r}"
        )
    return PositionCost(
        direction=direction,
        entry_price=float(entry_price),
        entry_at=as_utc(entry_at),
        legs=costs,
        gross_pct=sum(c.gross_pct for c in costs),
        fee_pct=sum(c.fee_pct for c in costs),
        funding_pct=sum(c.funding_pct for c in costs),
        net_pct=sum(c.net_pct for c in costs),
    )
