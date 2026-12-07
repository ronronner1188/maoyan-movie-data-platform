"""Command-line data quality validation and report generation."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .checks import run_checks


PROJECT_ROOT = Path(__file__).resolve().parent.parent
JSON_REPORT = "data_quality_latest.json"
MD_REPORT = "data_quality_latest.md"


def _display(value):
    return "待确认" if value is None else str(value)


def render_markdown(report):
    summary = report["summary"]
    metrics = report["metrics"]
    mode = "严格" if report["acceptance"]["strict"] else "默认"
    result = "通过" if report["acceptance"]["passed"] else "失败"
    lines = [
        "# 猫眼电影数据质量检查报告", "",
        f"- 检查时间 **{report['checked_at']}**",
        f"- 数据库 **{report['database_path']}**",
        f"- 快照日期 **{_display(metrics['snapshot_date'])}**",
        f"- 最新视图 **{_display(metrics['latest_rows'])}** 条，其中热映 **{_display(metrics['hot_movie_count'])}** 部",
        f"- 榜单 **{_display(metrics['board_rows'])}** 条、**{_display(metrics['distinct_board_movies'])}** 部",
        f"- 榜单种类 **{_display(metrics['board_type_count'])}**，跨榜 **{_display(metrics['cross_board_movies'])}** 部",
        f"- {mode}模式验收 **{result}**", "",
        "## 规则统计", "",
        f"- 共 **{summary['total_rules']}** 项，通过 **{summary['passed_rules']}** 项，跳过 **{summary['skipped_rules']}** 项",
        f"- ERROR **{summary['error_count']}**，WARNING **{summary['warning_count']}**，INFO **{summary['info_count']}**", "",
        "## 发现的问题", "",
    ]
    findings = [r for r in report["results"] if r["severity"] in {"ERROR", "WARNING"}]
    if not findings:
        lines.extend(["未发现 ERROR 或 WARNING。", ""])
    for item in findings:
        fields = "、".join(item["fields"]) or "对象级"
        lines.extend([
            f"### {item['severity']} · {item['rule']} · {item['source']}", "",
            item["message"], "", f"- 检查字段为 {fields}。",
            f"- 建议处理方式为 {item['advice']}", "",
            "~~~json", json.dumps(item["details"], ensure_ascii=False, indent=2), "~~~", "",
        ])
    lines.extend(["## 各项检查", ""])
    for item in report["results"]:
        fields = "、".join(item["fields"])
        suffix = f"（{fields}）" if fields else ""
        lines.append(f"- **{item['status']}** · {item['rule']} · {item['source']}{suffix}。{item['message']}")
    for item in report["results"]:
        if item["rule"] == "data.field_profile":
            lines.extend(["", f"## {item['source']} 字段分布", "",
                          "| 字段 | NULL | 空字符串 | 纯空白 | 数值零 | 必填缺失 |",
                          "|---|---:|---:|---:|---:|---:|"])
            for field, counts in item["details"]["fields"].items():
                values = [counts[k] for k in ("null", "empty_string", "whitespace_string",
                                               "numeric_zero", "required_missing")]
                cells = " | ".join("—" if v is None else str(v) for v in values)
                lines.append(f"| {field} | {cells} |")
        if item["rule"] == "board.coverage":
            lines.extend(["", "## 按榜单覆盖率", "",
                          "| 榜单 | 记录 | 去重影片 | 有效评分 | 详情完整率 | 指标完整率 | 重复键组 | 指标单位 |",
                          "|---|---:|---:|---:|---:|---:|---:|---|"])
            for row in item["details"]["by_board"]:
                units = "，".join(f"{m['metric']}（{m['unit'] or '待确认'}）" for m in row["metric_kinds"])
                lines.append(
                    f"| {row['board_type']} | {row['records']} | {row['distinct_movies']} | "
                    f"{row['valid_scores']} | {row['detail_completeness']:.1%} | "
                    f"{row['metric_completeness']:.1%} | {row['duplicate_key_groups']} | {units} |"
                )
    return "\n".join(lines) + "\n"


def write_reports(report, directory):
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as staging:
        temp = Path(staging)
        (temp / JSON_REPORT).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8",
        )
        (temp / MD_REPORT).write_text(render_markdown(report), encoding="utf-8")
        for filename in (JSON_REPORT, MD_REPORT):
            (temp / filename).replace(directory / filename)


def main(argv=None, *, root=PROJECT_ROOT):
    parser = argparse.ArgumentParser(description="只读验收猫眼电影 SQLite 和最新导出")
    parser.add_argument("--strict", action="store_true", help="WARNING 也会使验收失败")
    options = parser.parse_args(argv)
    report = run_checks(root / "data")
    summary = report["summary"]
    failed = bool(summary["error_count"] or (options.strict and summary["warning_count"]))
    report["acceptance"] = {"strict": options.strict, "passed": not failed}
    directory = root / "reports"
    try:
        write_reports(report, directory)
    except (OSError, ValueError, TypeError) as exc:
        print(f"质量报告生成失败（{directory}）：{exc}", file=sys.stderr)
        return 1
    print(f"验收{'失败' if failed else '通过'} | ERROR {summary['error_count']} | "
          f"WARNING {summary['warning_count']} | INFO {summary['info_count']}")
    print(f"报告目录 {directory}")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
