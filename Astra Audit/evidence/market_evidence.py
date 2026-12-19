"""Local candle/log checks and a static audit figure. No network or bot startup.

15m candles cannot reconstruct the exact minute execution sequence. Later
target touches below are path diagnostics, never simulated rescued trades.
"""
from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

OUT=pathlib.Path(__file__).resolve().parent
ROOT=OUT.parent.parent
sys.path.insert(0,str(ROOT));sys.dont_write_bytecode=True
for k in ("OMP_NUM_THREADS","OPENBLAS_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"):
    os.environ[k]="1"
os.environ["MPLCONFIGDIR"]=str(OUT/"mplconfig")
os.environ["NUMBA_CACHE_DIR"]=str(OUT/"numba_cache")
os.environ["NUMBA_DISABLE_JIT"]="1"
import pandas as pd
import pyarrow as pa
pa.set_cpu_count(1);pa.set_io_thread_count(1)
from market_structure.structure import analyze_structure
from backtest.resampler import resample_ohlcv

rows=json.loads((OUT/"trades.json").read_text(encoding="utf-8"))
metrics=json.loads((OUT/"metrics.json").read_text(encoding="utf-8"))
checks=[]
for symbol in sorted({r["symbol"] for r in rows}):
    path=ROOT/"ohlcv_cache"/(symbol.replace("/","_")+"_swap_15m.parquet")
    frame=pd.read_parquet(path)
    if "timestamp" in frame.columns:frame=frame.set_index("timestamp")
    frame.index=pd.to_datetime(frame.index,utc=True)
    frame=frame.sort_index()
    # Enough for all 199-candle snapshots, including 4h windows.
    frame=frame.loc[frame.index>=pd.Timestamp("2026-08-01",tz="UTC")]
    frames={"15m":frame}
    for tf in {r["timeframe"] for r in rows if r["symbol"]==symbol} - {"15m"}:
        frames[tf]=resample_ohlcv(frame,tf)
    for r in [r for r in rows if r["symbol"]==symbol]:
        candle=pd.Timestamp(r["entry_candle_open"],tz="UTC")
        window=frames[r["timeframe"]].loc[:candle].tail(199)
        item={"signal_id":r["id"],"timeframe":r["timeframe"],"cache_last":str(frame.index[-1]),
              "window_last":str(window.index[-1]),"expected_last":str(candle),"window_bars":len(window)}
        item["cache_close"]=float(window.iloc[-1]["close"])
        item["trace_close"]=r["signal_candle_close"]
        item["close_match"]=abs(item["cache_close"]-(item["trace_close"] or 0))<=max(1e-8,abs(item["cache_close"])*1e-8)
        item["open_match"]=abs(float(window.iloc[-1]["open"])-(r["entry_open"] or 0))<=max(1e-8,abs(float(window.iloc[-1]["open"]))*1e-8)
        state=analyze_structure(window,lookback=100,atr_value=r["entry_atr"] or 0)
        item["reconstructed_structure_trend"]=state.trend
        if state.last_bos:
            item["bos_age_bars"]=(len(window)-1)-state.last_bos.candle_index
            item["bos_type"]=state.last_bos.type
            item["bos_extreme_price"]=state.last_bos.level
            item["bos_extreme_at"]=str(state.last_bos.timestamp)
            item["would_fail_current_bos_age_10"]=item["bos_age_bars"]>10
        if r["status"]=="HIT_SL":
            # Use only full bars after the recorded close, ending inside original TTL.
            closed=pd.Timestamp(r["closed_at"],tz="UTC")
            expiry=pd.Timestamp(r["created_at"],tz="UTC")+pd.Timedelta(days=3)
            later=frame.loc[(frame.index>=closed.ceil("15min"))&(frame.index+pd.Timedelta(minutes=15)<=expiry)]
            item["later_path_censored"]=frame.index[-1]+pd.Timedelta(minutes=15)<expiry
            item["later_path_bars"]=len(later)
            if len(later):
                tp=(later["high"]>=r["tp"]) if r["signal_type"]=="BUY" else (later["low"]<=r["tp"])
                tp1=(later["high"]>=r["tp1"]) if r["signal_type"]=="BUY" else (later["low"]<=r["tp1"])
                item["later_tp2_touch"]=bool(tp.any());item["later_tp1_touch"]=bool(tp1.any())
                item["later_tp2_first_bar"]=str(later.index[tp][0]) if tp.any() else None
                before=later.loc[:later.index[tp][0]] if tp.any() else later
                adverse=(r["close_price"]-float(before["low"].min())) if r["signal_type"]=="BUY" else (float(before["high"].max())-r["close_price"])
                item["later_adverse_r_until_tp2_or_end"]=adverse/abs(r["close_price"]-r["sl"])
        checks.append(item)
(OUT/"candle_checks.json").write_text(json.dumps(checks,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")

initial=metrics["period"]
events=[]
for r in rows:
    events.append((r["created_at"],1,r))
    if r["closed_at"]:events.append((r["closed_at"],0,r))
active={};max_count=max_risk=max_same=0;worst={}
for ts,kind,r in sorted(events,key=lambda e:(e[0],e[1])):
    if kind:active[r["id"]]=r
    else:active.pop(r["id"],None)
    risk=sum(x["risk_pct"] for x in active.values())
    counts=collections.Counter(x["signal_type"] for x in active.values())
    same=max(counts.values(),default=0)
    if len(active)>max_count or risk>max_risk+1e-8:
        worst={"timestamp":ts,"ids":list(active),"count":len(active),"risk_pct":risk,"directions":dict(counts)}
    max_count=max(max_count,len(active));max_risk=max(max_risk,risk);max_same=max(max_same,same)

log=(ROOT/"logs/bot.log").read_text(encoding="utf-8",errors="replace").splitlines()
patterns={"circuit_breaker_activated":"Circuit breaker ACTIVATED", "outcome_history_incomplete":"Outcome history incomplete",
          "ticker_only_fallback":"ticker-only evaluation", "missing_minutes":"missing minute(s)",
          "pattern_analysis_failed":"Pattern analysis failed", "sl_tight_soft":"Risk soft gate: SL tight",
          "sl_wide_soft":"Risk soft gate: SL wide", "signals_emitted":" - Signal:",
          "not_armed_setups":"entry_armed=False", "setup_total":"ICT setup:", "timeframe_scans":"Starting scan:"}
log_counts={k:sum(v in line for line in log) for k,v in patterns.items()}
selected=[]
for n,line in enumerate(log,1):
    if any(v in line for v in ("Circuit breaker ACTIVATED", "Outcome history incomplete", "ticker-only evaluation", "missing minute(s)")):
        # These selected event types carry no credentials. Mask any unexpected URL/token.
        safe=re.sub(r"https?://\S+","[URL REDACTED]",line)
        safe=re.sub(r"\d{7,12}:[A-Za-z0-9_-]{20,}","[TOKEN REDACTED]",safe)
        selected.append({"line":n,"text":safe})
(OUT/"log_events.json").write_text(json.dumps(selected,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")

closed=[r for r in rows if r["status"]!="OPEN"]
sl=[x for x in checks if x.get("later_path_bars") is not None]
cont_ids={r["id"] for r in rows if r["setup_type"]=="continuation"}
cont=[x for x in checks if x["signal_id"] in cont_ids]
diag={"price_matches":sum(x["close_match"] for x in checks),"open_matches":sum(x["open_match"] for x in checks),
      "cache_probe_valid_for_exact_replay":False,
      "cache_probe_warning":"87 of 92 closes differ from saved live trace candles. BOS-age and later-target probes in these files are exploratory only and must not be used as strategy performance evidence. Cache update also freezes partial candles (see reproductions.json).",
      "median_abs_cache_close_difference_pct":statistics.median(abs(x["cache_close"]-x["trace_close"])/x["trace_close"]*100 for x in checks),
      "max_abs_cache_close_difference_pct":max(abs(x["cache_close"]-x["trace_close"])/x["trace_close"]*100 for x in checks),
      "n_checks":len(checks),"continuation_bos_reconstructed":len(cont),
      "continuation_bos_age_median":statistics.median(x["bos_age_bars"] for x in cont if "bos_age_bars" in x),
      "continuation_bos_older_than_10":sum(x.get("would_fail_current_bos_age_10",False) for x in cont),
      "sl_later_original_tp2_touched":sum(x.get("later_tp2_touch",False) for x in sl),
      "sl_later_original_tp1_touched":sum(x.get("later_tp1_touch",False) for x in sl),
      "sl_later_censored":sum(x.get("later_path_censored",False) for x in sl),"sl_paths":len(sl),
      "max_active_count":max_count,"max_active_risk_pct":max_risk,"max_same_direction_count":max_same,
      "max_risk_snapshot":worst,"log_event_counts":log_counts,
      "mfe_negative_count":sum(r["mfe_pct"] is not None and r["mfe_pct"]<0 for r in closed),
      "mae_negative_count":sum(r["mae_pct"] is not None and r["mae_pct"]<0 for r in closed),
      "entry_age_minutes_median":{tf:statistics.median(r["signal_age_minutes"] for r in rows if r["timeframe"]==tf) for tf in ("15m","1h","4h")},
      "entry_drift_abs_pct_max":{tf:max(abs(r["entry_drift_pct"] or 0) for r in rows if r["timeframe"]==tf) for tf in ("15m","1h","4h")},
      "sl_hold_under_1h":sum(r["status"]=="HIT_SL" and r["holding_hours"]<1 for r in rows),
      "risk_at_base_0_6_count":sum(abs(r["risk_pct"]-.6)<1e-9 for r in rows),
      "sl_under_0_4_pct_count":sum(r["sl_pct"]<.4 for r in rows),
      "sl_under_1_pct_count":sum(r["sl_pct"]<1 for r in rows),
      "sl_over_1_5_pct_count":sum(r["sl_pct"]>1.5 for r in rows)}
(OUT/"diagnostics.json").write_text(json.dumps(diag,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
plt.rcParams.update({"font.family":"DejaVu Sans","font.size":10})
fig,axs=plt.subplots(2,2,figsize=(12,8),layout="constrained")
ordered=sorted(closed,key=lambda r:(r["closed_at"],r["id"]))
total=gross=0;ys=[0];gs=[0]
for r in ordered:total+=r["r_net"];gross+=r["r_gross"];ys.append(total);gs.append(gross)
axs[0,0].plot(ys,label="После модельных издержек",color="#b42318",lw=2)
axs[0,0].plot(gs,label="До издержек",color="#546a7b",lw=1.5)
axs[0,0].set(title="Сумма R по закрытым сигналам",xlabel="Номер закрытия",ylabel="R, исходный стоп = 1R")
axs[0,0].legend(fontsize=8);axs[0,0].grid(alpha=.2)
axs[0,1].bar(["15m · 64","1h · 10","4h · 13"],[metrics["by_tf"][tf]["mean_r_net"] for tf in ("15m","1h","4h")],color=["#b42318","#d56b50","#849fae"])
axs[0,1].set(title="Средний результат на закрытый сигнал",ylabel="R после издержек");axs[0,1].axhline(0,color="black",lw=.6)
labels=["Заявленный P(TP)","Дошли до TP2", "Положительный PnL"]
axs[1,0].bar(labels,[100*metrics["calibration"]["mean_p_tp"],100*metrics["calibration"]["observed_full_tp_rate"],100*metrics["all"]["positive_rate"]],color=["#59798d","#b42318","#c67139"])
axs[1,0].set(title="Вероятность и наблюдаемые исходы",ylabel="% из 87 закрытых");axs[1,0].tick_params(axis="x",labelsize=9)
axs[1,0].text(.02,.98,"Разные события: TP2 и положительный PnL",transform=axs[1,0].transAxes,va="top",fontsize=8)
axs[1,1].bar(["BOS без OB/FVG\n51 закрыт", "Прочие\n36 закрыто"],[metrics["by_components"]["1"]["sum_r_net"],metrics["all"]["sum_r_net"]-metrics["by_components"]["1"]["sum_r_net"]],color=["#b42318","#849fae"])
axs[1,1].set(title="Вклад групп в суммарный результат",ylabel="R после издержек")
fig.suptitle("Astra Audit v1.0 · Журнал сигналов 15–21 октября 2026",fontsize=16,fontweight="bold")
fig.supxlabel("Срез локальной базы. Виртуальные исходы; не выписка биржи. Разные настройки по периодам.",fontsize=9)
fig.savefig(OUT.parent/"audit_overview.png",dpi=160)
plt.close(fig)
print(json.dumps(diag,indent=2,ensure_ascii=False))
