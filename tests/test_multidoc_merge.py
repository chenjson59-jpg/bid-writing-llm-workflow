"""补遗条款版本优先级合并的确定性纯函数测试（T-101）。

夹具全部内联，镜像 T-095 关系 oracle 的四类关系结构
（override/additive/untouched_control/independent），不读取 gitignored 的
eval/datasets/real 数据；全离线、无模型、无 IO、无网络。
"""
from __future__ import annotations

import inspect
import json
import sys

import pytest

from src.extraction.multidoc import (
    BASIS_ADDITIVE,
    BASIS_CONFLICT,
    BASIS_INDEPENDENT,
    BASIS_OVERRIDE,
    BASIS_UNTOUCHED,
    ROLE_ADDENDUM,
    ROLE_BOQ,
    ROLE_DRAWINGS,
    ROLE_MAIN,
    BundleDocument,
    ClauseEntry,
    EffectiveView,
    build_effective_view,
    clauses_from_tender_document,
)
from src.extraction.schema import TenderDocument


def _entry(key, value, doc_id, clause_ref="", quote=""):
    """构造条款条目。"""
    return ClauseEntry(
        clause_key=key,
        value=value,
        source_doc_id=doc_id,
        clause_ref=clause_ref,
        quote=quote,
    )


def _doc(doc_id, role, version, entries):
    """构造 bundle 文档。"""
    return BundleDocument(
        doc_id=doc_id,
        bundle_role=role,
        version_index=version,
        clauses=entries,
    )


def _basis_map(view):
    return {e.field: e for e in view.entries}


# ---- 退化与空输入 ----

def test_empty_input_returns_empty_view_without_raising():
    view = build_effective_view([])

    assert isinstance(view, EffectiveView)
    assert view.is_empty
    assert view.entries == ()
    assert view.superseded == ()
    assert view.conflicts == ()
    assert view.warnings == ()
    # 空视图也必须可 JSON 序列化，供未来项目级产物落盘
    json.dumps(view.to_dict(), ensure_ascii=False)


def test_single_main_document_degrades_to_untouched_control():
    doc = _doc(
        "doc-main",
        ROLE_MAIN,
        0,
        [_entry("bid_validity_days", "90 日历天", "doc-main", "第二章第2.4条")],
    )

    view = build_effective_view([doc])

    assert len(view.entries) == 1
    entry = view.entries[0]
    assert entry.field == "bid_validity_days"
    assert entry.value == "90 日历天"
    assert entry.source_doc_id == "doc-main"
    assert entry.basis == BASIS_UNTOUCHED
    assert entry.clause_ref == "第二章第2.4条"
    assert view.superseded == ()
    assert view.conflicts == ()
    assert view.warnings == ()


# ---- 四类关系：override / additive / untouched / independent ----

def test_addendum_override_points_to_addendum_and_marks_main_superseded():
    main = _doc(
        "doc-main",
        ROLE_MAIN,
        0,
        [_entry("bid_deadline", "2026-12-20 09:30", "doc-main", "第二章第2.6条")],
    )
    addendum = _doc(
        "doc-add-1",
        ROLE_ADDENDUM,
        1,
        [_entry("bid_deadline", "2026-12-27 09:30", "doc-add-1", "第二章修改条款一")],
    )

    view = build_effective_view([main, addendum])

    # 生效值唯一且指向补遗，主文件旧值不得留在生效视图
    assert len(view.entries) == 1
    effective = view.entries[0]
    assert effective.field == "bid_deadline"
    assert effective.value == "2026-12-27 09:30"
    assert effective.source_doc_id == "doc-add-1"
    assert effective.basis == BASIS_OVERRIDE

    assert len(view.superseded) == 1
    superseded = view.superseded[0]
    assert superseded.field == "bid_deadline"
    assert superseded.value == "2026-12-20 09:30"
    assert superseded.source_doc_id == "doc-main"
    assert superseded.superseded_by_doc_id == "doc-add-1"
    assert view.conflicts == ()


def test_additive_clause_merges_without_override_event():
    main = _doc(
        "doc-main", ROLE_MAIN, 0, [_entry("bid_validity_days", "90 日历天", "doc-main")]
    )
    addendum = _doc(
        "doc-add-1",
        ROLE_ADDENDUM,
        1,
        [_entry("ebidding_drill", "2026-12-22 在线演练", "doc-add-1", "新增第2.9条")],
    )

    view = build_effective_view([main, addendum])

    entries = _basis_map(view)
    assert entries["ebidding_drill"].basis == BASIS_ADDITIVE
    assert entries["ebidding_drill"].source_doc_id == "doc-add-1"
    # 新增条款不产生覆盖事件
    assert view.superseded == ()
    assert entries["bid_validity_days"].basis == BASIS_UNTOUCHED


def test_unchanged_controls_keep_main_value_when_addendum_silent():
    main = _doc(
        "doc-main",
        ROLE_MAIN,
        0,
        [
            _entry("bid_deadline", "2026-12-20 09:30", "doc-main"),
            _entry("bid_validity_days", "90 日历天", "doc-main"),
            _entry("construction_period", "180 日历天", "doc-main"),
        ],
    )
    addendum = _doc(
        "doc-add-1", ROLE_ADDENDUM, 1, [_entry("bid_deadline", "2026-12-27 09:30", "doc-add-1")]
    )

    view = build_effective_view([main, addendum])

    entries = _basis_map(view)
    assert entries["bid_validity_days"].basis == BASIS_UNTOUCHED
    assert entries["bid_validity_days"].value == "90 日历天"
    assert entries["bid_validity_days"].source_doc_id == "doc-main"
    assert entries["construction_period"].basis == BASIS_UNTOUCHED
    assert entries["construction_period"].source_doc_id == "doc-main"
    assert entries["bid_deadline"].basis == BASIS_OVERRIDE


def test_independent_facts_are_only_resolvable_from_owner_document():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("bid_deadline", "v0", "doc-main")])
    boq = _doc(
        "doc-boq",
        ROLE_BOQ,
        0,
        [_entry("boq:030101001001:line", "场地平整 4200 m3", "doc-boq")],
    )
    drawings = _doc(
        "doc-draw",
        ROLE_DRAWINGS,
        0,
        [_entry("drawing:pressure", "最不利点自由水压 0.28 MPa", "doc-draw")],
    )

    view = build_effective_view([main, boq, drawings])

    independent = {e.field: e for e in view.entries if e.basis == BASIS_INDEPENDENT}
    assert set(independent) == {"boq:030101001001:line", "drawing:pressure"}
    assert independent["boq:030101001001:line"].source_doc_id == "doc-boq"
    assert independent["drawing:pressure"].source_doc_id == "doc-draw"


# ---- 多补遗版本序 ----

def test_multiple_addenda_apply_by_version_index_regardless_of_input_order():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("bid_deadline", "v0", "doc-main")])
    add_v1 = _doc("doc-add-1", ROLE_ADDENDUM, 1, [_entry("bid_deadline", "v1", "doc-add-1")])
    add_v2 = _doc("doc-add-2", ROLE_ADDENDUM, 2, [_entry("bid_deadline", "v2", "doc-add-2")])

    # 故意乱序传入：高版本补遗排在最前
    view_shuffled = build_effective_view([add_v2, main, add_v1])
    view_ordered = build_effective_view([main, add_v1, add_v2])

    for view in (view_shuffled, view_ordered):
        assert len(view.entries) == 1
        assert view.entries[0].value == "v2"
        assert view.entries[0].source_doc_id == "doc-add-2"
        assert view.entries[0].basis == BASIS_OVERRIDE
        # 主文件值与一号补遗值都必须留痕为 superseded
        chain = {(s.source_doc_id, s.value, s.superseded_by_doc_id) for s in view.superseded}
        assert chain == {
            ("doc-main", "v0", "doc-add-1"),
            ("doc-add-1", "v1", "doc-add-2"),
        }

    # 合并结果与输入顺序无关（确定性）
    assert view_shuffled.to_dict() == view_ordered.to_dict()


# ---- 冲突：不猜解、全候选保留、显式 conflict ----

def test_same_version_addenda_conflict_keeps_all_candidates():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("bid_bond", "80 万元", "doc-main")])
    add_a = _doc("doc-add-a", ROLE_ADDENDUM, 1, [_entry("bid_bond", "50 万元", "doc-add-a")])
    add_b = _doc("doc-add-b", ROLE_ADDENDUM, 1, [_entry("bid_bond", "60 万元", "doc-add-b")])

    view = build_effective_view([main, add_a, add_b])

    # 冲突键不得静默择一生效
    assert "bid_bond" not in {e.field for e in view.entries}
    assert len(view.conflicts) == 1
    conflict = view.conflicts[0]
    assert conflict.field == "bid_bond"
    candidates = {(c.source_doc_id, c.value) for c in conflict.candidates}
    assert candidates == {
        ("doc-main", "80 万元"),
        ("doc-add-a", "50 万元"),
        ("doc-add-b", "60 万元"),
    }
    assert conflict.reason
    assert view.warnings


def test_duplicate_distinct_values_within_one_document_conflict():
    doc = _doc(
        "doc-main",
        ROLE_MAIN,
        0,
        [
            _entry("bid_deadline", "2026-12-20", "doc-main"),
            _entry("bid_deadline", "2026-12-28", "doc-main"),
        ],
    )

    view = build_effective_view([doc])

    assert view.entries == ()
    assert len(view.conflicts) == 1
    assert len(view.conflicts[0].candidates) == 2
    assert view.warnings


def test_same_value_duplicate_is_idempotent_without_conflict():
    doc = _doc(
        "doc-main",
        ROLE_MAIN,
        0,
        [
            _entry("bid_deadline", "2026-12-20", "doc-main", "ref-a"),
            _entry("bid_deadline", "2026-12-20", "doc-main", "ref-b"),
        ],
    )

    view = build_effective_view([doc])

    assert len(view.entries) == 1
    assert view.entries[0].basis == BASIS_UNTOUCHED
    assert view.conflicts == ()


def test_conflict_blocks_later_addendum_from_silently_reviving_field():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("bid_bond", "80 万元", "doc-main")])
    add_a = _doc("doc-add-a", ROLE_ADDENDUM, 1, [_entry("bid_bond", "50 万元", "doc-add-a")])
    add_b = _doc("doc-add-b", ROLE_ADDENDUM, 1, [_entry("bid_bond", "60 万元", "doc-add-b")])
    add_c = _doc("doc-add-c", ROLE_ADDENDUM, 2, [_entry("bid_bond", "70 万元", "doc-add-c")])

    view = build_effective_view([main, add_a, add_b, add_c])

    assert "bid_bond" not in {e.field for e in view.entries}
    candidate_docs = {c.source_doc_id for c in view.conflicts[0].candidates}
    # 后续补遗候选只能并入冲突，不得自动复活为生效值
    assert candidate_docs == {"doc-main", "doc-add-a", "doc-add-b", "doc-add-c"}


def test_independent_key_collision_with_distinct_value_conflicts():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("shared_key", "主文件值", "doc-main")])
    boq = _doc("doc-boq", ROLE_BOQ, 0, [_entry("shared_key", "清单值", "doc-boq")])

    view = build_effective_view([main, boq])

    assert "shared_key" not in {e.field for e in view.entries}
    assert len(view.conflicts) == 1
    assert {c.source_doc_id for c in view.conflicts[0].candidates} == {
        "doc-main",
        "doc-boq",
    }


def test_independent_key_collision_with_same_value_warns_but_keeps_effective():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("shared_key", "同一文本", "doc-main")])
    boq = _doc("doc-boq", ROLE_BOQ, 0, [_entry("shared_key", "同一文本", "doc-boq")])

    view = build_effective_view([main, boq])

    assert len(view.entries) == 1
    assert view.entries[0].source_doc_id == "doc-main"
    assert view.conflicts == ()
    assert view.warnings


# ---- 同一性约束：合并键只能是 clause_key，禁止值/假名匹配 ----

def test_merge_uses_clause_key_not_value_or_desensitized_alias():
    # 镜像 T-095 bid_bond 场景：同 clause_key 跨文档值不同 → 覆盖；
    # 不同 clause_key 即使值完全相同也不得合并
    main = _doc(
        "doc-main",
        ROLE_MAIN,
        0,
        [
            _entry("bid_bond", "【金额B】万元", "doc-main"),
            _entry("other_key", "完全相同的值", "doc-main"),
        ],
    )
    addendum = _doc(
        "doc-add-1",
        ROLE_ADDENDUM,
        1,
        [
            _entry("bid_bond", "【金额B】万元（实际原值不同）", "doc-add-1"),
            _entry("new_key", "完全相同的值", "doc-add-1"),
        ],
    )

    view = build_effective_view([main, addendum])

    entries = _basis_map(view)
    assert entries["bid_bond"].basis == BASIS_OVERRIDE
    assert entries["bid_bond"].source_doc_id == "doc-add-1"
    assert entries["other_key"].basis == BASIS_UNTOUCHED
    assert entries["new_key"].basis == BASIS_ADDITIVE


# ---- 输入校验与容错 ----

def test_invalid_constructor_inputs_raise():
    with pytest.raises(ValueError, match="clause_key"):
        ClauseEntry(clause_key="  ", value="v", source_doc_id="d")
    with pytest.raises(ValueError, match="value"):
        ClauseEntry(clause_key="k", value="", source_doc_id="d")
    with pytest.raises(ValueError, match="source_doc_id"):
        ClauseEntry(clause_key="k", value="v", source_doc_id=" ")
    with pytest.raises(ValueError, match="version_index"):
        BundleDocument(doc_id="d", bundle_role=ROLE_MAIN, version_index=-1, clauses=())
    with pytest.raises(TypeError, match="version_index"):
        BundleDocument(
            doc_id="d", bundle_role=ROLE_MAIN, version_index="1", clauses=()
        )
    with pytest.raises(ValueError, match="doc_id"):
        BundleDocument(doc_id=" ", bundle_role=ROLE_MAIN, version_index=0, clauses=())


def test_entry_source_doc_must_match_owning_document():
    entry = _entry("k", "v", "doc-other")
    with pytest.raises(ValueError, match="source_doc_id"):
        BundleDocument(
            doc_id="doc-main", bundle_role=ROLE_MAIN, version_index=0, clauses=[entry]
        )


def test_unknown_bundle_role_warns_and_isolated_without_raising():
    rogue = _doc(
        "doc-x",
        "not_a_real_role",
        0,
        [_entry("rogue_fact", "孤立事实", "doc-x")],
    )

    view = build_effective_view([rogue])

    assert view.warnings
    assert "not_a_real_role" in view.warnings[0]
    assert view.entries[0].basis == BASIS_INDEPENDENT
    assert view.entries[0].source_doc_id == "doc-x"
    assert view.conflicts == ()


# ---- TenderDocument 适配 ----

def test_clauses_from_tender_document_projects_only_non_empty_scalars():
    tender = TenderDocument(
        doc_id="tender01",
        doc_type="tender_file",
        project_name="测试项目",
        tender_no="",
        budget_amount="",
        bid_deadline="2026-12-20 09:30",
        bid_open_place="",
        technical_requirements=["列表字段无语义键，不得臆造 clause_key"],
    )

    bundle_doc = clauses_from_tender_document(tender, ROLE_MAIN, 0)

    assert bundle_doc.doc_id == "tender01"
    assert bundle_doc.bundle_role == ROLE_MAIN
    assert bundle_doc.version_index == 0
    assert {c.clause_key: c.value for c in bundle_doc.clauses} == {
        "project_name": "测试项目",
        "bid_deadline": "2026-12-20 09:30",
    }
    assert all(c.source_doc_id == "tender01" for c in bundle_doc.clauses)
    assert all(c.clause_ref == "" for c in bundle_doc.clauses)


def test_clauses_from_tender_document_accepts_dict_and_preserves_metadata():
    tender = TenderDocument(doc_id="tender02", doc_type="tender_file", tender_no="NO-1")

    bundle_doc = clauses_from_tender_document(tender.to_dict(), ROLE_ADDENDUM, 2)

    assert bundle_doc.bundle_role == ROLE_ADDENDUM
    assert bundle_doc.version_index == 2
    assert [c.clause_key for c in bundle_doc.clauses] == ["tender_no"]


# ---- 视图结构与纯函数约束 ----

def test_effective_entry_shape_aligns_t095_oracle_fields():
    main = _doc("doc-main", ROLE_MAIN, 0, [_entry("k", "v", "doc-main")])
    view = build_effective_view([main])

    entry_dict = view.to_dict()["entries"][0]
    # 与 T-095 effective_view 条目同键（clause_ref 为扩展溯源键）
    assert set(entry_dict) == {
        "field",
        "value",
        "source_doc_id",
        "basis",
        "clause_ref",
    }
    assert entry_dict["basis"] == BASIS_UNTOUCHED
    assert BASIS_CONFLICT not in {e.basis for e in view.entries}


def test_module_is_pure_without_third_party_io_or_model_dependencies():
    from src.extraction import multidoc

    third_party = {
        name
        for name, obj in vars(multidoc).items()
        if inspect.ismodule(obj) and name not in sys.stdlib_module_names
    }
    assert third_party == set()

    source = inspect.getsource(multidoc)
    for banned in (
        "import openai",
        "import httpx",
        "import requests",
        "import chromadb",
        "import sqlalchemy",
        "subprocess",
        "socket",
        "async def",
    ):
        assert banned not in source
