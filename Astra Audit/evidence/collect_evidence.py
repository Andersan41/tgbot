"""Astra Audit v1.0: read-only source analysis; writes only beside this file.

Run from any directory with: python -B "Astra Audit/evidence/collect_evidence.py"
SQLite is opened mode=ro, then backed up into RAM for a consistent snapshot.
No bot entry points, exchange clients, database wrappers or pickle models run.
"""
from __future__ import annotations

import ast
import collections
import hashlib
import json
import math
import os
import pathlib
import re
import runpy
import sqlite3
import statistics
import subprocess
import sys
from datetime import datetime, timezone

OUT = pathlib.Path(__file__).resolve().parent
ROOT = OUT.parent.parent


def save(name, obj):
    (OUT / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dt(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def avg(items):
    items = [x for x in items if x is not None]
    return statistics.mean(items) if items else None


def summary(rows):
    closed = [r for r in rows if r["pnl_pct"] is not None and r["status"] != "OPEN"]
    wins = [r for r in closed if r["pnl_pct"] > 0]
    losses = [r for r in closed if r["pnl_pct"] < 0]
    gp = sum(r["pnl_pct"] for r in wins)
    gl = -sum(r["pnl_pct"] for r in losses)
    rp = sum(r["r_net"] for r in wins)
    rl = -sum(r["r_net"] for r in losses)
    n = len(closed)
    p = len(wins) / n if n else None
    ci = None
    if n:
        z = 1.96
        centre = (p + z*z/(2*n)) / (1+z*z/n)
        half = z * math.sqrt(p*(1-p)/n+z*z/(4*n*n)) / (1+z*z/n)
        ci = [centre-half, centre+half]
    return {
        "n": len(rows), "closed": n, "open": len(rows)-n,
        "statuses": dict(collections.Counter(r["status"] for r in rows)),
        "positive_net": len(wins), "negative_net": len(losses), "positive_rate": p,
        "positive_rate_wilson95_iid_only": ci,
        "sum_net_price_pct": gp-gl, "profit_factor_price_pct": gp/gl if gl else None,
        "sum_r_net": rp-rl, "mean_r_net": avg(r["r_net"] for r in closed),
        "profit_factor_r": rp/rl if rl else None,
        "mean_net_price_pct": avg(r["pnl_pct"] for r in closed),
        "avg_win_r": avg(r["r_net"] for r in wins), "avg_loss_r": avg(r["r_net"] for r in losses),
        "sum_gross_r": sum(r["r_gross"] for r in closed),
        "sum_cost_r": sum(r["r_gross"]-r["r_net"] for r in closed),
        "mean_p_tp": avg(r["p_tp"] for r in closed),
        "mean_rr": avg(r["rr"] for r in rows),
        "median_rr": statistics.median(r["rr"] for r in rows) if rows else None,
        "median_sl_pct": statistics.median(r["sl_pct"] for r in rows) if rows else None,
        "mean_sl_pct": avg(r["sl_pct"] for r in rows),
        "mean_holding_hours": avg(r["holding_hours"] for r in closed),
        "sum_fixed_base_equity_proxy_pct": sum(r["r_net"]*r["risk_pct"] for r in closed),
        "partial_count": sum(r["partial_at"] is not None for r in rows),
    }


def group(rows, key):
    buckets = collections.defaultdict(list)
    for r in rows:
        buckets[str(key(r))].append(r)
    return {k: summary(v) for k, v in sorted(buckets.items())}


def main():
    os.chdir(ROOT)
    dbpath = ROOT / "data/signals.db"
    src = sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)
    src.execute("PRAGMA query_only=ON")
    conn = sqlite3.connect(":memory:")
    src.backup(conn)
    src.close()
    conn.row_factory = sqlite3.Row
    tables = {r[0]: conn.execute('SELECT count(*) FROM "'+r[0]+'"').fetchone()[0]
              for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    (OUT / "schema.sql").write_text(";\n\n".join(r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE type='table'"))+";\n", encoding="utf-8")
    signals = [dict(r) for r in conn.execute("SELECT * FROM signals ORDER BY id")]
    outcomes = {r["signal_id"]: dict(r) for r in conn.execute("SELECT * FROM signal_outcomes")}
    traces = [dict(r) for r in conn.execute("SELECT * FROM decision_traces WHERE signal_id IS NOT NULL ORDER BY id")]
    linked = collections.defaultdict(list)
    for t in traces:
        for key in ("config_snapshot", "feature_snapshot", "execution_snapshot", "gate_path"):
            t[key] = json.loads(t[key]) if t[key] else None
        linked[t["signal_id"]].append(t)
    save("linked_traces.json", traces)
    rows = []
    configs = {}
    for s in signals:
        o = outcomes[s["id"]]
        t = linked[s["id"]][-1] if linked[s["id"]] else {}
        feature, cfg = t.get("feature_snapshot") or {}, t.get("config_snapshot") or {}
        ex = t.get("execution_snapshot") or {}
        cfgid = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:12]
        configs[cfgid] = cfg
        r = dict(s)
        r.update({k: v for k, v in o.items() if k not in ("id", "signal_id", "close_price")})
        r["exit_price"] = o["close_price"]
        r["sl_pct"] = abs(s["sl"]-s["close_price"])/s["close_price"]*100
        r["tp_pct"] = abs(s["tp"]-s["close_price"])/s["close_price"]*100
        r["rr"] = r["tp_pct"]/r["sl_pct"]
        r["r_net"] = o["pnl_pct"]/r["sl_pct"] if o["pnl_pct"] is not None else None
        sign = 1 if s["signal_type"] == "BUY" else -1
        gross = sign*(o["close_price"]-s["close_price"])/s["close_price"]*100 if o["close_price"] else None
        if gross is not None and o["partial_price"] is not None:
            share = o["partial_share"] or 0.5
            gross = gross*(1-share) + share*sign*(o["partial_price"]-s["close_price"])/s["close_price"]*100
        r["gross_pct"] = gross
        r["r_gross"] = gross/r["sl_pct"] if gross is not None else None
        r["holding_hours"] = (dt(o["closed_at"])-dt(s["created_at"])).total_seconds()/3600 if o["closed_at"] else None
        r["p_tp"] = feature.get("p_tp", (s["confidence_v2_pct"] or 0)/100)
        r["setup_type"] = feature.get("setup_type")
        r["overall_quality"] = feature.get("overall_quality")
        r["components"] = feature.get("components")
        r["regime"] = feature.get("regime", t.get("regime"))
        r["mtf_aligned"] = feature.get("mtf_aligned")
        r["context_score"] = feature.get("context_score")
        r["adx"] = feature.get("adx",t.get("adx"))
        r["atr_pct"] = feature.get("atr_pct", t.get("atr_pct"))
        r["sl_atr"] = abs(s["sl"]-s["close_price"])/s["entry_atr"] if s["entry_atr"] else None
        r["config_id"] = cfgid
        r["trace_id"] = t.get("id")
        r["gate_path"] = t.get("gate_path")
        r["signal_candle_close"] = ex.get("close")
        r["entry_drift_pct"] = (s["close_price"]-ex["close"])/ex["close"]*100 if ex.get("close") else None
        tf_minutes = {"15m":15, "1h":60, "4h":240}.get(s["timeframe"])
        r["signal_age_minutes"] = (dt(s["created_at"])-dt(s["entry_candle_open"])).total_seconds()/60-tf_minutes if tf_minutes and s["entry_candle_open"] else None
        rows.append(r)
    save("trades.json", rows)
    save("historical_configs.json", configs)
    stats = {"all": summary(rows), "by_tf": group(rows, lambda r:r["timeframe"]),
        "by_setup": group(rows, lambda r:r["setup_type"]),
        "by_setup_tf": group(rows, lambda r:r["setup_type"]+":"+r["timeframe"]),
        "by_direction": group(rows, lambda r:r["signal_type"]),
        "by_regime": group(rows, lambda r:r["regime"]),
        "by_components": group(rows, lambda r:r["components"]),
        "by_mtf": group(rows, lambda r:r["mtf_aligned"]),
        "by_symbol": group(rows, lambda r:r["symbol"]),
        "by_date": group(rows, lambda r:r["created_at"][:10]),
        "by_config": group(rows, lambda r:r["config_id"]),
        "by_sl_band": group(rows, lambda r:"<1%" if r["sl_pct"]<1 else "1-1.5%" if r["sl_pct"]<=1.5 else ">1.5%"),
        "by_p_band": group(rows, lambda r:"<45%" if r["p_tp"]<.45 else "45-50%" if r["p_tp"]<.5 else "50-55%" if r["p_tp"]<.55 else "55-60%" if r["p_tp"]<.6 else ">=60%"),
        "period": {"first_signal":rows[0]["created_at"], "last_signal":rows[-1]["created_at"],
          "last_check": max(o["checked_at"] or "" for o in outcomes.values())},
        "tables":tables,
        "trace_stages": [dict(r) for r in conn.execute("SELECT final_stage,count(*) n FROM decision_traces GROUP BY final_stage ORDER BY n DESC")],
        "trace_versions": [dict(r) for r in conn.execute("SELECT strategy_version,count(*) n,min(timestamp) first,max(timestamp) last FROM decision_traces GROUP BY strategy_version")],
        "anomalies": {"duplicate_trace_ids": {k:len(v) for k,v in linked.items() if len(v)>1},
          "sl_over_1_5_pct": [r["id"] for r in rows if r["sl_pct"]>1.5],
          "negative_mfe": [r["id"] for r in rows if r["mfe_pct"] is not None and r["mfe_pct"]<0],
          "negative_mae": [r["id"] for r in rows if r["mae_pct"] is not None and r["mae_pct"]<0]},
    }
    closed = sorted([r for r in rows if r["r_net"] is not None],key=lambda r:(r["closed_at"],r["id"]))
    equity=peak=dd=0.0
    losses=max_losses=0
    for r in closed:
        equity+=r["r_net"]; peak=max(peak,equity); dd=max(dd,peak-equity)
        losses = losses+1 if r["r_net"]<0 else 0
        max_losses=max(losses,max_losses)
    stats["closed_order"] = {"max_drawdown_cumulative_r":dd,"max_negative_streak":max_losses}
    stats["calibration"] = {"mean_p_tp":avg(r["p_tp"] for r in closed),
        "observed_full_tp_rate":sum(r["status"]=="HIT_TP" for r in closed)/len(closed),
        "brier_full_tp":avg((r["p_tp"]-int(r["status"]=="HIT_TP"))**2 for r in closed),
        "brier_positive_net":avg((r["p_tp"]-int(r["pnl_pct"]>0))**2 for r in closed)}
    save("metrics.json",stats)
    # settings.py only constructs dataclasses and reads .env; does not start services.
    settings = runpy.run_path(str(ROOT / "config/settings.py"))
    cfg=settings["config"]
    current = json.loads(settings["build_config_snapshot"]())
    current.update({"strategy_mode": settings["STRATEGY_MODE"],"version":settings["VERSION"],
      "exchange":cfg.exchange.name,"market_type":cfg.exchange.market_type,
      "symbols":cfg.trading.symbols,"exchange_fee_pct":cfg.trading.exchange_fee_pct,
      "slippage_pct":cfg.trading.slippage_pct})
    save("current_config_safe.json",current)
    tracked=subprocess.run(["git","ls-files","-z"],cwd=ROOT,capture_output=True,check=True).stdout.decode().split("\0")
    hashes={p:digest(ROOT/p) for p in tracked if p and (ROOT/p).is_file() and p!=".env"}
    manifest={"audit_version":"1.0","analysis_date_local":"2026-11-30 Europe/Minsk",
      "collected_at_utc":datetime.now(timezone.utc).isoformat(),"python":sys.version,
      "git_head":subprocess.run(["git","rev-parse","HEAD"],cwd=ROOT,capture_output=True,text=True,check=True).stdout.strip(),
      "git_status":subprocess.run(["git","status","--short"],cwd=ROOT,capture_output=True,text=True,check=True).stdout,
      "db_sha256":digest(dbpath),"tracked_hashes":hashes,"db_integrity":conn.execute("PRAGMA integrity_check").fetchone()[0]}
    if not (OUT/"manifest_initial.json").exists():save("manifest_initial.json",manifest)
    save("manifest_latest.json",manifest)
    print(json.dumps({"all":stats["all"],"by_tf":stats["by_tf"],"by_setup":stats["by_setup"],"by_config":stats["by_config"],"calibration":stats["calibration"]},ensure_ascii=False,indent=2))


if __name__ == "__main__":
    main()
