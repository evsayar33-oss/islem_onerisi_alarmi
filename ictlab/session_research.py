"""Fixed session-aware historical FVG study; no first-seen or trading claim.

14 prior complete hourly ranges, 3 adjacent setup bars, fixed 0.1 median
range threshold. Hold 12/24 *observed* hours, not wall-clock hours. Any
gap is explicit. No candidate ranking, no synthetic prices.
"""
from collections import defaultdict
from exit_policy_research import compare as compare_exits, compare_peer, add as add_exits, report as exit_report
from datetime import timedelta
from statistics import median, mean
from pathlib import Path
import json

from ictlab.config import ASSETS
from ictlab.prospective_collector import read, sha, valid_candle, canonical
from ictlab.prospective_rules import stamp, data_rows, HOUR

SCHEMA = "ICT.session_observed_fvg_replay.v1"
HORIZONS = (12, 24)
MAX_GAP = timedelta(hours=72)
MAX_SPAN = timedelta(days=7)


def first_seen(captures):
    """Keep distinct source identities; never overwrite first complete bars."""
    books = defaultdict(dict)
    revisions = defaultdict(int)
    for capture in captures:
        now = stamp(capture["captured_utc"])
        for asset, spec in ASSETS.items():
            exact = capture.get("datasets", {}).get(asset, {})
            proxy = capture.get("proxy_datasets", {}).get(asset+"_FUTURES_PROXY", {})
            sources = []
            if exact.get("instrument") == (spec.binance or spec.dukascopy):
                sources.append(("EXACT", exact["instrument"], data_rows(exact, now)))
            if proxy.get("symbol")==spec.yahoo and proxy.get("source")=="YAHOO_CONTINUOUS_FUTURES_PROXY_60M" and proxy.get("distinct_from_primary_dukas_bid") is True:
                rows = {}
                for bar in proxy.get("bars", []):
                    t = stamp(bar["open_utc"])
                    if t+HOUR<=now and valid_candle(bar):
                        if t in rows:
                            raise ValueError("DUPLICATE_PROXY_BAR")
                        rows[t] = bar
                sources.append(("CONTEXT_FUTURES", spec.yahoo, rows))
            for role, instrument, rows in sources:
                key = asset, role, instrument
                for t, bar in rows.items():
                    if t in books[key]:
                        if books[key][t][0] != bar:
                            revisions[key] += 1
                    else:
                        books[key][t] = (bar, capture["sha256"])
    return books, revisions


def rule(bars, times, i):
    if i < 14 or times[i]-times[i-1]!=HOUR or times[i-1]-times[i-2]!=HOUR:
        return None
    if times[i]-times[i-14]>MAX_SPAN or any(b-a>MAX_GAP for a,b in zip(times[i-14:i],times[i-13:i+1])):
        return None
    scale = median(b["high"]-b["low"] for b in bars[i-14:i])
    if scale <= 0:
        return None
    old, new = bars[i-2], bars[i]
    if new["low"]-old["high"] >= .1*scale:
        return 1
    if old["low"]-new["high"] >= .1*scale:
        return -1
    return 0


def exit_challenger(bars, entry, terminal, side, cost):
    """Frozen exploratory close-trigger policies, executed at the next observed open."""
    if not side:
        return {}
    start=bars[entry]["open"]
    result={}
    for name in ("no_progress_3","target_1pct","stop_1pct","target_or_stop_1pct"):
        stop=terminal
        for j in range(entry,terminal):
            signed=side*(bars[j]["close"]/start-1)
            if ((name=="no_progress_3" and j-entry==2 and signed<=0)
                or (name in ("target_1pct","target_or_stop_1pct") and signed>=.01)
                or (name in ("stop_1pct","target_or_stop_1pct") and signed<=-.01)):
                stop=j+1
                break
        result[name]={"net_return":side*(bars[stop]["open"]/start-1)-cost,
                      "hold_observed_bars":stop-entry}
    return result


def evaluate(book, horizon, cost_bps):
    times = sorted(book)
    bars = [book[t][0] for t in times]
    windows, active = [], []
    exit_book={}
    eligible = dropped = 0
    i = 14
    # Frozen schedule: nonoverlapping candidate windows even when flat.
    while i < len(times):
        side = rule(bars, times, i)
        if side is None:
            i += 1
            continue
        eligible += 1
        entry, exit_ = i+1, i+1+horizon
        if exit_ >= len(times):
            break
        path = times[i:exit_+1]
        gaps = [b-a for a,b in zip(path,path[1:])]
        if path[-1]-path[0]>MAX_SPAN or any(x>MAX_GAP or x<HOUR for x in gaps):
            dropped += 1
            i += 1
            continue
        r = bars[exit_]["open"]/bars[entry]["open"]-1
        cost = cost_bps/10000
        row = {"feature_utc":times[i].isoformat(), "entry_utc":times[entry].isoformat(),
               "exit_utc":times[exit_].isoformat(), "observed_hold_bars":horizon,
               "actual_elapsed_hours":(times[exit_]-times[entry])/HOUR,
               "gap_count":sum(x>HOUR for x in gaps), "max_gap_hours":max(gaps)/HOUR,
               "side":side, "reference_return":r, "net_return":side*r-(cost if side else 0),
               "net_2x_cost":side*r-(2*cost if side else 0),
               "long_control_net":r-cost, "flat_control_net":0,
               "feature_capture_sha256":book[times[i]][1],
               "entry_capture_sha256":book[times[entry]][1],
               "exit_capture_sha256":book[times[exit_]][1]}
        row["exit_challenger"]=exit_challenger(bars,entry,exit_,side,cost)
        windows.append(row)
        if side:
            active.append(row)
            start=bars[entry]["open"]
            add_exits(exit_book,"LONG" if side==1 else "SHORT",compare_peer(
                [side*(bars[j]["close"]/start-1) for j in range(entry,exit_)],
                [side*(bars[j]["open"]/start-1) for j in range(entry,exit_+1)],cost))
        i = exit_
    def avg(rows, field):
        return mean(x[field] for x in rows) if rows else None
    policies={}
    for name in ("no_progress_3","target_1pct","stop_1pct","target_or_stop_1pct"):
        marks=[x for x in active if name in x["exit_challenger"]]
        policies[name]={"n":len(marks),
                        "mean_net":mean(x["exit_challenger"][name]["net_return"] for x in marks) if marks else None,
                        "mean_delta_vs_fixed":mean(x["exit_challenger"][name]["net_return"]-x["net_return"] for x in marks) if marks else None,
                        "mean_hold_bars":mean(x["exit_challenger"][name]["hold_observed_bars"] for x in marks) if marks else None}
    return {"expanded_exit_policy_replay_only":exit_report(exit_book),"exit_challenger_replay_only":policies,"eligible_nonoverlap_candidates":eligible, "gap_rejections":dropped,
            "marked_windows":len(windows), "active_windows":len(active),
            "mean_active_net":avg(active,"net_return"), "mean_active_net_2x_cost":avg(active,"net_2x_cost"),
            "mean_matched_long_control":avg(active,"long_control_net"),
            "mean_all_windows_net":avg(windows,"net_return"), "windows":windows}


def study(ledger):
    captures = read(ledger)
    books, revisions = first_seen(captures)
    results = {}
    for asset, spec in ASSETS.items():
        identities = [("EXACT",spec.binance or spec.dukascopy)]
        if not spec.binance:
            identities.append(("CONTEXT_FUTURES",spec.yahoo))
        for role, instrument in identities:
            key = asset,role,instrument
            book = books.get(key,{})
            results[asset+":"+role] = {"instrument":instrument, "role":role,
                "first_complete_bars":len(book), "ignored_bar_revisions":revisions.get(key,0),
                "cost_bps_reference_only":spec.cost_bps,
                "horizons":{str(h):evaluate(book,h,spec.cost_bps) for h in HORIZONS}}
    return {"schema":SCHEMA,"raw_capture_count":len(captures),
            "source_chain_head":captures[-1]["sha256"] if captures else None,
            "historical_replay":True,"untouched_oos":False,"not_executable_fills":True,
            "research_only":True,"paper_approved":False,"live_allowed":False,
            "planned_rule_cells":len(results)*len(HORIZONS),"results":results}


def publish(ledger, output):
    report = study(ledger)
    path = Path(output)
    path.parent.mkdir(parents=True,exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(canonical(report)+"\n")
    temp.replace(path)
    return report

FORWARD_SCHEMA = "ICT.session_observed_fvg_forward.v1"

def recovery_receipt(row,books):
    reg=row["registration"];old=row.get("result")
    if not old or old.get("status")!="OBSERVED_BAR_REFERENCE_MARK" or not reg["side"]:return None
    h=reg["observed_hold_bars"];side=reg["side"];cost=reg["cost_bps"]/10000
    book=books.get((reg["asset"],"EXACT",reg["instrument"]),{})
    entry,exit_=stamp(old["entry_utc"]),stamp(old["exit_utc"])
    seq=sorted(t for t in book if entry<=t<=exit_)
    if len(seq)!=h+1 or seq[0]!=entry or seq[-1]!=exit_:return None
    if book[entry][1]!=old["entry_capture_sha256"] or book[exit_][1]!=old["exit_capture_sha256"]:return None
    if any(not HOUR<=b-a<=MAX_GAP for a,b in zip(seq,seq[1:])):return None
    marks=[book[t][0] for t in seq];start=marks[0]["open"]
    raw=marks[-1]["open"]/start-1
    if abs(raw-old["reference_return"])>1e-10:return None
    policies=compare_exits([side*(m["close"]/start-1) for m in marks[:-1]],
                           [side*(m["open"]/start-1) for m in marks],cost)
    if not policies:return None
    return {"schema":"ICT_RECOVERY_V1","original_result_sha256":row["result_sha256"],
            "original_net":old["net_return"],"original_nonpositive":old["net_return"]<=0,
            "source_path_sha256":sha([(t.isoformat(),book[t][1],book[t][0]) for t in seq]),
            "policies":policies,"research_only":True,"untouched_oos":False,"not_executable_fills":True}


def advance(ledger, state_path, now=None):
    """New independent first-seen lane; old exact wall-clock records unchanged."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("NAIVE_RESEARCH_CLOCK")
    captures = read(ledger)
    if captures and stamp(captures[-1]["captured_utc"])>now:
        raise ValueError("CAPTURE_AFTER_RESEARCH_CLOCK")
    books,_ = first_seen(captures)
    path = Path(state_path)
    state = json.loads(path.read_text()) if path.exists() else {"schema":FORWARD_SCHEMA,"records":[]}
    if state["schema"]!=FORWARD_SCHEMA:
        raise ValueError("SESSION_STATE_SCHEMA")
    for row in state["records"]:
        reg = row["registration"]
        if sha(reg)!=row["id"] or (row.get("result") and sha(row["result"])!=row.get("result_sha256")):
            raise ValueError("SESSION_STATE_DIGEST")
        if row.get("result"):
            continue
        registered = stamp(reg["registered_utc"])
        book = books.get((reg["asset"],"EXACT",reg["instrument"]),{})
        times = sorted(t for t in book if t>registered)
        h = reg["observed_hold_bars"]
        result = None
        if len(times)>h:
            sequence=times[:h+1]
            gaps=[b-a for a,b in zip(sequence,sequence[1:])]
            if sequence[-1]-registered<=MAX_SPAN and all(HOUR<=g<=MAX_GAP for g in gaps):
                a,b=book[sequence[0]],book[sequence[-1]]
                raw=b[0]["open"]/a[0]["open"]-1
                side=reg["side"];cost=reg["cost_bps"]/10000 if side else 0
                result={"status":"OBSERVED_BAR_REFERENCE_MARK","entry_utc":sequence[0].isoformat(),
                        "exit_utc":sequence[-1].isoformat(),"entry_capture_sha256":a[1],
                        "exit_capture_sha256":b[1],"actual_elapsed_hours":(sequence[-1]-sequence[0])/HOUR,
                        "gap_count":sum(g>HOUR for g in gaps),"reference_return":raw,
                        "net_return":side*raw-cost,"net_2x_cost":side*raw-2*cost,
                        "long_control_net":raw-reg["cost_bps"]/10000,
                        "not_executable_fill":True,"observed_at":now.isoformat()}
        if result is None and now>registered+MAX_SPAN+MAX_GAP:
            result={"status":"UNRESOLVED_OBSERVED_WINDOW","observed_at":now.isoformat()}
        if result is not None:
            row["result"]=result;row["result_sha256"]=sha(result)
    # Never backdate registrations or substitute a continuous futures symbol.
    for asset,spec in ASSETS.items():
        instrument=spec.binance or spec.dukascopy
        book=books.get((asset,"EXACT",instrument),{})
        times=sorted(book)
        if not times or now-times[-1]-HOUR>timedelta(hours=30):
            continue
        bars=[book[t][0] for t in times]
        # A session break can leave the last complete bar isolated. Use the
        # most recent *eligible* three-hour setup inside the same 30h age cap.
        feature=None
        for i in range(len(times)-1,13,-1):
            if now-times[i]-HOUR>timedelta(hours=30):
                break
            side=rule(bars,times,i)
            if side is not None:
                feature=times[i]
                break
        if feature is None:
            continue
        for h in HORIZONS:
            candidates=[r for r in state["records"] if r["registration"]["asset"]==asset and r["registration"]["observed_hold_bars"]==h]
            if any(not r.get("result") or r["registration"]["feature_utc"]==feature.isoformat() for r in candidates):
                continue
            reg={"asset":asset,"instrument":instrument,"observed_hold_bars":h,"side":side,
                 "registered_utc":now.isoformat(),"feature_utc":feature.isoformat(),
                 "feature_capture_sha256":book[feature][1],"source_chain_head":captures[-1]["sha256"],
                 "cost_bps":spec.cost_bps,"research_only":True,"paper_approved":False,"live_allowed":False}
            state["records"].append({"id":sha(reg),"registration":reg})
    recovery=state.setdefault("strategy_recovery",{})
    # Separate evidence, never rewrite the result or its digest.
    candidates=[r for r in state["records"] if r.get("result") and r["registration"]["side"] and r["id"] not in recovery]
    for r in candidates[:64]:
        receipt=recovery_receipt(r,books)
        if receipt is not None:recovery[r["id"]]=receipt
    state.update(research_only=True,paper_approved=False,live_allowed=False)
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(".tmp");tmp.write_text(canonical(state)+"\n");tmp.replace(path)
    return state
