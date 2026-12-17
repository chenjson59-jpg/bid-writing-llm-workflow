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
    GoldenBundle,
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


def _execute_document(
    sample: GoldenSample,
    work_dir: Path,
    caller: Any | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    """执行一份文档的抽取、精确投影比较与字段指标。"""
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
    return actual, raw_doc, metrics, diffs


def _normalized_anchor(value: Any) -> str:
    # 与生产 ground_check 完全一致的空白/表格分隔符归一化。
    from src.extraction.extractor import _normalize_for_ground

    return _normalize_for_ground(value)


def _require_anchor(
    samples: dict[str, GoldenSample],
    doc_id: Any,
    quote: Any,
    label: str,
) -> None:
    if not isinstance(doc_id, str) or doc_id not in samples:
        raise ValueError(f"关系 gold {label} 引用了未知 doc_id：{doc_id!r}")
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError(f"关系 gold {label} 缺少原文锚点 quote")
    markdown = samples[doc_id].markdown
    if _normalized_anchor(quote) not in _normalized_anchor(markdown):
        raise ValueError(f"关系 gold {label} 的 quote 未在 {doc_id} 原文命中")


def _build_bundle_documents(
    bundle: GoldenBundle,
    samples: dict[str, GoldenSample],
) -> list[Any]:
    """由冻结原文锚点构造合并输入；不把这些锚点冒充为自动抽取结果。"""
    from src.extraction.multidoc import BundleDocument, ClauseEntry

    clauses: dict[str, list[ClauseEntry]] = {doc_id: [] for doc_id in samples}

    def add(doc_id: str, key: Any, value: Any, ref: Any, quote: Any, label: str) -> None:
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"关系 gold {label} 缺少 clause_key")
        clauses[doc_id].append(
            ClauseEntry(
                clause_key=key,
                value=str(value),
                source_doc_id=doc_id,
                clause_ref=str(ref or ""),
                quote=str(quote or ""),
            )
        )

    relations = bundle.relations
    for item in relations["clause_overrides"]:
        if not isinstance(item, dict):
            raise TypeError("clause_overrides 元素必须是对象")
        label = f"clause_overrides[{item.get('clause_key', '?')}]"
        main_id = item.get("main_doc_id")
        addendum_id = item.get("addendum_doc_id")
        _require_anchor(samples, main_id, item.get("main_quote"), label + ".main")
        _require_anchor(
            samples, addendum_id, item.get("addendum_quote"), label + ".addendum"
        )
        if item.get("expected_effective_doc_id") != addendum_id:
            raise ValueError(f"{label} 的 expected_effective_doc_id 必须指向补遗")
        if item.get("expected_effective_quote") != item.get("addendum_quote"):
            raise ValueError(f"{label} 的生效 quote 必须与补遗 quote 一致")
        add(
            main_id, item["clause_key"], item["main_quote"],
            item.get("main_clause_ref"), item["main_quote"], label + ".main",
        )
        add(
            addendum_id, item["clause_key"], item["addendum_quote"],
            item.get("addendum_clause_ref"), item["addendum_quote"],
            label + ".addendum",
        )

    for item in relations["unchanged_controls"]:
        if not isinstance(item, dict):
            raise TypeError("unchanged_controls 元素必须是对象")
        label = f"unchanged_controls[{item.get('clause_key', '?')}]"
        doc_id = item.get("owner_doc_id")
        _require_anchor(samples, doc_id, item.get("effective_quote"), label)
        value = item.get("effective_value")
        if not isinstance(value, str) or _normalized_anchor(value) not in _normalized_anchor(
            item["effective_quote"]
        ):
            raise ValueError(f"{label} 的 effective_value 必须是 effective_quote 的子串")
        add(
            doc_id, item["clause_key"], value, item.get("clause_ref"),
            item["effective_quote"], label,
        )

    for item in relations["additive_clauses"]:
        if not isinstance(item, dict):
            raise TypeError("additive_clauses 元素必须是对象")
        label = f"additive_clauses[{item.get('clause_key', '?')}]"
        doc_id = item.get("doc_id")
        _require_anchor(samples, doc_id, item.get("quote"), label)
        add(
            doc_id, item.get("clause_key"), item["quote"], item.get("clause_ref"),
            item["quote"], label,
        )

    manifest_roles = {
        str(entry["doc_id"]): str(entry["bundle_role"])
        for entry in bundle.manifest["documents"]
    }
    for item in relations["independent_facts"]:
        if not isinstance(item, dict):
            raise TypeError("independent_facts 元素必须是对象")
        label = f"independent_facts[{item.get('fact_key', '?')}]"
        doc_id = item.get("doc_id")
        _require_anchor(samples, doc_id, item.get("quote"), label)
        if item.get("source_role") != manifest_roles.get(doc_id):
            raise ValueError(f"{label} 的 source_role 与 manifest 不一致")
        add(doc_id, item.get("fact_key"), item["quote"], "", item["quote"], label)

    return [
        BundleDocument(
            doc_id=str(entry["doc_id"]),
            bundle_role=str(entry["bundle_role"]),
            version_index=int(entry["version_index"]),
            clauses=tuple(clauses[str(entry["doc_id"])]),
        )
        for entry in bundle.manifest["documents"]
    ]


class _MemoryQueryCollection:
    """只实现 golden 所需的确定性子串 query，并执行 Chroma where 白名单。"""

    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self._chunks = chunks
        self.query_calls = 0
        self.wheres: list[dict[str, Any] | None] = []

    def query(
        self,
        query_texts: list[str],
        n_results: int = 10,
        where: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.query_calls += 1
        self.wheres.append(where)
        allowed: set[str] | None = None
        if where and "doc_id" in where:
            condition = where["doc_id"]
            if not isinstance(condition, dict) or "$in" not in condition:
                raise AssertionError(f"意外的 doc_id where：{where!r}")
            allowed = set(condition["$in"])
        query = _normalized_anchor(query_texts[0])
        hits = []
        for chunk in self._chunks:
            doc_id = str(chunk["metadata"]["doc_id"])
            if allowed is not None and doc_id not in allowed:
                continue
            if query and query in _normalized_anchor(chunk["text"]):
                hits.append(chunk)
        hits = hits[:n_results]
        return {
            "ids": [[chunk["id"] for chunk in hits]],
            "documents": [[chunk["text"] for chunk in hits]],
            "metadatas": [[chunk["metadata"] for chunk in hits]],
            "distances": [[0.0 for _ in hits]],
        }


class _MemoryChromaClient:
    def __init__(self, collection: _MemoryQueryCollection) -> None:
        self._collection = collection

    def get_collection(self, _name: str, embedding_function: Any = None) -> Any:
        return self._collection


def _project_retrieval(
    bundle: GoldenBundle,
    samples: dict[str, GoldenSample],
) -> tuple[dict[str, Any], list[str]]:
    """用真实 ChromaRetriever + 内存 collection 验证项目作用域与来源归属。"""
    from src.vectorstore.retrieval import ChromaRetriever

    doc_ids = [str(entry["doc_id"]) for entry in bundle.manifest["documents"]]
    chunks = [
        {
            "id": f"{doc_id}:full-markdown",
            "text": samples[doc_id].markdown,
            "metadata": {"doc_id": doc_id},
        }
        for doc_id in doc_ids
    ]
    collection = _MemoryQueryCollection(chunks)
    client = _MemoryChromaClient(collection)
    retriever = ChromaRetriever(
        "golden-multidoc", doc_ids=doc_ids, client=client
    )
    if retriever.degraded:
        raise RuntimeError("内存 Chroma collection 初始化意外降级")

    fact_doc_ids: dict[str, list[str]] = {}
    for item in bundle.relations["independent_facts"]:
        fact_key = str(item["fact_key"])
        hits = retriever.search(str(item["quote"]), limit=10)
        fact_doc_ids[fact_key] = sorted(
            {
                str(hit.get("metadata", {}).get("doc_id", ""))
                for hit in hits
                if hit.get("metadata", {}).get("doc_id")
            }
        )

    calls_before_empty = collection.query_calls
    empty_retriever = ChromaRetriever(
        "golden-multidoc", doc_ids=[], client=client
    )
    empty_hits = empty_retriever.search("空作用域不得查询", limit=10)
    empty_short_circuit = (
        empty_hits == [] and collection.query_calls == calls_before_empty
    )
    report = {
        "fact_doc_ids": fact_doc_ids,
        "empty_scope_short_circuit": empty_short_circuit,
        "query_count": collection.query_calls,
    }

    expected_fact_docs = {
        str(item["fact_key"]): [str(item["doc_id"])]
        for item in bundle.relations["independent_facts"]
    }
    diffs = _diff(
        "multidoc.retrieval.fact_doc_ids", fact_doc_ids, expected_fact_docs
    )
    if not empty_short_circuit:
        diffs.append("multidoc.retrieval.empty_scope: 空作用域未短路或仍查询 collection")
    return report, diffs


def _combine_document_metrics(
    name: str, document_metrics: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """把同一 bundle 的四份文档作为一个顶层样本汇总字段指标。"""
    metrics = list(document_metrics.values())
    tp = sum(item["counts"]["tp"] for item in metrics)
    fp = sum(item["counts"]["fp"] for item in metrics)
    fn = sum(item["counts"]["fn"] for item in metrics)

    def ratio(numerator: int, denominator: int) -> float | None:
        return None if denominator == 0 else numerator / denominator

    evidence = sum(item["grounding"]["evidence_units"] for item in metrics)
    ungrounded = sum(item["grounding"]["ungrounded"] for item in metrics)
    return {
        "name": name,
        "counts": {"tp": tp, "fp": fp, "fn": fn},
        "precision": ratio(tp, tp + fp),
        "recall": ratio(tp, tp + fn),
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
        "issues": [
            issue
            for item in metrics
            for issue in item.get("issues", [])
        ],
        "grounding": {
            "evidence_units": evidence,
            "ungrounded": ungrounded,
            "ungrounded_rate": ratio(ungrounded, evidence),
            "ungrounded_fields": [
                f"{doc_id}:{field}"
                for doc_id, item in document_metrics.items()
                for field in item["grounding"].get("ungrounded_fields", [])
            ],
            "empty_quote_units": sum(
                item["grounding"].get("empty_quote_units", 0) for item in metrics
            ),
        },
        "documents": document_metrics,
    }


def _run_bundle_sample(
    bundle: GoldenBundle,
    work_dir: Path,
    *,
    caller: Any | None,
    caller_factory: Callable[[GoldenSample], Any] | None,
) -> EvalResult:
    from src.bid_writer.conflict_resolution import resolve_conflicts
    from src.bid_writer.facts import (
        FACT_PROJECT_NAME,
        FACT_TENDER_NO,
        SourcedTender,
        build_project_fact_ledger,
    )
    from src.extraction.multidoc import build_effective_view

    samples = {doc.meta["doc_id"]: doc for doc in bundle.documents}
    actual_documents: dict[str, Any] = {}
    document_metrics: dict[str, dict[str, Any]] = {}
    raw_models: list[str] = []
    diffs: list[str] = []

    for doc in bundle.documents:
        doc_id = str(doc.meta["doc_id"])
        doc_caller = caller_factory(doc) if caller_factory is not None else caller
        try:
            actual, raw_doc, metrics, doc_diffs = _execute_document(
                doc, work_dir / "documents", doc_caller
            )
        except KeyError as exc:
            raise KeyError(
                f"Golden bundle 文档 {doc.name}（{doc_id}）夹具缺失或耗尽：{exc}"
            ) from exc
        actual_documents[doc_id] = actual
        document_metrics[doc_id] = metrics
        # 为差异补上 doc_id 前缀；_execute_document 的既有单文档路径保持原样。
        diffs.extend(f"documents.{doc_id}.{item}" for item in doc_diffs)
        model = (raw_doc.get("extraction_meta") or {}).get("model", "")
        if model:
            raw_models.append(str(model))

    bundle_docs = _build_bundle_documents(bundle, samples)
    view = build_effective_view(bundle_docs)
    view_dict = view.to_dict()
    effective_entries = [
        {
            "field": item["field"],
            "value": item["value"],
            "source_doc_id": item["source_doc_id"],
            "basis": item["basis"],
        }
        for item in view_dict["entries"]
    ]
    superseded_entries = [
        {
            "field": item["field"],
            "value": item["value"],
            "source_doc_id": item["source_doc_id"],
            "superseded_by_doc_id": item["superseded_by_doc_id"],
        }
        for item in view_dict["superseded"]
    ]
    diffs.extend(
        _diff(
            "multidoc.effective_view",
            effective_entries,
            bundle.relations["effective_view"],
        )
    )
    diffs.extend(
        _diff(
            "multidoc.superseded_view",
            superseded_entries,
            bundle.relations["superseded_view"],
        )
    )
    diffs.extend(_diff("multidoc.conflicts", view_dict["conflicts"], []))
    diffs.extend(_diff("multidoc.warnings", view_dict["warnings"], []))

    from src.extraction.schema import TenderDocument

    sourced = [
        SourcedTender(
            doc_id=str(entry["doc_id"]),
            bundle_role=str(entry["bundle_role"]),
            version_index=int(entry["version_index"]),
            tender=TenderDocument(**actual_documents[str(entry["doc_id"])]),
        )
        for entry in bundle.manifest["documents"]
    ]
    ledger = build_project_fact_ledger(sourced, view)
    resolution = resolve_conflicts(ledger)
    expectations = bundle.relations["project_fact_expectations"]
    fact_source_ids: dict[str, list[str]] = {}
    for key, fact_type in (
        ("project_name_source_doc_ids", FACT_PROJECT_NAME),
        ("tender_no_source_doc_ids", FACT_TENDER_NO),
    ):
        fact_source_ids[key] = sorted(
            {
                source.doc_id
                for fact in ledger.facts
                if fact.fact_type == fact_type
                for source in fact.sources
            }
        )
        diffs.extend(
            _diff(
                f"multidoc.project_facts.{key}",
                fact_source_ids[key],
                expectations.get(key),
            )
        )
    conflict_types = [conflict.fact_type for conflict in ledger.conflicts]
    diffs.extend(
        _diff(
            "multidoc.project_facts.conflict_count",
            len(ledger.conflicts),
            expectations.get("conflict_count"),
        )
    )
    diffs.extend(
        _diff(
            "multidoc.project_facts.conflict_fact_types",
            conflict_types,
            expectations.get("conflict_fact_types"),
        )
    )
    resolution_entries = []
    for entry in resolution.entries:
        selected = entry.selected
        resolution_entries.append(
            {
                "fact_type": entry.fact_type,
                "decision": entry.decision,
                "reason": entry.reason,
                "selected_value": selected.value if selected else None,
                "selected_unit": selected.unit if selected else None,
                "selected_confidence": selected.confidence if selected else None,
                "candidate_count": len(entry.candidates),
            }
        )
    diffs.extend(
        _diff(
            "multidoc.project_facts.resolution_entry_count",
            len(resolution.entries),
            expectations.get("resolution_entry_count"),
        )
    )
    diffs.extend(
        _diff(
            "multidoc.project_facts.resolution_entries",
            resolution_entries,
            expectations.get("resolution_entries"),
        )
    )

    retrieval, retrieval_diffs = _project_retrieval(bundle, samples)
    diffs.extend(retrieval_diffs)

    actual = {
        "bundle_id": bundle.manifest["bundle_id"],
        "documents": actual_documents,
        "effective_view": effective_entries,
        "superseded_view": superseded_entries,
        "project_fact_ledger": ledger.to_dict(),
        "conflict_resolution": resolution.to_dict(),
        "retrieval": retrieval,
    }
    return EvalResult(
        name=bundle.name,
        passed=not diffs,
        diffs=diffs,
        actual=actual,
        metrics=_combine_document_metrics(bundle.name, document_metrics),
        model=raw_models[0] if raw_models else "",
    )


def run_sample(
    sample: GoldenSample | GoldenBundle,
    work_dir: Path,
    *,
    caller: Any | None = None,
    caller_factory: Callable[[GoldenSample], Any] | None = None,
) -> EvalResult:
    """运行单文档样本或多文档 bundle；caller_factory 按文档构造真实 caller。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(sample, GoldenBundle):
        return _run_bundle_sample(
            sample,
            work_dir,
            caller=caller,
            caller_factory=caller_factory,
        )

    if caller is None and caller_factory is not None:
        caller = caller_factory(sample)
    actual, raw_doc, metrics, diffs = _execute_document(sample, work_dir, caller)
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


def _smoke_check(sample: GoldenSample | GoldenBundle, actual: dict[str, Any]) -> bool:
    """真实模式冒烟判定：单文档/bundle 所有 doc_id 与样本一致。"""
    if isinstance(sample, GoldenBundle):
        documents = actual.get("documents") or {}
        return all(
            (documents.get(str(doc.meta.get("doc_id")) or "") or {}).get("doc_id")
            == doc.meta.get("doc_id")
            for doc in sample.documents
        )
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
                result = run_sample(sample, Path(tmp), caller_factory=factory)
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