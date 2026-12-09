"""多文档补遗条款版本优先级合并：项目级生效视图（T-101）。

零 LLM、零 IO、零网络的确定性纯函数库：把 bundle 内各文档的条款条目按
``bundle_role`` 与 ``version_index`` 合并为项目级生效视图，关系语义对齐
T-095 关系 oracle 的四类关系：

- ``override``：补遗同 ``clause_key`` 条款覆盖主文件或低版本补遗，旧值
  留痕到 ``superseded``，不得继续作为生效值；
- ``additive``：补遗引入的新 ``clause_key``，并入视图且不产生覆盖事件；
- ``untouched_control``：主文件有、补遗未涉及的条款，原值继续生效；
- ``independent``：清单/图纸等独立来源的独有事实，仅归属文档可命中；
- ``conflict``：无法按角色与版本序裁决的同键异值，全部候选保留在
  ``conflicts``，不静默择一、不引入模型仲裁。

同一性约束（T-095 §4 冻结约束）：合并键只允许 ``clause_key``（字段语义）
与 ``clause_ref``（条款编号）；脱敏假名按文档独立分配，禁止作为跨文档
同一性判断依据。

本模块不 import 任何第三方库，不访问文件系统、网络与模型，不接入
pipeline/API/写作链；消费者为 T-102 事实表多来源合并及后续集成卡。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

# ---- bundle 角色枚举（与 T-098 project_document.bundle_role 五值对齐）----
ROLE_MAIN = "main_tender"
ROLE_ADDENDUM = "addendum"
ROLE_BOQ = "boq"
ROLE_DRAWINGS = "drawings"
ROLE_OTHER = "other"
BUNDLE_ROLES = (
    ROLE_MAIN,
    ROLE_ADDENDUM,
    ROLE_BOQ,
    ROLE_DRAWINGS,
    ROLE_OTHER,
)
# 独立检索来源角色：条目不参与主文件/补遗覆盖裁决，按 independent 归属
_INDEPENDENT_ROLES = (ROLE_BOQ, ROLE_DRAWINGS, ROLE_OTHER)

# ---- 生效依据枚举（对齐 T-095 effective_view.basis）----
BASIS_OVERRIDE = "override"
BASIS_ADDITIVE = "additive"
BASIS_UNTOUCHED = "untouched_control"
BASIS_INDEPENDENT = "independent"
# conflict 只体现在 EffectiveView.conflicts，不会出现在 entries[].basis
BASIS_CONFLICT = "conflict"

# TenderDocument 可确定性投影的基础标量字段（对齐 schema.BASIC_SCALAR_KEYS）
_TENDER_SCALAR_FIELDS = (
    "project_name",
    "tender_no",
    "budget_amount",
    "bid_deadline",
    "bid_open_place",
)


def _clean(value: Any) -> str:
    """转字符串并去除首尾空白；None 视为空串。"""
    return "" if value is None else str(value).strip()


@dataclass(frozen=True)
class ClauseEntry:
    """一条参与合并的条款条目；``clause_key`` 是唯一允许的同一性判断键。"""

    clause_key: str
    value: str
    source_doc_id: str
    clause_ref: str = ""
    quote: str = ""

    def __post_init__(self) -> None:
        if not _clean(self.clause_key):
            raise ValueError("clause_key 不得为空白")
        if not _clean(self.value):
            raise ValueError("value 不得为空白")
        if not _clean(self.source_doc_id):
            raise ValueError("source_doc_id 不得为空白")
        object.__setattr__(self, "clause_key", _clean(self.clause_key))
        object.__setattr__(self, "value", _clean(self.value))
        object.__setattr__(self, "source_doc_id", _clean(self.source_doc_id))
        object.__setattr__(self, "clause_ref", _clean(self.clause_ref))
        object.__setattr__(self, "quote", _clean(self.quote))


@dataclass(frozen=True)
class BundleDocument:
    """bundle 内一份文档及其携带的条款条目与归属元数据。"""

    doc_id: str
    bundle_role: str
    version_index: int
    clauses: tuple[ClauseEntry, ...] = ()

    def __post_init__(self) -> None:
        doc_id = _clean(self.doc_id)
        if not doc_id:
            raise ValueError("doc_id 不得为空白")
        if isinstance(self.version_index, bool) or not isinstance(
            self.version_index, int
        ):
            raise TypeError("version_index 必须为 int")
        if self.version_index < 0:
            raise ValueError("version_index 必须为非负整数")
        clauses = tuple(self.clauses)
        for entry in clauses:
            if not isinstance(entry, ClauseEntry):
                raise TypeError("clauses 元素必须为 ClauseEntry")
            # 归属防错：条目的来源文档必须与所属文档一致，避免独立事实归错 doc_id
            if entry.source_doc_id != doc_id:
                raise ValueError(
                    f"条款 {entry.clause_key} 的 source_doc_id="
                    f"{entry.source_doc_id} 与归属文档 {doc_id} 不一致"
                )
        object.__setattr__(self, "doc_id", doc_id)
        object.__setattr__(self, "clauses", clauses)


@dataclass(frozen=True)
class EffectiveClause:
    """项目级生效视图中的一条生效条款，字段对齐 T-095 effective_view。"""

    field: str
    value: str
    source_doc_id: str
    basis: str
    clause_ref: str = ""


@dataclass(frozen=True)
class SupersededClause:
    """被高版本条款覆盖的旧值留痕。"""

    field: str
    value: str
    source_doc_id: str
    superseded_by_doc_id: str
    clause_ref: str = ""


@dataclass(frozen=True)
class ConflictClause:
    """无法确定性裁决的同键异值冲突；全部候选原样保留。"""

    field: str
    candidates: tuple[ClauseEntry, ...]
    reason: str


@dataclass(frozen=True)
class EffectiveView:
    """项目级生效视图：生效条目、覆盖留痕、冲突候选与降级警告。"""

    entries: tuple[EffectiveClause, ...] = ()
    superseded: tuple[SupersededClause, ...] = ()
    conflicts: tuple[ConflictClause, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.entries or self.superseded or self.conflicts or self.warnings)

    def to_dict(self) -> dict[str, Any]:
        """JSON 友好序列化，供未来项目级产物落盘与跨层传递。"""
        return {
            "entries": [asdict(entry) for entry in self.entries],
            "superseded": [asdict(entry) for entry in self.superseded],
            "conflicts": [
                {
                    "field": conflict.field,
                    "candidates": [asdict(candidate) for candidate in conflict.candidates],
                    "reason": conflict.reason,
                }
                for conflict in self.conflicts
            ],
            "warnings": list(self.warnings),
        }


class _MergeEngine:
    """合并状态机：所有状态仅存在于单次调用内，方法均为同步纯计算。"""

    def __init__(self) -> None:
        self.effective: dict[str, EffectiveClause] = {}
        self.order: dict[str, int] = {}
        self.superseded: list[SupersededClause] = []
        self.conflict_candidates: dict[str, list[ClauseEntry]] = {}
        self.conflict_reason: dict[str, str] = {}
        self.conflict_order: list[str] = []
        # 补遗已处理记录：clause_key -> (version_index, doc_id)
        self.addendum_seen: dict[str, tuple[int, str]] = {}
        self.warnings: list[str] = []
        self._sequence = 0

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def _next_order(self) -> int:
        order = self._sequence
        self._sequence += 1
        return order

    def _append_candidate(self, key: str, entry: ClauseEntry) -> None:
        bucket = self.conflict_candidates[key]
        if not any(
            candidate.source_doc_id == entry.source_doc_id
            and candidate.value == entry.value
            and candidate.clause_ref == entry.clause_ref
            for candidate in bucket
        ):
            bucket.append(entry)

    def mark_conflict(
        self, key: str, reason: str, incoming: list[ClauseEntry]
    ) -> None:
        """把 key 转入冲突态：原生效值与历史覆盖留痕全部并入候选。"""
        if key not in self.conflict_candidates:
            self.conflict_candidates[key] = []
            self.conflict_order.append(key)
            self.conflict_reason[key] = reason
            old = self.effective.pop(key, None)
            if old is not None:
                self.order.pop(key, None)
                self.conflict_candidates[key].append(
                    ClauseEntry(
                        clause_key=key,
                        value=old.value,
                        source_doc_id=old.source_doc_id,
                        clause_ref=old.clause_ref,
                    )
                )
            # 该 key 此前的覆盖留痕也属于候选历史，随冲突一并保留
            for record in self.superseded:
                if record.field == key:
                    self.conflict_candidates[key].append(
                        ClauseEntry(
                            clause_key=key,
                            value=record.value,
                            source_doc_id=record.source_doc_id,
                            clause_ref=record.clause_ref,
                        )
                    )
            self.superseded[:] = [s for s in self.superseded if s.field != key]
            self._warn(f"条款 {key} 存在无法确定性裁决的冲突，已保留全部候选")
        for entry in incoming:
            self._append_candidate(key, entry)

    def apply_main(self, entry: ClauseEntry) -> None:
        key = entry.clause_key
        if key in self.conflict_candidates:
            self._append_candidate(key, entry)
            return
        current = self.effective.get(key)
        if current is None:
            self.effective[key] = EffectiveClause(
                field=key,
                value=entry.value,
                source_doc_id=entry.source_doc_id,
                basis=BASIS_UNTOUCHED,
                clause_ref=entry.clause_ref,
            )
            self.order[key] = self._next_order()
            return
        if current.value == entry.value:
            # 同键同值（含跨主文件文档）视为同一事实，幂等去重
            return
        self.mark_conflict(
            key,
            "主文件角色内同 clause_key 存在不同取值，无法确定性裁决",
            [entry],
        )

    def apply_addendum(self, entry: ClauseEntry, version_index: int) -> None:
        key = entry.clause_key
        if key in self.conflict_candidates:
            self._append_candidate(key, entry)
            return
        seen = self.addendum_seen.get(key)
        if seen is not None:
            seen_version, seen_doc = seen
            same_version_other_doc = (
                seen_version == version_index and seen_doc != entry.source_doc_id
            )
            if same_version_other_doc:
                self.mark_conflict(
                    key,
                    f"同 version_index={version_index} 的多份补遗对 {key} "
                    "给出不同取值，版本序无法裁决",
                    [entry],
                )
                return
            if seen_doc == entry.source_doc_id:
                current = self.effective.get(key)
                if (
                    current is not None
                    and current.source_doc_id == entry.source_doc_id
                    and current.value != entry.value
                ):
                    self.mark_conflict(
                        key,
                        f"补遗文档 {entry.source_doc_id} 内 {key} 存在不同取值",
                        [entry],
                    )
                    return
        current = self.effective.get(key)
        if current is None:
            # 主文件与先前补遗均无此键：新增条款，不产生覆盖事件
            self.effective[key] = EffectiveClause(
                field=key,
                value=entry.value,
                source_doc_id=entry.source_doc_id,
                basis=BASIS_ADDITIVE,
                clause_ref=entry.clause_ref,
            )
            self.order[key] = self._next_order()
        elif current.value == entry.value and current.source_doc_id == entry.source_doc_id:
            # 同一文档同值重申，幂等不重复留痕
            pass
        else:
            # 补遗显式携带同键即覆盖；旧值留痕 superseded，生效指针指向补遗
            self.superseded.append(
                SupersededClause(
                    field=key,
                    value=current.value,
                    source_doc_id=current.source_doc_id,
                    superseded_by_doc_id=entry.source_doc_id,
                    clause_ref=current.clause_ref,
                )
            )
            self.effective[key] = EffectiveClause(
                field=key,
                value=entry.value,
                source_doc_id=entry.source_doc_id,
                basis=BASIS_OVERRIDE,
                clause_ref=entry.clause_ref,
            )
        self.addendum_seen[key] = (version_index, entry.source_doc_id)

    def apply_independent(self, entry: ClauseEntry) -> None:
        key = entry.clause_key
        if key in self.conflict_candidates:
            self._append_candidate(key, entry)
            return
        current = self.effective.get(key)
        if current is None:
            self.effective[key] = EffectiveClause(
                field=key,
                value=entry.value,
                source_doc_id=entry.source_doc_id,
                basis=BASIS_INDEPENDENT,
                clause_ref=entry.clause_ref,
            )
            self.order[key] = self._next_order()
            return
        if current.value == entry.value:
            self._warn(
                f"独立来源 {entry.source_doc_id} 的 {key} 与已生效条目同键同值，"
                "保留原生效条目并标记警告"
            )
            return
        self.mark_conflict(
            key,
            f"独立来源 {entry.source_doc_id} 与已生效条目就 {key} 给出不同取值",
            [entry],
        )

    def build(self) -> EffectiveView:
        entries = tuple(
            self.effective[key] for key in sorted(self.order, key=self.order.get)
        )
        conflicts = tuple(
            ConflictClause(
                field=key,
                candidates=tuple(self.conflict_candidates[key]),
                reason=self.conflict_reason[key],
            )
            for key in self.conflict_order
        )
        return EffectiveView(
            entries=entries,
            superseded=tuple(self.superseded),
            conflicts=conflicts,
            warnings=tuple(self.warnings),
        )


def _partition_documents(
    documents: Any, engine: _MergeEngine
) -> tuple[list[BundleDocument], list[BundleDocument], list[BundleDocument]]:
    """按角色分组并排序；处理顺序与输入顺序无关，保证合并确定性。"""
    main_docs: list[BundleDocument] = []
    addendum_docs: list[BundleDocument] = []
    independent_docs: list[BundleDocument] = []
    for doc in documents:
        if not isinstance(doc, BundleDocument):
            raise TypeError("documents 元素必须为 BundleDocument")
        role = doc.bundle_role
        if role == ROLE_MAIN:
            main_docs.append(doc)
        elif role == ROLE_ADDENDUM:
            addendum_docs.append(doc)
        elif role in _INDEPENDENT_ROLES:
            independent_docs.append(doc)
        else:
            engine._warn(
                f"未知 bundle_role {role!r}，文档 {doc.doc_id} 按独立来源隔离处理"
            )
            independent_docs.append(doc)
    main_docs.sort(key=lambda d: (d.version_index, d.doc_id))
    addendum_docs.sort(key=lambda d: (d.version_index, d.doc_id))
    independent_docs.sort(
        key=lambda d: (d.bundle_role, d.version_index, d.doc_id)
    )
    return main_docs, addendum_docs, independent_docs


def build_effective_view(
    documents: list[BundleDocument] | tuple[BundleDocument, ...],
) -> EffectiveView:
    """把 bundle 内多份文档的条款条目合并为项目级生效视图。

    裁决顺序固定为：主文件 → 补遗（按 ``version_index`` 升序，高版本覆盖
    低版本）→ 清单/图纸等独立来源；同版本多文档异值等无法裁决的情形进入
    ``conflicts``，不静默择一。空输入返回空结构，不抛异常。
    """
    if not documents:
        return EffectiveView()

    engine = _MergeEngine()
    main_docs, addendum_docs, independent_docs = _partition_documents(documents, engine)

    for doc in main_docs:
        for entry in doc.clauses:
            engine.apply_main(entry)
    for doc in addendum_docs:
        for entry in doc.clauses:
            engine.apply_addendum(entry, doc.version_index)
    for doc in independent_docs:
        for entry in doc.clauses:
            engine.apply_independent(entry)

    return engine.build()


def clauses_from_tender_document(
    doc: Any, bundle_role: str, version_index: int
) -> BundleDocument:
    """把 ``TenderDocument``（或其 ``to_dict()`` 字典）投影为 BundleDocument。

    仅投影 5 个非空基础标量字段，``clause_key`` 取字段名；列表类字段
    （requirements/factors 等）没有稳定语义键，本函数不臆造键，需由上层
    以关系侧车或显式 ``ClauseEntry`` 输入，避免无依据的跨文档同一性判断。
    """
    if isinstance(doc, dict):
        doc_id = _clean(doc.get("doc_id"))

        def read(name: str) -> Any:
            return doc.get(name)
    else:
        doc_id = _clean(getattr(doc, "doc_id", ""))

        def read(name: str) -> Any:
            return getattr(doc, name, "")

    if not doc_id:
        raise ValueError("TenderDocument 缺少 doc_id，无法构造归属文档")

    entries = []
    for field_name in _TENDER_SCALAR_FIELDS:
        value = _clean(read(field_name))
        if value:
            entries.append(
                ClauseEntry(
                    clause_key=field_name,
                    value=value,
                    source_doc_id=doc_id,
                )
            )
    return BundleDocument(
        doc_id=doc_id,
        bundle_role=bundle_role,
        version_index=version_index,
        clauses=tuple(entries),
    )
