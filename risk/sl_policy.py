"""
risk/sl_policy.py — явная политика границ SL (P1.3, аудит A05/A06).

Исторически:
  * ``RISK_ENGINE_SL_MIN_PCT``/``MAX_PCT`` только логировались;
  * для «структурных» источников верхняя граница вообще не проверялась;
  * sweep имел собственный floor 0.5%, а структурные уровни —
    ``max(1%, 1 ATR)``, то есть единого порога не было.

Здесь решение зафиксировано явно и проверяемо:

  * **Нижняя граница** (``min_pct``) — micro-stop: при стопе меньше неё
    издержки оборота сопоставимы с риском (A06: 0.20% при стопе 0.0706% —
    это ~2.83R). Режим ``hard`` блокирует, ``soft`` только фиксирует.
  * **Верхняя граница** (``max_pct``) — для НЕструктурных источников
    (ATR fallback и пр.) подчиняется режиму; для структурных источников
    это ОБЪЯВЛЕННОЕ исключение ``structural_max`` (широкий причинный стоп не
    подменяется «красивым» уровнем; окончательный cap — 3 ATR в Trade
    Engine). Исключение видно в вердикте и тестируется.
  * **ATR-пол** (``min_atr_mult``) — для неструктурных SL: стоп меньше
    ``min_atr_mult × ATR`` несоразмерен волатильности; режим применяется так
    же, как к нижней границе.

Режим по умолчанию — ``soft`` (текущее поведение: вердикт + лог, без
блокировки), чтобы не менять генерацию сигналов без A/B (P2). ``hard``
включается через ``RISK_SL_BOUNDS_MODE=hard``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Optional

SL_BOUNDS_MODES = ("soft", "hard")

# Источники, для которых широкий стоп — осознанное структурное исключение.
STRUCTURAL_SL_SOURCES = frozenset({
    "sweep_extreme", "ob_boundary", "swing_point", "structure_break",
    "structural", "bos_level", "ob", "fractal", "bos",
})

EXCEPTION_STRUCTURAL_MAX = "structural_max"


@dataclass(frozen=True)
class SlBounds:
    """Границы и режим политики SL (фиксируются на прогон)."""

    min_pct: float
    max_pct: float
    min_atr_mult: float = 1.5
    mode: Literal["soft", "hard"] = "soft"

    def __post_init__(self) -> None:
        if self.mode not in SL_BOUNDS_MODES:
            raise ValueError(
                f"sl_bounds_mode must be one of {SL_BOUNDS_MODES}, got {self.mode!r}"
            )
        for name in ("min_pct", "max_pct", "min_atr_mult"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
        if self.min_pct > self.max_pct:
            raise ValueError(
                f"min_pct {self.min_pct} > max_pct {self.max_pct}"
            )


@dataclass(frozen=True)
class SlVerdict:
    """Вердикт по границам SL: блокировка, причины, объявленное исключение."""

    ok: bool
    blocked: bool
    reasons: tuple[str, ...] = ()
    exception: Optional[str] = None
    structural: bool = False


def evaluate_sl_bounds(
    sl_distance_pct: float,
    source: Optional[str],
    atr_pct: float,
    bounds: SlBounds,
) -> SlVerdict:
    """Проверить финальный SL против явной политики (см. docstring модуля)."""
    if not math.isfinite(sl_distance_pct) or sl_distance_pct <= 0:
        raise ValueError(f"sl_distance_pct must be > 0, got {sl_distance_pct!r}")
    structural = source is not None and source in STRUCTURAL_SL_SOURCES
    hard = bounds.mode == "hard"
    reasons: list[str] = []
    blocked = False
    exception: Optional[str] = None

    def _flag(kind: str, message: str) -> None:
        nonlocal blocked
        reasons.append(f"{kind}: {message}")
        if kind == "hard":
            blocked = True

    if sl_distance_pct < bounds.min_pct:
        kind = "hard" if hard else "soft"
        _flag(
            kind,
            f"SL tight {sl_distance_pct:.2f}% < min {bounds.min_pct}% "
            f"(execution costs dominate micro-stops)",
        )

    if sl_distance_pct > bounds.max_pct:
        if structural:
            exception = EXCEPTION_STRUCTURAL_MAX
            reasons.append(
                f"exception {EXCEPTION_STRUCTURAL_MAX}: structural SL "
                f"{sl_distance_pct:.2f}% > max {bounds.max_pct}% "
                f"(source={source!r}; final cap is Trade Engine max_sl_atr)"
            )
        else:
            kind = "hard" if hard else "soft"
            _flag(
                kind,
                f"SL wide {sl_distance_pct:.2f}% > max {bounds.max_pct}% "
                f"(source={source!r})",
            )

    if not structural and atr_pct > 0:
        min_from_atr = atr_pct * bounds.min_atr_mult
        if sl_distance_pct < min_from_atr:
            kind = "hard" if hard else "soft"
            _flag(
                kind,
                f"SL tight vs ATR {sl_distance_pct:.2f}% < "
                f"{bounds.min_atr_mult}x ATR ({min_from_atr:.2f}%)",
            )

    return SlVerdict(
        ok=not blocked,
        blocked=blocked,
        reasons=tuple(reasons),
        exception=exception,
        structural=structural,
    )
