from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from research_price_action_29_documents import INITIAL_CASH, OverlayCase
from stress_price_action_priority_candidate import (
    _modern_context,
    _old_context,
    _paired,
    _run_modern,
    _run_old,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "price_action_momentum_priority_stress.json"
REPORT = ROOT / "docs" / "价格行为动量三策略排序压力测试_2026-08-23.md"
CANDIDATE = OverlayCase(
    "price_action_priority_momentum",
    "只在趋势回调、快速突破和抱团龙头内部按价格行为质量重排同日候选",
    "baseline",
    priority=True,
    priority_strategies=("trend", "fast", "crowd"),
)


def main() -> int:
    modern = _modern_context()
    modern_rows = []
    scenarios = [
        ("标准50万", 500_000.0, 0.0, 0.0, 0),
        ("实盘5万", 50_000.0, 0.0, 0.0, 0),
        ("滑点10bp", 500_000.0, 10.0, 0.0, 0),
        ("滑点20bp", 500_000.0, 20.0, 0.0, 0),
    ]
    for drop in (0.05, 0.10):
        for salt in range(3):
            scenarios.append((f"随机漏单{drop:.0%}-样本{salt + 1}", 500_000.0, 0.0, drop, salt))
    for label, capital, slippage, drop, salt in scenarios:
        for candidate in (False, True):
            row = _run_modern(
                modern,
                label=label,
                candidate=candidate,
                capital=capital,
                slippage=slippage,
                drop_fraction=drop,
                drop_salt=salt,
                candidate_case=CANDIDATE,
            )
            modern_rows.append(row)
            metric = row["metrics"]
            print(
                f"{label} {'候选' if candidate else '基线'}：{metric['total_return_pct']:+.2f}% "
                f"胜率{metric['win_rate_pct']:.2f}% DD{metric['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    neighborhood = []
    for mode in (
        "default",
        "bucket5",
        "bucket6",
        "bucket7",
        "safe_bucket",
        "no_volume",
        "half_return",
        "heavy_safety",
        "structure_only",
    ):
        row = _run_modern(
            modern,
            label=f"邻域-{mode}",
            candidate=True,
            capital=INITIAL_CASH,
            slippage=0.0,
            score_mode=mode,
            candidate_case=CANDIDATE,
        )
        neighborhood.append(row)
        metric = row["metrics"]
        print(
            f"邻域 {mode}：{metric['total_return_pct']:+.2f}% "
            f"留出{metric['holdout']['return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}%",
            flush=True,
        )

    old = _old_context()
    old_rows = []
    for capital in (50_000.0, 500_000.0):
        for candidate in (False, True):
            row = _run_old(
                old,
                candidate=candidate,
                capital=capital,
                candidate_case=CANDIDATE,
            )
            old_rows.append(row)
            metric = row["metrics"]
            print(
                f"旧市场{capital / 10000:g}万 {'候选' if candidate else '基线'}："
                f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    comparisons = _paired(modern_rows, "")
    standard = next(item for item in comparisons if item["label"] == "标准50万")
    small_capital = next(item for item in comparisons if item["label"] == "实盘5万")
    slip = [item for item in comparisons if item["label"].startswith("滑点")]
    omissions = [item for item in comparisons if item["label"].startswith("随机漏单")]
    old_comparisons = []
    for capital in (50_000.0, 500_000.0):
        pair = [row for row in old_rows if row["capital"] == capital]
        base = next(row for row in pair if not row["candidate"])["metrics"]
        candidate = next(row for row in pair if row["candidate"])["metrics"]
        old_comparisons.append(
            {
                "capital": capital,
                "return_delta_pct": round(candidate["total_return_pct"] - base["total_return_pct"], 4),
                "drawdown_delta_pct": round(candidate["max_drawdown_pct"] - base["max_drawdown_pct"], 4),
            }
        )
    # The user's explicit objective order is return > win rate > drawdown > PF.
    # Drawdown is therefore an absolute safety ceiling, not a near-equality gate.
    standard_pass = bool(
        standard["return_delta_pct"] > 0
        and standard["win_rate_delta_pct"] >= 0
        and next(
            row["metrics"]["max_drawdown_pct"]
            for row in modern_rows
            if row["label"] == "标准50万" and row["candidate"]
        )
        <= 18.0
    )
    small_capital_pass = bool(
        small_capital["return_delta_pct"] > 0
        and next(
            row["metrics"]["max_drawdown_pct"]
            for row in modern_rows
            if row["label"] == "实盘5万" and row["candidate"]
        )
        <= 18.0
    )
    slippage_pass = bool(all(item["return_delta_pct"] > 0 for item in slip))
    omission_pass = bool(sum(item["return_delta_pct"] > 0 for item in omissions) >= 5)
    neighborhood_pass = bool(
        sum(
            row["metrics"]["total_return_pct"] > 956.7064
            and row["metrics"]["max_drawdown_pct"] <= 18.0
            for row in neighborhood
        )
        >= 6
    )
    old_pass = bool(
        all(item["return_delta_pct"] >= -5.0 and item["drawdown_delta_pct"] <= 2.0 for item in old_comparisons)
    )
    accepted = bool(
        standard_pass
        and small_capital_pass
        and slippage_pass
        and omission_pass
        and neighborhood_pass
        and old_pass
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "candidate": asdict(CANDIDATE),
        "selection_priority": "累计收益 > 胜率 > 回撤 > PF；最大回撤设置18%绝对安全上限",
        "modern_results": modern_rows,
        "paired_comparisons": comparisons,
        "parameter_neighborhood": neighborhood,
        "old_market_results": old_rows,
        "old_market_comparisons": old_comparisons,
        "acceptance": {
            "standard_pass": standard_pass,
            "small_capital_pass": small_capital_pass,
            "slippage_pass": slippage_pass,
            "omission_pass": omission_pass,
            "neighborhood_pass": neighborhood_pass,
            "old_market_pass": old_pass,
            "accepted": accepted,
            "production_applied": False,
        },
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 价格行为动量三策略排序：压力测试",
        "",
        f"结论：{'通过研究验收' if accepted else '未通过研究验收'}；本任务只要求构建与测试，未覆盖生产策略。",
        "",
        "候选仅在趋势回调、快速突破、抱团龙头各自出现多个同日买点时，按T-1价格结构重新排序；不改变市场总控、策略切换、仓位、止损和卖出。",
        "",
        "## 现代市场情景",
        "",
        "|情景|方案|收益|胜率|回撤|PF|重点期|留出期|",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in modern_rows:
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{'候选' if row['candidate'] else '基线'}|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
        )
    lines.extend(("", "## 参数邻域", "", "|模式|收益|胜率|回撤|PF|留出|", "|---|---:|---:|---:|---:|---:|"))
    for row in neighborhood:
        metric = row["metrics"]
        lines.append(
            f"|{row['score_mode']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|{metric['holdout']['return_pct']:+.2f}%|"
        )
    lines.extend(("", "## 旧市场压力", "", "|资金|方案|收益|回撤|PF|", "|---:|---|---:|---:|---:|"))
    for row in old_rows:
        metric = row["metrics"]
        lines.append(
            f"|{row['capital'] / 10000:g}万|{'候选' if row['candidate'] else '基线'}|"
            f"{metric['total_return_pct']:+.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
