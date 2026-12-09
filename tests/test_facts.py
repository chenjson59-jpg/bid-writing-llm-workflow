"""全局事实表测试（T-029）：全部离线、纯函数，不依赖模型与文件系统。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.bid_writer.facts import (
    FACT_BUDGET,
    FACT_DEPOSIT,
    FACT_DURATION,
    FACT_PROJECT_NAME,
    FACT_TENDER_NO,
    FACT_TYPES,
    FACT_VALIDITY,
    Fact,
    FactConflict,
    FactLedger,
    FactSource,
    SourcedTender,
    build_fact_ledger,
    build_project_fact_ledger,
)
from src.extraction.multidoc import (
    ROLE_ADDENDUM,
    ROLE_BOQ,
    ROLE_MAIN,
    BundleDocument,
    ClauseEntry,
    build_effective_view,
)


def _tender(**kwargs) -> SimpleNamespace:
    base = {
        "doc_id": "doc1",
        "project_name": "",
        "tender_no": "",
        "budget_amount": "",
        "contract_highlights": [],
        "technical_requirements": [],
        "service_requirements": [],
        "preliminary_review": [],
        "qualifications": [],
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def _values(ledger: FactLedger, fact_type: str) -> list[tuple[str, str]]:
    return [(f.value, f.unit) for f in ledger.by_type(fact_type)]


# ---- 空与边界 ----


def test_empty_tender_builds_empty_ledger():
    ledger = build_fact_ledger(_tender())
    assert ledger.is_empty is True
    assert ledger.to_dict()["facts"] == []


def test_budget_amount_without_number_is_skipped():
    ledger = build_fact_ledger(_tender(budget_amount="以招标文件正式公布为准"))
    assert ledger.by_type(FACT_BUDGET) == []


def test_unknown_tender_shape_does_not_raise():
    # 鸭子类型：缺失属性的对象按空值处理，不抛 AttributeError
    ledger = build_fact_ledger(SimpleNamespace(doc_id="x"))
    assert ledger.is_empty is True


# ---- 扁平结构化字段（confidence=1.0）----


def test_flat_budget_amount_wanyuan_normalized_to_yuan():
    ledger = build_fact_ledger(_tender(budget_amount="437.677万元"))
    facts = ledger.by_type(FACT_BUDGET)
    assert len(facts) == 1
    fact = facts[0]
    assert fact.value == "4376770.00"
    assert fact.unit == "元"
    assert fact.confidence == 1.0
    assert fact.source == "basic.budget_amount"
    assert fact.reviewed is False


def test_flat_budget_amount_yuan_kept():
    ledger = build_fact_ledger(_tender(budget_amount="5000元"))
    assert _values(ledger, FACT_BUDGET) == [("5000.00", "元")]


def test_flat_project_name_and_tender_no():
    ledger = build_fact_ledger(
        _tender(project_name="智慧校园建设项目", tender_no="ZC-2026-001")
    )
    name = ledger.by_type(FACT_PROJECT_NAME)
    no = ledger.by_type(FACT_TENDER_NO)
    assert [f.value for f in name] == ["智慧校园建设项目"]
    assert [f.value for f in no] == ["ZC-2026-001"]
    assert all(f.unit == "" and f.confidence == 1.0 for f in name + no)


# ---- 文本规则抽取（confidence=0.8）----


def test_duration_calendar_day_normalized_to_day():
    ledger = build_fact_ledger(
        _tender(contract_highlights=["计划工期 180 日历天，具体以合同约定为准。"])
    )
    assert _values(ledger, FACT_DURATION) == [("180", "天")]
    fact = ledger.by_type(FACT_DURATION)[0]
    assert fact.label == "工期"
    assert fact.confidence == 0.8
    assert fact.source == "contract_highlights[0]"


def test_workday_and_month_keep_own_units():
    ledger = build_fact_ledger(
        _tender(
            contract_highlights=[
                "工期 60 工作日完成安装。",
                "服务期限 12 个月。",
            ]
        )
    )
    pairs = _values(ledger, FACT_DURATION)
    assert ("60", "工作日") in pairs
    assert ("12", "月") in pairs


def test_deposit_wanyuan_normalized():
    ledger = build_fact_ledger(
        _tender(contract_highlights=["投标保证金：5万元，须从基本账户转出。"])
    )
    assert _values(ledger, FACT_DEPOSIT) == [("50000.00", "元")]


def test_validity_in_days():
    ledger = build_fact_ledger(
        _tender(preliminary_review=["投标有效期为 90 天。"])
    )
    assert _values(ledger, FACT_VALIDITY) == [("90", "天")]


def test_budget_anchors_longest_first():
    # 「最高限价」必须作为整体锚点命中，不被「限价」之类短词干扰
    ledger = build_fact_ledger(
        _tender(technical_requirements=["本项目最高限价 120.5 万元。"])
    )
    assert _values(ledger, FACT_BUDGET) == [("1205000.00", "元")]


def test_qualification_requirement_scanned():
    ledger = build_fact_ledger(
        _tender(
            qualifications=[
                {"requirement": "投标保证金 2 万元，到账截止时间另行通知。"}
            ]
        )
    )
    assert _values(ledger, FACT_DEPOSIT) == [("20000.00", "元")]


def test_window_does_not_cross_sentence():
    # 锚点与数字被句号隔断，不得跨句拼接出虚假事实
    ledger = build_fact_ledger(
        _tender(contract_highlights=["投标保证金按招标文件执行。金额为 3 万元。"])
    )
    assert ledger.by_type(FACT_DEPOSIT) == []


def test_duplicate_fact_deduped_keeping_first_source():
    ledger = build_fact_ledger(
        _tender(
            contract_highlights=["工期 180 日历天。"],
            technical_requirements=["总工期 180 天。"],
        )
    )
    facts = ledger.by_type(FACT_DURATION)
    assert len(facts) == 1
    assert facts[0].source == "contract_highlights[0]"


def test_conflicting_facts_are_all_kept():
    ledger = build_fact_ledger(
        _tender(contract_highlights=["工期 180 日历天。", "工期要求 200 天。"])
    )
    values = [f.value for f in ledger.by_type(FACT_DURATION)]
    assert sorted(values) == ["180", "200"]


def test_placeholder_window_creates_no_fact():
    ledger = build_fact_ledger(
        _tender(contract_highlights=["工期【待填写：工期】日历天。"])
    )
    assert ledger.by_type(FACT_DURATION) == []


# ---- 序列化 ----


def test_to_dict_from_dict_roundtrip():
    ledger = build_fact_ledger(
        _tender(
            project_name="智慧校园建设项目",
            contract_highlights=["工期 180 日历天。", "投标保证金 5 万元。"],
        )
    )
    payload = ledger.to_dict()
    restored = FactLedger.from_dict(payload)
    assert [(f.fact_type, f.value, f.unit) for f in restored.facts] == [
        (f.fact_type, f.value, f.unit) for f in ledger.facts
    ]


def test_from_dict_tolerates_none_and_garbage():
    assert FactLedger.from_dict(None).is_empty is True
    assert FactLedger.from_dict({"facts": "x"}).is_empty is True
    assert FactLedger.from_dict({"facts": [{"fact_type": "duration"}]}).facts == [
        Fact(fact_type="duration", label="", value="", unit="", raw_text="", source="", confidence=0.0)
    ]


def test_raw_text_truncated():
    long_line = "投标保证金" + "很" * 300 + " 5 万元"
    ledger = build_fact_ledger(_tender(contract_highlights=[long_line]))
    # 窗口限制下锚点与数字距离超过 12 字时本就不命中；构造可命中场景验证截断保护
    fact_ledger = FactLedger.from_dict(
        {"facts": [{"fact_type": "duration", "raw_text": "x" * 500}]}
    )
    assert len(fact_ledger.facts[0].raw_text) <= 200
    assert isinstance(ledger, FactLedger)


# ---- T-102 多来源事实台账（跨文档去重、来源溯源、superseded 联动、兼容）----


def _sourced(doc_id, role, version, **kwargs):
    return SourcedTender(doc_id, role, version, _tender(**kwargs))


def _budget_view(main_value, add_value):
    """T-101 生效视图：补遗同 clause_key 覆盖主文件预算。"""
    documents = [
        BundleDocument(
            "doc-main",
            ROLE_MAIN,
            0,
            (ClauseEntry(clause_key="budget_amount", value=main_value, source_doc_id="doc-main"),),
        ),
        BundleDocument(
            "doc-add1",
            ROLE_ADDENDUM,
            1,
            (ClauseEntry(clause_key="budget_amount", value=add_value, source_doc_id="doc-add1"),),
        ),
    ]
    return build_effective_view(documents)


def test_project_ledger_empty_documents_returns_empty():
    ledger = build_project_fact_ledger([])
    assert ledger.is_empty is True
    assert ledger.to_dict()["facts"] == []
    assert ledger.conflicts == ()


def test_project_ledger_single_document_attaches_source():
    ledger = build_project_fact_ledger(
        [_sourced("doc-main", ROLE_MAIN, 0, budget_amount="437.677万元")]
    )
    single = build_fact_ledger(_tender(budget_amount="437.677万元"))
    fact = ledger.by_type(FACT_BUDGET)[0]
    assert _values(ledger, FACT_BUDGET) == _values(single, FACT_BUDGET)
    assert fact.sources == (
        FactSource("doc-main", ROLE_MAIN, "basic.budget_amount"),
    )
    # 旧字段保留首现 location，旧消费者口径不变
    assert fact.source == "basic.budget_amount"


def test_same_fact_across_documents_deduped_with_all_sources():
    docs = [
        _sourced("doc-main", ROLE_MAIN, 0, budget_amount="500万元"),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(docs)
    facts = ledger.by_type(FACT_BUDGET)
    assert len(facts) == 1
    assert facts[0].sources == (
        FactSource("doc-main", ROLE_MAIN, "basic.budget_amount"),
        FactSource("doc-add1", ROLE_ADDENDUM, "basic.budget_amount"),
    )
    assert ledger.conflicts == ()


def test_conflicting_values_all_kept_and_marked():
    docs = [
        _sourced("doc-main", ROLE_MAIN, 0, budget_amount="437.677万元"),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(docs, view=None)
    assert sorted(v for v, _ in _values(ledger, FACT_BUDGET)) == [
        "4376770.00",
        "5000000.00",
    ]
    conflict = next(c for c in ledger.conflicts if c.fact_type == FACT_BUDGET)
    assert isinstance(conflict, FactConflict)
    assert tuple(sorted(conflict.values)) == ("4376770.00", "5000000.00")
    assert set(conflict.units) == {"元"}
    assert {s.doc_id for s in conflict.sources} == {"doc-main", "doc-add1"}


def test_superseded_basic_fact_produces_no_effective_entry():
    view = _budget_view("437.677万元", "500万元")
    # 前置：T-101 视图确实把主文件旧值留痕为 superseded
    assert [(s.field, s.source_doc_id) for s in view.superseded] == [
        ("budget_amount", "doc-main")
    ]
    docs = [
        _sourced("doc-main", ROLE_MAIN, 0, budget_amount="437.677万元"),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(docs, view=view)
    assert _values(ledger, FACT_BUDGET) == [("5000000.00", "元")]
    assert ledger.by_type(FACT_BUDGET)[0].sources[0].doc_id == "doc-add1"
    # 旧值被过滤，不制造伪冲突
    assert ledger.conflicts == ()


def test_superseded_filter_does_not_touch_text_scan_facts():
    view = _budget_view("437.677万元", "500万元")
    docs = [
        _sourced(
            "doc-main",
            ROLE_MAIN,
            0,
            budget_amount="437.677万元",
            technical_requirements=["本项目预算金额 100 万元。"],
        ),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(docs, view=view)
    values = {v for v, _ in _values(ledger, FACT_BUDGET)}
    # 扁平旧值被过滤；补遗新值生效；文本扫描事实不被臆造删除
    assert values == {"1000000.00", "5000000.00"}
    text_fact = next(f for f in ledger.by_type(FACT_BUDGET) if f.value == "1000000.00")
    assert text_fact.sources[0].location == "technical_requirements[0]"


def test_view_none_keeps_superseded_value_as_conflict():
    docs = [
        _sourced("doc-main", ROLE_MAIN, 0, budget_amount="437.677万元"),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(docs)
    # 无视图不过滤：旧值保留，与新值形成冲突且全部保留
    assert {v for v, _ in _values(ledger, FACT_BUDGET)} == {
        "4376770.00",
        "5000000.00",
    }
    assert [c.fact_type for c in ledger.conflicts] == [FACT_BUDGET]


def test_independent_role_source_recorded():
    ledger = build_project_fact_ledger(
        [_sourced("doc-boq", ROLE_BOQ, 0, contract_highlights=["投标保证金：5万元。"])]
    )
    fact = ledger.by_type(FACT_DEPOSIT)[0]
    assert fact.sources == (
        FactSource("doc-boq", ROLE_BOQ, "contract_highlights[0]"),
    )


def test_project_ledger_order_independent_of_input_order():
    first = _sourced("doc-main", ROLE_MAIN, 0, budget_amount="500万元")
    second = _sourced(
        "doc-add1", ROLE_ADDENDUM, 1, contract_highlights=["工期 180 日历天。"]
    )
    assert build_project_fact_ledger([first, second]).to_dict() == (
        build_project_fact_ledger([second, first]).to_dict()
    )


def test_legacy_payload_without_sources_and_conflicts_deserializes():
    legacy = {
        "version": 1,
        "ledger_source": "deterministic_v1",
        "facts": [
            {
                "fact_type": "budget",
                "label": "预算金额",
                "value": "5000000.00",
                "unit": "元",
                "raw_text": "500万元",
                "source": "basic.budget_amount",
                "confidence": 1.0,
            }
        ],
    }
    ledger = FactLedger.from_dict(legacy)
    assert ledger.facts[0].sources == ()
    assert ledger.conflicts == ()
    assert ledger.facts[0].value == "5000000.00"


def test_project_ledger_roundtrip_contains_sources_and_conflicts():
    docs = [
        _sourced("doc-main", ROLE_MAIN, 0, budget_amount="437.677万元"),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(docs)
    payload = ledger.to_dict()
    json.dumps(payload, ensure_ascii=False)
    assert payload["version"] == 1
    assert "sources" in payload["facts"][0]
    assert payload["conflicts"][0]["fact_type"] == FACT_BUDGET
    restored = FactLedger.from_dict(payload)
    assert restored.conflicts == ledger.conflicts
    assert restored.facts[0].sources == ledger.facts[0].sources


def test_conflict_order_follows_fact_types():
    # 同时存在 budget 与 duration 两类冲突时，输出顺序遵循 FACT_TYPES 常量
    docs = [
        _sourced(
            "doc-main",
            ROLE_MAIN,
            0,
            budget_amount="100万元",
            contract_highlights=["工期 180 日历天。"],
        ),
        _sourced(
            "doc-add1",
            ROLE_ADDENDUM,
            1,
            budget_amount="200万元",
            contract_highlights=["工期 200 日历天。"],
        ),
    ]
    ledger = build_project_fact_ledger(docs)
    conflict_types = [c.fact_type for c in ledger.conflicts]
    expected = [name for name in FACT_TYPES if name in conflict_types]
    assert conflict_types == expected
    assert conflict_types == [FACT_BUDGET, FACT_DURATION]


def test_sourced_tender_validation():
    with pytest.raises(ValueError):
        _sourced(" ", ROLE_MAIN, 0)
    with pytest.raises(ValueError):
        _sourced("doc", ROLE_MAIN, -1)
    with pytest.raises(TypeError):
        _sourced("doc", ROLE_MAIN, True)
    with pytest.raises(ValueError):
        SourcedTender("doc", ROLE_MAIN, 0, None)


def test_text_scan_location_preserved_in_fact_source():
    ledger = build_project_fact_ledger(
        [_sourced("doc-main", ROLE_MAIN, 0, contract_highlights=["工期 180 日历天。"])]
    )
    fact = ledger.by_type(FACT_DURATION)[0]
    assert fact.source == "contract_highlights[0]"
    assert fact.sources[0].location == "contract_highlights[0]"


def test_conflict_sources_union_dedup():
    docs = [
        _sourced("doc-main", ROLE_MAIN, 0, budget_amount="100万元"),
        _sourced("doc-add1", ROLE_ADDENDUM, 1, budget_amount="200万元"),
        _sourced("doc-add2", ROLE_ADDENDUM, 2, budget_amount="100万元"),
    ]
    ledger = build_project_fact_ledger(docs)
    conflict = next(c for c in ledger.conflicts if c.fact_type == FACT_BUDGET)
    assert [s.doc_id for s in conflict.sources] == [
        "doc-main",
        "doc-add1",
        "doc-add2",
    ]
    fact_100 = next(
        f for f in ledger.by_type(FACT_BUDGET) if f.value == "1000000.00"
    )
    assert [s.doc_id for s in fact_100.sources] == ["doc-main", "doc-add2"]


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
