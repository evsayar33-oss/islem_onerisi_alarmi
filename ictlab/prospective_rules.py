"""First-seen exact-source ICT FVG research. Never emits orders or PAPER approval.

The archival hourly data may be delayed. Each forecast starts at acquisition,
not the old candle's close. CME proxies are deliberately excluded.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from ictlab.config import ASSETS
from ictlab.data import DUKA_DIVISOR
from ictlab.prospective_collector import canonical, read, sha, valid_candle

SCHEMA = "ICT.first_seen_fvg_research.v1"
RULES = ("FVG_RECENT_12H", "FVG_RECENT_12H_H4_BREAK")
# Entire finite new FVG grammar is registered independently from the historical
# 30-trade discovery/selection gate. Legacy two rules remain unchanged.
GRID=tuple((a,w,h,rev) for a in (.05,.10,.20) for w in (3,6,12) for h in ("ANY","AGREE","OPPOSE") for rev in (False,True))
def grid_id(a,w,h,rev):
    return f"FVG_ATR_{a:g}_AGE_{w}_H4_{h}"+("_REVERSE" if rev else "")
GRID_RULES=tuple(grid_id(*x) for x in GRID)
LONG_RULES={f"{rule}_HOLD_{h}H":(rule,h) for rule in RULES for h in (12,24)}
HOUR = timedelta(hours=1)
MAX_SIGNAL_AGE = timedelta(hours=30)
GRACE = timedelta(hours=72)


def stamp(s):
    t=datetime.fromisoformat(s)
    if t.tzinfo is None:
        raise ValueError("NAIVE_SOURCE_CLOCK")
    return t.astimezone(timezone.utc)


def data_rows(dataset, now):
    out={}
    for bar in dataset.get("bars",[]):
        # Old sealed partial-minute evidence remains readable, but new
        # registrations/settlements need an explicit complete hourly receipt.
        if dataset.get("instrument") in DUKA_DIVISOR and bar.get("source_minute_count")!=60:
            continue
        t=stamp(bar["open_utc"])
        if t+HOUR<=now and valid_candle(bar):
            if t in out:raise ValueError("DUPLICATE_SOURCE_BAR")
            out[t]=bar
    return out


def signals(rows, now, extended=False):
    if not rows:return None
    last=max(rows)
    if now-last-HOUR>MAX_SIGNAL_AGE:return None
    # Strict hourly observations. Never bridge holidays/missing hours.
    times=[last-i*HOUR for i in reversed(range(30))]
    if not all(t in rows for t in times):return None
    b=[rows[t] for t in times]
    side=0
    for i in range(len(b)-1,len(b)-13,-1):
        prior=range(i-14,i)
        atr=sum(max(b[j]["high"]-b[j]["low"],abs(b[j]["high"]-b[j-1]["close"]),
                    abs(b[j]["low"]-b[j-1]["close"])) for j in prior)/14
        old=b[i-2]
        if atr<=0:continue
        if b[i]["low"]-old["high"]>=.1*atr and all(x["close"]>=old["high"] for x in b[i+1:]):
            side=1;break
        if old["low"]-b[i]["high"]>=.1*atr and all(x["close"]<=old["low"] for x in b[i+1:]):
            side=-1;break
    # Last fully completed UTC H4, compared with its immediately previous H4.
    end=(last+HOUR).replace(minute=0,second=0,microsecond=0)
    end=end.replace(hour=end.hour-end.hour%4)
    keys=[end-i*HOUR for i in reversed(range(1,9))]
    h4=None
    if all(k in rows for k in keys):
        a,p=[rows[k] for k in keys[:4]],[rows[k] for k in keys[4:]]
        h4=1 if p[-1]["close"]>max(x["high"] for x in a) else -1 if p[-1]["close"]<min(x["low"] for x in a) else 0
    result={"FVG_RECENT_12H":side,"FVG_RECENT_12H_H4_BREAK":side if h4==side else 0}
    if extended:
        for threshold,age,mode,reverse in GRID:
            direction=0
            for i in range(len(b)-1,len(b)-age-1,-1):
                prior=range(i-14,i)
                atr=sum(max(b[j]["high"]-b[j]["low"],abs(b[j]["high"]-b[j-1]["close"]),abs(b[j]["low"]-b[j-1]["close"])) for j in prior)/14
                if atr<=0:continue
                old=b[i-2]
                if b[i]["low"]-old["high"]>=threshold*atr and all(x["close"]>=old["high"] for x in b[i+1:]):
                    direction=1;break
                if old["low"]-b[i]["high"]>=threshold*atr and all(x["close"]<=old["low"] for x in b[i+1:]):
                    direction=-1;break
            if mode!="ANY" and h4 is None:continue
            if mode=="AGREE" and h4!=direction:direction=0
            if mode=="OPPOSE" and h4!=-direction:direction=0
            result[grid_id(threshold,age,mode,reverse)]=-direction if reverse else direction
        for name,(base,_) in LONG_RULES.items():
            result[name]=result[base]
    return result,last


def advance_research(raw_ledger,state_path,now=None,extended=False):
    now=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    path=Path(state_path)
    state=json.loads(path.read_text()) if path.exists() else {"schema":SCHEMA,"records":[],"last_source_digest":None}
    if state["schema"]!=SCHEMA:raise ValueError("RESEARCH_SCHEMA")
    for r in state["records"]:
        if sha(r["registration"])!=r["id"] or (r.get("result") and sha(r["result"])!=r.get("result_sha256")):
            raise ValueError("RESEARCH_RECEIPT_SHA_INVALID")
    if extended:
        state["catalog"]={"rules":list(RULES+GRID_RULES+tuple(LONG_RULES)),"assets":list(ASSETS),
                          "planned":len(ASSETS)*len(RULES+GRID_RULES+tuple(LONG_RULES))}
    captures=read(raw_ledger)
    if not captures:return state
    scan=captures[-1]
    clocks=[stamp(capture["captured_utc"]) for capture in captures]
    if clocks[-1]>now:raise ValueError("SOURCE_AFTER_RESEARCH_CLOCK")
    parsed={}
    # A new raw capture may omit a temporarily unavailable instrument or
    # roll beyond the forecast window. Choose the first usable retained
    # capture *after registration* and inside the declared grace period.
    for r in state["records"]:
        if r.get("result"):continue
        reg=r["registration"]
        entry,exit_=stamp(reg["entry_utc"]),stamp(reg["exit_utc"])
        registered=stamp(reg["registered_utc"])
        first=max(bisect_right(clocks,registered),bisect_left(clocks,exit_+HOUR))
        end=bisect_right(clocks,exit_+GRACE)
        result=None
        if first<end:
            duration=LONG_RULES.get(reg["rule"],(None,4))[1]
            if exit_-entry!=duration*HOUR:raise ValueError("INVALID_REGISTERED_HORIZON")
            keys=[entry+i*HOUR for i in range(duration+1)]
            for idx in range(first,end):
                capture=captures[idx]
                ds=capture.get("datasets",{}).get(reg["asset"],{})
                if capture["sha256"]==reg["source_sha256"] or ds.get("instrument")!=reg["instrument"]:
                    continue
                cache_key=(idx,reg["asset"])
                if cache_key not in parsed:
                    parsed[cache_key]=data_rows(ds,clocks[idx])
                rows=parsed[cache_key]
                if all(k in rows for k in keys):
                    raw=rows[exit_]["open"]/rows[entry]["open"]-1
                    side=reg["side"]
                    result={"status":"EXACT_REFERENCE_OPEN_TO_OPEN","capture_sha256":capture["sha256"],
                            "observed_utc":now.isoformat(),"gross_mark_return":raw,
                            "costed_signal_return":side*raw-(reg["cost_bps"]/10000 if side else 0),
                            "not_executable_fill":True}
                    break
        if result is None and now>exit_+GRACE:
            result={"status":"UNRESOLVED_EXACT_WINDOW","observed_utc":now.isoformat()}
        if result is not None:
            r["result"]=result;r["result_sha256"]=sha(result)
    if state.get("last_source_digest")!=scan["sha256"]:
        existing={(r["registration"]["asset"],r["registration"]["rule"],r["registration"]["feature_bar_utc"]) for r in state["records"]}
        for asset,ds in scan.get("datasets",{}).items():
            if asset not in ASSETS:continue
            spec=ASSETS[asset]
            if ds.get("instrument")!=(spec.binance or spec.dukascopy):continue
            measured=signals(data_rows(ds,stamp(scan["captured_utc"])),now,extended=extended)
            if measured is None:continue
            values,last=measured
            for rule,side in values.items():
                if (asset,rule,last.isoformat()) in existing:continue
                entry=now.replace(minute=0,second=0,microsecond=0)+HOUR
                # No overlapping target windows for the same asset and rule.
                if any(r["registration"]["asset"]==asset and r["registration"]["rule"]==rule and
                       stamp(r["registration"]["exit_utc"])>entry for r in state["records"]):continue
                reg={"asset":asset,"instrument":ds["instrument"],"rule":rule,"side":side,
                     "registered_utc":now.isoformat(),"source_sha256":scan["sha256"],
                     "feature_bar_utc":last.isoformat(),"entry_utc":entry.isoformat(),
                     "exit_utc":(entry+LONG_RULES.get(rule,(None,4))[1]*HOUR).isoformat(),"cost_bps":spec.cost_bps,
                     "research_only":True,"paper_approved":False,"live_allowed":False}
                state["records"].append({"id":sha(reg),"registration":reg})
        state["last_source_digest"]=scan["sha256"]
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(".tmp");temp.write_text(canonical(state)+"\n");temp.replace(path)
    return state


def summary(state, source_scan=None):
    out={}
    for r in state.get("records",[]):
        reg=r["registration"];key=reg["asset"]+":"+reg["rule"]
        m=out.setdefault(key,{"registered":0,"active_signals":0,"exact":0,"unresolved":0,"pending":0,"costed_active_returns":[],"extra_stress_cost_sum":0.0})
        m["registered"]+=1;m["active_signals"]+=int(reg["side"]!=0)
        result=r.get("result",{})
        if result.get("status")=="EXACT_REFERENCE_OPEN_TO_OPEN":
            m["exact"]+=1
            if reg["side"]:
                m["costed_active_returns"].append(result["costed_signal_return"])
                # Baseline already includes one round trip. Reuse the cost
                # frozen with this exact record, never today's config.
                m["extra_stress_cost_sum"]+=reg["cost_bps"]/10000
        elif result:m["unresolved"]+=1
        else:m["pending"]+=1
    for v in out.values():
        x=v.pop("costed_active_returns")
        v["matched_active_returns"]=len(x)
        extra=v.pop("extra_stress_cost_sum")
        net=sum(x)
        v["mean_costed_active_return"]=net/len(x) if x else None
        v["mean_2x_costed_active_return"]=(net-extra)/len(x) if x else None
    catalog=state.get("catalog",{})
    rules=catalog.get("rules",list(RULES))
    coverage={}
    for asset in catalog.get("assets",list(ASSETS)):
        rows=[out[asset+":"+rule] for rule in rules if asset+":"+rule in out]
        item={"planned_rule_cells":len(rules),"registered_rule_cells":len(rows),
              "unregistered_rule_cells":len(rules)-len(rows),
              "exact_marked_rule_cells":sum(r["exact"]>0 for r in rows),
              "pending_rule_cells":sum(r["pending"]>0 for r in rows)}
        if source_scan is not None:
            exact=source_scan.get("datasets",{}).get(asset,{})
            proxy=asset+"_FUTURES_PROXY" in source_scan.get("proxy_datasets",{})
            spec=ASSETS[asset]
            if exact.get("instrument")== (spec.binance or spec.dukascopy):
                item["current_source_status"]="EXACT_SOURCE_PRESENT"
            elif proxy:
                item["current_source_status"]="EXACT_SOURCE_MISSING_CONTEXT_PROXY_ONLY"
            else:
                item["current_source_status"]="EXACT_SOURCE_MISSING"
            item["current_source_failure_codes"]=sorted({
                str(value) for key,value in source_scan.get("failed_sources",{}).items()
                if key.startswith(asset+"/")
            })
        coverage[asset]=item
    return {"schema":SCHEMA,"research_only":True,"paper_approved":False,"live_allowed":False,
            "rules":rules,"planned_asset_rules":catalog.get("planned",len(ASSETS)*len(RULES)),
            "cost_review":{"unit":"MODELED_ROUND_TRIP_RETURN","registration_policy":"EXACT_SOURCE_BEFORE_OUTCOME_NO_COST_VETO",
                           "baseline_multiplier":1,"stress_multiplier":2,"actual_execution_cost_verified":False},
            "registrations":len(state.get("records",[])),"results":out,"coverage_by_asset":coverage}
