"""Randomization diagnosis on a fixed historical source tape, not a live strategy."""
import numpy as np
from perturb_archive_20261118 import OUT, Study, _modern_context, run, summarize, write


def permute_years(dates, weights, seed):
    generator = np.random.default_rng(seed)
    shifted = weights.copy()
    years = np.array([day.year for day in dates])
    offsets = {}
    for year in sorted(set(years)):
        indices = np.flatnonzero(years == year)
        offset = int(generator.integers(20, len(indices) - 19))
        shifted[indices] = np.roll(weights[indices], offset, axis=0)
        np.testing.assert_allclose(np.sum(shifted[indices], axis=0), np.sum(weights[indices], axis=0))
        offsets[str(year)] = offset
    return shifted, offsets


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    capital = 50000
    seeds = list(range(341700,341730))
    payload = {"plan": {"capital": capital,"seeds": seeds,
        "method": "Preserve within-year frequency of each exposure/strategy, rotate all weights together by pseudo-random within-year offset >=20 sessions in both directions. Ranking and sizing signals and source trades remain on their true dates. This destroys only the observed routing alignment. Nontradable retrospective placebo; distribution conditional on frozen source tape, not a data-snooping-corrected p-value."},
        "cases": []}
    write("perturb_route_placebo.json", payload)
    study = Study(_modern_context(),lag_sizing_state=True)
    market, dates, sources, weight, *rest = study.context
    payload["actual"] = summarize(run(study,capital),capital)
    for seed in seeds:
        shifted,offsets = permute_years(dates,weight,seed)
        study.context = (market,dates,sources,shifted,*rest)
        summary = summarize(run(study,capital),capital)
        payload["cases"].append({"seed":seed,"offsets":offsets,"periods":summary})
        write("perturb_route_placebo.json", payload)
    payload["comparison"] = {}
    for window,actual in payload["actual"].items():
        values = np.array([row["periods"][window]["return_pct"] for row in payload["cases"]])
        drawdowns = np.array([row["periods"][window]["max_drawdown_pct"] for row in payload["cases"]])
        payload["comparison"][window] = {"actual_return":actual["return_pct"],
            "return_min_median_max":np.round(np.percentile(values, [0,50,100]),3).tolist(),
            "drawdown_min_median_max":np.round(np.percentile(drawdowns, [0,50,100]),3).tolist(),
            "seeds_matching_or_beating_actual":int(np.sum(values>=actual["return_pct"]))}
    write("perturb_route_placebo.json", payload)
    print(payload["comparison"])


if __name__ == "__main__":
    main()
