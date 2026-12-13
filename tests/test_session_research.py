import unittest
from datetime import datetime,timedelta,timezone
from ictlab.session_research import evaluate,rule,HOUR

class SessionResearch(unittest.TestCase):
    def sample(self, gap_at=20, gap_hours=3):
        start=datetime(2026,12,1,tzinfo=timezone.utc)
        times=[start+(i+(gap_hours if i>=gap_at else 0))*HOUR for i in range(70)]
        prices=[{"open":100+i*.5,"close":100+i*.5,"high":100.1+i*.5,"low":99.9+i*.5,
                 "volume":1} for i in range(70)]
        return times,prices
    def test_setup_not_across_gap(self):
        t,b=self.sample()
        self.assertIsNone(rule(b,t,20))
        self.assertIsNone(rule(b,t,21))
        self.assertEqual(rule(b,t,22),1)
    def test_observed_hold_gap_report_and_cost(self):
        t,b=self.sample()
        r=evaluate(dict(zip(t,[(x,"old") for x in b])),12,10)
        self.assertGreater(r["marked_windows"],0)
        w=r["windows"][0]
        self.assertEqual(w["observed_hold_bars"],12)
        self.assertEqual(w["actual_elapsed_hours"],15)
        self.assertGreater(w["gap_count"],0)
        self.assertAlmostEqual(w["net_return"]-w["net_2x_cost"],.001)
        self.assertTrue(all(x["entry_utc"]>=y["exit_utc"] for y,x in zip(r["windows"],r["windows"][1:])))
    def test_long_gap_is_rejected(self):
        t,b=self.sample(gap_hours=90)
        r=evaluate(dict(zip(t,[(x,"old") for x in b])),12,10)
        self.assertGreater(r["gap_rejections"],0)
    def test_first_seen_no_backdating_dedup_future_marks_and_wrong_identity(self):
        import tempfile
        from pathlib import Path
        from ictlab.session_research import advance
        from ictlab.prospective_collector import append,sha,SCHEMA
        now=datetime(2026,12,1,12,tzinfo=timezone.utc)
        def capture(at,start,n,instrument="BTCUSDT"):
            bars=[{"open_utc":(start+i*HOUR).isoformat(),"open":100+i,
                   "close":100+i,"high":100+i+.1,"low":100+i-.1,"volume":1} for i in range(n)]
            return {"schema":SCHEMA,"captured_utc":at.isoformat(),"datasets":{"BTC":{"instrument":instrument,
                       "bars":bars,"latest_complete_bar":bars[-1]["open_utc"],"provider_provenance":[{"raw_sha256":sha(bars)}]}},
                    "proxy_datasets":{},"failed_sources":{}}
        with tempfile.TemporaryDirectory() as d:
            ledger=Path(d)/"raw.jsonl";state=Path(d)/"state.json"
            append(ledger,capture(now,now-20*HOUR,20))
            result=advance(ledger,state,now)
            self.assertEqual(len(result["records"]),2)
            ids={r["id"] for r in result["records"]}
            self.assertEqual(advance(ledger,state,now),result)
            append(ledger,capture(now+27*HOUR,now+HOUR,25,"OTHER"))
            result=advance(ledger,state,now+27*HOUR)
            self.assertTrue(all("result" not in r for r in result["records"]))
            append(ledger,capture(now+28*HOUR,now+HOUR,25))
            result=advance(ledger,state,now+28*HOUR)
            old=[r for r in result["records"] if r["id"] in ids]
            self.assertEqual(len(old),2)
            for r in old:
                self.assertEqual(r["result"]["status"],"OBSERVED_BAR_REFERENCE_MARK")
                self.assertGreater(r["result"]["entry_utc"],now.isoformat())
                self.assertEqual(r["result"]["actual_elapsed_hours"],r["registration"]["observed_hold_bars"])
                self.assertFalse(r["registration"]["live_allowed"])
                if r["registration"]["side"]:
                    recovery=result["strategy_recovery"][r["id"]]
                    self.assertEqual(recovery["original_result_sha256"],r["result_sha256"])
                    self.assertFalse(recovery["untouched_oos"])

    def test_exit_challenger_next_open_and_short(self):
        from ictlab.session_research import exit_challenger
        bars=[{"open":100.,"close":102.},{"open":101.,"close":101.},{"open":104.,"close":104.}]
        a=exit_challenger(bars,0,2,1,.001)
        self.assertAlmostEqual(a["target_1pct"]["net_return"],.009)
        self.assertEqual(a["target_1pct"]["hold_observed_bars"],1)
        b=exit_challenger(bars,0,2,-1,.001)
        self.assertAlmostEqual(b["stop_1pct"]["net_return"],-.011)
        self.assertEqual(exit_challenger(bars,0,2,0,.001),{})
