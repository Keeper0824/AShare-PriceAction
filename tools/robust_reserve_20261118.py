"""Exploratory follow-up: separate cash bucket, never forces sales or borrows."""
import json
from robust_candidates_20261118 import OUT, CAPITALS, SPECS, Study, _modern_context, _old_context, run, write


def main():
    SPECS.update(reserve10={"reserve":.10},reserve20={"reserve":.20})
    names=("reserve10","reserve20")
    protocol={"context":"Exploratory after failed upper-return candidates, not added to original winner list.",
              "rules":"At first flat pre-open of each calendar quarter, separate 10% or 20% of total cash; untouched until next qualifying quarter, zero yield. Same equity rules, sell/lot constraints; no forced rebalance.",
              "pick":"Smallest reserve with both fund sizes under 12% DD on truncated training, normal and extra 10bp. If none, diagnose 20%. No net-return hurdle for this defensive alternative: explicitly not a return upgrade.",
              "stress":"12 paired seeds, 10% missed sources and 10bp per side, plus old market. No redeployment."}
    write("reserve_protocol.json",protocol)
    study=Study(_modern_context())
    training=[run(study,name,cap,training=True,bp=bp) for name in names for cap in CAPITALS for bp in (0,10)]
    valid=[name for name in names if max(row["all"]["max_drawdown_pct"] for row in training if row["name"]==name)<12]
    name=valid[0] if valid else names[-1]
    seeds=json.loads((OUT/"perturb_plan.json").read_text(encoding="utf-8"))["seeds"]
    result=dict(training=training,name=name,valid=valid,seeds=seeds)
    write("reserve.json",result)
    result["test"]=[run(study,name,cap,bp=bp) for cap in CAPITALS for bp in (0,10)]
    result["stress"]=[run(study,name,cap,bp=10,miss=.1,seed=seed) for cap in CAPITALS for seed in seeds]
    write("reserve.json",result)
    del study
    study=Study(_old_context())
    result["old"]=[run(study,name,cap) for cap in CAPITALS]
    write("reserve.json",result)


if __name__=="__main__":
    main()
