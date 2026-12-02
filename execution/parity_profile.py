"""
execution/parity_profile.py — замороженный профиль паритета live↔backtest
(P0.3, план §3.2 «Выбранные правила — Q3 и Q4» и §3.3 «Критерий»).

Профиль фиксирует всё, что должно совпадать у двух адаптеров, чтобы
результаты вообще были сравнимы:

  * ``costs`` — замороженные ``CostParams`` (доли, а не проценты);
  * ``ttl`` + округление модели истечения: ``deadline = entry_at + ttl``,
    модельное истечение — ближайшая минутная граница НА/ПОСЛЕ deadline
    (``ceil_to_minute``); округление вверх < 1 минуты зафиксировано версией
    политики;
  * ``max_trade_duration_bars = 0`` — только для прогона паритета:
    активный bar-count выход (72 бара) не эквивалентен live, и заявлять
    паритет с ним нельзя. Live отдельного лимита не добавляет, а
    исследовательские режимы сохраняют прежнюю настройку, но их
    результаты не называются идентичными live;
  * ``minute_source``: ``strict_1m`` (паритет требует покрытие 1m из P0.2)
    либо ``approximate_15m`` — отдельный режим с честным именем, не
    паритет;
  * ``entry_fill = "signal_bar_close"`` — вход по close сигнального бара,
    доступный только при его закрытии (никаких задним числом извлечённых
    минутных экстремумов до этого момента).

Модуль чистый: ни config, ни БД, ни сети. Конфиг конвертируется один раз
через ``ParityProfile.from_config`` и дальше не перечитывается.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from execution.costs import (
    FUNDING_MODEL_CONTINUOUS,
    CostParams,
    cost_params_from_config,
)
from execution.exits import as_utc, ceil_to_minute

PARITY_PROFILE_VERSION = "astra-p0.3-v1"

TTL_ROUNDING_CEIL_MINUTE = "ceil_minute"
MINUTE_SOURCE_STRICT = "strict_1m"
MINUTE_SOURCE_APPROXIMATE = "approximate_15m"
MINUTE_SOURCES = (MINUTE_SOURCE_STRICT, MINUTE_SOURCE_APPROXIMATE)
ENTRY_FILL_SIGNAL_BAR_CLOSE = "signal_bar_close"


@dataclass(frozen=True)
class ParityProfile:
    """Параметры прогона/сделки, одинаковые у live- и backtest-адаптера."""

    costs: CostParams
    ttl: timedelta
    max_trade_duration_bars: int = 0
    ttl_rounding: str = TTL_ROUNDING_CEIL_MINUTE
    minute_source: str = MINUTE_SOURCE_STRICT
    entry_fill: str = ENTRY_FILL_SIGNAL_BAR_CLOSE

    def __post_init__(self) -> None:
        if self.max_trade_duration_bars != 0:
            raise ValueError(
                "parity profile requires MAX_TRADE_DURATION_BARS=0: "
                "a bar-count exit is not live-equivalent"
            )
        if not isinstance(self.ttl, timedelta) or self.ttl <= timedelta(0):
            raise ValueError(f"ttl must be a positive timedelta, got {self.ttl!r}")
        if self.ttl_rounding != TTL_ROUNDING_CEIL_MINUTE:
            raise ValueError(
                f"parity profile uses ttl_rounding={TTL_ROUNDING_CEIL_MINUTE!r}, "
                f"got {self.ttl_rounding!r}"
            )
        if self.minute_source not in MINUTE_SOURCES:
            raise ValueError(
                f"unknown minute_source {self.minute_source!r}; "
                f"choose one of {MINUTE_SOURCES}"
            )
        if self.entry_fill != ENTRY_FILL_SIGNAL_BAR_CLOSE:
            raise ValueError(
                f"parity profile uses entry_fill={ENTRY_FILL_SIGNAL_BAR_CLOSE!r}, "
                f"got {self.entry_fill!r}"
            )
        if self.costs.funding_model != FUNDING_MODEL_CONTINUOUS:
            raise ValueError(
                "parity profile uses the live continuous funding model "
                f"({FUNDING_MODEL_CONTINUOUS!r}), "
                f"got {self.costs.funding_model!r}"
            )

    @property
    def is_strict(self) -> bool:
        """Строгий паритет требует минутного покрытия (P0.2), не 15m."""
        return self.minute_source == MINUTE_SOURCE_STRICT

    def expiry_deadline(self, entry_at: datetime) -> datetime:
        """Модельное истечение: deadline=entry_at+ttl, округление ВВЕРХ до минуты."""
        return ceil_to_minute(as_utc(entry_at) + self.ttl)

    def to_dict(self) -> dict:
        """Снимок профиля для отчёта прогона (параметры фиксированы заранее)."""
        return {
            "profile_version": PARITY_PROFILE_VERSION,
            "ttl_seconds": self.ttl.total_seconds(),
            "ttl_rounding": self.ttl_rounding,
            "max_trade_duration_bars": self.max_trade_duration_bars,
            "minute_source": self.minute_source,
            "entry_fill": self.entry_fill,
            "strict": self.is_strict,
            "costs": self.costs.to_dict(),
        }

    @classmethod
    def from_config(
        cls,
        cfg,
        *,
        ttl_days: int | None = None,
        market_type: str | None = None,
        minute_source: str = MINUTE_SOURCE_STRICT,
    ) -> "ParityProfile":
        """Собрать профиль из config ОДИН раз (проценты → доли внутри costs)."""
        days = int(cfg.outcome_ttl_days if ttl_days is None else ttl_days)
        return cls(
            costs=cost_params_from_config(cfg, market_type=market_type),
            ttl=timedelta(days=days),
            minute_source=minute_source,
        )
