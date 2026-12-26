"""Pre-registered, per-variant evaluation. Missing outcomes never earn zero R."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D
from math import atan2, cos, exp, isfinite, lgamma, log, pi, sin, sqrt
from pathlib import Path
from statistics import correlation, stdev


def stamp(value):
    value = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if value.utcoffset() is None:
        raise ValueError("RZ_NAIVE_TIME")
    return value.astimezone(timezone.utc)


def split_time(times):
    """Choose boundary nearest 60% by count. Do this *before* replaying labels."""
    groups = Counter(stamp(t) for t in times)
    if len(groups) < 2:
        raise ValueError("RZ_SPLIT_UNAVAILABLE")
    n, k, candidates = sum(groups.values()), 0, []
    for t in sorted(groups):
        if k:
            candidates.append((abs(5*k - 3*n), t))
        k += groups[t]
    return min(candidates)[1]


def partition(row, boundary):
    start = stamp(row["decision"])
    entry = stamp(row["filled_at"])
    end = stamp(row["exit_at"])
    if not start <= entry <= end:
        raise ValueError("RZ_TIME_ORDER")
    if start < boundary <= end:
        return "PURGED"
    return "IS" if entry < boundary else "OOS"


def student_sf(t, df):
    """One-sided Student survival for integer df, x = sqrt(df) tan(theta).

    For t >= 1, use the positive series for I_z(df/2,1/2) to avoid
    cancellation of tiny upper tails. Near the origin integrate cos^n
    using the two-step recurrence with closed forms for n=0,1.
    """
    if not isfinite(t) or type(df) is not int or df < 1:
        raise ValueError("RZ_STUDENT_DOMAIN")
    if t < 0:
        return 1 - student_sf(-t, df)
    if t >= 1:
        z = df / (df + t*t)
        if z == 0:
            return 0.0
        a = df / 2
        # B_z(a, 1/2) = z**a/a times a sum of positive terms.
        term = total = 1.
        for k in range(1, 200000):
            term *= z * (a+k-1)/(a+k) * (k-.5)/k
            total += term
            if term <= 1e-16 * total:
                return .5 * exp(a*log(z)-log(a)+lgamma(a+.5)-lgamma(a)-lgamma(.5)) * total
        raise ValueError("RZ_STUDENT_CONVERGENCE")
    theta = atan2(t, sqrt(df))
    a, b = theta, sin(theta)
    c, term = cos(theta), b
    for k in range(2, df):
        term *= c
        a, b = b, ((k-1)*a + term)/k
    integral = a if df == 1 else b
    return .5 - integral * exp(lgamma((df+1)/2)-lgamma(df/2)) / sqrt(pi)


def holm(raw):
    if any(not isfinite(p) or not 0 <= p <= 1 for p in raw.values()):
        raise ValueError("RZ_BAD_P")
    out = {}
    maximum = 0
    for i, name in enumerate(sorted(raw, key=lambda key: (raw[key], key))):
        maximum = max(maximum, raw[name] * (len(raw)-i))
        out[name] = min(1, maximum)
    return out


def avg(values):
    return sum(values, D(0)) / len(values) if values else None


def weekly(points):
    by_week = defaultdict(list)
    for t, value in points:
        year, week, _ = stamp(t).isocalendar()
        by_week[f"{year:04d}-W{week:02d}"].append(value)
    m = {k: avg(by_week[k]) for k in sorted(by_week)}
    values = list(m.values())
    w = len(values)
    std = stdev(values) if w >= 2 else None
    t = float(avg(values) * D(w).sqrt() / std) if std else None
    lag1 = None
    sequence = list(map(float, values))
    if w >= 3 and len(set(sequence[1:])) > 1 and len(set(sequence[:-1])) > 1:
        lag1 = correlation(sequence[:-1], sequence[1:])
    total = sum(values)
    leave_two = [(total - a - b)/(w-2)
                 for a, b in zip(values, values[1:])] if w >= 3 else []
    return {"W": w, "means": m, "t": t, "p": 1. if t is None else student_sf(t, w-1),
            "technical": "RZ_WEEKLY_UNDEFINED" if t is None else None,
            "lag1": lag1, "drop_adjacent_min": min(leave_two, default=None),
            "drop_adjacent_max": max(leave_two, default=None)}


def drawdown(rows):
    running = peak = dd = D(0)
    for row in sorted(rows, key=lambda x: (stamp(x["exit_at"]), x["id"])):
        running += D(row["net_r"])
        peak = max(peak, running)
        dd = max(dd, peak-running)
    return dd


def closed(rows, boundary):
    result, ids = [], set()
    for r in rows:
        if r["id"] in ids:
            raise ValueError("RZ_DUPLICATE_ID")
        ids.add(r["id"])
        if r["status"] != "RESOLVED":
            continue
        if r.get("net_r") is None or not D(r["net_r"]).is_finite():
            raise ValueError("RZ_MISSING_RESULT")
        sample = partition(r, boundary)
        if sample != "PURGED":
            result.append(dict(r, sample=sample))
    return result


def paired_effect(base, decisions, portfolio, boundary):
    """Frozen-opportunity comparison, distinct from the new portfolio ledger."""
    baseline = [x for x in closed(base, boundary) if x["sample"] == "OOS"]
    ledger = [x for x in closed(portfolio, boundary) if x["sample"] == "OOS"]
    points = []
    unknown = []
    for row in baseline:
        decision = decisions.get(row["id"])
        if decision not in ("PASS", "BLOCK"):
            unknown.append(row["id"])
            continue
        delta = -D(row["net_r"]) if decision == "BLOCK" else D(0)
        points.append((row["filled_at"], delta))
    return {"n": len(points), "unknown": unknown, "mean_delta": avg([x for _, x in points]),
            "portfolio_delta": sum(D(x["net_r"]) for x in ledger) - sum(D(x["net_r"]) for x in baseline),
            "weekly": weekly(points)}


def summarize(rows, boundary):
    valid = closed(rows, boundary)
    n = len(valid)
    is_r = [D(x["net_r"]) for x in valid if x["sample"] == "IS"]
    oos_r = [D(x["net_r"]) for x in valid if x["sample"] == "OOS"]
    total = defaultdict(D)
    groups = defaultdict(lambda: defaultdict(list))
    for x in valid:
        total[x["symbol"]] += D(x["net_r"])
        for key in ("symbol", "side", "tf", "source", "depth", "segment", "partial"):
            groups[key][str(x.get(key))].append(D(x["net_r"]))
    top = sorted(total, key=lambda sym: (-total[sym], sym))[:3]
    ex = [(x["filled_at"], D(x["net_r"])) for x in valid if x["symbol"] not in top]
    normal = [(x["filled_at"], D(x["net_r"])) for x in valid]
    faded = [(x["filled_at"], D(x["fade_r"])) for x in valid
             if x.get("fade_r") is not None and x.get("fade_exit") is not None
             and not stamp(x["decision"]) < boundary <= stamp(x["fade_exit"])]
    complete = [D(x["net_r"]) for x in valid if x.get("partial") is False]
    no_ambiguous = [D(x["net_r"]) for x in valid if "AMBIGUOUS_TOUCH" not in x.get("flags", ())]
    stages = defaultdict(Counter)
    for row in rows:
        group = "|".join(str(row.get(k)) for k in ("source", "tf", "side", "scenario", "depth"))
        stages[group].update(row.get("stages", []))
    return {
        "funnel_source_tf_side_scenario_depth": {k: dict(v) for k, v in stages.items()},
        "factor_coverage": dict(Counter(x["factor"] for x in rows if "factor" in x)),
        "opportunities": len(rows), "fills": sum(bool(x.get("filled_at")) for x in rows),
        "statuses": dict(Counter(x["status"] for x in rows)),
        "reasons": dict(Counter(x.get("reason", "") for x in rows)),
        "purged": sum(x["status"] == "RESOLVED" for x in rows) - n,
        "n": n, "n_is": len(is_r), "n_oos": len(oos_r),
        "is_fraction": len(is_r)/n if n else None,
        "mean_is": avg(is_r), "mean_oos": avg(oos_r),
        "mean": avg(is_r+oos_r), "sum": sum(is_r+oos_r, D(0)),
        "cost_r": sum((D(x["cost_r"]) for x in valid if x.get("cost_r") is not None), D(0)),
        "mean_stop_pct": avg([D(x["risk_pct"]) for x in valid if x.get("risk_pct") is not None]),
        "entry_stop_fraction": sum(x.get("entry_stop", False) for x in valid)/n if n else None,
        "max_drawdown_r": drawdown(valid), "weekly": weekly(normal),
        "fade_mean": avg([x for _, x in faded]), "fade_n": len(faded),
        "fade_coverage": len(faded)/n if n else None, "fade_weekly": weekly(faded),
        "ex_top_3": top, "ex_mean": avg([x for _, x in ex]), "ex_weekly": weekly(ex),
        "ex_partial_n": len(complete), "ex_partial_mean": avg(complete),
        "ex_ambiguous_n": len(no_ambiguous), "ex_ambiguous_mean": avg(no_ambiguous),
        "cuts": {k: {name: {"n": len(v), "sum": sum(v), "mean": avg(v)}
                     for name, v in sub.items()} for k, sub in groups.items()},
    }


def evaluate(registry, variants, boundary, *, approved=False):
    """All hypotheses stay in the family even if inputs were absent or invalid."""
    raw = dict.fromkeys(registry["family"], 1.)
    results = {}
    for name in registry["profiles"]:
        var = variants.get(name, {})
        metrics = summarize(var.get("rows", []), boundary)
        reasons = list(var.get("blockers", ()))
        if not approved:
            reasons.append("RZ_RESEARCH_NOT_APPROVED")
        if not var.get("parity"):
            reasons.append("RZ_NO_PARITY")
        if not var.get("data_verified"):
            reasons.append("RZ_UNVERIFIED_DATA")
        if any({"RZ_FILL_VIOLATION", "RZ_GAP_THROUGH_SL"}.intersection(x.get("flags", ()))
               or x.get("reason") in ("RZ_GRID_CHANGE", "RZ_DATA_GAP") for x in var.get("rows", [])):
            reasons.append("RZ_EXECUTION_VIOLATION")
        blocked = bool(reasons)
        if not blocked:
            raw[name] = metrics["weekly"]["p"]
        if name in registry["factors"]:
            effect = paired_effect(var.get("base", []), var.get("decisions", {}),
                                   var.get("rows", []), boundary)
            metrics["increment"] = effect
            if not blocked:
                raw[name + ":delta"] = effect["weekly"]["p"]
            if not effect["n"] or effect["mean_delta"] <= 0:
                reasons.append("OOS_PAIRED")
            if effect["portfolio_delta"] <= 0:
                reasons.append("OOS_PORTFOLIO")
            if effect["unknown"]:
                reasons.append("UNKNOWN_FACTOR")
        if metrics["n"] < 300:
            reasons.append("N_LT_300")
        for key in ("mean_is", "mean_oos", "ex_mean"):
            if metrics[key] is None or metrics[key] <= 0:
                reasons.append(key.upper())
        if metrics["weekly"]["t"] is None or metrics["weekly"]["t"] < 1.5:
            reasons.append("WEEKLY_T")
        if metrics["fade_mean"] is None or metrics["fade_mean"] > 0:
            reasons.append("FADE")
        if (metrics["weekly"]["drop_adjacent_min"] is not None
                and metrics["weekly"]["drop_adjacent_min"] <= 0):
            reasons.append("UNSTABLE_SIGN")
        if abs(metrics["weekly"]["lag1"] or 0) >= .7:
            reasons.append("DEPENDENT_WEEKS_REVIEW")
        results[name] = {"metrics": metrics, "reasons": reasons, "blocked": blocked}
    adjusted = holm(raw)
    for name, result in results.items():
        if adjusted[name] > .05 or adjusted.get(name + ":delta", 0) > .05:
            result["reasons"].append("HOLM")
        result["status"] = "BLOCKED" if result["blocked"] else "REJECT" if result["reasons"] else "GO"
    return {"boundary": boundary.isoformat(), "raw": raw, "holm": adjusted, "variants": results}


def main(argv=None):
    from scripts.measure_rz_baseline import load_registry, read_bundle, write_bundle
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        registry = load_registry(args.registry)
        variants = {}
        baseline = read_bundle(args.run / "base", registry, "base")
        for branch in ("filters", "scenarios"):
            bundle = read_bundle(args.run / branch, registry, branch)
            if bundle["base_hash"] != baseline["hash"]:
                raise ValueError("RZ_MIXED_RUN")
            variants.update(bundle["variants"])
        result = evaluate(registry, variants, stamp(baseline["boundary"]))
        report = "# T1 · SYNTHETIC ONLY\n\n" + "\n".join(
            f"- {k} {r['status']} — {', '.join(r['reasons'])}" for k, r in result["variants"].items())
        write_bundle(args.run / "statistics", registry, "statistics", result, report)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.error(f"BLOCKED {exc}")


if __name__ == "__main__":
    main()
