"""编写阶段 Golden Data 离线评测 runner（T-022）。

在不调用 ``src.pipeline.run_bid_writer``（其硬构造 ChromaRetriever 并写 upload/）的
前提下，直接组合生产函数 ``plan_sections → run_write_pipeline → build_report``，
以脚本化假模型与 Fake 检索驱动完整编写链，输出可重复的冻结基线指标。

硬约束：零网络、零真实 LLM/Embedding、不碰 chroma_db/、不写 upload/、
max_concurrency=1、夹具缺失或耗尽显式抛错。
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval.harness import realmode, realretrieval
from eval.harness.writing_metrics import (
    ARM_A,
    ARM_B,
    ARMS,
    _delta_to_jsonable,
    ab_delta,
    build_writing_report,
    compare_metrics,
    project_volatile,
    summarize_report,
)
from src.bid_writer.assembly import assemble_markdown, build_report
from src.bid_writer.graph import run_write_pipeline
from src.bid_writer.profile_schema import infer_profile_schema
from src.bid_writer.schema import PROFILE_FIELD_LABELS, BidderProfile, WriteOptions
from src.bid_writer.usage import UsageMeter
from src.bid_writer.workflow import plan_sections
from src.extraction.schema import TenderDocument

# 固定时钟：信封不含真实时间戳，保证同结果序列化字节一致
_FROZEN_CLOCK = datetime(2026, 1, 1)
_TITLE_RE = re.compile(r"^章节标题：(.+?)\s*$", re.MULTILINE)

# (内部角色键, system 消息识别字样)；顺序敏感，策划/编写字样不可互相包含
_ROLE_MARKERS: tuple[tuple[str, str], ...] = (
    ("planner", "编写策划助手"),
    ("reviewer", "评审助手"),
    ("reviser", "修订助手"),
    ("writer", "文件编写助手"),
)
_JSON_MODE_ROLES = frozenset({"planner", "reviewer"})

_ARM_MAX_REVISIONS = {ARM_A: 0, ARM_B: 1}


class WritingCaller:
    """脚本化 ModelCaller：按「角色 + 章节标题」键控消费夹具队列。

    夹具键：``planner`` 或 ``writer:<标题>`` / ``reviewer:<标题>`` /
    ``reviser:<标题>``。键缺失、队列耗尽、角色无法识别、标题解析失败或
    json_mode 与角色不符时一律显式抛错，不做静默兜底。
    """

    def __init__(self, fixtures: dict[str, list[dict[str, Any]]]) -> None:
        self._queues: dict[str, list[dict[str, Any]]] = {
            key: list(responses) for key, responses in fixtures.items()
        }
        self.consumption: dict[str, int] = {}

    def detect_role(self, messages: list[dict[str, str]]) -> str:
        system_content = messages[0]["content"] if messages else ""
        for role, marker in _ROLE_MARKERS:
            if marker in system_content:
                return role
        raise RuntimeError(f"无法从 system 提示词识别调用角色：{system_content[:40]!r}")

    @staticmethod
    def _title_of(messages: list[dict[str, str]]) -> str:
        user_content = messages[-1]["content"] if messages else ""
        match = _TITLE_RE.search(user_content)
        if not match:
            raise KeyError("无法从提示词首行解析「章节标题：...」，夹具键控失败")
        return match.group(1).strip()

    def generate(self, messages: list[dict[str, str]], json_mode: bool) -> dict[str, Any]:
        role = self.detect_role(messages)
        expects_json = role in _JSON_MODE_ROLES
        if json_mode != expects_json:
            raise TypeError(
                f"{role} 角色要求 json_mode={expects_json}，实际收到 {json_mode}"
            )
        if role == "planner":
            key = "planner"
        else:
            key = f"{role}:{self._title_of(messages)}"

        queue = self._queues.get(key)
        if not queue:
            raise KeyError(f"Writing 夹具缺失或已耗尽：{key}")
        self.consumption[key] = self.consumption.get(key, 0) + 1
        return dict(queue.pop(0))


def assert_planner_consumed(caller: WritingCaller) -> None:
    """planner 异常会被生产 _planner_llm 静默吞掉并回退确定性大纲，这里显式守门。"""
    consumed = caller.consumption.get("planner", 0)
    if consumed != 1:
        raise RuntimeError(
            f"planner 夹具实际消费 {consumed} 次（期望恰好 1 次），"
            "疑似 planner 调用异常被生产代码静默兜底为确定性大纲"
        )


class ScriptedRetriever:
    """按章节标题键控的 Fake 检索回调，签名与 ChromaRetriever.search 兼容。"""

    def __init__(self, chunks_by_title: dict[str, list[dict[str, Any]]]) -> None:
        self._chunks = {
            title: list(chunks) for title, chunks in chunks_by_title.items()
        }

    def __call__(self, query: str, top_k: int) -> list[dict[str, Any]]:
        if query not in self._chunks:
            raise KeyError(f"检索夹具缺失章节：{query}（top_k={top_k}）")
        return copy.deepcopy(self._chunks[query])


class LenientScriptedRetriever(ScriptedRetriever):
    """T-054 真实模式检索：夹具未命中时降级为空检索并记录，不抛 KeyError。

    真实 planner 生成的章节标题不固定，无法保证命中离线 retrieval.json 键；
    真实 Embedding/Chroma 检索明确为不做项，未命中即按检索降级处理并在报告留痕。
    """

    def __init__(self, chunks_by_title: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(chunks_by_title)
        self.misses: list[str] = []

    def __call__(self, query: str, top_k: int) -> list[dict[str, Any]]:
        try:
            return super().__call__(query, top_k)
        except KeyError:
            self.misses.append(query)
            return []


@dataclass
class WritingSample:
    """一份编写评测样本的全部离线输入与冻结期望。"""

    name: str
    tender: TenderDocument
    profile: BidderProfile
    fixtures: dict[str, list[dict[str, Any]]]
    retrieval: dict[str, list[dict[str, Any]]]
    config: dict[str, Any] = field(default_factory=dict)
    expected: dict[str, Any] = field(default_factory=dict)
    root: Path | None = None


def load_writing_sample(sample_dir: Path) -> WritingSample:
    """从 Golden 样本目录加载 writing/ 数据集，缺文件或 JSON 非法时显式报错。"""
    sample_dir = Path(sample_dir)
    name = sample_dir.parent.name

    def _load(filename: str, *, required: bool) -> Any:
        path = sample_dir / filename
        if not path.is_file():
            if required:
                raise ValueError(f"编写样本 {name} 缺少必需文件：writing/{filename}")
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"编写样本 {name} 的 writing/{filename} JSON 非法：{exc}") from exc

    extraction_path = sample_dir.parent / "expected_extraction.json"
    if not extraction_path.is_file():
        raise ValueError(f"编写样本 {name} 缺少已冻结的 expected_extraction.json")
    tender_data = json.loads(extraction_path.read_text(encoding="utf-8"))
    tender = TenderDocument(**{k: v for k, v in tender_data.items()})

    fixtures = _load("fixtures.json", required=True)
    retrieval = _load("retrieval.json", required=True)
    profile_raw = _load("profile.json", required=False) or {}
    config = _load("config.json", required=False) or {}
    expected = _load("expected_writing_metrics.json", required=True)
    if not isinstance(fixtures, dict) or not isinstance(retrieval, dict):
        raise TypeError(f"编写样本 {name} 的 fixtures/retrieval 必须是 JSON 对象")

    placeholder_expectation = expected.get("expected_placeholders") or {}
    present = set(placeholder_expectation.get("present") or [])
    absent = set(placeholder_expectation.get("absent") or [])
    overlap = present & absent
    if overlap:
        raise ValueError(f"编写样本 {name} 占位符 present/absent 相交：{sorted(overlap)}")

    return WritingSample(
        name=name,
        tender=tender,
        profile=BidderProfile.from_dict(profile_raw),
        fixtures=fixtures,
        retrieval=retrieval,
        config=config,
        expected=expected,
        root=sample_dir,
    )


def _write_options(arm: str) -> WriteOptions:
    return WriteOptions(
        max_revisions=_ARM_MAX_REVISIONS[arm],
        min_score=75,
        max_sections=0,
        export_word=False,
        target_words=1200,
        top_k=6,
    )


def execute_arm(
    sample: WritingSample,
    arm: str,
    *,
    caller_factory: Callable[..., Any] = WritingCaller,
    enforce_planner_guard: bool = True,
    retriever: Callable[[str, int], list[dict[str, Any]]] | None = None,
    return_artifacts: bool = False,
) -> dict[str, Any] | tuple[dict[str, Any], Any, list[Any]]:
    """对单个样本跑一个 A/B 臂，返回未剔除易变字段的完整指标。

    enforce_planner_guard 仅对脚本 WritingCaller 生效（真实 caller 没有
    consumption 计数）；retriever 为 None 时沿用严格脚本检索（离线默认）。
    return_artifacts=True 时额外返回 report 与 drafts（T-089 正文导出），
    默认 False 时返回值契约不变。
    """
    if arm not in ARMS:
        raise ValueError(f"未知评测臂：{arm}")
    options = _write_options(arm)
    tender_dict = sample.tender.to_dict()
    schema = infer_profile_schema(tender_dict, PROFILE_FIELD_LABELS)

    raw_caller = caller_factory(sample.fixtures)
    meter = UsageMeter(price_input=0.0, price_output=0.0)
    caller = meter.wrap(raw_caller)

    plans = plan_sections(
        sample.tender,
        sample.profile,
        target_words=options.target_words,
        max_sections=options.max_sections,
        caller=caller,
        schema=schema,
    )
    if enforce_planner_guard:
        assert_planner_consumed(raw_caller)

    retriever = retriever or ScriptedRetriever(sample.retrieval)
    drafts = run_write_pipeline(
        plans,
        sample.tender,
        sample.profile,
        options,
        retriever,
        caller,
        max_concurrency=1,
        schema=schema,
    )

    report = build_report(
        sample.tender.doc_id,
        sample.tender.project_name,
        sample.profile.company_name,
        drafts,
        sample.tender,
        sample.profile,
        _FROZEN_CLOCK,
        schema=schema,
        retrieval_degraded=bool(sample.config.get("retrieval_degraded", False)),
    )
    report.llm_usage = meter.summary()

    placeholder_expectation = sample.expected.get("expected_placeholders") or {}
    projected = summarize_report(
        report.to_dict(),
        placeholder_expectation.get("present") or [],
        placeholder_expectation.get("absent") or [],
    )
    if return_artifacts:
        return projected, report, drafts
    return projected


def _emit_text_artifacts(
    sample: WritingSample,
    drafts: list[Any],
    run_dir: Path,
    arm: str,
    date_text: str,
) -> dict[str, str | list[str]]:
    """T-089：把整文与逐章 markdown 落到 run 目录，返回 run_dir 相对 posix 路径。"""
    arm_text_dir = run_dir / sample.name / arm
    sections_dir = arm_text_dir / "sections"
    sections_dir.mkdir(parents=True, exist_ok=True)
    document = assemble_markdown(
        sample.tender.project_name, sample.profile.company_name, drafts, date_text
    )
    (arm_text_dir / "document.md").write_text(
        document, encoding="utf-8", newline="\n"
    )
    section_rel: list[str] = []
    for draft in drafts:
        fname = f"{draft.plan.order:02d}_{draft.plan.id}.md"
        body = f"## {draft.plan.title}\n\n{draft.markdown.strip()}\n"
        (sections_dir / fname).write_text(
            body, encoding="utf-8", newline="\n"
        )
        section_rel.append(f"{sample.name}/{arm}/sections/{fname}")
    return {
        "document": f"{sample.name}/{arm}/document.md",
        "sections": section_rel,
    }


def run_sample(sample: WritingSample) -> dict[str, Any]:
    """跑两臂并与人工冻结期望比较，计算 A/B 差值。"""
    arms: dict[str, dict[str, Any]] = {}
    projected_metrics: dict[str, dict[str, Any]] = {}
    expected_arms = sample.expected.get("arms") or {}
    for arm in ARMS:
        actual = execute_arm(sample, arm)
        projected = project_volatile(actual)
        projected_metrics[arm] = projected
        diffs = compare_metrics(projected, expected_arms.get(arm, {}))
        arms[arm] = {"passed": not diffs, "diffs": diffs, "metrics": projected}

    return {
        "name": sample.name,
        "expected_placeholders": sample.expected.get("expected_placeholders") or {
            "present": [],
            "absent": [],
        },
        "arms": arms,
        "ab_delta": ab_delta(projected_metrics[ARM_A], projected_metrics[ARM_B]),
    }


def discover_sample_dirs(datasets_dir: Path) -> list[Path]:
    return sorted(
        child / "writing"
        for child in sorted(datasets_dir.iterdir())
        if child.is_dir() and (child / "writing" / "fixtures.json").is_file()
    )


def run_all(datasets_dir: Path | None = None) -> list[dict[str, Any]]:
    """加载全部含 writing/ 子目录的 Golden 样本并顺序执行，不产生仓库文件残留。"""
    datasets_dir = datasets_dir or (
        Path(__file__).resolve().parents[1] / "datasets" / "golden"
    )
    results = []
    for sample_dir in discover_sample_dirs(datasets_dir):
        results.append(run_sample(load_writing_sample(sample_dir)))
    if not results:
        raise ValueError(f"未在 {datasets_dir} 发现任何 writing/ 编写评测样本")
    return results


def _default_real_caller(sample: WritingSample) -> Any:
    """真实模式默认 caller 工厂：生产 DeepSeek caller 与样本内容无关。"""
    return realmode.build_real_caller()


def run_real(
    datasets_dir: Path | None = None,
    *,
    run_dir: Path | None = None,
    caller_factory: Callable[[WritingSample], Any] | None = None,
    llm_real: bool = True,
    real_retrieval: bool = False,
    retrieval_builder: Callable[..., realretrieval.RealRetrievalHandle] | None = None,
    emit_text: bool = False,
    clock: datetime | None = None,
) -> dict[str, Any]:
    """真实模式编排：LLM 与检索两个开关可组合（T-054 + T-058）。

    - llm_real=True（T-054 默认）：真实 LLM caller，planner 守门关闭；
    - llm_real=False：脚本 WritingCaller，planner 守门保持开启；
    - real_retrieval=True：样本 Markdown 入隔离临时 Chroma，GuardedRetriever
      显式失败；False 时沿用 T-054 宽松夹具检索。
    不与冻结期望做门禁比较，compare_metrics 仅作信息性 diff 截断入报告。
    """
    factory = caller_factory or _default_real_caller
    retrieval_builder = retrieval_builder or realretrieval.build_real_retrieval
    if run_dir is None:
        run_dir = realmode.new_real_run_dir("writing")
    run_dir.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now(UTC).isoformat()
    date_text = (clock or datetime.now(UTC)).date().isoformat()

    datasets_dir = datasets_dir or (
        Path(__file__).resolve().parents[1] / "datasets" / "golden"
    )
    retrieval_mode = (
        realretrieval.RETRIEVAL_REAL if real_retrieval else realretrieval.RETRIEVAL_OFFLINE
    )
    sample_reports: list[dict[str, Any]] = []
    for sample_dir in discover_sample_dirs(datasets_dir):
        sample = load_writing_sample(sample_dir)
        entry: dict[str, Any] = {
            "name": sample.name,
            "smoke_passed": False,
            "error": None,
            "arms": {},
            "ab_delta": {},
        }
        projected_metrics: dict[str, dict[str, Any]] = {}
        try:
            handle = None
            if real_retrieval:
                # golden 样本的 Markdown/meta 与 writing 数据同目录，入库前守门 doc_id 一致
                parsed_doc = realretrieval.load_retrieval_doc(sample_dir.parent)
                if parsed_doc.doc_id != sample.tender.doc_id:
                    raise realretrieval.RealRetrievalError(
                        f"样本 {sample.name} doc_id 不一致："
                        f"meta={parsed_doc.doc_id} writing={sample.tender.doc_id}"
                    )
                handle = retrieval_builder(
                    parsed_doc, chroma_dir=run_dir / sample.name / "chroma"
                )
            for arm in ARMS:
                if llm_real:
                    raw_caller = factory(sample)
                    enforce_guard = False
                else:
                    raw_caller = WritingCaller(sample.fixtures)
                    enforce_guard = True
                if real_retrieval:
                    # 每臂一个独立守卫，zero_hit/degraded 统计按臂隔离（共享同一隔离库）
                    retriever = handle.fresh_retriever()
                else:
                    retriever = LenientScriptedRetriever(sample.retrieval)
                if emit_text:
                    actual, _report_obj, drafts = execute_arm(
                        sample,
                        arm,
                        caller_factory=lambda fixtures, caller=raw_caller: caller,
                        enforce_planner_guard=enforce_guard,
                        retriever=retriever,
                        return_artifacts=True,
                    )
                else:
                    actual = execute_arm(
                        sample,
                        arm,
                        caller_factory=lambda fixtures, caller=raw_caller: caller,
                        enforce_planner_guard=enforce_guard,
                        retriever=retriever,
                    )
                projected = project_volatile(actual)
                projected_metrics[arm] = projected
                expected_arm = (sample.expected.get("arms") or {}).get(arm, {})
                info_diffs = compare_metrics(projected, expected_arm)
                arm_dir = run_dir / sample.name
                arm_dir.mkdir(parents=True, exist_ok=True)
                (arm_dir / f"{arm}.metrics.json").write_text(
                    json.dumps(projected, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                arm_entry: dict[str, Any] = {
                    "metrics": projected,
                    "diff_count": len(info_diffs),
                    "diffs": info_diffs[: realmode.MAX_INFO_DIFFS],
                }
                if emit_text:
                    arm_entry["text_artifacts"] = _emit_text_artifacts(
                        sample, drafts, run_dir, arm, date_text
                    )
                if real_retrieval:
                    arm_entry["retrieval"] = {
                        "mode": realretrieval.RETRIEVAL_REAL,
                        "indexed_chunks": handle.indexed_chunks,
                        "degraded": retriever.degraded,
                        "zero_hit_queries": retriever.zero_hit_queries,
                        "chroma_dir": str(handle.chroma_dir),
                    }
                else:
                    arm_entry["retrieval_misses"] = list(retriever.misses)
                    arm_entry["retrieval_degraded"] = bool(retriever.misses) or bool(
                        sample.config.get("retrieval_degraded", False)
                    )
                entry["arms"][arm] = arm_entry
            entry["ab_delta"] = _delta_to_jsonable(
                ab_delta(projected_metrics[ARM_A], projected_metrics[ARM_B])
            )
            entry["smoke_passed"] = True
        except Exception as exc:  # noqa: BLE001 - 冒烟边界需记录任意网络/模型失败，不中断其余样本
            entry["error"] = {"type": type(exc).__name__, "message": str(exc)}
        sample_reports.append(entry)

    report = {
        "schema_version": 1,
        "kind": "writing_real_eval",
        "mode": realmode.MODE_REAL,
        "retrieval_mode": retrieval_mode,
        "started_at": started_at,
        "run_dir": str(run_dir),
        "samples": sample_reports,
    }
    (run_dir / realmode.WRITING_REPORT_NAME).write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def format_summary(results: list[dict[str, Any]]) -> str:
    lines = [
        "编写评测指标（T-022；A=max_revisions=0 单轮直写，B=max_revisions=1 评审修订闭环）：",
        (
            f"{'样本':<16}{'臂':<18}{'调用':>4}{'token':>7}{'修订':>4}"
            f"{'计划/正文/证据覆盖':>22}{'引用有效率':>12}{'规则错误':>8}"
        ),
    ]
    for result in results:
        for arm in ARMS:
            metrics = result["arms"][arm]["metrics"]
            coverage = metrics["coverage"]
            coverage_text = (
                f"{coverage['plan']['covered']}/{coverage['body']['covered']}/"
                f"{coverage['evidence']['covered']}"
            )
            lines.append(
                f"{result['name']:<16}{arm:<18}"
                f"{metrics['llm_usage'].get('calls', 0):>4}"
                f"{metrics['llm_usage'].get('total_tokens', 0):>7}"
                f"{metrics['total_revisions']:>4}{coverage_text:>22}"
                f"{_percent(metrics['citation']['citation_valid_rate']):>12}"
                f"{metrics['rules']['rule_total_errors']:>8}"
            )
    return "\n".join(lines)


def _main_real(
    args: argparse.Namespace, *, llm_real: bool, retrieval_real: bool
) -> int:
    """真实模式入口：配置预检（退出码 2）→ 两臂非门禁冒烟（失败退出码 1）。"""
    try:
        # 预检在创建运行目录之前失败，避免半成品
        if llm_real:
            realmode.ensure_real_configured()
        if retrieval_real:
            realretrieval.ensure_embedding_configured()
        report = run_real(
            args.datasets_dir,
            llm_real=llm_real,
            real_retrieval=retrieval_real,
            emit_text=args.emit_text,
        )
    except realmode.RealCallerConfigError as exc:
        print(f"真实模式配置错误：{exc}", file=sys.stderr)
        return 2
    llm_label = "real" if llm_real else "offline_fixture"
    retrieval_label = report.get("retrieval_mode", realretrieval.RETRIEVAL_OFFLINE)
    for sample in report["samples"]:
        if sample["smoke_passed"]:
            first_arm = next(iter((sample.get("arms") or {}).values()), None)
            chunk_label = ""
            if isinstance(first_arm, dict) and isinstance(
                first_arm.get("retrieval"), dict
            ):
                chunk_label = f"，入库 {first_arm['retrieval']['indexed_chunks']} 块"
            print(
                f"[REAL] [OK] {sample['name']}"
                f"（LLM={llm_label} retrieval={retrieval_label}{chunk_label}，两臂冒烟通过）"
            )
        else:
            error = sample["error"] or {}
            print(
                f"[REAL] [FAIL] {sample['name']}："
                f"{error.get('type', 'Unknown')} {error.get('message', '')}"
            )
    passed = sum(1 for sample in report["samples"] if sample["smoke_passed"])
    total = len(report["samples"])
    print(f"\n真实模式冒烟汇总：{passed}/{total} 份样本两臂通过（非门禁，不与冻结基线比较）")
    print(f"报告目录：{report['run_dir']}")
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"报告副本：{args.out}")
    return 0 if passed == total else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="编写阶段 Golden Data 离线评测（T-022）")
    parser.add_argument("--out", type=Path, default=None, help="可选：把 JSON 报告写入该路径")
    parser.add_argument("--datasets-dir", type=Path, default=None, help="可选：数据集目录（如 gitignored 的 eval/datasets/real）；缺省为 eval/datasets/golden")
    parser.add_argument(
        "--real",
        action="store_true",
        help="真实 caller 模式：调用真实 LLM（付费触网），只做非门禁冒烟；默认离线",
    )
    parser.add_argument(
        "--real-retrieval",
        action="store_true",
        help="真实检索模式：真实 Embedding + 隔离临时 Chroma（付费触网），可与 --real 组合",
    )
    parser.add_argument(
        "--emit-text",
        action="store_true",
        help="真实模式可选：把每臂完整正文与逐章 markdown 落到 run 目录（T-089，仅与 --real/--real-retrieval 组合）",
    )
    args = parser.parse_args(argv)
    try:
        llm_mode = realmode.resolve_mode(real_flag=args.real)
        retrieval_mode = realretrieval.resolve_retrieval_mode(
            real_flag=args.real_retrieval
        )
    except ValueError as exc:
        print(f"模式参数错误：{exc}", file=sys.stderr)
        return 2
    llm_real = llm_mode == realmode.MODE_REAL
    retrieval_real = retrieval_mode == realretrieval.RETRIEVAL_REAL
    if args.emit_text and not (args.real or args.real_retrieval):
        print("--emit-text 仅能与 --real 或 --real-retrieval 组合使用", file=sys.stderr)
        return 2
    if llm_real or retrieval_real:
        return _main_real(args, llm_real=llm_real, retrieval_real=retrieval_real)

    results = run_all(args.datasets_dir)
    all_passed = True
    for result in results:
        for arm in ARMS:
            arm_result = result["arms"][arm]
            if arm_result["passed"]:
                print(f"[PASS] {result['name']} {arm}")
            else:
                all_passed = False
                print(f"[FAIL] {result['name']} {arm}")
                for diff in arm_result["diffs"]:
                    print(f"       - {diff}")
    passed = sum(
        1
        for result in results
        if all(result["arms"][arm]["passed"] for arm in ARMS)
    )
    print(f"\n汇总：{passed}/{len(results)} 份样本两臂全部匹配")
    print()
    print(format_summary(results))

    if args.out is not None:
        args.out.write_text(
            json.dumps(build_writing_report(results), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())