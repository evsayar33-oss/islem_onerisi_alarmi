import pandas as pd
from scripts import rule_search as r
def test_same_exact_candidate_replayed_once_per_frozen_dataset(monkeypatch):
    calls=[]
    def replay(*args):
        calls.append(args)
        return pd.DataFrame({"R":[1.,-1.]})
    monkeypatch.setattr(r,"replay_trades",replay)
    p={"ctx":object(),"R":object(),"XB":object(),"FB":object()}
    get=r.candidate_replays(p)
    key=r.replay_key({"mask":1,"kmask":2,"cfg":3,"e":4})
    a=get(*key)
    assert a is get(*key)
    assert len(calls)==1
    assert get(1,2,3,5) is not a
    assert r.candidate_replays(p)(*key) is not a
    assert len(calls)==3
