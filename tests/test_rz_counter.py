"""Real M15 to H4 parent, H1 counter pair, rounded plan, fill and TP."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from scripts.measure_rz_baseline import Control, load_registry, portfolio
from scripts.measure_rz_scenarios import counter_bars, project, tape
from scripts.rz_replay import STEP, rz

TICK = D(".01")


def run(mirror=False, **changes):
    bars = tuple(counter_bars(mirror))
    cfg = rz.RangeZoneConfig(tick_size=TICK, **changes)
    events = tape(bars, cfg)
    return events, [e for e in events if e.kind == "candidate"], bars


@pytest.mark.parametrize("mirror,entry,target", [(False, "117.16", "110.5"), (True, "102.84", "109.5")])
def test_completed_pair_causal_execution(mirror, entry, target):
    events, candidates, bars = run(mirror)
    reg = load_registry()
    assert len(candidates) == 1
    event, = candidates
    pair, = [e for e in events if e.kind == "h1_pair"]
    a, b = (pair.as_dict()["details"][key] for key in ("r1", "r2"))
    assert a["r1_finished"] and not b["r1_finished"]
    assert a["confirm_idx"] < b["anchor_idx"] <= b["bos_idx"] <= b["confirm_idx"]
    assert a["parent_id"] == b["parent_id"] and a["parent_version"] == b["parent_version"]
    assert a["structure_id"] != b["structure_id"]
    # R1: этот тест больше не ждёт RZ_PAIR_ORDER на основной ленте — после
    # перехода границы опоры на открытие бара (A1) BOS 491175 не находит
    # эпизода с открытием >= 15:00 и вторая опора не возникает. Негатив
    # порядка пары вынесен в отдельную валидную ленту
    # test_pair_order_rejection_on_negative_tape.
    assert event.candidate.event_ids == (a["structure_id"], b["structure_id"])
    assert event.plan.limit_price == D(entry) and event.plan.tp2 == D(target)
    assert event.candidate.side == ("LONG" if mirror else "SHORT")
    assert event.plan.tp1 is None and event.plan.partial_share == 0
    ops, windows = project(events, bars, reg["profiles"]["H-009"], model_risk=True)
    row, = portfolio(ops, windows, event.available_utc, Control(reg))
    assert row["fill"] == D(entry) and row["reason"] == "TP2"
    assert row["filled_at"] == event.available_utc
    assert row["exit_at"] == event.available_utc + 2*STEP
    assert row["net_r"] > 4
    prefix = tape(bars[:-3], rz.RangeZoneConfig(tick_size=TICK))
    assert not any(e.kind in ("candidate", "h1_pair") for e in prefix)
    assert events[:len(prefix)] == prefix


def negative_pair_order_tape(mirror):
    """Валидная отрицательная лента RZ_PAIR_ORDER: l H1 491170 (10:00) опущен
    до 117.5 — 491170 становится фрактал-минимумом (цель 117.5, known 13:00),
    BOS 491176 опирается на FVG-эпизод 491174, и вторая опора оказывается не
    позже подтверждения первой (r2.anchor <= r1.confirm)."""
    bars = list(counter_bars(mirror))
    lo = datetime(2026, 1, 12, 10, 0, tzinfo=timezone.utc)
    hi = lo + timedelta(hours=1)
    for i, bar in enumerate(bars):
        if lo <= bar.open_ts < hi:
            bars[i] = replace(bar, h=D("102.5")) if mirror else replace(bar, l=D("117.5"))
            break
    return tuple(bars)


@pytest.mark.parametrize("mirror", [False, True])
def test_pair_order_rejection_on_negative_tape(mirror):
    """Заменяющий контроль RZ_PAIR_ORDER для H-009 (отдельная валидная лента)."""
    events = tape(negative_pair_order_tape(mirror), rz.RangeZoneConfig(tick_size=TICK))
    reject, = [e for e in events if e.reason == "RZ_PAIR_ORDER"]
    a, b = (reject.as_dict()["details"][key] for key in ("r1", "r2"))
    assert reject.kind == "rejected"
    assert a["r1_finished"]
    assert a["bos_idx"] <= a["confirm_idx"] < b["bos_idx"] <= b["confirm_idx"]
    assert b["anchor_idx"] <= a["confirm_idx"]
    # Лента остаётся валидной: следующая пара торгуема как обычно.
    pair, = [e for e in events if e.kind == "h1_pair"]
    assert pair.reason == "ENTER_GRID"
    assert len([e for e in events if e.kind == "candidate"]) == 1


@pytest.mark.parametrize("mode", ["ob_only", "ob_first", "best_known_rr"])
@pytest.mark.parametrize("mirror", [False, True])
def test_ob_arbitration(mode, mirror):
    events, candidates, _ = run(mirror, counter_entry=mode)
    event, = candidates
    assert event.plan.limit_price == D("102.70" if mirror else "117.30")
    assert len(event.candidate.zone_refs) == 2
    pair, = [e for e in events if e.kind == "h1_pair"]
    assert pair.reason == "ENTER_OB"
    details = pair.as_dict()["details"]
    assert D(details["ob_rr"]) > D(details["grid_rr"])


def test_reversed_origin_and_reaction_wait():
    events, candidates, _ = run(fib_origin="high")
    assert not candidates and any(e.reason == "RZ_NO_GRID" for e in events)
    assert not run(fib_reaction="reclaim_close")[1]
    event, = run(fib_reaction="deeper_limit", fib_entry=D(".705"))[1]
    assert event.plan.limit_price == D("117.39")


def test_missing_slot_prevents_cross_segment_pair():
    bars = list(counter_bars())
    del bars[-26]
    events = tape(bars, rz.RangeZoneConfig(tick_size=TICK))
    assert not any(e.kind in ("candidate", "h1_pair") for e in events)
