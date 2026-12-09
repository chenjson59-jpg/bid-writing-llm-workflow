"""T-104 项目级事实台账接入写作管线：归属解析与降级助手离线测试。

全部用例通过注入 membership_loader/extraction_loader 隔离真实数据库与磁盘，
零网络、零真实模型、零真实库 DDL。
"""
from __future__ import annotations

import pytest

from src.bid_writer import project_facts
from src.bid_writer.facts import (
    FACT_BUDGET,
    FACT_DEPOSIT,
    FactSource,
    build_fact_ledger,
)
from src.errors import BidWriteError
from src.extraction.schema import TenderDocument

DOC_MAIN = "1111111111111111"
DOC_ADD = "2222222222222222"
PROJECT_ID = 1


def make_tender(
    doc_id: str = DOC_MAIN,
    *,
    budget: str = "",
    project_name: str = "示例项目",
    tender_no: str = "",
) -> TenderDocument:
    return TenderDocument(
        doc_id=doc_id,
        doc_type="tender_file",
        project_name=project_name,
        tender_no=tender_no,
        budget_amount=budget,
    )


def _row(doc_id: str, project_id: int, role: str, version: int, row_id: int) -> dict:
    return {
        "id": row_id,
        "project_id": project_id,
        "doc_id": doc_id,
        "bundle_role": role,
        "version_index": version,
        "created_at": None,
    }


def test_db_unavailable_degrades_to_single_doc():
    tender = make_tender(budget="100万元")
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: None
    )

    assert result.reason == project_facts.REASON_DEGRADED_DB
    assert result.ledger.to_dict() == build_fact_ledger(tender).to_dict()
    assert len(result.warnings) == 1
    assert result.warnings[0].startswith(project_facts.FACT_LEDGER_WARNING_PREFIX)
    assert "数据库不可用" in result.warnings[0]


def test_no_membership_is_single_doc_without_warning():
    tender = make_tender(budget="100万元")
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: []
    )

    assert result.reason == project_facts.REASON_SINGLE_NO_MEMBERSHIP
    assert result.warnings == ()
    assert result.ledger.to_dict() == build_fact_ledger(tender).to_dict()


def test_loader_exception_degrades_without_raising():
    def boom(_doc_id):
        raise RuntimeError("connection lost")

    tender = make_tender()
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=boom
    )

    assert result.reason == project_facts.REASON_DEGRADED_DB
    assert len(result.warnings) == 1
    assert result.ledger.to_dict() == build_fact_ledger(tender).to_dict()


def test_multi_membership_degrades_with_sorted_project_ids():
    rows = [
        _row(DOC_MAIN, 2, "main_tender", 0, 1),
        _row(DOC_MAIN, 1, "main_tender", 0, 2),
    ]
    tender = make_tender(budget="100万元")
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: rows
    )

    assert result.reason == project_facts.REASON_DEGRADED_MULTI
    assert result.ledger.to_dict() == build_fact_ledger(tender).to_dict()
    assert len(result.warnings) == 1
    message = result.warnings[0]
    assert message.startswith(project_facts.FACT_LEDGER_WARNING_PREFIX)
    assert "project_id=1、project_id=2" in message

    # 乱序归属行产出完全相同的 warning（确定性）
    shuffled = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: list(reversed(rows))
    )
    assert shuffled.warnings == result.warnings


def test_project_ledger_applies_addendum_supersede():
    main_tender = make_tender(DOC_MAIN, budget="100万元", tender_no="T-001")
    addendum_tender = make_tender(DOC_ADD, budget="200万元", tender_no="T-001")
    rows = [
        _row(DOC_MAIN, PROJECT_ID, "main_tender", 0, 1),
        _row(DOC_ADD, PROJECT_ID, "addendum", 1, 2),
    ]
    loaded: list[str] = []

    def fake_extract(doc_id: str) -> TenderDocument:
        loaded.append(doc_id)
        return addendum_tender

    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN,
        main_tender,
        membership_loader=lambda doc_id: rows,
        extraction_loader=fake_extract,
    )

    assert result.reason == project_facts.REASON_PROJECT
    assert result.warnings == ()
    budget = result.ledger.by_type(FACT_BUDGET)
    assert [(fact.value, fact.unit) for fact in budget] == [("2000000.00", "元")]
    # superseded 旧值被过滤，预算无冲突标记
    assert all(c.fact_type != FACT_BUDGET for c in result.ledger.conflicts)
    source_doc_ids = {s.doc_id for fact in budget for s in fact.sources}
    assert source_doc_ids == {DOC_ADD}
    # 当前文档复用入参 tender，不重复走 extraction_loader
    assert loaded == [DOC_ADD]


def test_same_value_across_docs_dedupes_and_keeps_all_sources():
    # 文本扫描事实（非 basic.*）不参与 superseded 过滤，同值跨源应去重并保留双来源
    main_tender = TenderDocument(
        doc_id=DOC_MAIN,
        doc_type="tender_file",
        project_name="示例项目",
        contract_highlights=["投标保证金：5万元，须从基本账户转出。"],
    )
    addendum_tender = TenderDocument(
        doc_id=DOC_ADD,
        doc_type="tender_file",
        project_name="示例项目",
        contract_highlights=["投标保证金：5万元，须从基本账户转出。"],
    )
    rows = [
        _row(DOC_MAIN, PROJECT_ID, "main_tender", 0, 1),
        _row(DOC_ADD, PROJECT_ID, "addendum", 1, 2),
    ]
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN,
        main_tender,
        membership_loader=lambda doc_id: rows,
        extraction_loader=lambda doc_id: addendum_tender,
    )

    deposits = result.ledger.by_type(FACT_DEPOSIT)
    assert len(deposits) == 1
    assert {s.doc_id for s in deposits[0].sources} == {DOC_MAIN, DOC_ADD}


def test_missing_sibling_extraction_degrades_to_single_doc():
    main_tender = make_tender(DOC_MAIN, budget="100万元")
    rows = [
        _row(DOC_MAIN, PROJECT_ID, "main_tender", 0, 1),
        _row(DOC_ADD, PROJECT_ID, "addendum", 1, 2),
    ]

    def fake_extract(doc_id: str) -> TenderDocument:
        raise BidWriteError(f"文档没有结构化抽取结果：{doc_id}")

    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN,
        main_tender,
        membership_loader=lambda doc_id: rows,
        extraction_loader=fake_extract,
    )

    assert result.reason == project_facts.REASON_DEGRADED_MISSING
    assert result.ledger.to_dict() == build_fact_ledger(main_tender).to_dict()
    assert len(result.warnings) == 1
    assert DOC_ADD in result.warnings[0]
    assert result.warnings[0].startswith(project_facts.FACT_LEDGER_WARNING_PREFIX)


def test_single_member_project_uses_project_path_with_sources():
    tender = make_tender(DOC_MAIN, budget="100万元")
    rows = [_row(DOC_MAIN, PROJECT_ID, "main_tender", 0, 1)]
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN,
        tender,
        membership_loader=lambda doc_id: rows,
        extraction_loader=lambda doc_id: pytest.fail("单文档项目不应再加载抽取"),
    )

    assert result.reason == project_facts.REASON_PROJECT
    budget = result.ledger.by_type(FACT_BUDGET)
    assert [(fact.value, fact.unit) for fact in budget] == [("1000000.00", "元")]
    assert budget[0].sources == (
        FactSource(DOC_MAIN, "main_tender", "basic.budget_amount"),
    )


def test_same_inputs_produce_identical_serialization():
    tender = make_tender(DOC_MAIN, budget="100万元")
    rows = [_row(DOC_MAIN, PROJECT_ID, "main_tender", 0, 1)]
    first = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: rows
    )
    second = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: rows
    )
    assert first.ledger.to_dict() == second.ledger.to_dict()


def test_warnings_are_tuple_with_unified_prefix():
    tender = make_tender()
    result = project_facts.resolve_project_fact_ledger(
        DOC_MAIN, tender, membership_loader=lambda doc_id: None
    )
    assert isinstance(result.warnings, tuple)
    assert all(
        w.startswith(project_facts.FACT_LEDGER_WARNING_PREFIX) for w in result.warnings
    )
