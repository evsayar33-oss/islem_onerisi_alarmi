"""Prospective free 1h market-data collector for ICT research (NO TRADING).

Separate from historical locked ICT holdout. Never calls the trading
simulator, issues a signal, places an order, or retroactively marks a
yesterday candle as a contemporaneous strategy prediction.

Historical bars fetched *today* are labeled first-observed TODAY and are
only eligible as future research input from today's acquisition time onward.
No manufactured OHLC highs/lows or interpolated gaps.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import gzip
import tempfile
import re
import io
import json
import lzma
import math
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

from ictlab.config import ASSETS
from ictlab.data import DUKA_DIVISOR, decode_dukascopy_candles

SCHEMA = "ICT.prospective_real_market_data.v1"
ENDPOINT = "https://datafeed.dukascopy.com/datafeed"
BINANCE = "https://data.binance.vision/data/spot/daily/klines"
BINANCE_PUBLIC_KLINES = "https://data-api.binance.vision/api/v3/klines"
MAX_COMPRESSED_BYTES = 4000000
MAX_RAW_BYTES = 12000000


def canonical(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def sha(row):
    return hashlib.sha256(canonical(row).encode("utf-8")).hexdigest()


def fetch_public(url):
    response = requests.get(url, timeout=18,
                            headers={"User-Agent": "ICT-free-research-data/1"})
    if response.status_code == 404:
        return None
    response.raise_for_status()
    if len(response.content) > MAX_COMPRESSED_BYTES:
        raise ValueError("OVERSIZED_PROVIDER_RESPONSE")
    return response.content


def valid_candle(ohlc):
    try:
        o,h,l,c,v = [float(ohlc[k]) for k in ("open","high","low","close","volume")]
    except (ValueError, KeyError, TypeError, OverflowError):
        return False
    return (all(math.isfinite(z) for z in (o,h,l,c,v))
            and min(o,h,l,c)>0 and v>=0
            and h>=max(o,c,l) and l<=min(o,c,h))


def binance_rows(raw, day, observed):
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        files = [n for n in bundle.namelist() if n.endswith(".csv")]
        if len(files) != 1:
            raise ValueError("BINANCE_INVALID_ARCHIVE")
        with bundle.open(files[0]) as fh:
            payload = fh.read(MAX_RAW_BYTES + 1)
    if len(payload) > MAX_RAW_BYTES:
        raise ValueError("BINANCE_UNCOMPRESSED_OVERSIZE")
    rows = {}
    for row in csv.reader(io.StringIO(payload.decode("utf-8-sig"))):
        if len(row) < 7:
            continue
        try:
            stamp = int(row[0])
            # Binance public archives switched 2025+ to microsecond UTC.
            seconds = stamp / (1000000 if stamp >= 10**15 else 1000)
            opened = datetime.fromtimestamp(seconds,timezone.utc)
            bar = {k:float(v) for k,v in zip(
                ("open","high","low","close","volume"),row[1:6])}
        except (OverflowError, ValueError, TypeError, OSError):
            continue
        if (opened.date()!=day or opened+timedelta(hours=1)>observed
                or opened.minute!=0 or opened.second!=0 or opened.microsecond!=0
                or not valid_candle(bar)):
            continue
        key=opened.isoformat()
        candle={"open_utc":key, **{k:round(float(v),8) for k,v in bar.items()}}
        if key in rows and rows[key]!=candle:
            raise ValueError("BINANCE_CONFLICTING_DUPLICATE_BAR")
        rows[key]=candle
    return [rows[k] for k in sorted(rows)]


def binance_recent_rows(raw, start, cutoff):
    """Official public Spot API. Validate explicit millisecond close time."""
    data=json.loads(raw)
    if not isinstance(data,list) or len(data)>48:raise ValueError("BINANCE_PUBLIC_RESPONSE")
    out={}
    for row in data:
        if not isinstance(row,list) or len(row)!=12 or type(row[0]) is not int or type(row[6]) is not int:
            raise ValueError("BINANCE_PUBLIC_KLINE_SCHEMA")
        ms=row[0]
        opened=datetime.fromtimestamp(ms/1000,timezone.utc)
        if ms%3600000 or row[6]!=ms+3599999:
            raise ValueError("BINANCE_PUBLIC_KLINE_TIME")
        if not start<=opened or opened+timedelta(hours=1)>cutoff:
            continue
        values={k:float(v) for k,v in zip(("open","high","low","close","volume"),row[1:6])}
        if not valid_candle(values):raise ValueError("BINANCE_PUBLIC_KLINE_OHLC")
        key=opened.isoformat()
        if key in out:raise ValueError("BINANCE_PUBLIC_DUPLICATE_HOUR")
        out[key]={"open_utc":key,**{k:round(v,8) for k,v in values.items()}}
    return [out[k] for k in sorted(out)]


def dukascopy_rows(raw,day,observed,symbol):
    # Bounded decode: exactly the daily minute-file record width.
    try:
        decoder=lzma.LZMADecompressor()
        data=decoder.decompress(raw,max_length=24*1440+1)
    except lzma.LZMAError as exc:
        raise ValueError("DUKASCOPY_INVALID_ARCHIVE") from exc
    if len(data)>24*1440 or len(data)%24 or not decoder.eof or decoder.unused_data:
        raise ValueError("DUKASCOPY_INVALID_MINUTE_FILE")
    midnight = datetime(day.year,day.month,day.day,tzinfo=timezone.utc)
    frame=decode_dukascopy_candles(raw,midnight,DUKA_DIVISOR[symbol])
    if frame.empty:
        return []
    if frame.index.has_duplicates:
        raise ValueError("DUKASCOPY_DUPLICATE_MINUTE")
    frame=frame.sort_index()
    out=[]
    for stamp,group in frame.groupby(frame.index.floor("h")):
        opened=stamp.to_pydatetime().astimezone(timezone.utc)
        if opened.date()!=day or opened+timedelta(hours=1)>observed:
            continue
        # A partial minute set can understate hourly highs/lows and volume.
        # Only a complete exact 60-minute grid forms a 1h prospective candle.
        expected=pd.date_range(stamp,periods=60,freq="min")
        if not group.index.equals(expected):
            continue
        if not all(valid_candle(x) for x in group.to_dict("records")):
            continue
        values={"open":group.iloc[0]["open"],"high":group["high"].max(),
                "low":group["low"].min(),"close":group.iloc[-1]["close"],
                "volume":group["volume"].sum()}
        if valid_candle(values):
            out.append({"open_utc":opened.isoformat(),
                        **{k:round(float(v),8) for k,v in values.items()},
                        "source_minute_count":60})
    return out


def previous_market_candidate_days(now, wanted=3):
    """Select previous weekday UTC dates, not assumed completed sessions.

    Holiday calendars and early closes are provider-specific. Missing source
    remains missing; this only ensures Monday scans include the last Friday.
    Do NOT manufacture the skipped weekend/holiday bars.
    """
    days = []
    cursor = now.date()
    while len(days) < wanted:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            days.append(cursor)
    return sorted(days)


# These are distinct CME-style continuous futures proxies, NOT Dukascopy
# BID CFDs and NEVER substitutions in ICT strategy backtests/production.
YAHOO_FUTURES_PROXIES = {
    "NQ": "NQ=F", "SPX": "ES=F", "XAU": "GC=F", "XAG": "SI=F",
}


def futures_proxy_rows(raw, ticker, observed):
    """Read public Yahoo 60m OHLCV with strict instrument/time sanity.

    Yahoo continuous rolls, pricing and session hours differ materially from
    the original Dukascopy CFD market. Retain this dataset only as a parallel
    context-control series. It MUST NOT be selected as the same asset in the
    historical ICT regime/fill engine.
    """
    if not raw or len(raw) > MAX_COMPRESSED_BYTES:
        raise ValueError("YAHOO_PROXY_RESPONSE_INVALID")
    payload = json.loads(raw)
    result = payload.get("chart", {}).get("result", [])
    if not isinstance(result, list) or len(result) != 1:
        raise ValueError("YAHOO_PROXY_CHART_UNAVAILABLE")
    chart = result[0]
    meta = chart.get("meta", {})
    if meta.get("symbol") != ticker:
        raise ValueError("YAHOO_PROXY_WRONG_INSTRUMENT")
    indicators = chart.get("indicators", {}).get("quote", [])
    timestamps = chart.get("timestamp", [])
    if not isinstance(indicators, list) or len(indicators) != 1:
        raise ValueError("YAHOO_PROXY_QUOTES_UNAVAILABLE")
    quote = indicators[0]
    names = ("open", "high", "low", "close", "volume")
    if not all(isinstance(quote.get(k), list) for k in names):
        raise ValueError("YAHOO_PROXY_INCOMPLETE_FIELDS")
    seen = {}
    for i, ts in enumerate(timestamps):
        try:
            t = datetime.fromtimestamp(int(ts),timezone.utc)
            if (t + timedelta(hours=1) > observed
                    or t < observed - timedelta(days=7)):
                continue
            bar = {name: quote[name][i] for name in names}
            if not valid_candle(bar):
                continue
        except (TypeError,ValueError,OverflowError,OSError,IndexError):
            continue
        seen[t.isoformat()] = {
            "open_utc":t.isoformat(),
            **{k:round(float(v),8) for k,v in bar.items()}}
    return [seen[k] for k in sorted(seen)]


def collect_futures_context_proxies(now, get, failures):
    """Data are deliberately NOT merged into exact-venue CFD observations."""
    result={}
    for asset,ticker in YAHOO_FUTURES_PROXIES.items():
        url=("https://query1.finance.yahoo.com/v8/finance/chart/"
             +ticker.replace("=","%3D")+"?range=7d&interval=60m")
        try:
            blob=get(url)
            if blob is None:
                failures[asset+"/YAHOO_PROXY"]="NO_PUBLIC_CHART"
                continue
            bars=futures_proxy_rows(blob,ticker,now)
            if not bars:
                failures[asset+"/YAHOO_PROXY"]="NO_VERIFIED_CLOSED_PROXY_BARS"
                continue
            result[asset+"_FUTURES_PROXY"]={
                "symbol":ticker,
                "source":"YAHOO_CONTINUOUS_FUTURES_PROXY_60M",
                "distinct_from_primary_dukas_bid":True,
                "execution_substitute_permitted":False,
                "trade_signal_permitted":False,
                "source_recorded_utc":now.isoformat(),
                "provider_sha256":hashlib.sha256(blob).hexdigest(),
                "provider_url":url,
                "latest_complete_bar":bars[-1]["open_utc"],
                "bars":bars,
            }
        except (ValueError,TypeError,KeyError,OverflowError,
                requests.RequestException,OSError) as exc:
            status=(getattr(getattr(exc,"response",None),"status_code",None)
                    if isinstance(exc,requests.RequestException) else None)
            failures[asset+"/YAHOO_PROXY"]=(
                "HTTP_"+str(status) if status else type(exc).__name__)
    return result


def collect(now=None,get=fetch_public):
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("UTC_CLOCK_REQUIRED")
    now=now.astimezone(timezone.utc)
    datasets={}
    failures={}
    for asset,spec in ASSETS.items():
        rows={}
        provenance=[]
        # Crypto trades through weekends. US index/metal derivatives have
        # exchange sessions: use previous three weekdays (candidate dates)
        # and verify every requested day against actual published bars.
        days = ([(now-timedelta(days=lag)).date() for lag in (2,1)]
                if spec.binance else previous_market_candidate_days(now))
        # Retry the newest transient failure once after the first pass.
        # 403/429 still stop that instrument; a real denial isn't retried.
        queue=list(days)
        for day in queue:
            if spec.binance:
                url=f"{BINANCE}/{spec.binance}/1h/{spec.binance}-1h-{day}.zip"
            else:
                instrument=spec.dukascopy
                url=(f"{ENDPOINT}/{instrument}/{day.year}/{day.month-1:02d}/"
                     f"{day.day:02d}/BID_candles_min_1.bi5")
            try:
                blob=get(url)
                if blob is None:
                    failures[f"{asset}/{day}"]="NOT_PUBLISHED_OR_MARKET_CLOSED"
                    continue
                parsed=(binance_rows(blob,day,now) if spec.binance
                        else dukascopy_rows(blob,day,now,spec.dukascopy))
                if not parsed:
                    failures[f"{asset}/{day}"]="NO_VALID_COMPLETE_BARS"
                    continue
                failures.pop(f"{asset}/{day}",None)
                provenance.append({"provider":"BINANCE_SPOT_ARCHIVE" if spec.binance
                                   else "DUKASCOPY_BID_CANDLES",
                                   "day":day.isoformat(),
                                   "raw_sha256":hashlib.sha256(blob).hexdigest(),
                                   "url":url})
                for row in parsed:
                    rows[row["open_utc"]]=row
            except (requests.RequestException, ValueError, TypeError,
                    KeyError, OSError, zipfile.BadZipFile, EOFError,
                    RuntimeError) as exc:
                code=getattr(getattr(exc,"response",None),"status_code",None)
                failures[f"{asset}/{day}"]=(
                    "HTTP_"+str(code) if code else type(exc).__name__)
                # A real 403 access denial or 429 throttling is not a
                # market holiday. Do not hammer every historical day and
                # misclassify blocked provider access as 'no session'.
                if spec.binance and code in (403,429,451):
                    failures[asset+"/PRIMARY_PROVIDER_ACCESS"]="BINANCE_ARCHIVE_BLOCKED_HTTP_"+str(code)
                    break
                if not spec.binance and code in (403,429):
                    failures[asset+"/PRIMARY_PROVIDER_ACCESS"]=(
                        "DUKASCOPY_BLOCKED_HTTP_"+str(code))
                    break
                transient = (code in (500,502,503,504)
                             or isinstance(exc,requests.exceptions.Timeout)
                             or (isinstance(exc,requests.exceptions.ConnectionError)
                                 and not isinstance(exc,requests.exceptions.SSLError)))
                if day == days[-1] and len(queue)==len(days) and transient:
                    queue.append(day)
        if spec.binance and asset+"/PRIMARY_PROVIDER_ACCESS" not in failures:
            # A small conservative buffer after each hour's close. Use the
            # official market-data-only endpoint and preserve archive values.
            cutoff=(now-timedelta(minutes=2)).replace(minute=0,second=0,microsecond=0)
            start=cutoff-timedelta(hours=48)
            url=(BINANCE_PUBLIC_KLINES+"?symbol="+spec.binance+"&interval=1h&limit=48"
                 +"&startTime="+str(int(start.timestamp()*1000))+"&endTime="+str(int(cutoff.timestamp()*1000)-1))
            try:
                blob=get(url)
                if blob is None:raise ValueError("BINANCE_PUBLIC_NOT_PUBLISHED")
                recent=binance_recent_rows(blob,start,cutoff)
                if not recent:raise ValueError("BINANCE_PUBLIC_NO_COMPLETE_BARS")
                # A disagreement is a source-quality event, not permission to
                # revise a sealed archive or mix conflicting quotes.
                if any(row["open_utc"] in rows and rows[row["open_utc"]]!=row for row in recent):
                    raise ValueError("BINANCE_PUBLIC_ARCHIVE_CONFLICT")
                provenance.append({"provider":"BINANCE_SPOT_PUBLIC_KLINES","start_utc":start.isoformat(),
                                   "cutoff_utc":cutoff.isoformat(),"raw_sha256":hashlib.sha256(blob).hexdigest(),"url":url})
                for row in recent:rows.setdefault(row["open_utc"],row)
            except (requests.RequestException,ValueError,TypeError,KeyError,OSError,OverflowError) as exc:
                code=getattr(getattr(exc,"response",None),"status_code",None)
                failures[asset+"/BINANCE_PUBLIC_KLINES"]="HTTP_"+str(code) if code else str(exc) if isinstance(exc,ValueError) else type(exc).__name__
        if rows:
            datasets[asset]={"instrument":spec.binance or spec.dukascopy,
                              "source_recorded_utc":now.isoformat(),
                              "latest_complete_bar":max(rows),
                              "bars": [rows[k] for k in sorted(rows)],
                              "provider_provenance":provenance,
                              "signals_first_observed_in_past":False,
                              "is_prospective_trade_confirmation":False}
    # Explicit 1h CME-style proxies for contextual analysis, never direct
    # replacement for missing Dukascopy BID CFD market observations.
    proxies=collect_futures_context_proxies(now,get,failures)
    return {"schema":SCHEMA,
            "captured_utc":now.isoformat(),
            "source_market":"SIX_ORIGINAL_ICT_ASSETS",
            "datasets":datasets,"proxy_datasets":proxies,
            "failed_sources":failures,
            "no_synthetic_intervals":True,
            "dukascopy_hourly_quality":"EXACT_60_VALID_UNIQUE_MINUTES_V2",
            "historical_fetched_later_not_retroactive_first_seen_signal":True,
            "research_only":True,"paper_approved":False,"live_allowed":False}


def segment_dir(path):
    return Path(path).with_suffix(".segments")


def ledger_texts(path):
    # Old JSONL bytes remain immutable; segments extend the same SHA chain.
    if path.exists():
        with path.open(encoding="utf-8") as fh:
            yield from fh
    folder=segment_dir(path)
    if folder.exists():
        for item in sorted(folder.iterdir()):
            if not re.fullmatch(r"[0-9]{12}-[0-9a-f]{64}\.json(?:\.gz)?",item.name):
                raise ValueError("ICT_UNKNOWN_SEGMENT")
            opener=gzip.open if item.suffix==".gz" else open
            with opener(item,"rb") as fh:
                raw=fh.read(MAX_RAW_BYTES+1)
            if len(raw)>MAX_RAW_BYTES:
                raise ValueError("ICT_SEGMENT_TOO_LARGE")
            record=json.loads(raw)
            if record["sha256"]!=item.name.split("-",1)[1].split(".")[0]:
                raise ValueError("ICT_SEGMENT_IDENTITY_INVALID")
            yield raw.decode("utf-8")


def read(path):
    path=Path(path)
    prev="GENESIS";last=None;out=[]
    for text in ledger_texts(path):
        rec=json.loads(text)
        signed={k:v for k,v in rec.items() if k!="sha256"}
        if rec.get("prev_sha256")!=prev or rec.get("sha256")!=sha(signed):
            raise ValueError("ICT_EVIDENCE_SHA_CHAIN_INVALID")
        stamp=datetime.fromisoformat(rec["captured_utc"])
        if stamp.tzinfo is None or (last is not None and stamp<=last):
            raise ValueError("ICT_EVIDENCE_CLOCK_REWIND")
        last=stamp;prev=rec["sha256"];out.append(rec)
    return out


def append(path,scan,*,segmented=False):
    old=read(path)
    if scan.get("schema")!=SCHEMA or (not scan["datasets"] and not scan.get("proxy_datasets")):
        return {"status":"NO_REAL_COMPLETE_BARS_NO_APPEND","records":len(old)}
    summary={asset: {"latest":v["latest_complete_bar"],"instrument":v.get("instrument"),
                     "raw_sha": [k["raw_sha256"] for k in v["provider_provenance"]]}
             for asset,v in scan["datasets"].items()}
    # Independent proxy source digests cannot silently mutate original
    # instrument truth; recording any new provider data never makes a trade.
    proxy_summary={asset: {"latest":v["latest_complete_bar"],"instrument":v.get("instrument"),
                           "raw_sha":v["provider_sha256"],
                           "instrument":v["symbol"]}
                   for asset,v in scan.get("proxy_datasets",{}).items()}
    digest_input={"primary_exact":summary,"independent_context_proxy":proxy_summary}
    if any(v.get("instrument") in DUKA_DIVISOR for v in scan["datasets"].values()):
        digest_input["dukascopy_hourly_quality"]=scan.get("dukascopy_hourly_quality")
    key=sha(digest_input)
    if old and old[-1].get("input_digest")==key:
        return {"status":"IDENTICAL_SOURCE_NO_DUPLICATE_EVENT","records":len(old)}
    row=dict(scan)
    row["input_digest"]=key
    row["prev_sha256"]=old[-1]["sha256"] if old else "GENESIS"
    row["sha256"]=sha({k:v for k,v in row.items() if k!="sha256"})
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    if old and datetime.fromisoformat(row["captured_utc"])<=datetime.fromisoformat(old[-1]["captured_utc"]):
        raise ValueError("ICT_EVIDENCE_CLOCK_REWIND")
    folder=segment_dir(path)
    if segmented or folder.exists():
        raw=(canonical(row)+"\n").encode("utf-8")
        if len(raw)>MAX_RAW_BYTES:raise ValueError("ICT_SEGMENT_TOO_LARGE")
        packed=gzip.compress(raw,compresslevel=9,mtime=0)
        use_gzip=len(packed)<len(raw)*.75
        payload=packed if use_gzip else raw
        if use_gzip and gzip.decompress(payload)!=raw:
            raise ValueError("ICT_SEGMENT_ROUNDTRIP")
        folder.mkdir(parents=True,exist_ok=True)
        target=folder/(f"{len(old)+1:012d}-{row['sha256']}.json"+(".gz" if use_gzip else ""))
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            candidate=Path(tmp)/"segment"
            candidate.write_bytes(payload)
            target.hardlink_to(candidate)
        print("ICT_SEGMENT_STORAGE",len(raw),len(payload),row["sha256"])
    else:
        with path.open("a",encoding="utf-8") as fh:
            fh.write(canonical(row)+"\n")
    return {"status":"APPENDED_REAL_DATA_NOT_A_STRATEGY_SIGNAL",
            "records":len(old)+1,"sha256":row["sha256"]}


def publish_source_status(ledger, scan=None):
    """A bounded metadata projection of the verified native ledger.

    No prices, no fabricated strategy signals and no timestamp inferred from
    candle dates. This remains small as the raw history grows.
    """
    rows = read(ledger)
    if not rows and scan is None:
        return
    last = rows[-1] if rows else {}
    attempt=scan if scan is not None else last
    status = {"schema": "ICT.prospective_source_status.v1",
              "captured_utc": attempt["captured_utc"], "ledger_head_sha256": last.get("sha256","GENESIS"),
              "ledger_captured_utc":last.get("captured_utc"),
              "record_count": len(rows), "exact_markets": sorted(attempt["datasets"]),
              "proxy_markets": sorted(attempt.get("proxy_datasets", {})),
              "failed_source_count": len(attempt.get("failed_sources", {})),
              "research_only": True, "paper_approved": False, "live_allowed": False,
              "historical_bars_are_not_prospective_signals": True}
    path = Path(ledger).with_name("source_status.json")
    temp = path.with_suffix(".tmp")
    temp.write_text(canonical(status) + "\n", encoding="utf-8")
    temp.replace(path)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--ledger",required=True)
    p.add_argument("--out",default="out/ict_real_data")
    args=p.parse_args()
    result=collect()
    report=append(args.ledger,result,segmented=True)
    publish_source_status(args.ledger,result)
    # Separate prospective contract; old raw captures stay unchanged.
    from ictlab.prospective_rules import advance_research, summary
    out=Path(args.out)
    out.mkdir(parents=True,exist_ok=True)
    try:
        forward=advance_research(args.ledger,Path(args.ledger).with_name("first_seen_fvg_research.json"),extended=True)
        research_report=summary(forward,source_scan=result)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        research_report={"status":"RESEARCH_ERROR","error_type":type(exc).__name__,
                         "research_only":True,"paper_approved":False,"live_allowed":False}
        print("ICT_RESEARCH_ERROR",type(exc).__name__,str(exc))
    (out/"forward_research.json").write_text(json.dumps(research_report,indent=2)+"\n")
    # New session-aware formulas never rewrite the original clock-based lane.
    from ictlab.session_research import publish, advance
    session_path=Path(args.ledger).with_name("session_replay_latest.json")
    session=publish(args.ledger,session_path)
    (out/"session_replay.json").write_text(canonical(session)+"\n")
    state=advance(args.ledger,Path(args.ledger).with_name("session_forward.json"))
    (out/"session_forward.json").write_text(canonical(state)+"\n")
    snapshot={"scan":result,"registry":report}
    (out/"source_report.json").write_text(
        json.dumps(snapshot,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    lines=["# ICT real-data collection; six original assets",
           "Crypto: previous two UTC dates plus official verified closed Spot API bars; US index/metals: previous three weekdays (calendar candidates only).",
           "Each candle requires real provider bytes. Earlier prices are NOT retroactive first-seen signals.",
           "Markets with valid bars: "+", ".join(result["datasets"]),
           "Independent CME futures CONTEXT PROXIES (not CFD replacements): "+
              ", ".join(result.get("proxy_datasets",{})),
           "Missing sources: "+str(len(result["failed_sources"])),
           "Evidence: "+report["status"],
           "No historical OOS re-selection, no synthetic candles, no PAPER/LIVE acceptance."]
    (out/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    print("ICT_COLLECT",len(result["datasets"]),"original markets;",
          len(result.get("proxy_datasets",{})),"independent proxy markets",
          len(result["failed_sources"]),"partial failures",report["status"])
    if not result["datasets"] and not result.get("proxy_datasets"):
        raise SystemExit("NO_VERIFIED_MARKET_BARS")


if __name__=="__main__":
    main()
