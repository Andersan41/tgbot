"""Parse the supplied MTT Telegram export; no inferred fills or win rate."""
import collections
import hashlib
import json
import pathlib
import re
import statistics
import sys
from datetime import datetime

SOURCE=pathlib.Path(r"E:\Projects\mtt intra\mtt.txt")
OUT=pathlib.Path(__file__).resolve().parent
raw=SOURCE.read_text(encoding="utf-8-sig")
sys.stdout.reconfigure(encoding="utf-8")
starts=list(re.finditer(r"^\[(\d{2}\.\d{2}\.\d{4} \d{1,2}:\d{2})\][ \t]*([^:\n]+):[ \t]*(.*)$",raw,re.M))
signals=[];others=[]
for i,m in enumerate(starts):
    text=raw[m.start():starts[i+1].start() if i+1<len(starts) else len(raw)]
    line=raw.count("\n",0,m.start())+1
    title=m.group(3).strip()
    def field(name):
        match=re.search(r"^"+re.escape(name)+r":\s*(.*)$",text,re.M)
        return match.group(1).strip() if match else None
    direction="BUY" if "BUY" in title else "SELL" if "SELL" in title else None
    if not direction or not field("Вход") or not field("Стоп-лосс"):
        others.append({"timestamp":m.group(1),"line":line,"title":title,"text":text});continue
    def number(x):
        if x is None:return None
        v=re.search(r"[-+]?\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?",x)
        return float(v.group().replace(",",".")) if v else None
    entry,sl,tp=map(number,(field("Вход"),field("Стоп-лосс"),field("Тейк-профит")))
    rr=abs(tp-entry)/abs(entry-sl) if all(x is not None for x in (entry,sl,tp)) and sl!=entry else None
    r={"line":line,"timestamp_unspecified_timezone":m.group(1),"direction":direction,
       "asset":field("Актив"),"htf_context":field("HTF контекст"),"htf_zone":field("HTF зона"),
       "ltf_trigger":field("LTF триггер"),"confirmation":field("Подтверждение"),"liquidity_sweep":field("Снятие ликвидности"),
       "entry":entry,"sl":sl,"tp":tp,"rr_computed":rr,
       "declared_rr":float(re.search(r"RR 1:([\d.]+)",text).group(1)) if re.search(r"RR 1:([\d.]+)",text) else None,
       "sl_pct":abs(entry-sl)/entry*100 if entry and sl is not None else None,
       "ai_confidence_pct":number(field("AI Уверенность")),
       "ai_fallback_explicit":"Резервная оценка (AI недоступен)" in text,
       "geometry_valid":bool(sl<entry<tp if direction=="BUY" else tp<entry<sl),
       "contains_explicit_no_sweep":bool(re.search("sweep не подтвержд|отсутстви[ея] sweep|sweep отсутств|без sweep",text,re.I)),
       "contains_weak_flow":bool(re.search("CVD отрицател|отрицательн.*CVD|слабый.*(?:поток|объём|объем)|объём ниже среднего",text,re.I))}
    signals.append(r)
def counts(k):return dict(collections.Counter(r[k] for r in signals))
summary={"source":str(SOURCE),"sha256":hashlib.sha256(SOURCE.read_bytes()).hexdigest(),"bytes":SOURCE.stat().st_size,
         "message_count":len(starts),"signal_count":len(signals),"other_message_count":len(others),
         "first_timestamp":starts[0].group(1) if starts else None,"last_timestamp":starts[-1].group(1) if starts else None,
         "directions":counts("direction"),"assets":counts("asset"),"htf_zones":counts("htf_zone"),
         "ltf_triggers":counts("ltf_trigger"),"confirmations":counts("confirmation"),
         "htf_contexts":counts("htf_context"),"invalid_geometry_count":sum(not r["geometry_valid"] for r in signals),
         "rr_median":statistics.median(r["rr_computed"] for r in signals if r["rr_computed"] is not None),
         "rr_within_0_01_of_3":sum(r["rr_computed"] is not None and abs(r["rr_computed"]-3)<.01 for r in signals),
         "declared_rr_counts":dict(collections.Counter(r["declared_rr"] for r in signals)),
         "sl_pct_min":min(r["sl_pct"] for r in signals),"sl_pct_median":statistics.median(r["sl_pct"] for r in signals),
         "sl_pct_max":max(r["sl_pct"] for r in signals),
         "valid_geometry_count":sum(r["geometry_valid"] for r in signals),
         "sl_pct_median_valid_geometry":statistics.median(r["sl_pct"] for r in signals if r["geometry_valid"]),
         "ltf_timeframes":dict(collections.Counter((r["ltf_trigger"] or "unknown").split()[0] for r in signals)),
         "sl_bands":dict(collections.Counter("<1%" if r["sl_pct"]<1 else "1-2%" if r["sl_pct"]<=2 else "2-3.5%" if r["sl_pct"]<=3.5 else ">3.5%" for r in signals)),
         "ai_min":min(r["ai_confidence_pct"] for r in signals if r["ai_confidence_pct"] is not None),
         "ai_max":max(r["ai_confidence_pct"] for r in signals if r["ai_confidence_pct"] is not None),
         "ai_median":statistics.median(r["ai_confidence_pct"] for r in signals if r["ai_confidence_pct"] is not None),
         "ai_fallback_explicit_count":sum(r["ai_fallback_explicit"] for r in signals),
         "explicit_no_sweep_mentions":sum(r["contains_explicit_no_sweep"] for r in signals),
         "weak_flow_mentions":sum(r["contains_weak_flow"] for r in signals),
         "none_bos_context":sum("BOS @ None" in (r["htf_context"] or "") for r in signals),
         "closure_messages":sum("Сделка закрыта" in x["title"] for x in others),
         "take_profit_closures":sum("TAKE PROFIT" in x["title"] for x in others),
         "stop_loss_closures":sum("STOP LOSS" in x["title"] for x in others)}
(OUT/"mtt_signals.json").write_text(json.dumps(signals,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
(OUT/"mtt_summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
(OUT/"mtt_other_messages.json").write_text(json.dumps(others,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
print(json.dumps(summary,ensure_ascii=False,indent=2))
