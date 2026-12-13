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

def test_positive_neighbor_uses_only_training_grid():
    rows=[]
    for cfg,rr,exp in [(1,2.,.4),(2,2.1,.2),(3,3.,.5)]:
        rows.append({"mask":1,"kmask":2,"e":0,"cfg":cfg,"rr":rr,"combo_id":"x",
                     "exp_is":exp,"exp_oos":exp,"n_is":100,"n_oos":40,
                     "stab_raw":1.,"sd_oos":1.,"t_is":3. if cfg==1 else 1.})
    grid=pd.DataFrame(rows)
    child=r.positive_neighbor_pick(grid,k=1)
    assert len(child)==1
    assert child.iloc[0]["cfg"]==2
    assert child.iloc[0]["evolution_parent"]==[1,2,1,0]
