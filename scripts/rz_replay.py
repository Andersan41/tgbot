"""Causal, isolated execution model. No connection to the scanner or live config.

`filled_at` is the open of the fill candle for cost accounting. Intra-candle
touches only become observable at the close. All exit shares refer to the
original position. Only a RESOLVED outcome has a realised net_r.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from importlib.util import module_from_spec, spec_from_file_location
from math import isfinite
from pathlib import Path
import sys
from typing import Callable, Iterable

from execution.costs import CostParams, ExitLeg, position_costs

ROOT = Path(__file__).resolve().parents[1]
STEP = timedelta(minutes=15)
TTL = timedelta(days=7)
Tick = D | Callable[[datetime], D]


def _isolated(name, file):
    # Both parent __init__.py files would import settings and read the environment.
    spec = spec_from_file_location(name, ROOT / file)
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rz = _isolated("_rz_research", "market_structure/range_zones/__init__.py")
economics = _isolated("_rz_trade_economics", "risk/trade_economics.py")


def _tick(value: Tick, when: datetime) -> D:
    step = value(when) if callable(value) else value
    if not isinstance(step, D) or not step.is_finite() or step <= 0:
        raise ValueError("RZ_BAD_TICK")
    return step


def _float(x: D) -> float:
    y = float(x)
    if not isfinite(y):
        raise ValueError("RZ_NONFINITE")
    return y


def sign(side) -> int:
    return 1 if rz.Side(side) == rz.Side.LONG else -1


BASE_MIN_RR = D("1.5")


def execution_gates(scenario):
    """Единые правила исполнения для одного сценария (A2).

    Первый запуск (``measure_rz_baseline._resolve``) и восстановление
    (``range_zone_shadow.resolve_pending``) считают пороги replay этой
    функцией, а не копируют их: min RR ``BASE_MIN_RR``, ``strict_net``
    для каскада, границы SL для всего, кроме ICT. Снимок без данных о
    сценарии (старый формат журнала) и НЕИЗВЕСТНЫЙ сценарий (R1 A2:
    не входит в явный список известных) получают строжайшую комбинацию —
    не мягче любого известного сценария, strict_net не ослабляется.
    Возвращает kwargs для ``replay``.
    """
    value = scenario.value if isinstance(scenario, rz.Scenario) else scenario
    known = {s.value for s in rz.Scenario}
    if not isinstance(value, str) or value not in known:
        return dict(base_min_rr=BASE_MIN_RR, strict_net=True, check_bounds=True)
    return dict(base_min_rr=BASE_MIN_RR,
                strict_net=value == rz.Scenario.CASCADE.value,
                check_bounds=value != rz.Scenario.ICT.value)


@dataclass(frozen=True)
class Economics:
    cost_r: D
    payout_r: D
    rr_net: D
    rr2: D
    ev: D | None
    kelly: D | None


def plan_economics(plan: rz.Plan, side: rz.Side, costs: CostParams, *,
                   entry: D | None = None, p_tp: D | None = None) -> Economics:
    s = sign(side)
    e = entry if entry is not None else (
        plan.limit_price if plan.entry_kind == rz.Entry.LIMIT else plan.reference_entry)
    if not isinstance(e, D) or not e.is_finite() or e <= 0:
        raise ValueError("RZ_GEOMETRY")
    d = s * (e - plan.sl)
    a = plan.partial_share
    if min(d, plan.sl, plan.tp2, s * (plan.tp2 - e)) <= 0:
        raise ValueError("RZ_GEOMETRY")
    rr2 = s * (plan.tp2 - e) / d
    rr1 = None if plan.tp1 is None else s * (plan.tp1 - e) / d
    if (rr1 is None and a != 0) or (rr1 is not None and not (0 < rr1 < rr2 and 0 < a < 1)):
        raise ValueError("RZ_BAD_TP")
    payout = rr2 if rr1 is None else a * rr1 + (1 - a) * rr2
    charge = D(str(costs.round_trip_rate)) * e / d
    api_cost = economics.execution_cost_r(_float(e), _float(d), costs.round_trip_rate)
    api_pay = economics.partial_payout_r(_float(rr2), None if rr1 is None else _float(rr1), _float(a))
    for x, y in ((charge, D(str(api_cost))), (payout, D(str(api_pay)))):
        if not y.is_finite() or abs(x - y) > D("1e-12") * max(1, abs(x), abs(y)):
            raise ValueError("RZ_ECONOMICS_PARITY")
    rr_net = (payout - charge) / (1 + charge)
    if ((payout > charge) != (api_pay > api_cost)
            or (rr_net >= plan.min_rr) != ((api_pay - api_cost) / (1 + api_cost) >= _float(plan.min_rr))):
        raise ValueError("RZ_ECONOMICS_THRESHOLD")
    ev = kelly = None
    if p_tp is not None:
        ev = D(str(economics.expected_net_r(_float(p_tp), api_pay, api_cost)))
        kelly = D(str(economics.net_kelly_fraction(_float(p_tp), api_pay, api_cost)))
    return Economics(charge, payout, rr_net, rr2, ev, kelly)


def build_plan(*, cfg, side, entry, at, anchor, atr, target, entry_kind,
               source, cost_id, midpoint=None, counter=False, bot_cap=None):
    """Freeze a new (non-ICT) plan using the T0 geometric rules at decision time."""
    s, tick = sign(side), cfg.tick_size
    limit = entry_kind == rz.Entry.LIMIT
    e = rz.round_away_from_entry(entry, tick, s) if limit else entry
    if midpoint is not None and not counter and s * (midpoint - e) <= 0:
        raise ValueError("RZ_EQ")
    caps = [x for x in (cfg.max_rr_cap, bot_cap) if x is not None and x > 0]
    cap = min(caps) if caps and cfg.tp_mode in ("capped", "split_capped") else None
    geom = rz.plan_geometry(
        E=e, B=anchor, s=s, A4=atr, target=target, tick=tick, sl_buf_atr=cfg.sl_buf_atr,
        range_atr_floor_pct=cfg.range_atr_floor_pct, min_stop_atr=cfg.min_stop_atr,
        micro_stop_pct=cfg.micro_stop_pct, max_stop_atr=cfg.max_stop_atr,
        use_cap=cap is not None, effective_cap=cap)
    if not geom.ok:
        raise ValueError(geom.codes[0])
    tp1 = None
    if not counter and cfg.tp_mode in ("split", "split_capped"):
        first = midpoint if midpoint is not None else (e + geom.tp2) / 2
        if s * (geom.tp2 - first) > 0:
            tp1 = rz.round_towards_entry(first, tick, s)
            if not 0 < s * (tp1 - e) < s * (geom.tp2 - e):
                raise ValueError("RZ_BAD_TP")
    return rz.Plan(entry_kind, e, e if limit else None, at,
                   at + cfg.order_ttl * STEP if limit else None,
                   geom.sl_raw, source, atr, target, geom.sl, tp1, geom.tp2,
                   cfg.partial_frac if tp1 is not None else D(0), cfg.min_rr, cap, cost_id)


@dataclass(frozen=True)
class Leg:
    price: D
    utc: datetime
    share: D
    reason: str


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str
    fill: D | None = None
    filled_at: datetime | None = None
    exit_at: datetime | None = None
    net_r: D | None = None
    cost_r: D | None = None
    legs: tuple[Leg, ...] = ()
    flags: tuple[str, ...] = ()
    risk_pct: D | None = None
    observed_at: datetime | None = None


def replay(plan: rz.Plan, side: rz.Side, bars: Iterable[rz.Bar], *, tick: Tick,
           costs=CostParams(), cancel_at=None, as_of=None, signal_close=None,
           midpoint=None, strict_net=False, base_min_rr=D(0), check_bounds=False,
           _mirror=None) -> Outcome:
    """Consume closed M15 bars once, in order, including optional warmup.

    With as_of=None, the supplied history is final. Set as_of to a clock for
    a pending shadow observation. A missing due bar is never a price gap.
    """
    start = rz.as_utc(plan.earliest_open_utc)
    s = sign(side)
    if rz.floor_15m_utc(start) != start:
        raise ValueError("RZ_SLOT")
    as_of = rz.as_utc(as_of) if as_of is not None else None
    cancel_at = rz.as_utc(cancel_at) if cancel_at is not None else None
    limit = plan.entry_kind == rz.Entry.LIMIT
    if plan.entry_kind not in tuple(rz.Entry):
        raise ValueError("RZ_ENTRY_KIND")
    deadline = plan.limit_deadline_utc
    if limit and (deadline is None or deadline <= start or rz.floor_15m_utc(deadline) != deadline):
        raise ValueError("RZ_DEADLINE")
    ref = plan.limit_price if limit else plan.reference_entry
    if _mirror is not None:
        limit = "LIMIT_TOUCH" in _mirror.flags or "LIMIT_OPEN" in _mirror.flags
    pre = plan_economics(plan, side, costs)
    prices = [ref, plan.sl, plan.tp2] + ([] if plan.tp1 is None else [plan.tp1])
    if any(x % _tick(tick, start) for x in prices):
        return Outcome("REJECTED", "RZ_GRID")
    if _mirror is None:
        if midpoint is not None and s * (midpoint - ref) <= 0:
            return Outcome("REJECTED", "RZ_EQ")
        if (pre.payout_r <= pre.cost_r or pre.rr2 < base_min_rr
                or strict_net and pre.rr_net < plan.min_rr):
            return Outcome("REJECTED", "RZ_RR_NET_LOW")
        if check_bounds and not D(".006") * ref <= abs(ref - plan.sl) <= 3 * plan.atr_4h:
            return Outcome("REJECTED", "RZ_SL_BOUNDS")

    fill = entered = risk_pct = None
    flags, legs = [], []
    stop = plan.sl
    remaining = D(1)
    expected = start
    previous = symbol = None

    def finish(status, reason, observed):
        net = charge = None
        exit_at = None
        if status == "RESOLVED":
            if sum(x.share for x in legs) != 1 or not risk_pct or risk_pct <= 0:
                raise ValueError("RZ_INCOMPLETE_EXIT")
            pos = position_costs(
                costs, direction="BUY" if s == 1 else "SELL",
                entry_price=_float(fill), entry_at=entered,
                legs=[ExitLeg(_float(x.price), x.utc, _float(x.share)) for x in legs])
            net = D(str(pos.net_pct)) / risk_pct
            charge = (D(str(pos.fee_pct)) + D(str(pos.funding_pct))) / risk_pct
            exit_at = legs[-1].utc
        return Outcome(status, reason, fill, entered, exit_at, net, charge,
                       tuple(legs), tuple(flags), risk_pct, observed)

    def close(price, when, reason):
        legs.append(Leg(price, when, remaining, reason))
        return finish("RESOLVED", reason, expected)

    for b in bars:
        t = rz.as_utc(b.open_ts)
        if as_of is not None and t + STEP > as_of:
            break
        if b.tf != rz.TF.M15 or (previous is not None and t <= previous) or (
                symbol is not None and b.symbol != symbol):
            raise ValueError("RZ_BAD_STREAM")
        previous, symbol = t, b.symbol
        if t < start:
            if t + STEP == start:
                signal_close = b.c
            continue
        if fill is None and cancel_at is not None and cancel_at <= expected:
            return finish("CANCELLED", "RZ_VERSION", expected)
        if t != expected:
            return finish("CENSORED_GAP" if fill else "CANCELLED", "RZ_DATA_GAP", expected + STEP)
        expected += STEP
        step = _tick(tick, t)
        if any(x % step for x in (b.o, b.h, b.l, b.c)):
            raise ValueError("RZ_BAR_GRID")
        if any(x % step for x in prices):
            return finish("CENSORED_GAP" if fill else "CANCELLED", "RZ_GRID_CHANGE", t)
        adverse, favourable = (b.l, b.h) if s == 1 else (b.h, b.l)
        new = fill is None
        if new:
            if _mirror is not None:
                fill = _mirror.fill
                flags.append("FADE")
            elif limit:
                if signal_close is None or s * (signal_close - ref) <= 0:
                    return finish("REJECTED", "RZ_LIMIT_SIDE", start)
                if s * (adverse - ref) > 0:
                    if s * (favourable - plan.tp2) >= 0:
                        return finish("CANCELLED", "RZ_TARGET_FIRST", expected)
                    if expected >= deadline:
                        return finish("UNFILLED", "RZ_NO_FILL", expected)
                    if expected >= start + TTL:
                        return finish("CENSORED_TTL", "RZ_TTL", expected)
                    continue
                fill = min(ref, b.o) if s == 1 else max(ref, b.o)
                flags.append("LIMIT_OPEN" if fill == b.o else "LIMIT_TOUCH")
            else:
                fill = b.o
                flags.append("NEXT_OPEN")
            entered = t
            risk_pct = D(100) * abs(fill - stop) / fill
            if s * (fill - stop) <= 0:
                flags.append("RZ_GAP_THROUGH_SL")
                risk_pct = D(100) * abs(ref - stop) / ref
                return close(fill, t, "SL")
            first = plan.tp2 if plan.tp1 is None else plan.tp1
            if limit and s * (favourable - first) >= 0:
                flags.append("AMBIGUOUS_TOUCH")
            if _mirror is None:
                invalid = s * (first - fill) <= 0
                if midpoint is not None and s * (midpoint - fill) <= 0:
                    invalid = True
                if not invalid:
                    actual = plan_economics(plan, side, costs, entry=fill)
                    invalid = (actual.payout_r <= actual.cost_r or actual.rr2 < base_min_rr
                               or strict_net and actual.rr_net < plan.min_rr
                               or check_bounds and not D(".006") * fill <= abs(fill - stop) <= 3 * plan.atr_4h)
                if invalid:
                    flags.append("RZ_FILL_VIOLATION")
                    return close(fill, t, "EMERGENCY")
        else:
            # The opening print precedes the rest of the candle.
            if s * (b.o - stop) <= 0:
                if b.o != stop:
                    flags.append("GAP_STOP")
                return close(b.o, t, "BE" if legs else "SL")
            if plan.tp1 is not None and not legs and s * (b.o - plan.tp1) >= 0:
                legs.append(Leg(plan.tp1, t, plan.partial_share, "TP1"))
                remaining -= plan.partial_share
                stop = fill
            if s * (b.o - plan.tp2) >= 0:
                return close(plan.tp2, t, "TP2")
        if s * (adverse - stop) <= 0:
            return close(stop, expected, "BE" if legs else "SL")
        if not (new and limit):
            if plan.tp1 is not None and not legs and s * (favourable - plan.tp1) >= 0:
                legs.append(Leg(plan.tp1, expected, plan.partial_share, "TP1"))
                remaining -= plan.partial_share
                stop = fill
                if s * (adverse - stop) <= 0:
                    return close(stop, expected, "BE")
            if s * (favourable - plan.tp2) >= 0:
                return close(plan.tp2, expected, "TP2")
        if expected >= start + TTL:
            return finish("CENSORED_TTL", "RZ_TTL", expected)
    if fill is None and cancel_at is not None and cancel_at <= expected and (
            as_of is None or cancel_at <= as_of):
        return finish("CANCELLED", "RZ_VERSION", expected)
    if as_of is not None:
        if expected + STEP <= as_of:
            return finish("CENSORED_GAP" if fill else "CANCELLED", "RZ_DATA_GAP", expected + STEP)
        return finish("PENDING", "RZ_AWAIT_BAR", as_of)
    return finish("CENSORED_END", "RZ_END", expected)


def fade(plan, side, bars, direct: Outcome, *, tick: Tick, costs=CostParams(), single=False):
    """Mirror actual fills, preserving the relative first target and original horizon."""
    e = direct.fill
    if e is None or sign(side) * (e - plan.sl) <= 0 or sign(side) * (plan.tp2 - e) <= 0:
        return Outcome("REJECTED", "RZ_FADE_UNMATCHED")
    opposite = rz.Side.SHORT if sign(side) == 1 else rz.Side.LONG
    first = None
    if plan.tp1 is not None and not single:
        fraction = (plan.tp1 - e) / (plan.tp2 - e)
        first = rz.round_towards_entry(e + fraction * (plan.sl - e),
                                       _tick(tick, direct.filled_at), sign(opposite))
        if not 0 < sign(opposite) * (first - e) < abs(plan.sl - e):
            return Outcome("REJECTED", "RZ_FADE_UNMATCHED")
    inverse = replace(plan, reference_entry=e, earliest_open_utc=direct.filled_at,
                      sl=plan.tp2, tp1=first, tp2=plan.sl,
                      partial_share=plan.partial_share if first is not None else D(0),
                      entry_kind=rz.Entry.NEXT_OPEN, limit_price=None, limit_deadline_utc=None)
    end = plan.earliest_open_utc + TTL
    result = replay(inverse, opposite, (b for b in bars if b.open_ts < end),
                    tick=tick, costs=costs, _mirror=direct)
    if result.status == "CENSORED_END" and result.observed_at == end:
        return replace(result, status="CENSORED_TTL", reason="RZ_TTL")
    return result
