"""Full outer comparison of independent closed-bar audit and replay exports."""
import argparse
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import importlib.util
import sys


def _load(name, rel):
    # Existing packages initialize the live bot at import time. Load only the adapter.
    file = Path(__file__).resolve().parents[1]/rel
    spec = importlib.util.spec_from_file_location(name,file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runtime = _load("_rz_profile","config/range_zone_runtime.py")
journal = _load("_rz_journal","storage/range_zone_audit.py")
shadow = _load("_rz_observer","scheduler/range_zone_shadow.py")


def _diff(a,b,path=""):
    if isinstance(a,dict) and isinstance(b,dict):
        return [d for k in sorted(a.keys() | b.keys())
                for d in ([path+k] if k not in a or k not in b
                          else _diff(a[k],b[k],path+k+"."))]
    if isinstance(a,list) and isinstance(b,list) and len(a)==len(b):
        return [d for i,(x,y) in enumerate(zip(a,b)) for d in _diff(x,y,path+str(i)+".")]
    if path.endswith("net_r.") and a is not None and b is not None:
        return [] if abs(Decimal(a)-Decimal(b)) <= Decimal("1e-8") else [path[:-1]]
    if path.split(".")[-2:-1] and path.split(".")[-2] in {
            "price","reference_entry","limit_price","tp1","tp2","sl","fill"}:
        if a is not None and b is not None and Decimal(a) == Decimal(b):
            return []
    return [] if a == b and type(a) is type(b) else [path[:-1]]


def compare(left,right):
    counts = [Counter(x["id"] for x in rows) for rows in (left,right)]
    a,b = [{x["id"]:x for x in rows} for rows in (left,right)]
    diffs = {}
    for k in sorted(set(a)|set(b)):
        changes = []
        if k not in a:
            changes.append("missing_shadow")
        elif k not in b:
            changes.append("missing_replay")
        else:
            changes.extend(_diff(a[k],b[k]))
        if any(c[k]>1 for c in counts):
            changes.append("duplicate")
        if changes:
            diffs[k]=changes
    return dict(status="FAIL" if diffs else "PASS" if a else "BLOCKED",
                differences=diffs, keys=len(set(a)|set(b)))


def assess(left,right,profile,window):
    check = compare(left,right)
    reasons = []
    if check["status"] != "PASS":
        reasons.append("PARITY")
    events=compare(window.get("shadow_events",[]),window.get("replay_events",[]))
    if events["status"] != "PASS":
        reasons.append("EVENT_PARITY")
    start,end,as_of = [datetime.fromisoformat(journal.utc(window[k])) for k in ("start","end","as_of")]
    if end-start < timedelta(days=28):
        reasons.append("WINDOW")
    if as_of < end+timedelta(days=7):
        reasons.append("IMMATURE")
    eligible = [x for x in left if x["config_hash"]==profile["config_hash"]
                and start<=datetime.fromisoformat(x["decision_utc"])<end]
    if len(eligible) != len(left):
        reasons.append("SCOPE")
    resolved = [Decimal(x["outcome"]["net_r"]) for x in eligible if x["status"]=="RESOLVED"
                and x["outcome"].get("net_r") is not None]
    if len(resolved)<100:
        reasons.append("SAMPLE")
    mean = sum(resolved)/len(resolved) if resolved else None
    if mean is None or mean<=0:
        reasons.append("EFFECT")
    if any(x["status"] in ("PENDING","CENSORED_END") for x in eligible):
        reasons.append("UNFINISHED")
    for field in ("no_leaks","no_loss","minute_parity","matched_code_costs","t1_go","owner_acceptance"):
        if profile.get(field) is not True:
            reasons.append(field.upper())
    if profile.get("filter") and Decimal(profile.get("paired_r","0"))<=0:
        reasons.append("PAIR")
    if Decimal(str(profile.get("p95_growth","1"))) > Decimal(".05"):
        reasons.append("LATENCY")
    return dict(parity=check,events=events,resolved=len(resolved),mean_net_r=str(mean) if resolved else None,
                statuses=dict(Counter(x["status"] for x in eligible)),reasons=reasons,
                status="FAIL" if check["differences"] or events["differences"] else "BLOCKED" if reasons else "REVIEW",
                live_allowed=False)


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    for key in ("manifest","profile","out"):
        cli.add_argument("--"+key, type=Path, required=True)
    args=cli.parse_args()
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        window=read(args.manifest)
        result=assess(window["shadow"],window["replay"],read(args.profile),window)
    except (KeyError,ValueError,OSError,TypeError,ArithmeticError) as exc:
        result={"status":"BLOCKED","reason":type(exc).__name__,"live_allowed":False}
    args.out.mkdir(parents=True,exist_ok=True)
    (args.out/"comparison.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    print(result["status"])
    return 0 if result["status"]=="REVIEW" else 1


if __name__=="__main__":
    raise SystemExit(main())
