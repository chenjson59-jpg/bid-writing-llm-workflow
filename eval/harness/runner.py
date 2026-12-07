"""Golden Data 离线评测 runner（T-020 精确匹配 + T-021 字段级指标）。

对每份样本跑完整 `run_extraction`（脚本化模型，零网络），把实际产物与人工核定的
期望产物做稳定投影后的精确比较，并在同一底座上叠加字段级 Precision/Recall/F1
与未溯源字段率。精确匹配仍是回归基线与退出码依据，指标为增强能力，不设门禁。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval.harness import realmode
from eval.harness.loader import (
    GoldenCaller,
    GoldenSample,
    load_all,
    markdown_to_parsed_doc,
)
from eval.harness.metrics import build_report, evaluate_sample
from src.extraction.extractor import run_extraction

# 易变/环境相关元数据：每次运行可能不同，不参与基线比较
VOLATILE_META_KEYS = {"elapsed_seconds", "cache_hit", "model", "content_sha256"}


@dataclass
class EvalResult:
    """单样本评测结果：精确匹配结论 + 字段级指标。"""

    name: str
    passed: bool
    diffs: list[str] = field(default_factory=list)
    actual: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    # 投影前捕获的模型名（投影会剔除该易变键），供真实模式报告使用
    model: str = ""


def project_document(doc: dict[str, Any]) -> dict[str, Any]:
    """剔除易变键后的稳定投影，实际产物与期望文件走同一投影。"""
    data = dict(doc)
    meta = {
        key: value
        for key, value in (data.get("extraction_meta") or {}).items()
        if key not in VOLATILE_META_KEYS
    }
    data["extraction_meta"] = meta
    return data


def _diff(path: str, actual: Any, expected: Any) -> list[str]:
    """递归比较，输出字段路径级差异。"""
    if isinstance(expected, dict) or isinstance(actual, dict):
        if not isinstance(expected, dict) or not isinstance(actual, dict):
            return [f"{path}: 类型不一致 actual={type(actual).__name__} expected={type(expected).__name__}"]
        diffs: list[str] = []
        for key in sorted(set(actual) | set(expected)):
            next_path = f"{path}.{key}" if path else key
            if key not in actual:
                diffs.append(f"{next_path}: 实际缺失（期望={expected[key]!r}）")
            elif key not in expected:
                diffs.append(f"{next_path}: 期望缺失（实际={actual[key]!r}）")
            else:
                diffs.extend(_diff(next_path, actual[key], expected[key]))
        return diffs
    if isinstance(expected, list) or isinstance(actual, list):
        if not isinstance(expected, list) or not isinstance(actual, list):
            return [f"{path}: 类型不一致 actual={type(actual).__name__} expected={type(expected).__name__}"]
        if len(actual) != len(expected):
            return [f"{path}: 列表长度不一致 actual={len(actual)} expected={len(expected)}"]
        diffs = []
        for index, (a, e) in enumerate(zip(actual, expected)):
            diffs.extend(_diff(f"{path}[{index}]", a, e))
        return diffs
    if actual != expected:
        return [f"{path}: actual={actual!r} expected={expected!r}"]
    return []


def run_sample(
    sample: GoldenSample,
    work_dir: Path,
    *,
    caller: Any | None = None,
) -> EvalResult:
    """在指定工作目录（通常是临时目录）运行单样本并比较期望产物。

    caller 为 None 时使用脚本化 GoldenCaller（离线默认）；T-054 真实模式注入
    生产 DeepSeekModelCaller，比较与指标投影逻辑两模式完全共用。
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    doc = markdown_to_parsed_doc(sample.markdown, sample.meta)
    if caller is None:
        caller = GoldenCaller(sample.fixtures)
    output_dir = work_dir / sample.name
    result_doc = run_extraction(doc, caller=caller, output_dir=output_dir, force=True)

    expected_path = sample.root / "expected_extraction.json"
    expected = project_document(json.loads(expected_path.read_text(encoding="utf-8")))
    raw_doc = result_doc.to_dict()
    actual = project_document(raw_doc)
    diffs = _diff("", actual, expected)
    metrics = evaluate_sample(sample.name, actual, expected, sample.markdown)
    return EvalResult(
        name=sample.name,
        passed=not diffs,
        diffs=diffs,
        actual=actual,
        metrics=metrics,
        model=(raw_doc.get("extraction_meta") or {}).get("model", "") or "",
    )


def run_all(datasets_dir: Path | None = None) -> list[EvalResult]:
    """在单个临时目录内顺序跑完全部样本，不写 upload/ 与 chroma_db/。"""
    samples = load_all(datasets_dir)
    results: list[EvalResult] = []
    with tempfile.TemporaryDirectory(prefix="golden_eval_") as tmp:
        for sample in samples:
            results.append(run_sample(sample, Path(tmp)))
    return results


def _smoke_check(sample: GoldenSample, actual: dict[str, Any]) -> bool:
    """真实模式冒烟判定：链路跑完且 doc_id 与样本一致。

    真实 LLM 输出非确定性，不做冻结基线 pass/fail 门禁，只校验结构完整性。
    """
    return bool(actual.get("doc_id")) and actual.get("doc_id") == sample.meta.get("doc_id")


def _default_real_caller(sample: GoldenSample) -> Any:
    """真实模式默认 caller 工厂：生产 DeepSeek caller 与样本内容无关。"""
    return realmode.build_real_caller()


def run_real(
    datasets_dir: Path | None = None,
    *,
    run_dir: Path | None = None,
    caller_factory: Callable[[GoldenSample], Any] | None = None,
) -> dict[str, Any]:
    """T-054 真实 caller 模式：非门禁冒烟 + 同一套字段指标 + 信息性 diff。

    caller_factory 接收当前样本（测试可据此注入 GoldenCaller）；默认 None 时在
    调用期解析模块级 _default_real_caller（便于 monkeypatch）。每个样本独立构造
    caller，单样本失败显式记录，不回退夹具、不改写 golden，产物只写 run_dir
    （tmp_output/eval-real 下，已 gitignore）。
    """
    factory = caller_factory or _default_real_caller
    if run_dir is None:
        run_dir = realmode.new_real_run_dir("extraction")
    run_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(UTC).isoformat()

    samples = load_all(datasets_dir)
    sample_reports: list[dict[str, Any]] = []
    eval_results: list[EvalResult] = []
    with tempfile.TemporaryDirectory(prefix="golden_real_eval_") as tmp:
        for sample in samples:
            entry: dict[str, Any] = {
                "name": sample.name,
                "smoke_passed": False,
                "error": None,
                "metrics": {},
                "diff_count": 0,
                "diffs": [],
            }
            try:
                result = run_sample(sample, Path(tmp), caller=factory(sample))
                sample_dir = run_dir / sample.name
                sample_dir.mkdir(parents=True, exist_ok=True)
                (sample_dir / "extraction.actual.json").write_text(
                    json.dumps(result.actual, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                entry["smoke_passed"] = _smoke_check(sample, result.actual)
                entry["metrics"] = result.metrics
                entry["diff_count"] = len(result.diffs)
                entry["diffs"] = result.diffs[: realmode.MAX_INFO_DIFFS]
                eval_results.append(result)
            except Exception as exc:  # noqa: BLE001 - 冒烟边界需记录任意网络/模型失败，不中断其余样本
                entry["error"] = {"type": type(exc).__name__, "message": str(exc)}
            sample_reports.append(entry)

    model = eval_results[0].model if eval_results else ""
    aggregate = build_report(eval_results)["aggregate"] if eval_results else {}
    report = {
        "schema_version": 1,
        "kind": "extraction_real_eval",
        "mode": realmode.MODE_REAL,
        "started_at": started_at,
        "run_dir": str(run_dir),
        "model": model,
        "samples": sample_reports,
        "aggregate": aggregate,
    }
    (run_dir / realmode.EXTRACTION_REPORT_NAME).write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _display_width(text: str) -> int:
    """终端显示宽度：全角/宽字符计 2 列，其余计 1 列。"""
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


def _pad(text: str, width: int) -> str:
    return text + " " * max(width - _display_width(text), 1)


def _ratio_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def _percent_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def format_metrics_section(
    results: list[EvalResult], aggregate: dict[str, Any]
) -> str:
    """渲染终端字段指标表（micro 按字段量加权，macro 按样本等权）。"""
    headers = ("样本", "TP", "FP", "FN", "Precision", "Recall", "F1",
               "证据单元", "未溯源", "未溯源率")
    widths = (18, 5, 4, 4, 10, 8, 8, 9, 7, 9)
    lines = [
        "抽取字段指标（T-021；micro 按字段量加权，macro 按样本等权）：",
        "".join(_pad(header, width) for header, width in zip(headers, widths)),
    ]
    for result in results:
        metrics = result.metrics
        counts = metrics["counts"]
        grounding = metrics["grounding"]
        row = (
            result.name,
            str(counts["tp"]),
            str(counts["fp"]),
            str(counts["fn"]),
            _ratio_text(metrics["precision"]),
            _ratio_text(metrics["recall"]),
            _ratio_text(metrics["f1"]),
            str(grounding["evidence_units"]),
            str(grounding["ungrounded"]),
            _percent_text(grounding["ungrounded_rate"]),
        )
        lines.append("".join(_pad(cell, width) for cell, width in zip(row, widths)))

    micro = aggregate["micro"]
    micro_grounding = aggregate["grounding"]["micro"]
    macro = aggregate["macro"]
    macro_grounding = aggregate["grounding"]["macro"]
    micro_row = (
        "micro",
        str(micro["tp"]), str(micro["fp"]), str(micro["fn"]),
        _ratio_text(micro["precision"]), _ratio_text(micro["recall"]),
        _ratio_text(micro["f1"]),
        str(micro_grounding["evidence_units"]),
        str(micro_grounding["ungrounded"]),
        _percent_text(micro_grounding["ungrounded_rate"]),
    )
    macro_row = (
        "macro", "-", "-", "-",
        _ratio_text(macro["precision"]), _ratio_text(macro["recall"]),
        _ratio_text(macro["f1"]), "-", "-",
        _percent_text(macro_grounding["ungrounded_rate"]),
    )
    lines.append("".join(_pad(cell, width) for cell, width in zip(micro_row, widths)))
    lines.append("".join(_pad(cell, width) for cell, width in zip(macro_row, widths)))
    return "\n".join(lines)


def _main_real(args: argparse.Namespace) -> int:
    """真实 caller 模式入口：配置预检（退出码 2）→ 非门禁冒烟（失败退出码 1）。"""
    try:
        # 预检在创建运行目录之前失败，避免半成品；caller 在 run_real 内按样本构造
        realmode.ensure_real_configured()
        report = run_real(args.datasets_dir)
    except realmode.RealCallerConfigError as exc:
        print(f"真实模式配置错误：{exc}", file=sys.stderr)
        return 2
    for entry in report["samples"]:
        if entry["smoke_passed"]:
            print(f"[REAL] [OK] {entry['name']}（信息性差异 {entry['diff_count']} 条）")
        else:
            error = entry["error"] or {}
            print(
                f"[REAL] [FAIL] {entry['name']}："
                f"{error.get('type', 'Unknown')} {error.get('message', '')}"
            )
    passed = sum(1 for entry in report["samples"] if entry["smoke_passed"])
    total = len(report["samples"])
    print(f"\n真实模式冒烟汇总：{passed}/{total} 份样本通过（非门禁，不与冻结基线比较）")
    print(f"报告目录：{report['run_dir']}")
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"报告副本：{args.out}")
    return 0 if passed == total else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Golden Data 离线评测（T-020/T-021）")
    parser.add_argument("--out", type=Path, default=None, help="可选：把 JSON 报告写入该路径")
    parser.add_argument("--datasets-dir", type=Path, default=None, help="可选：数据集目录（如 gitignored 的 eval/datasets/real）；缺省为 eval/datasets/golden")
    parser.add_argument(
        "--real",
        action="store_true",
        help="真实 caller 模式：调用真实 LLM（付费触网），只做非门禁冒烟；默认离线",
    )
    args = parser.parse_args(argv)
    try:
        mode = realmode.resolve_mode(real_flag=args.real)
    except ValueError as exc:
        print(f"模式参数错误：{exc}", file=sys.stderr)
        return 2
    if mode == realmode.MODE_REAL:
        return _main_real(args)

    results = run_all(args.datasets_dir)
    for result in results:
        if result.passed:
            print(f"[PASS] {result.name}")
        else:
            print(f"[FAIL] {result.name}")
            for diff in result.diffs:
                print(f"       - {diff}")
    passed = sum(1 for r in results if r.passed)
    print(f"\n汇总：{passed}/{len(results)} 份样本匹配")

    report = build_report(results)
    print()
    print(format_metrics_section(results, report["aggregate"]))

    if args.out is not None:
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())