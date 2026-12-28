from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .models import AnalysisResult, BacktestResult

if TYPE_CHECKING:
    from .market import MarketScanResult

ACTION_CN = {"buy": "做多", "sell": "做空", "watch": "观察", "avoid": "回避"}
ORDER_CN = {"stop": "突破单", "limit": "限价单", "market": "市价单"}


def print_result(result: AnalysisResult, *, verbose: bool = True) -> None:
    primary = result.primary
    marker = "【下单候选】" if result.opportunity else "【暂无机会】"
    print(
        f"\n{marker} {result.symbol} {result.name} {result.timeframe} "
        f"K线={result.bar_time:%Y-%m-%d %H:%M}"
    )
    for line in result.explanation:
        print(f"  {line}")
    print(
        f"  首选策略：{primary.title} | 动作={ACTION_CN.get(primary.action, primary.action)} "
        f"| 评分={primary.score}/100"
    )
    if primary.plan:
        plan = primary.plan
        print(
            f"  计划：{ORDER_CN.get(plan.order_type, plan.order_type)} "
            f"入场={plan.entry:.3f} 止损={plan.stop:.3f} "
            f"TP1={plan.target1:.3f} TP2={plan.target2:.3f} "
            f"赔率={plan.reward_r1:.2f}R/{plan.reward_r2:.2f}R"
        )
        print(f"  失效：{plan.invalidation}")
    if primary.reasons:
        print("  依据：")
        for item in primary.reasons:
            print(f"    + {item}")
    if primary.blockers:
        print("  未下单原因：")
        for item in primary.blockers:
            print(f"    - {item}")
    if primary.risks:
        print("  风险：")
        for item in primary.risks:
            print(f"    ! {item}")
    if primary.watch_for:
        print("  下一触发条件：")
        for item in primary.watch_for:
            print(f"    > {item}")
    if result.data_warnings:
        for warning in result.data_warnings:
            print(f"  [数据警告] {warning}")
    if verbose and len(result.candidates) > 1:
        others = ", ".join(
            f"{item.title}={item.score}({ACTION_CN.get(item.action, item.action)})"
            for item in result.candidates[1:]
        )
        print(f"  其他策略：{others}")


def print_scan_table(results: list[AnalysisResult]) -> None:
    ordered = sorted(results, key=lambda item: (item.opportunity, item.primary.score), reverse=True)
    print("\n代码      名称       周期   结论   分数  策略               入场       止损")
    print("-" * 82)
    for result in ordered:
        plan = result.primary.plan
        action = ACTION_CN.get(result.primary.action, result.primary.action)
        entry = f"{plan.entry:.3f}" if plan else "-"
        stop = f"{plan.stop:.3f}" if plan else "-"
        print(
            f"{result.symbol:<9} {result.name[:8]:<8} {result.timeframe:<5} "
            f"{action:<4} {result.primary.score:>3}  {result.primary.title:<16} "
            f"{entry:>9} {stop:>9}"
        )


def print_market_scan(result: "MarketScanResult") -> None:
    print(
        f"\n【全主板 Top {len(result.opportunities)}】周期={result.timeframe} "
        f"股票池={result.universe_size} 已分析={result.analyzed} "
        f"潜在={result.preliminary_candidates} 最终机会={result.confirmed} "
        f"失败={result.error_count} 耗时={result.duration_seconds:.1f}s"
    )
    if result.error_count:
        print(f"  [数据警告] 有 {result.error_count} 只请求/分析失败，排名只基于成功样本。")
    if not result.opportunities:
        print("  当前没有股票同时通过执行周期、高周期和交易可执行性过滤。")
        return
    print("\n排名  代码      名称       方向  分数  成交额(亿)  策略                入场       止损      TP1")
    print("-" * 105)
    for rank, item in enumerate(result.opportunities, 1):
        analysis = item.result
        plan = analysis.primary.plan
        if plan is None:
            continue
        direction = "做多" if plan.direction == "long" else "做空"
        amt_str = (
            f"{item.snapshot.amount / 100_000_000:>8.2f}"
            if float(item.snapshot.amount or 0.0) > 0
            else f"{'—':>8}"
        )
        tp1_str = f"{plan.target1:>9.3f}" if float(plan.target1 or 0.0) > 0 else f"{'—':>9}"
        print(
            f"{rank:>2}    {analysis.symbol:<8} {analysis.name[:8]:<8} {direction:<4} "
            f"{analysis.primary.score:>3}   {amt_str}  "
            f"{analysis.primary.title:<18} {plan.entry:>9.3f} {plan.stop:>9.3f} {tp1_str}"
        )
    print("\n入选解释：")
    for rank, item in enumerate(result.opportunities, 1):
        analysis = item.result
        plan = analysis.primary.plan
        if plan is None:
            continue
        reasons = "；".join(analysis.primary.reasons[:3]) or "规则条件全部通过"
        print(
            f"  {rank}. {analysis.symbol}：{reasons}。"
            f"等待价格触发 {plan.entry:.3f}，未触发不追价；失效条件：{plan.invalidation}。"
        )


def _safe_report_symbol(symbol: str, file_symbol: str | None = None) -> str:
    candidate = str(file_symbol).strip() if file_symbol is not None else ""
    raw = candidate or str(symbol or "").strip()
    sanitized = re.sub(r"[^0-9A-Za-z_-]", "_", raw)
    return sanitized or "symbol"


def write_analysis_report(
    result: AnalysisResult,
    directory: str | Path,
    *,
    file_symbol: str | None = None,
) -> tuple[Path, Path]:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    stamp = result.analyzed_at.strftime("%Y%m%d_%H%M%S")
    sym_stem = _safe_report_symbol(result.symbol, file_symbol)
    stem = f"{stamp}_{sym_stem}_{result.timeframe}"
    json_path = root / f"{stem}.json"
    md_path = root / f"{stem}.md"
    _atomic_replace_text(
        json_path,
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2, allow_nan=False),
        prefix=f".{json_path.name}.",
    )
    _atomic_replace_text(
        md_path,
        _analysis_markdown(result),
        prefix=f".{md_path.name}.",
    )
    return json_path, md_path


def write_backtest_report(
    result: BacktestResult,
    directory: str | Path,
    *,
    file_symbol: str | None = None,
) -> Path:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    sym_stem = _safe_report_symbol(result.symbol, file_symbol)
    path = root / f"backtest_{sym_stem}_{result.timeframe}.json"
    _atomic_replace_text(
        path,
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2, allow_nan=False),
        prefix=f".{path.name}.",
    )
    return path


def _atomic_replace_text(target: Path, text: str, *, prefix: str) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        last_perm_err: PermissionError | None = None
        for attempt in range(5):
            try:
                tmp_path.replace(target)
                tmp_path = None
                last_perm_err = None
                break
            except PermissionError as exc:
                last_perm_err = exc
                if attempt < 4:
                    time.sleep(0.01 * (2**attempt))
        if last_perm_err is not None:
            raise last_perm_err
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def write_market_scan_report(
    result: "MarketScanResult", directory: str | Path
) -> tuple[Path, Path]:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    stamp = result.scanned_at.strftime("%Y%m%d_%H%M%S")
    stem = f"market_top_{stamp}_{result.timeframe}"
    json_path = root / f"{stem}.json"
    md_path = root / f"{stem}.md"
    json_text = json.dumps(result.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)
    md_text = _market_markdown(result)
    _atomic_replace_text(json_path, json_text, prefix=f".{json_path.name}.")
    _atomic_replace_text(md_path, md_text, prefix=f".{md_path.name}.")
    # Stable filenames make it easy for dashboards or another script to consume
    # the newest ranking without first listing the report directory.
    # Atomic replace prevents truncated JSON if a process exits mid-write;
    # commit markdown first so `market_top_latest.json` is the final atomic commit point.
    _atomic_replace_text(root / "market_top_latest.md", md_text, prefix=".market_top_latest.")
    _atomic_replace_text(root / "market_top_latest.json", json_text, prefix=".market_top_latest.")
    return json_path, md_path


def print_backtest(result: BacktestResult) -> None:
    pf = "-" if result.profit_factor is None else f"{result.profit_factor:.2f}"
    print(f"\n【回测】{result.symbol} {result.timeframe} 样本={result.bars}根")
    print(
        f"  交易={len(result.trades)} 胜={result.wins} 负={result.losses} "
        f"超时={result.timeouts} 胜率={result.win_rate:.1f}%"
    )
    print(
        f"  总收益={result.total_r:+.2f}R 平均={result.average_r:+.2f}R "
        f"最大回撤={result.max_drawdown_r:.2f}R 盈亏因子={pf}"
    )
    print("  注意：这是基础OHLC模拟，不包含逐笔成交路径，不等于实盘收益。")


def _analysis_markdown(result: AnalysisResult) -> str:
    p = result.primary
    lines = [
        f"# {result.symbol} {result.name} {result.timeframe} 规则分析",
        "",
        f"- 分析时间：{result.analyzed_at:%Y-%m-%d %H:%M:%S}",
        f"- 最新收盘K线：{result.bar_time:%Y-%m-%d %H:%M}",
        f"- 是否存在下单候选：{'是' if result.opportunity else '否'}",
        f"- 首选策略：{p.title}",
        f"- 动作：{ACTION_CN.get(p.action, p.action)}",
        f"- 评分：{p.score}/100",
        "",
        "## 结论",
        "",
        *[f"- {line}" for line in result.explanation],
    ]
    if p.plan:
        lines.extend(
            [
                "",
                "## 交易计划",
                "",
                f"- 订单：{ORDER_CN.get(p.plan.order_type, p.plan.order_type)}",
                f"- 方向：{'做多' if p.plan.direction == 'long' else '做空'}",
                f"- 入场：{p.plan.entry}",
                f"- 止损：{p.plan.stop}",
                f"- TP1：{p.plan.target1}（{p.plan.reward_r1:.2f}R）",
                f"- TP2：{p.plan.target2}（{p.plan.reward_r2:.2f}R）",
                f"- 失效：{p.plan.invalidation}",
            ]
        )
    for title, items in (
        ("依据", p.reasons),
        ("拦截原因", p.blockers),
        ("风险", p.risks),
        ("下一触发条件", p.watch_for),
    ):
        if items:
            lines.extend(["", f"## {title}", "", *[f"- {item}" for item in items]])
    lines.extend(
        [
            "",
            "> 本报告由确定性规则生成，仅用于研究和辅助判断，不构成投资建议。",
            "",
        ]
    )
    return "\n".join(lines)


def _market_markdown(result: "MarketScanResult") -> str:
    lines = [
        f"# 沪深主板 {result.timeframe} 进场机会排行榜",
        "",
        f"- 扫描时间：{result.scanned_at:%Y-%m-%d %H:%M:%S}",
        f"- 对应K线：{result.bar_time:%Y-%m-%d %H:%M}" if result.bar_time else "- 对应K线：无",
        f"- 股票池：{result.universe_size}",
        f"- 成功分析：{result.analyzed}",
        f"- 进入候选复核：{result.preliminary_candidates}",
        f"- 全部合格机会：{result.confirmed}",
        f"- 数据失败：{result.error_count}",
        f"- 耗时：{result.duration_seconds:.1f} 秒",
        "",
        "| 排名 | 代码 | 名称 | 方向 | 分数 | 策略 | 入场 | 止损 | TP1 | TP2 | 成交额(亿) |",
        "|---:|---|---|---|---:|---|---:|---:|---:|---:|---:|",
    ]
    for rank, item in enumerate(result.opportunities, 1):
        analysis = item.result
        plan = analysis.primary.plan
        if plan is None:
            continue
        amt_md = (
            f"{item.snapshot.amount / 100_000_000:.2f}"
            if float(item.snapshot.amount or 0.0) > 0
            else "—"
        )
        tp1_md = f"{plan.target1}" if float(plan.target1 or 0.0) > 0 else "—"
        tp2_md = f"{plan.target2}" if float(plan.target2 or 0.0) > 0 else "—"
        lines.append(
            f"| {rank} | {analysis.symbol} | {analysis.name} | "
            f"{'做多' if plan.direction == 'long' else '做空'} | {analysis.primary.score} | "
            f"{analysis.primary.title} | {plan.entry} | {plan.stop} | {tp1_md} | "
            f"{tp2_md} | {amt_md} |"
        )
    if not result.opportunities:
        lines.append("| - | - | 当前无合格机会 | - | - | - | - | - | - | - | - |")
    for rank, item in enumerate(result.opportunities, 1):
        analysis = item.result
        primary = analysis.primary
        plan = primary.plan
        if plan is None:
            continue
        lines.extend(
            [
                "",
                f"## {rank}. {analysis.symbol} {analysis.name}",
                "",
                *[f"- {line}" for line in analysis.explanation],
                f"- 触发方式：{ORDER_CN.get(plan.order_type, plan.order_type)}",
                f"- 入场/止损：{plan.entry} / {plan.stop}",
                f"- 目标位：{(plan.target1 if float(plan.target1 or 0.0) > 0 else '—')} / {(plan.target2 if float(plan.target2 or 0.0) > 0 else '—')}",
                f"- 失效条件：{plan.invalidation}",
                "",
                "入选依据：",
                "",
                *[f"- {reason}" for reason in primary.reasons],
                "",
                "主要风险：",
                "",
                *[f"- {risk}" for risk in primary.risks],
            ]
        )
    lines.extend(
        [
            "",
            "## 使用说明",
            "",
            "- 排名先比较策略核心优先级与规则分数，同分时优先成交额更高、盈亏比更好的标的。",
            "- 入场价为规则条件触发价或开盘执行参考价，不代表看到榜单后立即市价追入。",
            "- 默认只列做多机会，并过滤ST、新股、停牌、低成交额和接近涨跌停的标的。",
            "- 本结果只用于研究和辅助判断，不构成投资建议。",
            "",
        ]
    )
    if result.error_count:
        lines.extend(
            [
                "> 数据完整性警告：本轮存在请求或分析失败，排行榜只基于成功样本，不能视为完整全市场排名。",
                "",
            ]
        )
    return "\n".join(lines)
