from decimal import Decimal as D
from datetime import timedelta
from scripts.rz_replay import rz, replay

from scripts.measure_rz_scenarios import synthetic

def run(slots, modes=None, **changes):
    cfg=rz.RangeZoneConfig(tick_size=D(".01"),anchor_event="sweep_after_test",
                           tp_mode="boundary",**changes)
    flow=rz.CloseFlow(cfg,symbol="BTC/USDT",video=True,modes=modes)
    for slot in slots:
        flow.on_slot(slot.open_ts+timedelta(minutes=15),slot)
    return flow

def future_bar(event):
    T = event.available_utc
    buy = event.candidate.side is rz.Side.LONG
    entry, tp = event.plan.reference_entry, event.plan.tp2
    bar = rz.Bar("BTC/USDT",rz.TF.M15,int(T.timestamp())//900,T,entry,
                 tp+1 if buy else entry+1, entry-1 if buy else tp-1, tp, D(10),present_15m=1)
    return bar


def outcome(event):
    buy = event.candidate.side is rz.Side.LONG
    return replay(event.plan,event.candidate.side,[future_bar(event)],tick=D(".01"),midpoint=D("110.5" if buy else "109.5"))

from scripts.compare_rz_shadow import runtime, shadow, journal, compare
from execution.costs import CostParams
from dataclasses import replace
import json
import pytest


def trace(short=False):
    f = run(synthetic(short))
    event, = [e for e in f.events if e.kind == "candidate"]
    return f,event


def profile(event, capacity=64):
    key=event.candidate.config_hash
    return runtime.ShadowProfile(True,"shadow",key,(key,),True,capacity=capacity)


@pytest.mark.parametrize("short",[False,True])
def test_video_m15_through_shadow(short,tmp_path):
    f,e = trace(short)
    by_kind = {ev.kind:ev for ev in f.events}
    evidence=by_kind["bos"].as_dict()["details"]
    proof=evidence["sweep"]
    assert proof["k"] < proof["r"] <= proof["a0"] <= proof["t"] < evidence["impulse_idx"]
    assert by_kind["bos"].available_utc < by_kind["plain_dr"].available_utc
    assert by_kind["plain_dr"].available_utc < by_kind["zone_contact"].available_utc < e.available_utc
    assert by_kind["h1_confirm"].available_utc == e.available_utc == e.plan.earliest_open_utc
    assert e.plan.reference_entry == D(112 if short else 108)
    assert e.candidate.side == (rz.Side.SHORT if short else rz.Side.LONG)
    raw=e.as_dict()
    assert len(raw["zones"])==2 and raw["dr"]["left_high_id"] and raw["dr"]["left_low_id"]
    assert raw["decision"]["allowed"] and raw["decision"]["candidate_id"] == e.candidate.candidate_id
    out = outcome(e)
    assert out.status=="RESOLVED" and out.reason=="TP2" and out.net_r>2
    assert out.filled_at==e.available_utc and out.exit_at==e.available_utc+timedelta(minutes=15)
    store=journal.AuditStore(tmp_path)
    worker=shadow.ShadowWorker(profile(e))
    base = b"unchanged ICT"
    for event in f.events:
        assert worker.observe(base,event) is base
    worker.drain(store)
    assert not worker.halted and worker.counts["processed"]==len(f.events)
    assert compare(store.export_events(e.candidate.config_hash),
                   [dict(id=x.event_id,**x.as_dict()) for x in f.events])["status"]=="PASS"
    shadow.resolve_pending(store,{"BTC/USDT":[future_bar(e)]},as_of=out.exit_at,costs=CostParams())
    row,=store.rows()
    expected=dict(row, outcome=json.loads(rz.canonical_json(out)),status=out.status,
                  side=e.candidate.side.value, plan=json.loads(rz.canonical_json(e.plan)))
    assert compare([row],[expected])["status"]=="PASS"
    store.close()
    miss=run(synthetic(short,True))
    assert any(x.kind=="plain_dr" for x in miss.events)
    assert not any(x.kind in ("candidate","h1_confirm") for x in miss.events)


def test_flow_exact_prefix_and_gap():
    slots=synthetic()
    full=run(slots)
    for cut in (16,287,384,400,431,448,476,479):
        prefix=run(slots[:cut])
        end=slots[cut].open_ts
        assert prefix.events==tuple(x for x in full.events if x.available_utc<=end)
    f=run(slots[:448])
    assert f._watches
    t=slots[448].open_ts+timedelta(minutes=15)
    f.on_slot(t,None)
    assert not f._watches and rz.TF.H4 not in f._frames
    assert not f.on_slot(t,None).events
    for slot in slots[449:]:
        f.on_slot(slot.open_ts+timedelta(minutes=15),slot)
    assert not any(e.kind=="candidate" for e in f.events)


def test_wilder_warmup_and_causal_tick():
    slots=synthetic()
    f=run(slots[:14*16])
    assert f.frame(rz.TF.H4).atr.value is None
    for s in slots[224:240]:
        f.on_slot(s.open_ts+timedelta(minutes=15),s)
    assert f.frame(rz.TF.H4).atr.value == D(3)
    before=f.events
    for s in slots[240:]:
        f.on_slot(s.open_ts+timedelta(minutes=15),s,tick=D(".05"))
    assert f.events[:len(before)]==before and f.cfg.tick_size==D(".05")
    assert all(e.as_dict()["tick"]=="0.05" for e in f.events[len(before):])


@pytest.mark.parametrize("short",[False,True])
def test_c4_pending_opposite_through_m15(short):
    slots=synthetic(short)[:400]
    def prices(x):
        o,h,l,c=map(D,x)
        return (D(220)-o,D(220)-l,D(220)-h,D(220)-c) if short else (o,h,l,c)
    for n,bar in ((12,(104,107,103,105)),(16,(104,110,103,108))):
        for i in range(n*16,(n+1)*16):
            slots[i]=rz.Slot15(slots[i].open_ts,*prices(bar),D(12))
    f=run(slots,cycle_bos_count=2)
    r=f.frame(rz.TF.H4).r
    assert r.state is rz.RangeState.WAIT_PIVOT
    for _ in range(16):
        t=f.cursor_T
        result=f.on_slot(t+timedelta(minutes=15),rz.Slot15(t,*prices((119,119,98,99)),D(12)))
    assert r.state is rz.RangeState.SEEK and r.bos_idx is None
    assert len(r._consumed_targets)==3 and r._cycle_count==1
    assert [e.reason for e in result.events].count("opposite_bos")==1
    assert not any(e.kind=="plain_dr" for e in f.events)


def test_one_tick_miss_and_current_metadata():
    for short in (True,False):
        miss=run(synthetic(short,True))
        assert any(e.reason=="OB_NOT_REACHED" for e in miss.events)
        slots=synthetic(short)
        f=run(slots,modes={"d1_zone_aligned":rz.Mode.SHADOW,"volume_engulf_confirm":rz.Mode.LIVE})
        e,=[event for event in f.events if event.candidate and event.kind=="rejected"]
        meta=e.as_dict()["decision"]
        assert not meta["allowed"] and meta["quality"]["4h"]["present"]==16
        assert meta["filters"][0]["mode"]=="shadow" and meta["filters"][0]["result"]=="UNKNOWN"
        assert meta["segment_id"]==e.candidate.segment_id and len(meta["config_hash"])==64
        assert meta["plan"] and all(row["synthetic_plan"] and row["plan_ref"] for row in meta["filters"])


def control_flow(short):
    slots=synthetic(short)[:432]
    for n,bar in ((16,(104,109,103,106)),(24,(105,110,104,109.5)),
                  (25,(109,109.5,106,108)),(26,(108,109,105,106))):
        for i in range(n*16,(n+1)*16):
            o,h,l,c=map(lambda x:D(str(x)),bar)
            if short:
                o,h,l,c= (D(210)-o,D(210)-l,D(210)-h,D(210)-c)
            slots[i]=rz.Slot15(slots[i].open_ts,o,h,l,c,D(12))
    if short:
        for i,slot in enumerate(slots):
            if i//16 not in (16,24,25,26):
                slots[i]=replace(slot,o=slot.o-10,h=slot.h-10,l=slot.l-10,c=slot.c-10)
    return run(slots)


@pytest.mark.parametrize("short",[False,True])
@pytest.mark.parametrize("close",["109","110","110.01"])
def test_control1_previous_hypothesis_before_same_close_bos(short,close):
    f=control_flow(short)
    r=f.frame(rz.TF.H4).r
    old=r.range_id
    assert r.state is rz.RangeState.ACTIVE and (r.dr_low,r.dr_high)==(100,110)
    for _ in range(16):
        t=f.cursor_T
        result=f.on_slot(t+timedelta(minutes=15),rz.Slot15(t,D(108),D(111),D(107),D(close),D(1)))
    item,=[e for e in result.events if e.kind=="stretch_or_break"]
    before=item.as_dict()["dr"]
    assert before["range_id"]==old
    if close=="110.01":
        assert before["state"]==("RANGE_INVALIDATED" if short else "COMPLETED")
        assert before["high"]=="110" and r.range_id!=old
        assert any(e.kind=="bos" for e in result.events[result.events.index(item)+1:])
    else:
        assert r.state is rz.RangeState.ACTIVE and r.dr_high==111 and r.eq==D("105.5")
    assert not result.emitted


@pytest.mark.parametrize("short",[True,False])
def test_post_sweep_hard_and_limit_cancel(short):
    slots=synthetic(short)
    hard=run(slots,post_sweep_fvg="hard")
    assert any(e.reason=="RZ_POST_SWEEP_FVG" for e in hard.events)
    assert not any(e.kind=="candidate" for e in hard.events)
    f=run(slots[:432],entry_mode="direct")
    event,=[x for x in f.events if x.kind=="candidate"]
    assert event.plan.entry_kind is rz.Entry.LIMIT
    closed=f.cursor_T+timedelta(minutes=15)
    result=f.on_slot(closed,None)
    cancellation,=[ev for ev in result.events if ev.kind=="cancel"]
    assert cancellation.reason=="DATA_GAP" and cancellation.available_utc==closed
    assert cancellation.candidate.candidate_id==event.candidate.candidate_id
    assert not f._orders and not f.on_slot(closed,None).events
