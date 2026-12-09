"""事实冲突消解测试（T-105）：全部离线、纯函数，不依赖 LLM/网络/文件系统。

契约依据 docs/specs/2026-12-09-t105-fact-conflict-resolution.md：
R1 仅置信度级差（唯一 1.0 候选）可自动裁决，其余冲突一律回落人工占位。
"""
from __future__ import annotations

from types import SimpleNamespace

from src.bid_writer.conflict_resolution import (
    DECISION_PLACEHOLDER,
    DECISION_RESOLVED,
    FACT_CONFLICT_WARNING_PREFIX,
    REASON_CONFIDENCE_TIER,
    REASON_CROSS_UNIT_FAMILY,
    REASON_TIED_CONFIDENCE,
    ConflictResolution,
    resolve_conflicts,
)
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
    build_project_fact_ledger,
)
from src.bid_writer.rules import check_section_rules
from src.bid_writer.schema import PLACEHOLDER_RE, SectionPlan

DOC_ID = "0123456789abcdef"


def _plan(title: str = "施工组织设计") -> SectionPlan:
    return SectionPlan(
        id="section_1", title=title, order=1, strategy="generate",
        scoring_factors=[title],
    )


def _source(doc_id: str, location: str, role: str = "main_tender") -> FactSource:
    return FactSource(doc_id=doc_id, bundle_role=role, location=location)


def _fact(
    fact_type: str,
    value: str,
    unit: str,
    *,
    label: str | None = None,
    confidence: float = 0.8,
    source: str = "section.text",
    sources: tuple[FactSource, ...] = (),
) -> Fact:
    return Fact(
        fact_type=fact_type,
        label=label or fact_type,
        value=value,
        unit=unit,
        raw_text=f"{label or fact_type}{value}{unit}",
        source=source,
        confidence=confidence,
        sources=sources,
    )


def _conflict(facts: list[Fact]) -> FactConflict:
    """按 facts.py 生产形状手工构造单类型冲突（values/units 首现去重，sources 并集）。"""
    values: list[str] = []
    units: list[str] = []
    seen: set[tuple[str, str]] = set()
    sources: list[FactSource] = []
    for fact in facts:
        key = (fact.value, fact.unit)
        if key not in seen:
            seen.add(key)
            values.append(fact.value)
            units.append(fact.unit)
        for item in fact.sources:
            if item not in sources:
                sources.append(item)
    return FactConflict(
        fact_type=facts[0].fact_type,
        values=tuple(values),
        units=tuple(units),
        sources=tuple(sources),
    )


def _ledger(facts: list[Fact]) -> FactLedger:
    return FactLedger(facts=list(facts), conflicts=tuple(_conflict(f) for f in
                       _group_by_type(facts)))


def _group_by_type(facts: list[Fact]) -> list[list[Fact]]:
    ordered: list[str] = []
    buckets: dict[str, list[Fact]] = {}
    for fact in facts:
        if fact.fact_type not in buckets:
            buckets[fact.fact_type] = []
            ordered.append(fact.fact_type)
        buckets[fact.fact_type].append(fact)
    return [buckets[key] for key in ordered]


def _entry(ledger: FactLedger, fact_type: str):
    result = resolve_conflicts(ledger)
    return next(e for e in result.entries if e.fact_type == fact_type)


# ---- 1. 空与无冲突 ----


def test_empty_ledger_returns_empty_entries():
    result = resolve_conflicts(FactLedger())
    assert result.entries == ()
    assert result.to_dict() == {"version": 1, "entries": []}


def test_ledger_without_conflicts_returns_empty_and_keeps_facts():
    ledger = FactLedger(facts=[_fact(FACT_DURATION, "180", "天")])
    result = resolve_conflicts(ledger)
    assert result.entries == ()
    # 入参不被修改
    assert len(ledger.facts) == 1
    assert ledger.conflicts == ()


# ---- 2. 金额：唯一 1.0 候选 → R1 裁决 ----


def test_amount_confidence_tier_resolves():
    facts = [
        _fact(FACT_BUDGET, "5000000.00", "元", label="预算金额", confidence=1.0,
              source="basic.budget_amount",
              sources=(_source("doc-add1", "basic.budget_amount", "addendum"),)),
        _fact(FACT_BUDGET, "4376770.00", "元", label="最高限价", confidence=0.8,
              sources=(_source("doc-main", "section.text", "main_tender"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_BUDGET)
    assert entry.decision == DECISION_RESOLVED
    assert entry.reason == REASON_CONFIDENCE_TIER
    assert entry.placeholder is None
    assert entry.selected is not None
    assert entry.selected.value == "5000000.00"
    assert entry.selected.unit == "元"
    assert entry.selected.confidence == 1.0
    assert len(entry.candidates) == 2
    assert entry.warning.startswith(FACT_CONFLICT_WARNING_PREFIX)
    assert "5000000.00元" in entry.warning
    # 候选全部保留，0.8 候选不丢
    assert {c.value for c in entry.candidates} == {"5000000.00", "4376770.00"}


# ---- 3. 同级异值 → R0 占位 ----


def test_same_confidence_tier_falls_back_to_placeholder():
    facts = [
        _fact(FACT_DURATION, "180", "天", label="工期",
              sources=(_source("doc-main", "section.text"),)),
        _fact(FACT_DURATION, "200", "天", label="工期",
              sources=(_source("doc-add1", "section.text", "addendum"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_DURATION)
    assert entry.decision == DECISION_PLACEHOLDER
    assert entry.reason == REASON_TIED_CONFIDENCE
    assert entry.selected is None
    assert entry.placeholder == "【待填写：工期（候选：180天、200天）】"
    assert PLACEHOLDER_RE.fullmatch(entry.placeholder) is not None
    assert len(entry.candidates) == 2
    assert {c.value for c in entry.candidates} == {"180", "200"}
    assert entry.warning.startswith(FACT_CONFLICT_WARNING_PREFIX)


# ---- 4. 工期：同族级差可裁决；跨单位族无条件占位 ----


def test_duration_same_family_confidence_tier_resolves():
    facts = [
        _fact(FACT_DURATION, "200", "天", label="工期", confidence=1.0,
              source="basic.duration", sources=(_source("doc-add1", "basic.duration"),)),
        _fact(FACT_DURATION, "180", "天", label="工期", confidence=0.8,
              sources=(_source("doc-main", "section.text"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_DURATION)
    assert entry.decision == DECISION_RESOLVED
    assert entry.reason == REASON_CONFIDENCE_TIER
    assert entry.selected.value == "200"


def test_cross_unit_family_always_placeholders_even_with_tier():
    facts = [
        _fact(FACT_DURATION, "180", "天", label="工期", confidence=1.0,
              sources=(_source("doc-a", "basic.duration"),)),
        _fact(FACT_DURATION, "6", "月", label="工期", confidence=0.8,
              sources=(_source("doc-b", "section.text"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_DURATION)
    assert entry.decision == DECISION_PLACEHOLDER
    assert entry.reason == REASON_CROSS_UNIT_FAMILY
    assert entry.selected is None
    assert entry.placeholder == "【待填写：工期（候选：180天、6月）】"
    assert {c.unit for c in entry.candidates} == {"天", "月"}


# ---- 5. 字符串类：级差裁决与同级占位 ----


def test_string_confidence_tier_resolves():
    facts = [
        _fact(FACT_PROJECT_NAME, "阿尔法系统集成项目", "", label="项目名称",
              confidence=1.0, source="basic.project_name",
              sources=(_source("doc-main", "basic.project_name"),)),
        _fact(FACT_PROJECT_NAME, "阿尔法项目", "", label="项目名称", confidence=0.8,
              sources=(_source("doc-add1", "section.text", "addendum"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)),
                   FACT_PROJECT_NAME)
    assert entry.decision == DECISION_RESOLVED
    assert entry.selected.value == "阿尔法系统集成项目"
    assert entry.candidates[0].unit == ""


def test_string_same_tier_placeholder_has_no_unit_text():
    facts = [
        _fact(FACT_TENDER_NO, "A-001", "", label="项目编号",
              sources=(_source("doc-main", "basic.tender_no"),)),
        _fact(FACT_TENDER_NO, "A-002", "", label="项目编号",
              sources=(_source("doc-add1", "basic.tender_no", "addendum"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_TENDER_NO)
    assert entry.decision == DECISION_PLACEHOLDER
    assert entry.placeholder == "【待填写：项目编号（候选：A-001、A-002）】"


# ---- 6. 最高级自身并列 / 三候选无级差 → R0 ----


def test_top_tier_tie_falls_back_to_placeholder():
    facts = [
        _fact(FACT_BUDGET, "5000000.00", "元", label="预算金额", confidence=1.0,
              sources=(_source("doc-a", "basic.budget_amount"),)),
        _fact(FACT_BUDGET, "4800000.00", "元", label="预算金额", confidence=1.0,
              sources=(_source("doc-b", "basic.budget_amount", "addendum"),)),
        _fact(FACT_BUDGET, "4376770.00", "元", label="最高限价", confidence=0.8,
              sources=(_source("doc-c", "section.text"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_BUDGET)
    assert entry.decision == DECISION_PLACEHOLDER
    assert entry.reason == REASON_TIED_CONFIDENCE
    assert len(entry.candidates) == 3


def test_three_text_scan_candidates_no_tier_placeholders():
    facts = [
        _fact(FACT_DEPOSIT, "100000.00", "元", label="投标保证金",
              sources=(_source("doc-a", "section.text"),)),
        _fact(FACT_DEPOSIT, "120000.00", "元", label="投标保证金",
              sources=(_source("doc-b", "section.text", "addendum"),)),
        _fact(FACT_DEPOSIT, "90000.00", "元", label="保证金",
              sources=(_source("doc-c", "section.text", "boq"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_DEPOSIT)
    assert entry.decision == DECISION_PLACEHOLDER
    assert entry.reason == REASON_TIED_CONFIDENCE
    assert len(entry.candidates) == 3


# ---- 7. 乱序稳定性 ----


def test_resolution_independent_of_fact_input_order():
    def build(order: list[int]) -> FactLedger:
        pool = [
            _fact(FACT_BUDGET, "5000000.00", "元", label="预算金额", confidence=1.0,
                  sources=(_source("doc-a", "basic.budget_amount"),)),
            _fact(FACT_BUDGET, "4376770.00", "元", label="最高限价", confidence=0.8,
                  sources=(_source("doc-b", "section.text"),)),
            _fact(FACT_VALIDITY, "90", "天", label="投标有效期",
                  sources=(_source("doc-a", "section.text"),)),
            _fact(FACT_VALIDITY, "60", "天", label="有效期",
                  sources=(_source("doc-b", "section.text", "addendum"),)),
        ]
        facts = [pool[i] for i in order]
        # 对齐生产 _build_conflicts：冲突顺序固定按 FACT_TYPES，与 Fact 输入顺序无关
        groups = {group[0].fact_type: group for group in _group_by_type(facts)}
        conflicts = tuple(
            _conflict(groups[fact_type])
            for fact_type in FACT_TYPES
            if fact_type in groups
        )
        return FactLedger(facts=facts, conflicts=conflicts)

    first = resolve_conflicts(build([0, 1, 2, 3])).to_dict()
    second = resolve_conflicts(build([3, 2, 1, 0])).to_dict()
    assert first == second


# ---- 8. marker 合规、字符防护与规则跳过 ----


def test_marker_sanitizes_special_characters():
    facts = [
        _fact(FACT_PROJECT_NAME, "甲、乙项目】一期", "", label="项目名称",
              sources=(_source("doc-a", "basic.project_name"),)),
        _fact(FACT_PROJECT_NAME, "丙项目", "", label="项目名称",
              sources=(_source("doc-b", "section.text", "addendum"),)),
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)),
                   FACT_PROJECT_NAME)
    assert entry.placeholder is not None
    assert PLACEHOLDER_RE.fullmatch(entry.placeholder) is not None
    # 、 与 】 被替换，marker 内只允许收尾出现一个 】
    assert entry.placeholder == "【待填写：项目名称（候选：丙项目、甲，乙项目]一期）】"


def test_marker_in_markdown_skips_fact_mismatch():
    facts = [
        _fact(FACT_DURATION, "180", "天", label="工期",
              sources=(_source("doc-main", "section.text"),)),
        _fact(FACT_DURATION, "200", "天", label="工期",
              sources=(_source("doc-add1", "section.text", "addendum"),)),
    ]
    ledger = FactLedger(facts=facts, conflicts=(_conflict(facts),))
    marker = _entry(ledger, FACT_DURATION).placeholder
    result = check_section_rules(
        f"工期{marker}。", _plan(), [], doc_id=DOC_ID, ledger=ledger
    )
    assert all(error["code"] != "FACT_MISMATCH" for error in result.errors)


# ---- 9. 序列化往返与 legacy 兼容 ----


def test_resolution_to_dict_from_dict_roundtrip():
    facts = [
        _fact(FACT_BUDGET, "5000000.00", "元", label="预算金额", confidence=1.0,
              sources=(_source("doc-a", "basic.budget_amount"),)),
        _fact(FACT_BUDGET, "4376770.00", "元", label="最高限价", confidence=0.8,
              sources=(_source("doc-b", "section.text"),)),
    ]
    result = resolve_conflicts(FactLedger(facts=facts, conflicts=(_conflict(facts),)))
    payload = result.to_dict()
    restored = ConflictResolution.from_dict(payload)
    assert restored.to_dict() == payload
    entry = restored.entries[0]
    assert entry.selected.confidence == 1.0
    assert entry.candidates[0].locations


def test_from_dict_tolerates_none_and_garbage():
    assert ConflictResolution.from_dict(None).entries == ()
    assert ConflictResolution.from_dict("garbage").entries == ()
    assert ConflictResolution.from_dict({}).entries == ()
    assert ConflictResolution.from_dict({"entries": "x"}).entries == ()


def test_legacy_ledger_without_conflicts_key_resolves_empty():
    legacy = FactLedger.from_dict(
        {"version": 1, "facts": [
            {"fact_type": FACT_DURATION, "label": "工期", "value": "180",
             "unit": "天", "raw_text": "工期180天", "source": "section.text",
             "confidence": 0.8},
        ]}
    )
    assert legacy.conflicts == ()
    assert resolve_conflicts(legacy).entries == ()


# ---- 10. 来源位置：并集排序与单文档回退 ----


def test_locations_union_sorted_and_single_doc_fallback():
    facts = [
        _fact(FACT_DURATION, "180", "天", label="工期",
              sources=(_source("doc-b", "z.loc"), _source("doc-a", "a.loc"))),
        _fact(FACT_DURATION, "200", "天", label="工期",
              source="basic.duration"),  # 单文档入口 sources 为空
    ]
    entry = _entry(FactLedger(facts=facts, conflicts=(_conflict(facts),)), FACT_DURATION)
    by_value = {c.value: c for c in entry.candidates}
    assert by_value["180"].locations == ("a.loc", "z.loc")
    assert by_value["200"].locations == ("basic.duration",)


def test_entries_follow_conflict_order_and_input_ledger_untouched():
    facts = [
        _fact(FACT_VALIDITY, "90", "天", label="投标有效期",
              sources=(_source("doc-a", "section.text"),)),
        _fact(FACT_VALIDITY, "60", "天", label="有效期",
              sources=(_source("doc-b", "section.text"),)),
        _fact(FACT_DEPOSIT, "100000.00", "元", label="投标保证金",
              sources=(_source("doc-a", "section.text"),)),
        _fact(FACT_DEPOSIT, "120000.00", "元", label="投标保证金",
              sources=(_source("doc-b", "section.text"),)),
    ]
    ledger = FactLedger(facts=facts, conflicts=tuple(
        _conflict(group) for group in _group_by_type(facts)
    ))
    snapshot = ledger.to_dict()
    result = resolve_conflicts(ledger)
    assert [e.fact_type for e in result.entries] == [FACT_VALIDITY, FACT_DEPOSIT]
    assert ledger.to_dict() == snapshot


# ---- 11. 生产构建器集成：真实项目级 ledger 直连消解 ----


def _sourced_tender(doc_id: str, role: str, version: int, **kwargs) -> SourcedTender:
    base = {
        "doc_id": doc_id,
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
    return SourcedTender(doc_id, role, version, SimpleNamespace(**base))


def test_project_ledger_confidence_tier_resolves_end_to_end():
    documents = [
        _sourced_tender(
            "doc-main", "main_tender", 0,
            contract_highlights=["最高限价 437.677万元"],
        ),
        _sourced_tender(
            "doc-add1", "addendum", 1, budget_amount="500万元"
        ),
    ]
    ledger = build_project_fact_ledger(documents, view=None)
    assert len(ledger.conflicts) == 1
    result = resolve_conflicts(ledger)
    entry = result.entries[0]
    assert entry.fact_type == FACT_BUDGET
    assert entry.decision == DECISION_RESOLVED
    assert entry.reason == REASON_CONFIDENCE_TIER
    assert entry.selected.value == "5000000.00"
    all_locations = {loc for c in entry.candidates for loc in c.locations}
    assert "basic.budget_amount" in all_locations
    assert "contract_highlights[0]" in all_locations


def test_project_ledger_two_basic_budgets_ties_to_placeholder():
    documents = [
        _sourced_tender("doc-main", "main_tender", 0, budget_amount="437.677万元"),
        _sourced_tender("doc-add1", "addendum", 1, budget_amount="500万元"),
    ]
    ledger = build_project_fact_ledger(documents, view=None)
    entry = resolve_conflicts(ledger).entries[0]
    assert entry.decision == DECISION_PLACEHOLDER
    assert entry.reason == REASON_TIED_CONFIDENCE
    assert entry.placeholder == (
        "【待填写：预算金额（候选：4376770.00元、5000000.00元）】"
    )
