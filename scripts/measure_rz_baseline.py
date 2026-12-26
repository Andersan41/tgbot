"""Offline T1 control on frozen scanner inputs. No bot, data fetches or live config.

The executable demonstration uses only embedded synthetic observations.
Real measurements require a separately accepted scanner input tape and a
verified universe. A manifest by itself cannot authorize an experiment.
"""
from __future__ import annotations

import argparse
import builtins
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from itertools import groupby
import json
import logging
from pathlib import Path
import platform
import sys
from types import SimpleNamespace as NS

from execution.costs import CostParams
from scripts.rz_replay import ROOT, STEP, execution_gates, fade, plan_economics, replay, rz, economics, sign
from scripts.rz_statistics import split_time, stamp


REGISTRY = Path(__file__).with_name("rz_experiments.json")
GATES = ("indicators", "compression_regime", "direction_filter", "symbol_filter",
         "confluence_mode", "sl_tp", "direction_check", "symbol_overrides",
         "entry_zone", "htf_bias", "range_half", "portfolio_admission")


def encode(value):
    return json.dumps(value, default=rz.to_canonical, sort_keys=True, allow_nan=False,
                      ensure_ascii=False, separators=(",", ":")).encode()


def digest(value):
    return sha256(encode(value)).hexdigest()


def load_registry(path=REGISTRY):
    reg = json.loads(Path(path).read_bytes())
    if digest(reg) != "d759b7aae46f285b05a0b9b57e8d832bce434ae423ed720d9bb97cf4184c8bd3":
        raise ValueError("RZ_REGISTRY_DRIFT")
    family = [*reg["profiles"], *(f"{name}:delta" for name in reg["factors"])]
    if reg["family"] != family or len(set(family)) != 10:
        raise ValueError("RZ_FAMILY")
    for key, factor in reg["factors"].items():
        assert_single_factor(reg["control"], reg["profiles"][key], factor)
    return reg


def assert_single_factor(base, profile, factor):
    diff = [k for k in set(base) | set(profile) if k not in base or k not in profile
            or encode(base[k]) != encode(profile[k])]
    if diff != [factor] or base.get(factor) is not False or profile.get(factor) is not True:
        raise ValueError("RZ_NON_SINGLE_FACTOR")


def _ns(value):
    return NS(**{k: _ns(v) for k, v in value.items()}) if isinstance(value, dict) else value


def _offline_module(label, path, bindings):
    """Load original pure algorithms with dependency injection local to this module.

    No global monkeypatches. Reject unexpected project imports so that changing
    a dependency cannot implicitly activate settings or a live service.
    """
    def resolve(name, globals=None, locals=None, fromlist=(), level=0):
        if name in bindings and fromlist and not level:
            return bindings[name]
        if name not in {"__future__", "dataclasses", "typing", "math", "datetime",
                        "pandas", "execution.costs"} or level:
            raise ImportError(f"RZ_UNREVIEWED_DEPENDENCY {name}")
        return builtins.__import__(name, globals, locals, fromlist, level)

    spec = spec_from_file_location(label, ROOT / path)
    module = module_from_spec(spec)
    module.__builtins__ = dict(vars(builtins), __import__=resolve)
    sys.modules[label] = module
    spec.loader.exec_module(module)
    return module


class Control:
    """Run the unmodified PatternEngine, evaluator and RiskEngine on snapshots.

    Inputs such as compression, final post-quote geometry, context, direction
    and portfolio gates are required frozen observations, never assumed PASS.
    """
    def __init__(self, registry):
        self.cfg = _ns(registry["ict"])
        self.costs = CostParams(**registry["protocol"]["synthetic_costs"])
        logger = logging.Logger("rz-offline")
        logger.addHandler(logging.NullHandler())
        bindings = {"config.settings": NS(config=self.cfg), "loguru": NS(logger=logger),
                    "risk.trade_economics": economics}
        bindings["market_structure.structure"] = _offline_module(
            "_rz_structure", "market_structure/structure.py", bindings)
        bindings["risk.sl_policy"] = _offline_module("_rz_bounds", "risk/sl_policy.py", bindings)
        self.pattern = _offline_module("_rz_pattern", "strategy/pattern_engine.py", bindings).pattern_engine
        self.evaluator = _offline_module("_rz_signal", "strategy/signal_evaluator.py", bindings)
        self.risk = _offline_module("_rz_risk", "risk/engine.py", bindings)

    def assess(self, op, active, swept):
        snap, p = op.ict, op.plan
        if not snap:
            return "RZ_NO_ICT_TAPE", None, {}
        audit = {"gates": snap["gates"], "quote": snap["quote"]}
        for gate in GATES:
            if snap["gates"].get(gate) is not True:
                return "RZ_GATE_" + gate, None, audit
        inputs = dict(snap["pattern"])
        inputs["sweeps"] = [x for x in inputs["sweeps"]
                            if not swept(op, D(str(x.swept_level)), x.type)]
        setup = self.pattern.detect(**inputs)
        audit["setup"] = asdict(setup)
        if not setup.detected or not setup.is_reversal:
            return "RZ_NO_REVERSAL", None, audit
        want = "buy" if sign(op.side) == 1 else "sell"
        if setup.direction != want:
            return "RZ_DIRECTION_MISMATCH", None, audit
        htf = snap["htf"]
        want_htf = "bullish" if want == "buy" else "bearish"
        penalty = self.cfg.htf_mismatch if htf in ("bullish", "bearish") and htf != want_htf else 1.
        probability = dict(setup=setup, context_score=snap["context"], htf_result=NS(direction=htf),
                           htf_penalty=penalty, mtf_aligned=snap["mtf_aligned"])
        prob, confidence = self.evaluator.estimate_p_tp(**probability)
        if any(x.type == want_htf and x.sweep_count >= 2 for x in inputs["sweeps"]):
            prob = min(.85, prob + self.cfg.double_sweep_boost_p_tp)
            confidence = min(.85, prob)
        audit["probability"] = dict(context=snap["context"], htf=htf, penalty=penalty,
                                    mtf_aligned=snap["mtf_aligned"], p_tp=prob, confidence=confidence)
        state = self.risk.PortfolioState(len(active), float(sum(x[1] for x in active.values())),
                                         self.cfg.max_active_signals, self.cfg.max_portfolio_risk_pct)
        args = dict(portfolio=state, entry_price=float(p.reference_entry), sl=float(p.sl),
                    tp=float(p.tp2), atr_pct=snap["atr_pct"], p_tp=prob, confidence=confidence,
                    mss_quality=setup.mss_score, atr=inputs["atr"], sl_source=p.sl_source,
                    direction=want, tp1=None if p.tp1 is None else float(p.tp1),
                    partial_share=float(p.partial_share), costs=self.costs)
        decision = self.risk.risk_engine.evaluate(**args)
        audit["risk_args"] = dict(args, portfolio=asdict(state), costs=asdict(self.costs))
        audit["risk_decision"] = asdict(decision)
        audit["marked"] = [(x.swept_level, x.type) for x in inputs["sweeps"] if x.type == want_htf]
        if not decision.should_trade:
            return "RZ_RISK_DENIED", None, audit
        return None, D(str(decision.risk_pct)), audit


@dataclass(frozen=True)
class Opportunity:
    id: str
    symbol: str
    decision: datetime
    side: str
    plan: rz.Plan | None
    tick: object
    signal_close: D
    scenario: str = "ICT_REVERSAL"
    tf: str = "4h"
    source: str = "ICT"
    segment: str = ""
    depth: D | None = None
    partial: bool = False
    midpoint: D | None = None
    cancel_at: datetime | None = None
    reject: str | None = None
    risk_available: bool = False
    ict: dict = field(default_factory=dict)
    factors: dict = field(default_factory=dict)
    causal_level: D | None = None


def choose(items):
    """Select before real risk, without replacing a denied winner."""
    base = [op for op, _ in items if op.scenario == "ICT_REVERSAL"]
    if base:
        return base[0], "RZ_BASE_PRIORITY"
    if len({op.side for op, _ in items}) != 1:
        return None, "RZ_SIDE_CONFLICT"
    return min(items, key=lambda pair: (-pair[1], pair[0].id))[0], "RZ_LOST_PRIORITY"


def _resolve(op, bars, costs):
    if any(b.symbol != op.symbol for b in bars):
        raise ValueError("RZ_FOREIGN_BAR")
    p = op.plan
    # A2: пороги — та же функция, что у восстановления (resolve_pending).
    kw = dict(tick=op.tick, costs=costs, cancel_at=op.cancel_at, signal_close=op.signal_close,
              midpoint=op.midpoint, **execution_gates(op.scenario))
    out = replay(p, op.side, bars, **kw)
    mirror = fade(p, op.side, bars, out, tick=op.tick, costs=costs)
    one = replay(replace(p, tp1=None, partial_share=D(0)), op.side, bars, **kw)
    one_mirror = fade(p, op.side, bars, one, tick=op.tick, costs=costs, single=True)
    return dict(asdict(out), fade_r=mirror.net_r, fade_exit=mirror.exit_at, fade_status=mirror.status,
                direct_single=one.net_r, fade_single=one_mirror.net_r,
                entry_stop=out.reason == "SL" and out.exit_at <= out.filled_at + STEP)


def portfolio(opportunities, streams, boundary, control, decisions=None):
    """Process decisions chronologically. Exit information is released only at observed_at.

    Streams map candidate ID to the corresponding M15 window. New models use
    one unit of synthetic exposure, never the ICT Kelly estimate.
    """
    active, history, marks, rows, seen = {}, {}, [], [], set()
    pending_oos = True
    cfg = control.cfg
    halted = False
    ordered = sorted(opportunities, key=lambda x: x.decision)  # preserve scanner order on ties
    for when, slot in groupby(ordered, key=lambda x: x.decision):
        if pending_oos and when >= boundary:
            active.clear()
            history.clear()
            marks.clear()
            pending_oos = False
        for sym, (r, risk) in list(active.items()):
            if r["observed_at"] is not None and r["observed_at"] <= when:
                if {"RZ_GAP_THROUGH_SL", "RZ_FILL_VIOLATION"}.intersection(r["flags"]):
                    halted = True
                if r["status"] in ("RESOLVED", "CANCELLED", "UNFILLED"):
                    del active[sym]

        def swept(op, level, kind):
            return any(expiry > when and key == (op.symbol, op.tf, kind)
                       and abs(old-level)*100 <= D(str(cfg.level_tolerance_pct))*old
                       for expiry, key, old in marks)

        by_symbol = {}
        for op in slot:
            if not op.id or op.id in seen:
                raise ValueError("RZ_DUPLICATE_ID")
            seen.add(op.id)
            by_symbol.setdefault(op.symbol, []).append(op)
        for symbol, group in by_symbol.items():
            items, records = [], {}
            for op in group:
                row = {"id": op.id, "symbol": op.symbol, "decision": op.decision, "side": op.side,
                       "scenario": op.scenario, "tf": op.tf, "source": op.source, "segment": op.segment,
                       "depth": op.depth, "partial": op.partial, "status": "REJECTED",
                       "reason": op.reject, "stages": ["detected"], "factors": op.factors}
                rows.append(row)
                records[op.id] = row
                if row["reason"]:
                    continue
                if op.plan is None or op.plan.earliest_open_utc != when:
                    row["reason"] = "RZ_NO_CURRENT_PLAN"
                    continue
                if op.cancel_at is not None and op.cancel_at <= when:
                    row["reason"] = "RZ_VERSION"
                    continue
                if decisions is not None:
                    verdict = decisions.get(op.id, "UNKNOWN")
                    if verdict not in ("PASS", "BLOCK", "UNKNOWN"):
                        raise ValueError("RZ_BAD_FACTOR_DECISION")
                    row["factor"] = verdict
                    if verdict == "BLOCK" or (verdict == "UNKNOWN" and op.scenario != rz.Scenario.ICT):
                        row["reason"] = "RZ_FACTOR_" + verdict
                        continue
                    if verdict == "UNKNOWN":
                        # Preserve the ICT path. This cannot contribute a measured delta.
                        row["technical_warning"] = "RZ_NO_CONTEXT"
                if halted or symbol in active:
                    row["reason"] = "RZ_HALT" if halted else "RZ_SYMBOL_BUSY"
                    continue
                if op.scenario != rz.Scenario.ICT and op.tf != "4h":
                    row["reason"] = "RZ_BAD_TF"
                    continue
                last = history.get((symbol, op.tf))
                if last:
                    args = (op.tf, cfg.cooldown_minutes, cfg.tf_multiplier)
                    elapsed = when - last[0]
                    block = control.evaluator.dedup_block_window(last[0], when, last[1], op.side, *args)
                    if block or elapsed < timedelta(minutes=control.evaluator.get_cooldown_minutes(*args)):
                        row["reason"] = "RZ_COOLDOWN"
                        continue
                if op.causal_level is not None and swept(
                        op, op.causal_level, "bullish" if sign(op.side) == 1 else "bearish"):
                    row["reason"] = "RZ_ALREADY_SWEPT"
                    continue
                row["stages"].append("eligible")
                try:
                    ec = plan_economics(op.plan, op.side, control.costs)
                except ValueError as exc:
                    row["reason"] = str(exc)
                    continue
                row.update(plan=asdict(op.plan), economics=asdict(ec))
                row["stages"].append("planned")
                gates = execution_gates(op.scenario)
                if ec.payout_r <= ec.cost_r or ec.rr2 < gates["base_min_rr"] or (
                        gates["strict_net"] and ec.rr_net < op.plan.min_rr):
                    row["reason"] = "RZ_RR_NET_LOW"
                    continue
                if op.scenario == rz.Scenario.ICT:
                    reason, risk, audit = control.assess(op, active, swept)
                    row.update(audit=audit, risk=risk)
                    if reason:
                        row["reason"] = reason
                        continue
                items.append((op, ec.rr_net))
            if not items:
                continue
            winner, reason = choose(items)
            for op, _ in items:
                if op is not winner:
                    records[op.id]["reason"] = reason
            if winner is None:
                continue
            op = winner
            row = records[op.id]
            row["stages"].append("selected")
            units = row.get("risk", D(1))
            if not op.risk_available or len(active) >= cfg.max_active_signals or (
                    sum(x[1] for x in active.values()) + units > D(str(cfg.max_portfolio_risk_pct))):
                row["reason"] = "RZ_RISK_DENIED"
                continue
            row["sizing"] = "ICT" if op.scenario == rz.Scenario.ICT else "UNSIZED"
            result = _resolve(op, streams[op.id], control.costs)
            row.update(result)
            if row["status"] == "REJECTED":
                continue
            row["stages"].append("submitted")
            if row["fill"] is not None:
                row["stages"].append("filled")
            if row["status"] == "RESOLVED":
                row["stages"].append("resolved")
            active[symbol] = row, units
            history[symbol, op.tf] = when, op.side
            levels = row.get("audit", {}).get("marked", [])
            if op.causal_level is not None:
                levels = [(op.causal_level, "bullish" if sign(op.side) == 1 else "bearish")]
            for level, kind in levels:
                expiry = when + cfg.level_ttl_bars * rz.duration(op.tf)
                marks.append((expiry, (symbol, op.tf, kind), D(str(level))))
    return rows


def synthetic_inputs(registry):
    """Small deterministic snapshots for offline API and CLI contract tests.

    Gate booleans and detector inputs below are fixture *inputs*. They are not
    historical scan results. No mode permits feeding real quotes to this CLI.
    """
    opportunities, streams = [], {}
    for i in range(10):
        symbol = "SYN-" + str(i % 5)
        t = rz.utc(2025, 1, 6) + timedelta(weeks=i)
        s = 1 if i % 2 == 0 else -1
        side, kind = ("LONG", "bullish") if s == 1 else ("SHORT", "bearish")
        sweep = NS(type=kind, candle_index=15, is_valid=True, strength=.85, reclaim_candles=1,
                   volume_ratio=2., sweep_count=2 if i == 0 else 1, swept_level=100-s)
        event = NS(type=kind, candle_index=17, mss_score=80., causality_score=.9)
        pattern = dict(sweeps=[sweep], structure=NS(trend="ranging", last_mss=event),
                       order_blocks=[], fvgs=[], current_price=100., atr=1.,
                       candle_quality=NS(is_displacement=True, body_pct=1., body_atr_ratio=1.))
        snap = dict(pattern=pattern, gates=dict.fromkeys(GATES, True),
                    context=0., htf=kind, mtf_aligned=False, atr_pct=1.,
                    quote={"original": "100", "ticker": None, "rebuilt": False,
                           "final_sl_source": "sweep_extreme", "source": "model_15m"})
        p = rz.Plan(rz.Entry.BASE, D(100), None, t, None, D(100-s), "sweep_extreme",
                    D(1), D(100+4*s), D(100-s), D(100+2*s), D(100+4*s),
                    D(".5"), D("1.5"), D(6), digest(registry["protocol"]["synthetic_costs"]))
        from scripts.measure_rz_filters import evidence

        def signal_bar(age, op, close, volume):
            start = t - timedelta(hours=4*age)
            return rz.Bar(symbol, rz.TF.H4, int(start.timestamp())//14400, start,
                          D(op), D(max(op, close)), D(min(op, close)),
                          D(close), D(volume), present_15m=16)
        previous = signal_bar(2, 100-s, 100-2*s, 10)
        current = signal_bar(1, 100-2*s, 100, 16 if i % 4 < 2 else 15)
        factors = evidence(
            side=side, day_position=D(".5") + D(".25")*s*(1 if i % 3 == 1 else -1),
            previous=previous, current=current, decision=t, volume_verified=True,
            causal_level=D(100-s), segment="syn", tick=D(".05"),
            reclaim=dict(event_id=f"event-{i}", symbol=symbol, segment="syn", side=side,
                         level=D(100-s), known_at=t, continuous=True, role_unchanged=True,
                         kind="DEVIATION_RECLAIM" if i % 2 == 0 else "TOUCH_REJECT"))
        op = Opportunity(f"SYN-{i}", symbol, t, side, p, D(".05"), D(100),
                         risk_available=True, ict=snap, factors=factors, segment="syn")
        opportunities.append(op)
        win = i % 3 != 1
        extreme = 100 + (4 if win else -1)*s
        streams[op.id] = (rz.Bar(symbol, rz.TF.M15, int(t.timestamp())//900, t,
                                 D(100), D(max(100, extreme)), D(min(100, extreme)),
                                 D(extreme), D(10), present_15m=1),)
    return opportunities, streams


def source_hashes():
    names = ["strategy/pattern_engine.py", "strategy/signal_evaluator.py",
             "market_structure/structure.py", "execution/costs.py", "execution/exits.py",
             "risk/engine.py", "risk/trade_economics.py", "risk/sl_policy.py",
             "scripts/rz_statistics.py", "scripts/rz_replay.py",
             "scripts/measure_rz_baseline.py", "scripts/measure_rz_scenarios.py",
             "scripts/measure_rz_filters.py"]
    names += sorted(p.relative_to(ROOT).as_posix()
                    for p in (ROOT/"market_structure/range_zones").glob("*.py"))
    return {name: sha256((ROOT/name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for name in names}


def write_bundle(out, reg, branch, data, report=None):
    """Create-once output. The checksum file is the final commit marker."""
    out.mkdir(parents=True, exist_ok=False)
    bundle = dict(data, synthetic=True, branch=branch, registry_hash=digest(reg),
                  source_hashes=source_hashes(), python=platform.python_version(),
                  cost_snapshot=reg["protocol"]["synthetic_costs"])
    bundle["hash"] = digest(bundle)
    outputs = {"bundle.json": encode(bundle)}
    if report:
        outputs["verdict.md"] = report.encode()
    tables = {"opportunities": [], "plans": [], "fills": [], "outcomes": []}
    sets = data.get("variants", {"B": data} if "rows" in data else {})
    for key, subset in sets.items():
        for row in subset.get("rows", []):
            common = {"profile": key, "id": row["id"]}
            tables["opportunities"].append(dict(common, **{k: row[k] for k in (
                "symbol", "side", "decision", "source", "tf", "stages", "reason")}))
            if "submitted" in row["stages"]:
                tables["plans"].append(dict(common, plan=row["plan"]))
                tables["outcomes"].append(dict(common, **{k: row[k] for k in (
                    "status", "reason", "legs", "net_r", "cost_r", "flags", "fade_r", "fade_status")}))
            if "filled" in row["stages"]:
                tables["fills"].append(dict(common, fill=row["fill"], filled_at=row["filled_at"]))
    if sets:
        outputs.update({f"{name}.json": encode(rows) for name, rows in tables.items()})
    for name, content in outputs.items():
        (out/name).write_bytes(content)
    (out/"sha256.json").write_bytes(encode({k: sha256(v).hexdigest() for k, v in outputs.items()}))


def read_bundle(out, reg, branch):
    checks = json.loads((out/"sha256.json").read_bytes())
    names = {"bundle.json", "opportunities.json", "plans.json", "fills.json", "outcomes.json"}
    if set(checks) != names:
        raise ValueError("RZ_INCOMPLETE_BUNDLE")
    for name, expected in checks.items():
        content = (out/name).read_bytes()
        if sha256(content).hexdigest() != expected:
            raise ValueError("RZ_INPUT_HASH")
        if name == "bundle.json":
            obj = json.loads(content)
    saved = obj.pop("hash")
    if (saved != digest(obj) or obj.get("synthetic") is not True
            or obj["registry_hash"] != digest(reg) or obj["branch"] != branch
            or obj["source_hashes"] != source_hashes()):
        raise ValueError("RZ_INCOMPATIBLE_BUNDLE")
    obj["hash"] = saved
    return obj


def synth_base(reg):
    ops, bars = synthetic_inputs(reg)
    split = split_time(x.decision for x in ops)
    frozen = [asdict(op) for op in ops]
    input_hash = sha256(json.dumps([frozen, bars], sort_keys=True, default=lambda x:
                        vars(x) if isinstance(x, NS) else rz.to_canonical(x)).encode()).hexdigest()
    rows = portfolio(ops, bars, split, Control(reg))
    return {"boundary": split.isoformat(), "inputs_sha256": input_hash, "rows": rows}


def branch_cli(branch, fn, argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    parser.add_argument("--out", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
        reg = load_registry(args.registry)
        baseline = read_bundle(args.base, reg, "base")
        reconstructed = synth_base(reg)
        if any(encode(baseline[k]) != encode(v) for k, v in reconstructed.items()):
            raise ValueError("RZ_CONTROL_MISMATCH")
        data = fn(reg, baseline, stamp(baseline["boundary"]))
        write_bundle(args.out, reg, branch, dict(data, base_hash=baseline["hash"]))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.error(f"BLOCKED {exc}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--synthetic", action="store_true")
    inputs.add_argument("--manifest", type=Path)
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        reg = load_registry(args.registry)
        if args.manifest:
            universe = json.loads(args.manifest.read_bytes())
            if universe.get("status") != "READY" or len(universe.get("expected_symbols", ())) != 35:
                raise ValueError("RZ_UNIVERSE35_NOT_READY")
            raise ValueError("RZ_T0_ACCEPTANCE_AND_VERIFIED_ICT_TAPE_REQUIRED")
        write_bundle(args.out, reg, "base", synth_base(reg))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.error(f"BLOCKED {exc}")


if __name__ == "__main__":
    main()
