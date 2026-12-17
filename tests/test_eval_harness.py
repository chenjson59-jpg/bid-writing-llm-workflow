"""T-020 eval harness 机械正确性测试：用内联迷你样本，不依赖 eval/ 数据集与网络。"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from eval.harness.loader import (
    GoldenCaller,
    load_all,
    load_bundle,
    load_sample,
    markdown_to_parsed_doc,
)
from eval.harness.runner import project_document, run_sample

MARKDOWN = """# 第一章 投标邀请

项目名称：测试采购项目。
采购编号：TEST-2026-001。

# 第二章 评标办法

价格因素为 30 分，技术因素为 20 分。
"""

META = {
    "doc_id": "evaltest00000001",
    "doc_type": "tender_file",
    "parser": "local",
    "source_name": "golden_test.pdf",
    "scenario": "内联迷你样本",
}


def _fixture(content: dict) -> dict:
    return {
        "content": json.dumps(content, ensure_ascii=False),
        "finish_reason": "stop",
        "json_mode_used": True,
    }


def test_markdown_to_parsed_doc_splits_chapters():
    doc = markdown_to_parsed_doc(MARKDOWN, META)
    assert doc.doc_id == "evaltest00000001"
    assert [e.title for e in doc.toc] == ["第一章 投标邀请", "第二章 评标办法"]
    assert len(doc.sections) == 2
    assert "TEST-2026-001" in doc.sections[0].text
    assert all(e.level == 1 for e in doc.toc)
    # markdown 全文保留，供溯源核对使用
    assert "价格因素为 30 分" in doc.markdown


def test_golden_caller_consumes_queue_and_supports_retry():
    fixtures = {
        "第一章 投标邀请": [
            _fixture({"basic": {}}),  # 空结果会触发 _extract_unit 重试一次
            _fixture({"basic": {"project_name": "测试采购项目"}}),
        ],
    }
    caller = GoldenCaller(fixtures)
    messages = [{"role": "user", "content": "章节：第一章 投标邀请\n本章重点提取：基础信息。"}]
    first = caller.generate(messages, json_mode=True)
    second = caller.generate(messages, json_mode=True)
    assert json.loads(first["content"]) == {"basic": {}}
    assert "测试采购项目" in second["content"]
    # 队列耗尽后再次调用应显式报错，而不是静默返回空
    with pytest.raises(KeyError, match="第一章 投标邀请"):
        caller.generate(messages, json_mode=True)


def test_golden_caller_unknown_title_raises():
    caller = GoldenCaller({"第一章 投标邀请": [_fixture({"basic": {}})]})
    messages = [{"role": "user", "content": "章节：第九章 不存在\n正文"}]
    with pytest.raises(KeyError, match="第九章 不存在"):
        caller.generate(messages, json_mode=True)


def test_project_document_drops_volatile_meta():
    projected = project_document(
        {
            "doc_id": "x",
            "project_name": "项目",
            "extraction_meta": {
                "model": "deepseek",
                "prompt_version": "v13",
                "calls": 2,
                "cache_hit": False,
                "elapsed_seconds": 1.23,
                "content_sha256": "abc",
                "ungrounded_fields": [],
                "warnings": [],
                "json_mode_used": True,
            },
        }
    )
    meta = projected["extraction_meta"]
    assert "elapsed_seconds" not in meta
    assert "cache_hit" not in meta
    assert "model" not in meta
    assert "content_sha256" not in meta
    assert meta["calls"] == 2
    assert meta["prompt_version"] == "v13"


def _write_sample(root: Path) -> Path:
    sample_dir = root / "mini"
    sample_dir.mkdir()
    (sample_dir / "meta.json").write_text(json.dumps(META, ensure_ascii=False), encoding="utf-8")
    (sample_dir / "tender.md").write_text(MARKDOWN, encoding="utf-8")
    fixtures = {
        "第一章 投标邀请": [
            _fixture({"basic": {}}),
            _fixture(
                {
                    "basic": {
                        "project_name": "测试采购项目",
                        "tender_no": "TEST-2026-001",
                    }
                }
            ),
        ],
        "第二章 评标办法": [
            _fixture(
                {
                    "evaluation": {
                        "factors": [
                            {"category": "报价", "name": "价格因素", "score": "30分",
                             "source_quote": "价格因素为 30 分"},
                            {"category": "技术", "name": "技术因素", "score": 20,
                             "source_quote": "技术因素为 20 分"},
                        ]
                    }
                }
            )
        ],
    }
    (sample_dir / "llm_fixtures.json").write_text(
        json.dumps(fixtures, ensure_ascii=False), encoding="utf-8"
    )
    return sample_dir


def test_run_sample_matches_expected(tmp_path):
    sample_dir = _write_sample(tmp_path)
    expected = {
        "doc_id": "evaltest00000001",
        "doc_type": "tender_file",
        "project_name": "测试采购项目",
        "tender_no": "TEST-2026-001",
        "budget_amount": "",
        "bid_deadline": "",
        "bid_open_place": "",
        "evaluation_factors": [
            {"category": "报价", "name": "价格因素", "score": 30.0,
             "source_quote": "价格因素为 30 分"},
            {"category": "技术", "name": "技术因素", "score": 20.0,
             "source_quote": "技术因素为 20 分"},
        ],
        "preliminary_review": [],
        "score_table": [],
        "qualifications": [],
        "bid_format_items": [],
        "contract_highlights": [],
        "technical_requirements": [],
        "service_requirements": [],
        "extraction_meta": {
            "prompt_version": "v13",
            "parser": "local",
            "calls": 3,
            "json_mode_used": True,
            "ungrounded_fields": [],
            "warnings": [],
        },
    }
    (sample_dir / "expected_extraction.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    result = run_sample(load_sample(sample_dir), tmp_path / "work")
    assert result.passed is True, result.diffs


def test_run_sample_reports_mismatch(tmp_path):
    sample_dir = _write_sample(tmp_path)
    wrong = {
        "doc_id": "evaltest00000001",
        "doc_type": "tender_file",
        "project_name": "错误的项目名",
        "extraction_meta": {"calls": 99},
    }
    (sample_dir / "expected_extraction.json").write_text(
        json.dumps(wrong, ensure_ascii=False), encoding="utf-8"
    )
    result = run_sample(load_sample(sample_dir), tmp_path / "work")
    assert result.passed is False
    assert any("project_name" in d for d in result.diffs)


# ---------------------------------------------------------------------------
# T-110：多文档 bundle 契约（内联合成样本，不读取 real/08）
# ---------------------------------------------------------------------------

_BUNDLE_FILES = (
    "meta.json",
    "tender.md",
    "llm_fixtures.json",
    "expected_extraction.json",
)


def _matching_expected() -> dict:
    return {
        "doc_id": "evaltest00000001",
        "doc_type": "tender_file",
        "project_name": "测试采购项目",
        "tender_no": "TEST-2026-001",
        "budget_amount": "",
        "bid_deadline": "",
        "bid_open_place": "",
        "evaluation_factors": [
            {
                "category": "报价",
                "name": "价格因素",
                "score": 30.0,
                "source_quote": "价格因素为 30 分",
            },
            {
                "category": "技术",
                "name": "技术因素",
                "score": 20.0,
                "source_quote": "技术因素为 20 分",
            },
        ],
        "preliminary_review": [],
        "score_table": [],
        "qualifications": [],
        "bid_format_items": [],
        "contract_highlights": [],
        "technical_requirements": [],
        "service_requirements": [],
        "extraction_meta": {
            "prompt_version": "v13",
            "parser": "local",
            "calls": 3,
            "json_mode_used": True,
            "ungrounded_fields": [],
            "warnings": [],
        },
    }


def _write_bundle(tmp_path: Path, *, relations: dict | None = None) -> Path:
    source_root = tmp_path / "source"
    source_root.mkdir()
    single = _write_sample(source_root)
    (single / "expected_extraction.json").write_text(
        json.dumps(_matching_expected(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    root = tmp_path / "datasets" / "04_bundle"
    doc_dir = root / "documents" / "01_main"
    doc_dir.mkdir(parents=True)
    for name in _BUNDLE_FILES:
        shutil.copy2(single / name, doc_dir / name)
    doc_meta_path = doc_dir / "meta.json"
    doc_meta = json.loads(doc_meta_path.read_text(encoding="utf-8"))
    doc_meta.update(
        {
            "bundle_id": "bundle-test-01",
            "bundle_role": "main_tender",
            "version_index": 0,
            "synthetic": True,
        }
    )
    doc_meta_path.write_text(json.dumps(doc_meta, ensure_ascii=False), encoding="utf-8")
    (root / "provenance.md").write_text(
        "合成测试数据，非真实采购项目。", encoding="utf-8"
    )

    if relations is None:
        relations = {
            "kind": "multidoc_relations_gold",
            "schema_version": "golden/v1",
            "status": "frozen",
            "consumed_by_inrepo_code": True,
            "bundle_id": "bundle-test-01",
            "clause_overrides": [],
            "unchanged_controls": [],
            "additive_clauses": [],
            "independent_facts": [],
            "effective_view": [],
            "superseded_view": [],
            "project_fact_expectations": {
                "project_name_source_doc_ids": ["evaltest00000001"],
                "tender_no_source_doc_ids": ["evaltest00000001"],
                "conflict_count": 0,
                "conflict_fact_types": [],
                "resolution_entry_count": 0,
                "resolution_entries": [],
            },
        }
    (root / "gold").mkdir()
    (root / "gold" / "expected_multidoc_relations.json").write_text(
        json.dumps(relations, ensure_ascii=False), encoding="utf-8"
    )

    hashes = {
        name: hashlib.sha256((doc_dir / name).read_bytes()).hexdigest()
        for name in _BUNDLE_FILES
    }
    manifest = {
        "kind": "multidoc_bundle_manifest",
        "schema_version": "golden/v1",
        "status": "frozen",
        "consumed_by_inrepo_code": True,
        "bundle_id": "bundle-test-01",
        "synthetic": True,
        "documents": [
            {
                "dir": "documents/01_main",
                "bundle_role": "main_tender",
                "version_index": 0,
                "doc_id": "evaltest00000001",
                "files": list(_BUNDLE_FILES),
                "sha256": hashes,
            }
        ],
        "relations_gold": "gold/expected_multidoc_relations.json",
    }
    (root / "bundle.manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return root


def test_load_all_discovers_bundle_as_one_sample(tmp_path):
    root = _write_bundle(tmp_path)
    datasets = root.parent
    samples = load_all(datasets)

    assert [sample.name for sample in samples] == ["04_bundle"]
    bundle = samples[0]
    assert bundle.root == root
    assert len(bundle.documents) == 1
    assert bundle.documents[0].meta["doc_id"] == "evaltest00000001"
    assert bundle.relations["schema_version"] == "golden/v1"


def test_run_bundle_matches_each_document_and_relation_contract(tmp_path):
    root = _write_bundle(tmp_path)
    result = run_sample(load_bundle(root), tmp_path / "work")

    assert result.passed is True, result.diffs
    assert list(result.actual["documents"]) == ["evaltest00000001"]
    assert result.actual["effective_view"] == []
    assert result.actual["superseded_view"] == []
    assert result.actual["project_fact_ledger"]["conflicts"] == []
    assert result.actual["conflict_resolution"]["entries"] == []
    assert result.actual["retrieval"]["fact_doc_ids"] == {}
    assert result.actual["retrieval"]["empty_scope_short_circuit"] is True
    assert result.metrics["counts"]["tp"] > 0
    assert result.metrics["documents"]["evaltest00000001"]["counts"]["tp"] > 0


def test_load_bundle_missing_manifest_raises_clear_error(tmp_path):
    root = _write_bundle(tmp_path)
    (root / "bundle.manifest.json").unlink()

    with pytest.raises(ValueError, match="bundle.manifest.json"):
        load_bundle(root)


def test_load_bundle_bad_manifest_json_raises_clear_error(tmp_path):
    root = _write_bundle(tmp_path)
    (root / "bundle.manifest.json").write_text("{", encoding="utf-8")

    with pytest.raises(ValueError, match="bundle.manifest.json.*JSON|加载失败"):
        load_bundle(root)


def test_load_bundle_missing_tender_raises_clear_error(tmp_path):
    root = _write_bundle(tmp_path)
    (root / "documents" / "01_main" / "tender.md").unlink()

    with pytest.raises(ValueError, match="tender.md"):
        load_bundle(root)


def test_load_bundle_bad_relations_json_raises_clear_error(tmp_path):
    root = _write_bundle(tmp_path)
    (root / "gold" / "expected_multidoc_relations.json").write_text(
        "not-json", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="expected_multidoc_relations.json"):
        load_bundle(root)


def test_load_bundle_rejects_path_traversal(tmp_path):
    root = _write_bundle(tmp_path)
    manifest_path = root / "bundle.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["documents"][0]["dir"] = "../outside"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="路径|绝对|\\.\\."):
        load_bundle(root)


def test_bundle_fixture_exhaustion_names_document_and_chapter(tmp_path):
    root = _write_bundle(tmp_path)
    fixture_path = root / "documents" / "01_main" / "llm_fixtures.json"
    fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))
    fixtures.pop("第二章 评标办法")
    fixture_path.write_text(json.dumps(fixtures, ensure_ascii=False), encoding="utf-8")
    manifest_path = root / "bundle.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["documents"][0]["sha256"]["llm_fixtures.json"] = hashlib.sha256(
        fixture_path.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(KeyError, match="01_main|第二章 评标办法"):
        run_sample(load_bundle(root), tmp_path / "work")
