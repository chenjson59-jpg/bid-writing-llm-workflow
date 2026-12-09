"""事实冲突消解（T-105）：消费侧确定性策略，零 LLM、零 IO、零网络。

策略依据 ``docs/specs/2026-12-09-t105-fact-conflict-resolution.md``（Q1–Q5
已于 2026-12-09 拍板）：

- R1 自动裁决：同类型候选按 ``(value, unit)`` 归并后，最高置信度为 1.0 且
  该级只有一个异值候选时采信该候选，``decision="resolved"``，并强制输出
  warning 留痕；
- R0 人工占位：同级平局、最高级并列、工期跨单位族、多候选无级差时不自动
  择一，生成合规 ``【待填写】`` marker 与 warning，候选全部保留。

本模块不修改入参 ``FactLedger``，不改变 T-102 序列化契约，也不接写作管线。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.bid_writer.facts import (
    FACT_DURATION,
    FACT_VALIDITY,
    Fact,
    FactLedger,
)

DECISION_RESOLVED = "resolved"
DECISION_PLACEHOLDER = "placeholder"
REASON_CONFIDENCE_TIER = "confidence_tier"
REASON_TIED_CONFIDENCE = "tied_confidence"
REASON_CROSS_UNIT_FAMILY = "cross_unit_family"
FACT_CONFLICT_WARNING_PREFIX = "事实冲突消解："

RESOLUTION_VERSION = 1
_DURATION_TYPES = frozenset({FACT_DURATION, FACT_VALIDITY})
_DECISIONS = frozenset({DECISION_RESOLVED, DECISION_PLACEHOLDER})


@dataclass(frozen=True)
class ConflictCandidate:
    """一个异值候选：同 ``(value, unit)`` 事实归并后的快照值对象。"""

    fact_type: str
    label: str
    value: str
    unit: str
    confidence: float
    locations: tuple[str, ...]


@dataclass(frozen=True)
class ResolutionEntry:
    """单条 ``FactConflict`` 的消解结果。"""

    fact_type: str
    decision: str
    reason: str
    selected: ConflictCandidate | None
    candidates: tuple[ConflictCandidate, ...]
    placeholder: str | None
    warning: str


@dataclass(frozen=True)
class ConflictResolution:
    """整张台账的消解结果；空台账/无冲突时 ``entries`` 为空元组。"""

    entries: tuple[ResolutionEntry, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": RESOLUTION_VERSION,
            "entries": [_entry_to_dict(entry) for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ConflictResolution:
        """容忍 None/非 dict/缺键/脏元素，非法输入得到空结果。"""
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            return cls()
        entries: list[ResolutionEntry] = []
        for item in raw["entries"]:
            if not isinstance(item, dict) or not item.get("fact_type"):
                continue
            if item.get("decision") not in _DECISIONS:
                continue
            candidates = tuple(
                candidate
                for candidate in (
                    _candidate_from_dict(value)
                    for value in item.get("candidates") or ()
                )
                if candidate is not None
            )
            if not candidates:
                continue
            selected = _candidate_from_dict(item.get("selected"))
            entries.append(
                ResolutionEntry(
                    fact_type=str(item["fact_type"]),
                    decision=str(item["decision"]),
                    reason=str(item.get("reason") or ""),
                    selected=selected,
                    candidates=candidates,
                    placeholder=(
                        str(item["placeholder"])
                        if item.get("placeholder") is not None
                        else None
                    ),
                    warning=str(item.get("warning") or ""),
                )
            )
        return cls(entries=tuple(entries))


def resolve_conflicts(ledger: FactLedger | None) -> ConflictResolution:
    """对 ``ledger.conflicts`` 逐条执行确定性消解，不修改入参。

    空 ledger、无冲突 ledger 返回空结果，不抛异常；输出顺序跟随
    ``ledger.conflicts``（构建侧已按 ``FACT_TYPES`` 固定序）。
    """
    if ledger is None or ledger.is_empty:
        return ConflictResolution()
    entries: list[ResolutionEntry] = []
    for conflict in ledger.conflicts:
        typed = ledger.by_type(conflict.fact_type)
        if not typed:
            continue
        entries.append(_resolve_one(conflict.fact_type, typed))
    return ConflictResolution(entries=tuple(entries))


# ---- 内部实现 ---------------------------------------------------------------


def _resolve_one(fact_type: str, facts: list[Fact]) -> ResolutionEntry:
    candidates = _build_candidates(fact_type, facts)
    label = _pick_label(facts, fact_type)

    if fact_type in _DURATION_TYPES and len({c.unit for c in candidates}) >= 2:
        placeholder = _build_marker(label, candidates)
        return ResolutionEntry(
            fact_type=fact_type,
            decision=DECISION_PLACEHOLDER,
            reason=REASON_CROSS_UNIT_FAMILY,
            selected=None,
            candidates=candidates,
            placeholder=placeholder,
            warning=(
                f"{FACT_CONFLICT_WARNING_PREFIX}{label}候选跨工期单位族"
                f"（{'、'.join(sorted({c.unit for c in candidates}))}），"
                "不做跨族换算，已生成人工占位"
            ),
        )

    top_confidence = max(candidate.confidence for candidate in candidates)
    top = [c for c in candidates if c.confidence == top_confidence]
    if top_confidence == 1.0 and len(top) == 1:
        selected = top[0]
        return ResolutionEntry(
            fact_type=fact_type,
            decision=DECISION_RESOLVED,
            reason=REASON_CONFIDENCE_TIER,
            selected=selected,
            candidates=candidates,
            placeholder=None,
            warning=(
                f"{FACT_CONFLICT_WARNING_PREFIX}{label}存在 "
                f"{len(candidates)} 个异值候选，按置信度级差采信「"
                f"{selected.value}{selected.unit}」"
                f"（confidence={selected.confidence}），请人工复核"
            ),
        )

    placeholder = _build_marker(label, candidates)
    return ResolutionEntry(
        fact_type=fact_type,
        decision=DECISION_PLACEHOLDER,
        reason=REASON_TIED_CONFIDENCE,
        selected=None,
        candidates=candidates,
        placeholder=placeholder,
        warning=(
            f"{FACT_CONFLICT_WARNING_PREFIX}{label}存在 "
            f"{len(candidates)} 个同级异值候选，无法自动裁决，已生成人工占位"
        ),
    )


def _build_candidates(
    fact_type: str, facts: list[Fact]
) -> tuple[ConflictCandidate, ...]:
    """按 ``(value, unit)`` 归并事实；置信度取组内最高，位置并集排序。"""
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for fact in facts:
        key = (fact.value, fact.unit)
        bucket = buckets.setdefault(
            key, {"labels": set(), "confidences": [], "locations": set()}
        )
        if fact.label:
            bucket["labels"].add(fact.label)
        bucket["confidences"].append(fact.confidence)
        if fact.sources:
            for source in fact.sources:
                bucket["locations"].add(source.location)
        elif fact.source:
            # 单文档入口 sources 为空，回退 Fact.source 保留溯源
            bucket["locations"].add(fact.source)

    candidates: list[ConflictCandidate] = []
    for (value, unit) in sorted(buckets):
        bucket = buckets[(value, unit)]
        labels = sorted(bucket["labels"])
        candidates.append(
            ConflictCandidate(
                fact_type=fact_type,
                label=labels[0] if labels else fact_type,
                value=value,
                unit=unit,
                confidence=max(bucket["confidences"]),
                locations=tuple(sorted(bucket["locations"])),
            )
        )
    return tuple(candidates)


def _pick_label(facts: list[Fact], fact_type: str) -> str:
    labels = sorted({fact.label for fact in facts if fact.label})
    return labels[0] if labels else fact_type


def _sanitize(text: str) -> str:
    """marker 字符防护：顿号改逗号、右方括号改半角，避免破坏占位结构。"""
    return text.replace("、", "，").replace("】", "]")


def _build_marker(label: str, candidates: tuple[ConflictCandidate, ...]) -> str:
    parts = [
        _sanitize(f"{candidate.value}{candidate.unit}") for candidate in candidates
    ]
    return f"【待填写：{_sanitize(label)}（候选：{'、'.join(parts)}）】"


def _entry_to_dict(entry: ResolutionEntry) -> dict[str, Any]:
    return {
        "fact_type": entry.fact_type,
        "decision": entry.decision,
        "reason": entry.reason,
        "selected": (
            _candidate_to_dict(entry.selected)
            if entry.selected is not None
            else None
        ),
        "candidates": [_candidate_to_dict(c) for c in entry.candidates],
        "placeholder": entry.placeholder,
        "warning": entry.warning,
    }


def _candidate_to_dict(candidate: ConflictCandidate) -> dict[str, Any]:
    return {
        "fact_type": candidate.fact_type,
        "label": candidate.label,
        "value": candidate.value,
        "unit": candidate.unit,
        "confidence": candidate.confidence,
        "locations": list(candidate.locations),
    }


def _candidate_from_dict(raw: Any) -> ConflictCandidate | None:
    if not isinstance(raw, dict) or not raw.get("fact_type"):
        return None
    raw_locations = raw.get("locations")
    if isinstance(raw_locations, (list, tuple)):
        locations = tuple(str(item) for item in raw_locations if item)
    else:
        locations = ()
    return ConflictCandidate(
        fact_type=str(raw["fact_type"]),
        label=str(raw.get("label") or ""),
        value=str(raw.get("value") or ""),
        unit=str(raw.get("unit") or ""),
        confidence=float(raw.get("confidence") or 0.0),
        locations=locations,
    )