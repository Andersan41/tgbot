"""Offline reproductions of Astra Audit findings; no production mutation.

Core modules are imported with bytecode disabled; outcome tracker functions
are compiled from their AST with an in-memory fake DB and fake exchange.
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

OUT = pathlib.Path(__file__).resolve().parent
ROOT = OUT.parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
os.environ["LOG_DIR"] = str(OUT / "runtime_logs")
os.environ["LOG_FILE"] = str(OUT / "runtime_logs/bot.log")
os.environ["MPLCONFIGDIR"] = str(OUT / "mplconfig")
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["NUMBA_CACHE_DIR"] = str(OUT / "numba_cache")
os.environ["NUMBA_DISABLE_JIT"] = "1"

import pandas as pd
from loguru import logger
from config.settings import config
from market_structure.structure import BOS, StructureState, SwingPoint, _detect_bos_choch, _find_swing_points
from strategy.pattern_engine import PatternEngine
from strategy.signal_evaluator import estimate_p_tp
from strategy.invalidation import find_invalidation_buy
from risk.engine import RiskEngine, PortfolioState
from scheduler.outcome_window import first_touch, load_outcome_window

logger.remove()
results = {}
base = datetime(2026, 10, 15, tzinfo=timezone.utc)

# A complete pattern engine call, not just a gate fragment.
structure = StructureState(trend="bullish", last_bos=BOS("bullish", 99, base, 10))
setup = PatternEngine().detect([], [], structure, [], None, 100, atr=1)
assert setup.detected and setup.components_count == 1 and not setup.has_confirmation
results["bos_only_detected"] = dataclasses.asdict(setup)

# Both absolute stop bounds are soft; the hard R:R gate still works.
risk = RiskEngine(min_rr_ratio=2, sl_absolute_min_pct=.4, sl_absolute_max_pct=1.5, base_risk_pct=.6)
port = PortfolioState(max_active_signals=5, max_portfolio_risk_pct=10)
for key, sl, tp, src in [("wide_atr_stop",90,130,"atr"),("wide_structural_stop",90,130,"ob_boundary"),
                          ("micro_stop",99.9,100.3,"atr"),("bad_rr_control",99,101,"atr")]:
    results[key] = dataclasses.asdict(risk.evaluate(port,100,sl,tp,p_tp=.5,confidence=.5,atr=1,sl_source=src))
assert results["wide_atr_stop"]["should_trade"] and results["micro_stop"]["should_trade"]
assert not results["bad_rr_control"]["should_trade"]

# Sweep invalidation retains a separate legacy floor even in current code.
inv = find_invalidation_buy(100,[99.4],[],[],atr=1,min_sl_pct=1,min_sl_atr=1,max_sl_atr=3)
assert inv and inv.level == 99.4
results["sweep_floor_exception"] = {"invalidation":dataclasses.asdict(inv),"sl_after_15pct_atr_buffer":99.25,
                                       "distance_pct":.75,"configured_min_sl_pct":1.0}

# P(TP) has no target, stop or holding-time parameter.
p, conf = estimate_p_tp(setup=setup)
econ = risk.evaluate(port,100,99.5,101,p_tp=p,confidence=conf,atr=.2,sl_source="swing_point")
results["cost_blind_kelly"] = {"p_tp":p,"gross_rr":2,"risk_decision":dataclasses.asdict(econ),
    "cost_r_at_0_2pct_roundtrip":.4,"full_position_expected_r_at_claimed_p":p*2-(1-p)-.4,
    "partial_tp_all_winners_reach_tp2_expected_r":p*1.5-(1-p)-.4}
assert econ.should_trade and results["cost_blind_kelly"]["full_position_expected_r_at_claimed_p"] < 0

# BOS accepts swing extrema; closes are not supplied to the function.
swings = [SwingPoint(100,base,"high",0), SwingPoint(90,base+timedelta(hours=1),"low",1),
          SwingPoint(95,base+timedelta(hours=3),"low",3), SwingPoint(101,base+timedelta(hours=4),"high",4)]
bos, choch, count = _detect_bos_choch(swings)
assert bos and bos.type == "bullish" and bos.level == 101
results["bos_uses_new_extreme_not_broken_level"] = {"old_high":100,"new_high":101,"possible_close_below_old_high":99,
    "bos_level":bos.level,"bos_index":bos.candle_index,"accepts_close_input":False}

# Confirming a swing requires five later candles, so the label cannot be known at pivot time.
idx=pd.date_range(base,periods=18,freq="1h")
frame=pd.DataFrame({"open":[90]*18,"close":[90]*18,"high":[92+i*.01 for i in range(18)],
                    "low":[89-i*.01 for i in range(18)],"volume":[100]*18},index=idx)
frame.iloc[10,frame.columns.get_loc("high")]=100
visible=[]
for n in range(11,18):
    if any(s.candle_index==10 and s.type=="high" for s in _find_swing_points(frame.iloc[:n],lookback=50,swing_window=5)):
        visible.append(n-1)
assert visible[0]==15
results["swing_confirmation_delay"]={"pivot_bar":10,"first_observable_bar":visible[0],"delay_bars":5}

# Compile only actual outcome functions. No module-level DB/client construction.
tree=ast.parse((ROOT/"scheduler/outcome_tracker.py").read_text(encoding="utf-8"))
names={"_calculate_net_pnl","_combined_pnl","_calculate_excursion","check_open_outcomes"}
nodes=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
code=compile(ast.Module(body=nodes,type_ignores=[]),str(ROOT/"scheduler/outcome_tracker.py"),"exec")


async def partial_scenario(second_event):
    class Clock(datetime):
        value=base+timedelta(minutes=5)
        @classmethod
        def now(cls,tz=None):return cls.value
    signal=NS(id=1,symbol="TEST/USDT",timeframe="15m",signal_type="BUY",close_price=100.,sl=95.,tp=110.,tp1=105.,created_at=base)
    outcome=NS(id=1,signal_id=1,status="OPEN",partial_at=None,partial_price=None,partial_pnl_pct=None,partial_share=None,checked_at=base)
    frame=pd.DataFrame({"high":[101.]*11,"low":[100.5]*11,"close":[100.8]*11},index=pd.date_range(base,periods=11,freq="1min"))
    frame.loc[base+timedelta(minutes=1),["high","low","close"]]=[106,101,105.5]
    if second_event=="TP2":frame.loc[base+timedelta(minutes=2),["high","low","close"]]=[111,106,108]
    else:frame.loc[base+timedelta(minutes=2),["high","low","close"]]=[103,99,99.5]
    class MemoryDB:
        async def get_open_outcomes(self):return [outcome] if outcome.status=="OPEN" else []
        async def get_signal(self,sid):return signal
        async def record_partial(self,oid,price,pnl,share,checked_at=None):
            outcome.partial_at=Clock.value;outcome.partial_price=price;outcome.partial_pnl_pct=pnl
            outcome.partial_share=share;outcome.checked_at=checked_at
        async def touch_outcome_checked(self,oid,checked_at=None):outcome.checked_at=checked_at
        async def close_outcome(self,oid,status,price,pnl):outcome.status=status
        async def update_signal_excursion(self,*args):pass
        async def update_candidate_outcome_by_signal(self,*args):pass
    class MemoryExchange:
        async def fetch_ticker_price(self,*args):return 102.
        async def fetch_ohlcv(self,*args,**kwargs):return frame.loc[frame.index>=pd.Timestamp(kwargs["since"],unit="ms",tz="UTC")]
    env={"asyncio":asyncio,"datetime":Clock,"timezone":timezone,"timedelta":timedelta,"logger":logger,
         "db":MemoryDB(),"exchange_client":MemoryExchange(),"config":config,"OUTCOME_TTL_DAYS":3,
         "FUNDING_RATE_8H":.0001,"first_touch":first_touch,"load_outcome_window":load_outcome_window,
         "_symbol_tracker_lock":asyncio.Lock(),"_symbol_cooldown_until":{},"_symbol_fail_count":{},"_window_failures":{},
         "SYMBOL_FETCH_FAIL_THRESHOLD":3,"SYMBOL_FETCH_COOLDOWN_SECONDS":600,"WINDOW_FAILURE_LIMIT":3,
         "_send_partial_notification":AsyncMock(),"_send_close_notification":AsyncMock()}
    exec(code,env)
    await env["check_open_outcomes"]()
    after_first={"status":outcome.status,"partial_at":str(outcome.partial_at),"checked_at":str(outcome.checked_at)}
    Clock.value=base+timedelta(minutes=10)
    await env["check_open_outcomes"]()
    assert outcome.status=="OPEN"
    return {"chronological_events":["00:01 TP1",f"00:02 {second_event}"],"polls":["00:05","00:10"],
            "expected_status":"HIT_TP" if second_event=="TP2" else "HIT_BE", "observed_first_poll":after_first,
            "observed_second_poll_status":outcome.status,"events_after_tp1_skipped":True}


def run_immediate(coroutine):
    # All dependencies return immediately. Avoid creating a Windows event loop
    # (its internal loopback socket is unavailable in this sandbox).
    try:
        yielded = coroutine.send(None)
    except StopIteration as done:
        return done.value
    raise RuntimeError(f"Unexpected asynchronous I/O in offline reproduction: {yielded!r}")


results["partial_tp2_skipped"] = run_immediate(partial_scenario("TP2"))
results["partial_be_skipped"] = run_immediate(partial_scenario("BE"))

env={"datetime":datetime,"timezone":timezone,"config":config,"FUNDING_RATE_8H":.0001}
exec(compile(ast.Module(body=[n for n in nodes if isinstance(n,ast.FunctionDef)],type_ignores=[]),"outcome_functions","exec"),env)
results["excursion_is_last_observation"]={"buy_entry":100,"observed_exit_bar_high":98,"observed_exit_bar_low":95,
    "mfe_mae":env["_calculate_excursion"]("BUY",100,98,95)}
assert results["excursion_is_last_observation"]["mfe_mae"][0] == -2

# Actual cache update function: a previously cached partial candle is never
# replaced, and another open candle is appended. Storage is captured in RAM.
cachetree=ast.parse((ROOT/"backtest/cache_ohlcv.py").read_text(encoding="utf-8"))
cachenames={"update_history","_to_unified_df","_timeframe_to_ms"}
cachenodes=[n for n in cachetree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in cachenames]
class CacheClock(datetime):
    @classmethod
    def now(cls,tz=None):return base+timedelta(minutes=31)
old=pd.DataFrame({"open":[100.],"high":[101.],"low":[99.],"close":[100.],"volume":[10.]},index=pd.DatetimeIndex([base]))
new=pd.DataFrame({"open":[100.,110.,111.],"high":[112.,113.,114.],"low":[99.,109.,110.],"close":[110.,111.,112.],"volume":[100.,200.,5.]},index=pd.date_range(base,periods=3,freq="15min"))
captured={}
async def backward(symbol,timeframe,end,start,page):
    captured["requested_start_ms"]=start
    return new.loc[new.index>=pd.Timestamp(start,unit="ms",tz="UTC")],1
def capture_save(frame,*args):captured["saved"]=frame.copy()
cenv={"pd":pd,"Optional":__import__("typing").Optional,"BASE_TIMEFRAME":"15m","HISTORY_PAGE_SIZE":1000,
      "datetime":CacheClock,"timezone":timezone,"logger":logger,"UNIFIED_OHLCV_COLUMNS":["open","high","low","close","volume"],
      "unified_cache_path":lambda *a:NS(exists=lambda:True),"load_unified":lambda *a:old.copy(),"_marker_exists":lambda p:True,
      "exchange_client":NS(_markets_loaded=True),"_fetch_backward":backward,"save_unified":capture_save}
exec(compile(ast.Module(body=cachenodes,type_ignores=[]),"cache_ohlcv_functions","exec"),cenv)
added=run_immediate(cenv["update_history"]("TEST/USDT"))
saved=captured["saved"].set_index("timestamp")
assert saved.loc[base,"close"]==100 and new.loc[base,"close"]==110
assert saved.index[-1]==base+timedelta(minutes=30)
results["cache_freezes_partial_candles"]={"added":added,"time_now":"00:31", "cached_00_00_close":float(saved.loc[base,"close"]),
    "final_exchange_00_00_close":110,"newest_saved_candle_open":"00:30","newest_candle_not_closed_until":"00:45",
    "existing_open_candle_was_not_refreshed":True,"another_open_candle_was_stored":True}

(OUT/"reproductions.json").write_text(json.dumps(results,ensure_ascii=False,indent=2,default=str)+"\n",encoding="utf-8")
print(json.dumps(results,ensure_ascii=False,indent=2,default=str))
