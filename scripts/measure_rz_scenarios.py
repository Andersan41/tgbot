"""Standalone H-006–009 and separately labelled video diagnostics on CloseFlow."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

from scripts.measure_rz_baseline import (
    Control, Opportunity, branch_cli, digest, portfolio, synthetic_inputs,
)
from scripts.rz_replay import STEP, TTL, rz


def video_profile(registry, tick, ablation=None):
    v = registry["VIDEO_BASELINE_V1"]
    cfg = rz.RangeZoneConfig(tick_size=tick, anchor_event="sweep_after_test", tp_mode="boundary")
    values = rz.to_canonical(cfg)
    del values["tick_size"]
    if values != v["params"]:
        raise ValueError("RZ_VIDEO_DRIFT")
    changes = {} if ablation is None else v["ablation_overrides"][ablation].copy()
    video = changes.pop("video", True)
    return replace(cfg, **changes), video


def tape(bars, cfg, *, video=False, tick=None):
    """Supply expected slots, including gaps, and only then replay emitted plans."""
    flow = None
    expected = None
    for b in bars:
        if flow is None:
            flow = rz.CloseFlow(cfg, symbol=b.symbol, video=video)
            expected = b.open_ts
        if b.tf != rz.TF.M15 or b.symbol != flow.symbol or b.open_ts < expected:
            raise ValueError("RZ_BAD_STREAM")
        while expected < b.open_ts:
            flow.on_slot(expected + STEP, None, tick=None if tick is None else tick(expected))
            expected += STEP
        slot = rz.Slot15(b.open_ts, b.o, b.h, b.l, b.c, b.v)
        flow.on_slot(expected + STEP, slot, tick=None if tick is None else tick(expected))
        expected += STEP
    return flow.events if flow else ()


def project(events, bars, spec, *, tick=None, model_risk=False):
    """Join each versioned plan only to its own cancellation and next M15 slots."""
    bars = tuple(bars)
    by_close = {b.open_ts+STEP: (i, b) for i, b in enumerate(bars)}
    cancellations, selected, streams = {}, {}, {}
    for event in events:
        c = event.candidate
        if c is None or c.scenario_id != spec["scenario"]:
            continue
        variant = c.variant_id.split("/")[0]
        if "variant" in spec and spec["variant"] != variant:
            continue
        if event.kind == "cancel":
            cancellations.setdefault(c.candidate_id, event.available_utc)
            continue
        if event.kind not in ("candidate", "rejected"):
            continue
        if c.candidate_id in selected:
            raise ValueError("RZ_DUPLICATE_ID")
        t = event.available_utc
        i, signal = by_close[t]
        if signal.symbol != c.symbol or c.as_of_utc > t:
            raise ValueError("RZ_EVENT_PROVENANCE")
        data = event.as_dict()
        zones = data.get("zones", [])
        source = "+".join(sorted({z["zone_kind"] for z in zones})) or c.variant_id
        mid = (data.get("dr") or {}).get("eq") if variant == "trend" else None
        reject = event.reason if event.kind == "rejected" or not data["eligible"] else None
        if variant == "trend" and mid is None and not reject:
            reject = "RZ_MISSING_MID"
        selected[c.candidate_id] = Opportunity(
            c.candidate_id, c.symbol, t, c.side.value, c.plan,
            D(data["tick"]) if tick is None else tick, signal.c,
            scenario=c.scenario_id.value, source=source, segment=c.segment_id,
            depth=c.h4_zone_depth, partial=c.partial_htf_bucket or data["partial_htf_bucket"],
            midpoint=D(mid) if mid is not None else None, reject=reject,
            risk_available=model_risk)
        streams[c.candidate_id] = bars[i+1:i+1+TTL//STEP]
    return [replace(op, cancel_at=cancellations.get(key)) for key, op in selected.items()], streams


def h002_difference(ops, reference):
    """Compare event geometry, not profile-specific hashes or profit."""
    def comparable(op):
        p = op.plan
        return (op.symbol, op.decision, op.side, p.reference_entry, p.sl, p.tp2)
    if reference is None:
        return {"blocked": "RZ_NO_H002_REFERENCE"}
    current = {comparable(op) for op in ops if op.plan and not op.reject}
    old = {comparable(op) for op in reference if op.plan and not op.reject}
    return {"added": len(current-old), "removed": len(old-current),
            "shared": len(current & old), "blocked": None if current != old else "RZ_H002_DUPLICATE"}


def measure_profiles(reg, boundary, bars, ict_inputs, *, h002=None, tick=D(".05"),
                     model_risk=False, schedule=None):
    bars = tuple(bars)
    control = Control(reg)
    base_ops, base_streams = ict_inputs
    cfg = rz.RangeZoneConfig(tick_size=tick)
    events = tape(bars, cfg, tick=schedule)
    output = {}
    for name, spec in reg["profiles"].items():
        if name in reg["factors"]:
            continue
        ops, windows = project(events, bars, spec, tick=schedule, model_risk=model_risk)
        blockers = []
        comparison = None
        if spec.get("require_h002_difference"):
            comparison = h002_difference(ops, h002)
            if comparison["blocked"]:
                blockers.append(comparison["blocked"])
        if not ops:
            blockers.append("RZ_NO_CANDIDATES")
        rows = [] if blockers else portfolio(ops, windows, boundary, control)
        combined = [] if blockers else portfolio([*base_ops, *ops], {**base_streams, **windows},
                                                 boundary, control)
        output[name] = {"rows": rows, "blockers": blockers, "h002": comparison,
                        "opportunity_ids": [op.id for op in ops],
                        "after_ict": [x for x in combined if x["scenario"] != rz.Scenario.ICT]}
    diagnostics = video_diagnostics(reg, boundary, bars, tick, model_risk, schedule)
    return {"variants": output, "video_diagnostics": diagnostics,
            "flow_hash": digest([e.as_dict() for e in events]), "bars_hash": digest(bars)}


def video_diagnostics(reg, boundary, bars, tick, model_risk=False, schedule=None):
    control = Control(reg)
    diagnostics = {}
    for name in [None, *reg["VIDEO_BASELINE_V1"]["ablation_overrides"]]:
        cfg, video = video_profile(reg, tick, name)
        stream = tape(bars, cfg, video=video, tick=schedule)
        ops, windows = project(stream, bars, reg["profiles"]["H-008"],
                               tick=schedule, model_risk=model_risk)
        diagnostics[name or "VIDEO_BASELINE_V1"] = {
            "profile_hash": digest([cfg, video]), "events": len(stream),
            "tape_hash": digest([e.as_dict() for e in stream]),
            "rows": portfolio(ops, windows, boundary, control),
            "reason": None if ops else "RZ_NO_CANDIDATES",
        }
    return diagnostics


def synthetic(short=False, negative=False):
    # Weekly calendar origin. Every H4 is built from sixteen separate closed M15.
    initial = [(104,106,103,104)]*16 + [
        (104,110,103,106), (106,107,104,105), (105,106,101,102),
        (102,103,101.5,102), (102,107,102,106), (106,108,105,107),
        (107,108,104,106), (106,107,100,105), (105,121,104,119),
        (119,120,114,116), (116,117,112,115), (115,116,105,106)]
    hours = [b for b in initial for _ in range(4)]
    hours += [(106,107,104,105), (105,106,103,105), (105,107,104,106),
              (106,108,105,107), (107,107.5,104,105), (105,106,102,104),
              (104,111,103,110), (110,111,106.01 if negative else 105.5,108)]
    t=rz.utc(2026,1,5)
    slots=[]
    for o,h,l,c in hours:
        for _ in range(4):
            prices = map(lambda x:D(str(x)), (o,h,l,c))
            if short:
                a,b,d,e=prices
                prices = [D(220)-q for q in (a,d,b,e)]
            slots.append(rz.Slot15(t,*prices,D(12)))
            t+=timedelta(minutes=15)
    return slots


def synthetic_bars(*, strict_pivots=False):
    """Known OHLC path. Expand each H4 into sixteen closed M15 observations."""
    start = rz.utc(2025, 1, 6)
    path = [100, 101, 98, 101, 104, 100, 97, 101, 99, 101, 105, 103, 98, 100,
            102, 101, 100, 104, 108, 110, 107, 103, 101, 104, 106, 109, 111, 108,
            106, 103, 100, 99, 96, 95, 97, 99, 102, 106, 104, 102, 100, 97, 96,
            94, 98, 101, 104, 108, 107, 106, 104, 101, 100, 102, 107, 111]
    for i, (a, b) in enumerate(zip(path, path[1:])):
        points = [D(a) + D(b-a) * j/16 for j in range(17)]
        points = [rz.round_away_from_entry(p, D(".05"), 1) for p in points]
        for j, (o, c) in enumerate(zip(points, points[1:])):
            t = start + (16*i+j)*STEP
            # Equal adjacent wicks have no strict pivot. Perturb by 0/1/2 ticks
            # for a second path with independently confirmable structural targets.
            wick = D(".10") + (D(".05")*(i % 3) if strict_pivots else D(0))
            yield rz.Bar("SYN-0", rz.TF.M15, int(t.timestamp())//900, t,
                         o, max(o,c)+wick, min(o,c)-wick, c, D(10), present_15m=1)


def video_bars(short=False, negative=False):
    """Synthetic direct and mirrored fixtures, with a final executable slot."""
    slots = synthetic(short, negative)
    symbol = "BTC/USDT"
    for b in slots:
        yield rz.Bar(symbol, rz.TF.M15, int(b.open_ts.timestamp())//900, b.open_ts,
                     b.o, b.h, b.l, b.c, b.v, present_15m=1)
    t = slots[-1].open_ts + STEP
    last = (112, 113, 98, 99) if short else (108, 122, 107, 121)
    yield rz.Bar(symbol, rz.TF.M15, int(t.timestamp())//900, t, *map(D, last),
                 D(10), present_15m=1)


def counter_bars(mirror=False, *, execution=True):
    """Two descending H1 structures in the premium of one active bullish H4."""
    prefix = synthetic()
    slots = prefix[:27*16]
    pattern = prefix[16*16:27*16:16]

    def wave(ceiling):
        for x in pattern:
            yield tuple(D(ceiling) - (q-100)*D(".1") for q in (x.o, x.l, x.h, x.c))

    hours = [("119.55", "119.7", "119.4", "119.55")] * 64
    hours += list(wave(120))
    hours += [("118.5", "118.6", "117.4", "117.6"), ("117.6", "117.7", "117.25", "117.3")]
    hours += list(wave(118))
    for prices in hours:
        for _ in range(4):
            slots.append(rz.Slot15(slots[-1].open_ts+STEP, *map(D, prices), D(12)))
    if execution:
        for prices in [("116.5", "117.2", "116.3", "117"), ("117", "117", "110.4", "110.5")]:
            slots.append(rz.Slot15(slots[-1].open_ts+STEP, *map(D, prices), D(12)))
    for b in slots:
        ohlc = (220-b.o, 220-b.l, 220-b.h, 220-b.c) if mirror else (b.o, b.h, b.l, b.c)
        yield rz.Bar("SYN-PAIR", rz.TF.M15, int(b.open_ts.timestamp())//900, b.open_ts,
                     *ohlc, b.v, present_15m=1)


def measure(reg, base, boundary):
    data = measure_profiles(reg, boundary, synthetic_bars(strict_pivots=True),
                            synthetic_inputs(reg), model_risk=True)
    # Run H-009 on its own frozen path at the shared calendar split. Keep the mirrored
    # counterpart as a separate diagnostic, never combine two identical prices.
    for mirror in (False, True):
        bars = tuple(counter_bars(mirror))
        cfg = rz.RangeZoneConfig(tick_size=D(".01"))
        events = tape(bars, cfg)
        ops, streams = project(events, bars, reg["profiles"]["H-009"], model_risk=True)
        rows = portfolio(ops, streams, boundary, Control(reg))
        base_ops, base_streams = synthetic_inputs(reg)
        combined = portfolio([*base_ops, *ops], {**base_streams, **streams}, boundary, Control(reg))
        branch = {"bars_hash": digest(bars), "rows": rows,
                  "after_ict": [r for r in combined if r["scenario"] != rz.Scenario.ICT],
                  "blockers": [] if ops else ["RZ_NO_CANDIDATES"],
                  "opportunity_ids": [op.id for op in ops]}
        if mirror:
            data["counter_mirror"] = branch
        else:
            data["variants"]["H-009"] = branch
    # Separate observations, not pooled with H-008 or an ICT comparison.
    data["synthetic_video_pairs"] = {}
    for short, name in ((False, "LONG"), (True, "SHORT")):
        for negative in (False, True):
            window = tuple(video_bars(short, negative))
            key = name + ("_MISS" if negative else "")
            data["synthetic_video_pairs"][key] = video_diagnostics(
                reg, boundary, window, D(".01"), model_risk=True)
    return data


def main(argv=None):
    branch_cli("scenarios", measure, argv)


if __name__ == "__main__":
    main()
