"""Diagnostics of the training winner even when the 12% acceptance gate fails."""
import json
from datetime import date
from research_bottom_volume_20261104 import *


def main():
    payload=json.loads((OUT/'summary.json').read_text(encoding='utf-8'))
    ranked=sorted(payload['training'][1:],key=lambda x:x['return_pct'],reverse=True)
    best=Spec(**ranked[0]['spec'])
    payload['diagnostic_candidate']=dict(spec=asdict(best),accepted=False,
        reason='训练回撤未达12%，仅诊断不同区间和慢熊门，不改参数、不自动应用')
    dump(OUT/'summary.json',payload)
    m=load_market();f=features(m);sig=signals(m,f,best)
    from pa_rule_engine.market_regime import A500SlowRegime
    from pa_rule_engine.config import load_config
    model=A500SlowRegime(m.assets['a500'],load_config(ROOT/'config.json').market_regime)
    bear=np.array([model.state(cutoff=d).get('state')=='systemic_bear' for d in m.dates])
    payload['diagnostic_results']=[]
    for gated in [False,True]:
        for label,start,end,cap in [('full','2018-01-01','2026-08-07',500000.),
            ('holdout','2025-10-01','2026-08-07',500000.),('focus','2024-10-10','2026-08-07',500000.),
            ('2026','2026-01-01','2026-08-07',500000.),('old','2013-01-01','2017-12-31',500000.),
            ('50k','2018-01-01','2026-08-07',50000.)]:
            r=simulate(m,f,sig,best,start,end,capital=cap,bear=bear if gated else None)
            row=dict(name=best.name,period=label,gated=gated,capital=cap,**r['metrics'])
            payload['diagnostic_results'].append(row)
            dump(OUT/f'diagnostic_{label}_gate{int(gated)}.json',r)
            print('DIAGNOSTIC',json.dumps(row,ensure_ascii=False),flush=True)
    dump(OUT/'summary.json',payload)


if __name__=='__main__':main()
