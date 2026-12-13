import copy
import io
import json
import lzma
import struct
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ictlab.prospective_collector import (
    append, binance_rows, collect, dukascopy_rows, read, valid_candle, previous_market_candidate_days, futures_proxy_rows, publish_source_status, sha, SCHEMA,
)


def zip_klines(day, microseconds=True):
    opened=datetime(day.year,day.month,day.day,tzinfo=timezone.utc)
    ts=int(opened.timestamp()*(1000000 if microseconds else 1000))
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w") as archive:
        archive.writestr("test.csv",
            f"{ts},100,111,99,105,10,{ts},0,0,0,0,0\n")
    return buf.getvalue()


def duka_bytes(minutes=range(60)):
    # Real Dukascopy file layout: 24 bytes per candle, big endian.
    return lzma.compress(b"".join(struct.pack(">iiiiif",3600+i*60,100000,104000,98000,106000,25.0) for i in minutes))


class ProspectiveICT(unittest.TestCase):
    def test_lossless_segments_extend_legacy_chain(self):
        from ictlab.prospective_collector import segment_dir
        now=datetime(2026,12,8,7,tzinfo=timezone.utc)
        def capture(at,n):
            return {"schema":SCHEMA,"captured_utc":at.isoformat(),
                    "datasets":{"BTC":{"instrument":"BTCUSDT","latest_complete_bar":at.isoformat(),
                    "provider_provenance":[{"raw_sha256":sha(n)}],
                    "bars":[{"open":100,"close":101,"high":102,"low":99,"volume":20} for _ in range(500)]}}}
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"ledger.jsonl"
            append(path,capture(now,1))
            original=path.read_bytes()
            r=append(path,capture(now+timedelta(hours=1),2),segmented=True)
            self.assertEqual(r["records"],2)
            self.assertEqual(path.read_bytes(),original)
            records=read(path)
            self.assertEqual(records[1]["prev_sha256"],records[0]["sha256"])
            self.assertEqual(records[1]["sha256"],r["sha256"])
            self.assertIn("IDENTICAL_SOURCE",append(path,capture(now+timedelta(hours=1),2),segmented=True)["status"])
            f=next(segment_dir(path).iterdir())
            self.assertEqual(f.suffix,".gz")
            self.assertLess(f.stat().st_size,len(json.dumps(records[1]).encode())*.75)
            f.write_bytes(b"corrupt")
            with self.assertRaises((ValueError,OSError,EOFError)):read(path)

    def test_first_seen_rules_register_once_and_use_exact_future_bars(self):
        from ictlab.prospective_rules import advance_research, summary
        now=datetime(2026,11,29,8,tzinfo=timezone.utc)
        hour=timedelta(hours=1)
        def bars(start, prices):
            return [{"open_utc":(start+i*hour).isoformat(),"open":v,"high":v+1,
                     "low":v-1,"close":v,"volume":10} for i,v in enumerate(prices)]
        def capture(at, rows, instrument="BTCUSDT"):
            return {"schema":SCHEMA,"captured_utc":at.isoformat(),
                    "datasets":{"BTC":{"instrument":instrument,"bars":rows,
                    "latest_complete_bar":rows[-1]["open_utc"],
                    "provider_provenance":[{"raw_sha256":sha([instrument,rows])}]}},
                    "proxy_datasets":{},"failed_sources":{}}
        with tempfile.TemporaryDirectory() as d:
            raw=Path(d)/"ledger.jsonl"; state=Path(d)/"research.json"
            append(raw,capture(now,bars(now-30*hour,[100]*28+[105]*2)))
            result=advance_research(raw,state,now)
            self.assertEqual(len(result["records"]),2)
            self.assertEqual([r["registration"]["side"] for r in result["records"]],[1,1])
            self.assertTrue(all(r["registration"]["entry_utc"]==(now+hour).isoformat() for r in result["records"]))
            self.assertEqual(advance_research(raw,state,now)["records"],result["records"])
            future=bars(now+hour,[105,106,107,108,110])
            append(raw,capture(now+7*hour,future,"OTHER"))
            wrong=advance_research(raw,state,now+7*hour)
            self.assertTrue(all("result" not in r for r in wrong["records"]))
            receipt=append(raw,capture(now+8*hour,future))["sha256"]
            # Before the runner settles, the original source disappears.
            # The later wrong-instrument capture must not hide valid evidence.
            append(raw,capture(now+9*hour,future,"OTHER_AGAIN"))
            resolved=advance_research(raw,state,now+9*hour)
            self.assertEqual(len(resolved["records"]),2)
            for r in resolved["records"]:
                self.assertEqual(r["result"]["status"],"EXACT_REFERENCE_OPEN_TO_OPEN")
                self.assertEqual(r["result"]["capture_sha256"],receipt)
                self.assertAlmostEqual(r["result"]["costed_signal_return"],110/105-1-.001)
                self.assertTrue(r["result"]["not_executable_fill"])
            report=summary(resolved,source_scan={"datasets":{},"proxy_datasets":{"XAU_FUTURES_PROXY":{}},
                                                   "failed_sources":{"XAU/PRIMARY_PROVIDER_ACCESS":"DUKASCOPY_BLOCKED_HTTP_403"}})
            self.assertFalse(report["paper_approved"])
            for measured in report["results"].values():
                self.assertAlmostEqual(measured["mean_costed_active_return"],110/105-1-.001)
                self.assertAlmostEqual(measured["mean_2x_costed_active_return"],110/105-1-.002)
            self.assertEqual(report["coverage_by_asset"]["BTC"]["exact_marked_rule_cells"],2)
            self.assertEqual(report["coverage_by_asset"]["XAU"]["registered_rule_cells"],0)
            self.assertEqual(report["coverage_by_asset"]["XAU"]["unregistered_rule_cells"],2)
            self.assertEqual(report["coverage_by_asset"]["XAU"]["current_source_status"],
                             "EXACT_SOURCE_MISSING_CONTEXT_PROXY_ONLY")
            self.assertEqual(report["coverage_by_asset"]["XAU"]["current_source_failure_codes"],
                             ["DUKASCOPY_BLOCKED_HTTP_403"])

    def test_extended_horizons_frozen_and_require_complete_window(self):
        from ictlab.prospective_rules import advance_research,LONG_RULES
        now=datetime(2026,11,29,8,tzinfo=timezone.utc)
        hour=timedelta(hours=1)
        def capture(at,start,n):
            rows=[{"open_utc":(start+i*hour).isoformat(),"open":100+i,"high":101+i,"low":99+i,"close":100+i,"volume":10} for i in range(n)]
            return {"schema":SCHEMA,"captured_utc":at.isoformat(),"datasets":{"BTC":{"instrument":"BTCUSDT",
                "bars":rows,"latest_complete_bar":rows[-1]["open_utc"],"provider_provenance":[{"raw_sha256":sha(rows)}]}},"proxy_datasets":{},"failed_sources":{}}
        with tempfile.TemporaryDirectory() as d:
            raw=Path(d)/"ledger.jsonl";state=Path(d)/"state.json"
            append(raw,capture(now,now-30*hour,30))
            s=advance_research(raw,state,now,extended=True)
            long=[r for r in s["records"] if r["registration"]["rule"] in LONG_RULES]
            self.assertEqual(len(long),4)
            ids={r["id"] for r in long}
            append(raw,capture(now+6*hour,now+hour,5))
            s=advance_research(raw,state,now+6*hour,extended=True)
            self.assertTrue(all("result" not in r for r in s["records"] if r["id"] in ids))
            append(raw,capture(now+27*hour,now+hour,25))
            s=advance_research(raw,state,now+27*hour,extended=True)
            self.assertTrue(all(r["result"]["status"]=="EXACT_REFERENCE_OPEN_TO_OPEN" for r in s["records"] if r["id"] in ids))

    def test_first_seen_pending_expires_without_new_source(self):
        from ictlab.prospective_rules import advance_research
        now=datetime(2026,11,29,8,tzinfo=timezone.utc)
        rows=[{"open_utc":(now-timedelta(hours=30-i)).isoformat(),"open":100,
               "high":101,"low":99,"close":100,"volume":1} for i in range(30)]
        scan={"schema":SCHEMA,"captured_utc":now.isoformat(),"datasets":{"BTC":{
            "instrument":"BTCUSDT","bars":rows,"latest_complete_bar":rows[-1]["open_utc"],
            "provider_provenance":[{"raw_sha256":sha(rows)}]}},"proxy_datasets":{},"failed_sources":{}}
        with tempfile.TemporaryDirectory() as d:
            raw=Path(d)/"ledger.jsonl"; state=Path(d)/"research.json"
            append(raw,scan)
            self.assertEqual(len(advance_research(raw,state,now)["records"]),2)
            result=advance_research(raw,state,now+timedelta(days=5))
            self.assertTrue(all(r["result"]["status"]=="UNRESOLVED_EXACT_WINDOW" for r in result["records"]))

    def test_metadata_projection_uses_chain_capture_clock_and_no_prices(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Path(d) / "recent_1h.jsonl"
            row = {"schema": SCHEMA, "captured_utc": "2026-11-23T08:20:54+00:00",
                   "prev_sha256": "GENESIS", "datasets": {"BTC": {"bars": [{"close": 1}]}},
                   "proxy_datasets": {"NQ": {}}, "failed_sources": {"SPX": "403"}}
            row["sha256"] = sha(row)
            ledger.write_text(json.dumps(row) + "\n")
            publish_source_status(ledger)
            summary = json.loads((ledger.parent / "source_status.json").read_text())
            self.assertEqual(summary["captured_utc"], row["captured_utc"])
            self.assertEqual(summary["ledger_head_sha256"], row["sha256"])
            self.assertEqual(summary["exact_markets"], ["BTC"])
            self.assertNotIn("bars", summary)
            self.assertFalse(summary["paper_approved"])

    def test_latest_attempt_failure_does_not_rewrite_evidence_or_report_old_health(self):
        now=datetime(2026,11,24,10,tzinfo=timezone.utc)
        valid=collect(now,lambda u:zip_klines(date(2026,11,23)) if "BTCUSDT-1h-2026-11-23" in u else None)
        with tempfile.TemporaryDirectory() as d:
            ledger=Path(d)/"ledger.jsonl"
            append(ledger,valid)
            before=ledger.read_bytes()
            failed=collect(now+timedelta(days=1),lambda u:None)
            publish_source_status(ledger,failed)
            status=json.loads((ledger.parent/"source_status.json").read_text())
            self.assertEqual(status["exact_markets"],[])
            self.assertEqual(status["captured_utc"],failed["captured_utc"])
            self.assertEqual(status["ledger_captured_utc"],valid["captured_utc"])
            self.assertEqual(ledger.read_bytes(),before)

    def test_latest_transient_same_provider_retry(self):
        import requests
        now=datetime(2026,11,24,10,tzinfo=timezone.utc)
        calls=[]
        def get(url):
            if "XAUUSD/2026/10/23/" in url:
                calls.append(url)
                if len(calls)==1:
                    raise requests.exceptions.ConnectTimeout()
                return duka_bytes()
            return None
        scan=collect(now,get)
        self.assertEqual(len(calls),2)
        self.assertIn("XAU",scan["datasets"])
        self.assertNotIn("XAU/2026-11-23",scan["failed_sources"])
        self.assertFalse(scan["paper_approved"])

    def test_latest_socket_connection_reset_retries_once_but_tls_does_not(self):
        import requests
        now=datetime(2026,12,2,7,tzinfo=timezone.utc)
        calls=[]
        def get(url):
            if "XAGUSD/2026/11/01/" in url:
                calls.append(url)
                if sum("XAGUSD" in url for url in calls)==1:
                    raise requests.exceptions.ConnectionError("connection reset")
                return duka_bytes()
            if "XAUUSD/2026/11/01/" in url:
                calls.append(url)
                raise requests.exceptions.SSLError("certificate verification")
            return None
        scan=collect(now,get)
        self.assertEqual(sum("XAGUSD" in url for url in calls),2)
        self.assertEqual(sum("XAUUSD" in url for url in calls),1)
        self.assertIn("XAG",scan["datasets"])
        self.assertNotIn("XAU",scan["datasets"])
        self.assertEqual(scan["failed_sources"]["XAU/2026-12-01"],"SSLError")
        self.assertFalse(scan["paper_approved"])

    def test_inconsistent_ohlc_is_rejected_never_repaired(self):
        self.assertFalse(valid_candle(
            {"open":101,"high":100,"low":99,"close":100,"volume":1}))
        self.assertFalse(valid_candle(
            {"open":101,"high":110,"low":99,"close":103,"volume":-1}))

    def test_binance_us_vs_ms_timestamps(self):
        d=date(2026,11,23)
        now=datetime(2026,11,24,10,tzinfo=timezone.utc)
        for micro in (False,True):
            a=binance_rows(zip_klines(d,micro),d,now)
            self.assertEqual(len(a),1)
            self.assertEqual(a[0]["open_utc"],
                             "2026-11-23T00:00:00+00:00")

    def test_no_future_or_wrong_date_reused(self):
        d=date(2026,11,23)
        current=datetime(2026,11,23,0,30,tzinfo=timezone.utc)
        self.assertEqual(binance_rows(zip_klines(d),d,current),[])
        self.assertEqual(binance_rows(zip_klines(d),date(2026,11,22),
                                      datetime(2026,11,24,tzinfo=timezone.utc)),[])

    def test_real_dukascopy_lzma_scale_and_1hour_candle(self):
        d=date(2026,11,23)
        rows=dukascopy_rows(duka_bytes(),d,datetime(2026,11,24,tzinfo=timezone.utc),
                            "XAUUSD")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["open_utc"],"2026-11-23T01:00:00+00:00")
        self.assertEqual(rows[0]["open"],100.0)
        self.assertEqual(rows[0]["high"],106.0)

    def test_old_dukascopy_hour_cannot_settle_new_prospective_window(self):
        from ictlab.prospective_rules import data_rows
        bar={"open_utc":"2026-11-23T01:00:00+00:00","open":100,"high":106,
             "low":98,"close":104,"volume":25}
        observed=datetime(2026,11,24,10,tzinfo=timezone.utc)
        self.assertEqual(data_rows({"instrument":"XAUUSD","bars":[bar]},observed),{})
        self.assertEqual(len(data_rows({"instrument":"XAUUSD","bars":[dict(bar,source_minute_count=60)]},observed)),1)

    def test_incomplete_dukascopy_hour_is_not_exact(self):
        day=date(2026,11,23)
        observed=datetime(2026,11,24,10,tzinfo=timezone.utc)
        self.assertEqual(dukascopy_rows(duka_bytes(range(59)),day,observed,"XAUUSD"),[])
        with self.assertRaisesRegex(ValueError,"DUKASCOPY_DUPLICATE_MINUTE"):
            dukascopy_rows(duka_bytes([*range(60),59]),day,observed,"XAUUSD")

    def test_fake_provider_missing_is_explicit_not_imputed(self):
        now=datetime(2026,11,24,10,tzinfo=timezone.utc)
        def fetch(url):
            if "BTCUSDT-1h-2026-11-23" in url:
                return zip_klines(date(2026,11,23))
            return None
        a=collect(now,fetch)
        self.assertEqual(list(a["datasets"]),["BTC"])
        self.assertGreater(len(a["failed_sources"]),0)
        self.assertFalse(a["datasets"]["BTC"]["is_prospective_trade_confirmation"])
        self.assertFalse(a["paper_approved"])

    def test_monday_scan_includes_previous_friday_not_only_weekend(self):
        monday=datetime(2026,11,23,8,tzinfo=timezone.utc)
        days=previous_market_candidate_days(monday)
        self.assertEqual([str(d) for d in days],
                         ["2026-11-18","2026-11-19","2026-11-20"])
        seen=[]
        def provider(url):
            seen.append(url)
            if "BTCUSDT-1h-2026-11-22" in url:
                return zip_klines(date(2026,11,22))
            return None
        scan=collect(monday,provider)
        self.assertTrue(any("/2026/10/20/" in url for url in seen))
        self.assertFalse(any("/2026/10/21/" in url for url in seen))
        self.assertFalse(any("/2026/10/22/" in url for url in seen))
        self.assertEqual(scan["datasets"]["BTC"]["latest_complete_bar"],
                         "2026-11-22T00:00:00+00:00")
        self.assertEqual(list(scan["datasets"]),["BTC"])
        self.assertFalse(scan["live_allowed"])

    def test_independent_futures_proxy_strict_instrument_and_closed_time(self):
        now=datetime(2026,11,23,16,tzinfo=timezone.utc)
        valid=datetime(2026,11,23,12,tzinfo=timezone.utc)
        future=datetime(2026,11,23,16,tzinfo=timezone.utc)
        ts=[int(valid.timestamp()),int(future.timestamp())]
        data={"chart":{"result":[{
            "meta":{"symbol":"GC=F"},
            "timestamp":ts,
            "indicators":{"quote":[{
                "open":[4000,4005],"high":[4010,4012],
                "low":[3990,3991],"close":[4001,4002],
                "volume":[123,222]}]}}]}}
        raw=json.dumps(data).encode()
        x=futures_proxy_rows(raw,"GC=F",now)
        self.assertEqual(len(x),1)
        self.assertEqual(x[0]["close"],4001)
        with self.assertRaisesRegex(ValueError,"WRONG_INSTRUMENT"):
            futures_proxy_rows(raw,"XAUUSD",now)

    def test_futures_proxy_never_fills_missing_original_cfd_series(self):
        now=datetime(2026,11,23,16,tzinfo=timezone.utc)
        stamp=int(datetime(2026,11,20,12,tzinfo=timezone.utc).timestamp())
        chart={"chart":{"result":[{
            "meta":{"symbol":"NQ=F"},"timestamp":[stamp],
            "indicators":{"quote":[{
                "open":[24000],"high":[24100],"low":[23900],
                "close":[24050],"volume":[240]}]}}]}}
        def get(url):
            if "NQ%3DF" in url:
                return json.dumps(chart).encode()
            return None
        result=collect(now,get)
        self.assertNotIn("NQ",result["datasets"])
        self.assertIn("NQ_FUTURES_PROXY",result["proxy_datasets"])
        self.assertFalse(result["proxy_datasets"]["NQ_FUTURES_PROXY"]
                         ["execution_substitute_permitted"])
        self.assertFalse(result["paper_approved"])
        with tempfile.TemporaryDirectory() as d:
            f=Path(d)/"future_context.jsonl"
            self.assertEqual(append(f,result)["records"],1)
            self.assertIn("IDENTICAL_SOURCE",append(f,result)["status"])

    def test_sha_append_idempotence_and_tamper_detection(self):
        now=datetime(2026,11,24,10,tzinfo=timezone.utc)
        f=lambda url: zip_klines(date(2026,11,23)) if "BTCUSDT-1h-2026-11-23" in url else None
        scan=collect(now,f)
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"ledger.jsonl"
            self.assertEqual(append(path,scan)["records"],1)
            self.assertEqual(len(read(path)),1)
            self.assertIn("IDENTICAL_SOURCE",append(path,scan)["status"])
            forged=json.loads(path.read_text())
            forged["datasets"]["BTC"]["bars"][0]["close"]=999
            path.write_text(json.dumps(forged)+"\n")
            with self.assertRaisesRegex(ValueError,"ICT_EVIDENCE_SHA_CHAIN_INVALID"):
                read(path)


if __name__=="__main__":
    unittest.main()

class PublicSpotKlinesTests(unittest.TestCase):
    def test_exact_completed_closed_timestamp_and_no_synthetic(self):
        from ictlab.prospective_collector import binance_recent_rows
        now=datetime(2026,12,8,7,tzinfo=timezone.utc)
        def row(t):
            ms=int(t.timestamp()*1000)
            return [ms,"100","102","99","101","20",ms+3599999,"0",1,"0","0","0"]
        r=[row(now-timedelta(hours=1)),row(now)]
        parsed=binance_recent_rows(json.dumps(r).encode(),now-timedelta(days=2),now)
        self.assertEqual(len(parsed),1)
        self.assertEqual(parsed[0]["open_utc"],(now-timedelta(hours=1)).isoformat())
        r[0][6]-=1
        with self.assertRaises(ValueError):binance_recent_rows(json.dumps(r).encode(),now-timedelta(days=2),now)
    def test_same_identity_can_fill_today_no_archive_needed(self):
        now=datetime(2026,12,8,7,15,tzinfo=timezone.utc)
        t=int(now.replace(minute=0).timestamp()*1000)-3600000
        blob=json.dumps([[t,"100","102","99","101","20",t+3599999,"0",1,"0","0","0"]]).encode()
        scan=collect(now,lambda u:blob if "data-api.binance.vision" in u and "BTCUSDT" in u else None)
        self.assertTrue(scan["datasets"]["BTC"]["instrument"]=="BTCUSDT")
        self.assertEqual(scan["datasets"]["BTC"]["provider_provenance"][0]["provider"],"BINANCE_SPOT_PUBLIC_KLINES")
        self.assertNotIn("ETH",scan["datasets"])



class FirstSeenCostReviewTests(unittest.TestCase):
    def test_stress_is_paired_to_frozen_exact_cost_not_gate_or_fill(self):
        from ictlab.prospective_rules import summary
        def row(cost,side,result):
            return {"registration":{"asset":"BTC","rule":"FVG_RECENT_12H",
                                    "side":side,"cost_bps":cost},"result":result}
        def exact(value):
            return {"status":"EXACT_REFERENCE_OPEN_TO_OPEN","costed_signal_return":value}
        state={"records":[row(8,1,exact(.0005)),row(20,-1,exact(.0006)),row(10,0,exact(0)),
                          row(10,1,{"status":"UNRESOLVED_EXACT_WINDOW"}),row(10,1,{})]}
        before=copy.deepcopy(state)
        out=summary(state)
        mark=out["results"]["BTC:FVG_RECENT_12H"]
        self.assertEqual(mark["matched_active_returns"],2)
        self.assertAlmostEqual(mark["mean_costed_active_return"],.00055)
        self.assertAlmostEqual(mark["mean_2x_costed_active_return"],-.00085)
        self.assertEqual(out["cost_review"]["registration_policy"],"EXACT_SOURCE_BEFORE_OUTCOME_NO_COST_VETO")
        self.assertFalse(out["paper_approved"]);self.assertFalse(out["live_allowed"])
        self.assertEqual(state,before)

    def test_no_active_exact_marks_do_not_become_zero(self):
        from ictlab.prospective_rules import summary
        out=summary({"records":[{"registration":{"asset":"BTC","rule":"FVG_RECENT_12H",
                                                 "side":1,"cost_bps":10}}]})
        mark=out["results"]["BTC:FVG_RECENT_12H"]
        self.assertIsNone(mark["mean_costed_active_return"])
        self.assertIsNone(mark["mean_2x_costed_active_return"])
