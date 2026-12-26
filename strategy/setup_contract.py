"""
strategy/setup_contract.py — единый контракт сетапа (P1.1).

Аудит Astra 1.0: Trade Engine собирал экстремумы для SL из общего списка
(sweep→OB→swing→BOS→ATR) без привязки к тому конкретному sweep/OB, который
обосновал вход. Здесь каждая сделка связывает четыре вещи:

  * причинный уровень (``CausalLevel``) — конкретный sweep или BOS, который
    обосновал вход (для reversal — тот же ``select_causal_sweep``, что и в
    Pattern Engine; для continuation — конкретный BOS);
  * свежий триггер (``Trigger``) — тип, момент, возраст в барах и
    ``fresh`` относительно лимита из config;
  * конкретную зону входа (``EntryZone``) — OB/FVG, в которую возвращается
    цена (предпочтение — та зона, что Pattern Engine использовал как
    подтверждение);
  * основание отмены (``InvalidationBasis``) — уровень/причина, где идея
    мертва (маппинг из ``strategy.invalidation.Invalidation``).

Контракт — чистый frozen dataclass с детерминированными ``ref``-ID
(тип компонента + индекс свечи + цена), чтобы trace и отчёты могли
ссылаться на конкретный уровень (P1.5). Никаких БД/сети/Telegram.
Версия контракта фиксируется и сохраняется вместе с планом.

Жёсткость: P1.1 только фиксирует контракт и его полноту. Гейт
«неполный контракт → отказ» остаётся решением отдельного этапа (P2),
чтобы не менять генерацию сигналов без A/B.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

SETUP_CONTRACT_VERSION = "astra-p1.2"

TRIGGER_KINDS = ("sweep", "bos")
ZONE_KINDS = ("ob", "fvg")


def _as_utc(value) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _direction_type(direction: str) -> str:
    return "bullish" if direction == "buy" else "bearish"


def _age_bars(current_index: Optional[int], candle_index: Optional[int]) -> Optional[int]:
    if current_index is None or candle_index is None:
        return None
    return max(0, int(current_index) - int(candle_index))


def _fmt(value: Optional[float]) -> str:
    return f"{float(value):g}" if value is not None else "na"


def sweep_ref(sweep) -> str:
    """Стабильный ID sweep-уровня (тип + свеча + пробитый уровень)."""
    return (
        f"sweep:{getattr(sweep, 'type', 'na')}:"
        f"{getattr(sweep, 'candle_index', 'na')}:"
        f"{_fmt(getattr(sweep, 'swept_level', None))}"
    )


def bos_ref(bos) -> str:
    return (
        f"bos:{getattr(bos, 'type', 'na')}:"
        f"{getattr(bos, 'candle_index', 'na')}:"
        f"{_fmt(getattr(bos, 'level', None))}"
    )


def ob_ref(block) -> str:
    return (
        f"ob:{getattr(block, 'type', 'na')}:"
        f"{getattr(block, 'candle_index', 'na')}:"
        f"{_fmt(getattr(block, 'top', getattr(block, 'high', None)))}:"
        f"{_fmt(getattr(block, 'bottom', getattr(block, 'low', None)))}"
    )


def fvg_ref(gap) -> str:
    return (
        f"fvg:{getattr(gap, 'type', 'na')}:"
        f"{getattr(gap, 'index', getattr(gap, 'candle_index', 'na'))}:"
        f"{_fmt(getattr(gap, 'top', None))}:"
        f"{_fmt(getattr(gap, 'bottom', None))}"
    )


@dataclass(frozen=True)
class CausalLevel:
    """Конкретный уровень, обосновавший вход (не «ближайший подходящий»)."""

    kind: str                       # "sweep" | "bos"
    price: float                    # swept_level или уровень BOS
    at: Optional[datetime] = None
    candle_index: Optional[int] = None
    age_bars: Optional[int] = None
    ref: str = ""

    def __post_init__(self) -> None:
        if self.kind not in TRIGGER_KINDS:
            raise ValueError(f"unknown causal level kind {self.kind!r}")
        if self.price is None or float(self.price) <= 0:
            raise ValueError(f"causal level price must be > 0, got {self.price!r}")

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "price": self.price,
            "at": self.at.isoformat() if self.at else None,
            "candle_index": self.candle_index,
            "age_bars": self.age_bars,
            "ref": self.ref,
        }


@dataclass(frozen=True)
class Trigger:
    """Свежий триггер входа: тот же уровень + возраст и флаг свежести."""

    kind: str                       # "sweep" | "bos"
    price: Optional[float] = None
    at: Optional[datetime] = None
    candle_index: Optional[int] = None
    age_bars: Optional[int] = None
    fresh: bool = True
    max_age_bars: Optional[int] = None
    ref: str = ""

    def __post_init__(self) -> None:
        if self.kind not in TRIGGER_KINDS:
            raise ValueError(f"unknown trigger kind {self.kind!r}")

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "price": self.price,
            "at": self.at.isoformat() if self.at else None,
            "candle_index": self.candle_index,
            "age_bars": self.age_bars,
            "fresh": self.fresh,
            "max_age_bars": self.max_age_bars,
            "ref": self.ref,
        }


@dataclass(frozen=True)
class EntryZone:
    """Конкретная зона входа (OB/FVG), в которую возвращается цена."""

    kind: str                       # "ob" | "fvg"
    top: float
    bottom: float
    at: Optional[datetime] = None
    candle_index: Optional[int] = None
    ref: str = ""

    def __post_init__(self) -> None:
        if self.kind not in ZONE_KINDS:
            raise ValueError(f"unknown entry zone kind {self.kind!r}")
        if not (float(self.bottom) <= float(self.top)):
            raise ValueError(
                f"entry zone bottom {self.bottom!r} > top {self.top!r}"
            )

    @property
    def midpoint(self) -> float:
        return (float(self.top) + float(self.bottom)) / 2.0

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "top": self.top,
            "bottom": self.bottom,
            "midpoint": self.midpoint,
            "at": self.at.isoformat() if self.at else None,
            "candle_index": self.candle_index,
            "ref": self.ref,
        }


@dataclass(frozen=True)
class InvalidationBasis:
    """Основание отмены: уровень и причина (маппинг из Invalidation)."""

    kind: str                       # sweep_extreme|ob_boundary|structure_break|swing_point|atr
    level: float
    reason: str = ""
    buffer_pct: float = 0.0
    distance_pct: float = 0.0
    ref: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "level": self.level,
            "reason": self.reason,
            "buffer_pct": self.buffer_pct,
            "distance_pct": self.distance_pct,
            "ref": self.ref,
        }


@dataclass(frozen=True)
class SetupContract:
    """Замороженный контракт сетапа: причина, триггер, зона, отмена."""

    direction: str
    setup_type: str                 # "reversal" | "continuation"
    entry_price: float
    timeframe: str
    created_at: datetime
    causal: Optional[CausalLevel] = None
    trigger: Optional[Trigger] = None
    zone: Optional[EntryZone] = None
    invalidation: Optional[InvalidationBasis] = None
    version: str = SETUP_CONTRACT_VERSION

    @property
    def missing(self) -> list[str]:
        """Каких обязательных частей не хватает (пусто → контракт полный)."""
        missing: list[str] = []
        if self.causal is None:
            missing.append("causal_level")
        if self.trigger is None:
            missing.append("trigger")
        if self.zone is None:
            missing.append("zone")
        if self.invalidation is None:
            missing.append("invalidation")
        return missing

    @property
    def is_complete(self) -> bool:
        return not self.missing

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "direction": self.direction,
            "setup_type": self.setup_type,
            "entry_price": self.entry_price,
            "timeframe": self.timeframe,
            "created_at": self.created_at.isoformat(),
            "causal_level": self.causal.to_dict() if self.causal else None,
            "trigger": self.trigger.to_dict() if self.trigger else None,
            "zone": self.zone.to_dict() if self.zone else None,
            "invalidation": self.invalidation.to_dict() if self.invalidation else None,
            "missing": self.missing,
            "complete": self.is_complete,
        }


# ---------------------------------------------------------------------------
# Сборка контракта из тех же объектов, что видел Pattern Engine
# ---------------------------------------------------------------------------

def _latest_sweep(sweeps: list, want_type: str):
    matching = [s for s in sweeps if getattr(s, "type", None) == want_type]
    if not matching:
        return None
    return max(matching, key=lambda s: getattr(s, "candle_index", -1))


def _make_causal_sweep(sweep, current_index: Optional[int]):
    price = getattr(sweep, "swept_level", None)
    causal = CausalLevel(
        kind="sweep",
        price=float(price),
        at=_as_utc(getattr(sweep, "timestamp", None)),
        candle_index=getattr(sweep, "candle_index", None),
        age_bars=_age_bars(current_index, getattr(sweep, "candle_index", None)),
        ref=sweep_ref(sweep),
    )
    return causal


def _make_trigger(kind: str, price, at, candle_index, current_index,
                  max_age_bars: Optional[int], ref: str) -> Trigger:
    age = _age_bars(current_index, candle_index)
    fresh = True
    if age is not None and max_age_bars is not None and max_age_bars > 0:
        fresh = age <= max_age_bars
    return Trigger(
        kind=kind,
        price=float(price) if price is not None else None,
        at=_as_utc(at),
        candle_index=candle_index,
        age_bars=age,
        fresh=fresh,
        max_age_bars=max_age_bars,
        ref=ref,
    )


def _zone_distance(entry: float, bottom: float, top: float) -> float:
    if bottom <= entry <= top:
        return 0.0
    return min(abs(entry - bottom), abs(entry - top))


def _pick_zone(entry: float, want_type: str, setup, order_blocks: list,
               fvgs: list) -> Optional[EntryZone]:
    """Зона входа: подтверждение Pattern Engine, иначе ближайшая активная зона."""
    prefer_ob = bool(getattr(setup, "has_ob", False)) if setup is not None else False
    prefer_fvg = bool(getattr(setup, "has_fvg", False)) if setup is not None else False

    def _ob_candidates():
        return [
            ob for ob in order_blocks
            if getattr(ob, "type", None) == want_type
            and not getattr(ob, "mitigated", False)
        ]

    def _fvg_candidates():
        return [
            gap for gap in fvgs
            if getattr(gap, "type", None) == want_type
            and not getattr(gap, "filled", False)
        ]

    def _make_ob(ob) -> EntryZone:
        bottom = float(getattr(ob, "low", getattr(ob, "bottom", 0.0)))
        top = float(getattr(ob, "high", getattr(ob, "top", 0.0)))
        return EntryZone(
            kind="ob", top=top, bottom=bottom,
            at=_as_utc(getattr(ob, "timestamp", None)),
            candle_index=getattr(ob, "candle_index", None),
            ref=ob_ref(ob),
        )

    def _make_fvg(gap) -> EntryZone:
        return EntryZone(
            kind="fvg", top=float(gap.top), bottom=float(gap.bottom),
            at=_as_utc(getattr(gap, "timestamp", None)),
            candle_index=getattr(gap, "index", getattr(gap, "candle_index", None)),
            ref=fvg_ref(gap),
        )

    builders = {"ob": (_ob_candidates, _make_ob), "fvg": (_fvg_candidates, _make_fvg)}
    order = []
    if prefer_ob:
        order.append("ob")
    if prefer_fvg:
        order.append("fvg")
    order += [kind for kind in ("ob", "fvg") if kind not in order]

    for kind in order:
        candidates_fn, make = builders[kind]
        candidates = candidates_fn()
        if not candidates:
            continue
        best = min(
            candidates,
            key=lambda item: _zone_distance(
                entry,
                float(getattr(item, "low", getattr(item, "bottom", 0.0))),
                float(getattr(item, "high", getattr(item, "top", 0.0))),
            ),
        )
        return make(best)
    return None


def build_setup_contract(
    *,
    direction: str,
    entry_price: float,
    timeframe: str,
    structure=None,
    sweeps: Optional[list] = None,
    order_blocks: Optional[list] = None,
    fvgs: Optional[list] = None,
    invalidation=None,
    setup=None,
    current_index: Optional[int] = None,
    created_at: Optional[datetime] = None,
    max_trigger_age: Optional[int] = None,
) -> SetupContract:
    """Собрать контракт из объектов, которые уже видит Trade Engine.

    ``current_index`` — индекс последней ОБРАБОТАННОЙ свечи (для возраста
    триггера); при ``df`` его вычисляет вызывающий (``len(df) - 1``).
    ``max_trigger_age`` — лимит свежести (sweep для reversal, BOS для
    continuation; передаётся из config).
    """
    if direction not in ("buy", "sell"):
        raise ValueError(f"invalid direction {direction!r}")
    if entry_price is None or not float(entry_price) > 0:
        raise ValueError(f"invalid entry price {entry_price!r}")

    sweeps = list(sweeps or [])
    order_blocks = list(order_blocks or [])
    fvgs = list(fvgs or [])
    want_type = _direction_type(direction)
    created = _as_utc(created_at) if created_at is not None else datetime.now(timezone.utc)

    setup_type = getattr(setup, "setup_type", None)
    if setup_type not in ("reversal", "continuation"):
        setup_type = (
            "reversal"
            if getattr(structure, "last_mss", None) is not None
            else "continuation"
        )

    causal: Optional[CausalLevel] = None
    trigger: Optional[Trigger] = None

    if setup_type == "reversal":
        from market_structure.structure import select_causal_sweep

        mss = getattr(structure, "last_mss", None)
        sweep = select_causal_sweep(sweeps, mss) if mss is not None else None
        if sweep is None:
            sweep = _latest_sweep(sweeps, want_type)
        if sweep is not None:
            causal = _make_causal_sweep(sweep, current_index)
            trigger = _make_trigger(
                "sweep", causal.price, causal.at, causal.candle_index,
                current_index, max_trigger_age, causal.ref,
            )
    else:
        bos = getattr(structure, "last_bos", None)
        if bos is not None and getattr(bos, "type", None) == want_type:
            # P1.2: причинный уровень (когда сформирован) и триггер (когда
            # пробой подтверждён закрытым баром) — разные моменты времени.
            level_time = (getattr(bos, "level_time", None)
                          or getattr(bos, "timestamp", None))
            confirm_index = getattr(bos, "break_candle_index", None)
            if confirm_index is None:
                confirm_index = getattr(bos, "candle_index", None)
            confirm_time = (getattr(bos, "observed_at", None)
                            or getattr(bos, "break_time", None)
                            or getattr(bos, "timestamp", None))
            causal = CausalLevel(
                kind="bos",
                price=float(bos.level),
                at=_as_utc(level_time),
                candle_index=getattr(bos, "candle_index", None),
                age_bars=_age_bars(current_index, getattr(bos, "candle_index", None)),
                ref=bos_ref(bos),
            )
            trigger = _make_trigger(
                "bos", causal.price, confirm_time, confirm_index,
                current_index, max_trigger_age, causal.ref,
            )

    zone = _pick_zone(entry_price, want_type, setup, order_blocks, fvgs)

    basis: Optional[InvalidationBasis] = None
    if invalidation is not None:
        basis = InvalidationBasis(
            kind=str(getattr(invalidation, "type", "unknown")),
            level=float(getattr(invalidation, "level", 0.0)),
            reason=str(getattr(invalidation, "reason", "")),
            buffer_pct=float(getattr(invalidation, "buffer_pct", 0.0) or 0.0),
            distance_pct=float(getattr(invalidation, "distance_pct", 0.0) or 0.0),
            ref=(
                f"invalidation:{getattr(invalidation, 'type', 'unknown')}:"
                f"{_fmt(getattr(invalidation, 'level', None))}"
            ),
        )

    return SetupContract(
        direction=direction,
        setup_type=setup_type,
        entry_price=float(entry_price),
        timeframe=timeframe,
        created_at=created,
        causal=causal,
        trigger=trigger,
        zone=zone,
        invalidation=basis,
    )
