"""项目级多来源事实台账的写作管线接入（T-104）。

同步写作/重写/补写/重建链路通过本模块解析文档的项目归属，把 T-102
:func:`build_project_fact_ledger` 接入生产链路。无归属、持久层不可用、
一个文档归属多个项目或兄弟文档缺抽取结果时，严格退化单文档
:func:`build_fact_ledger`，不抛异常、不跨项目串事实；降级信号经
:class:`ProjectLedgerResult.warnings` 返回，由调用方写入既有
report.warnings，不新增 report.json 字段。

零 LLM、零网络：数据库与磁盘访问集中在两个可 monkeypatch 的 loader seam，
默认实现复用 :func:`run_isolated`（T-100/inspect 模式），测试全程离线。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.bid_writer.facts import (
    FactLedger,
    SourcedTender,
    build_fact_ledger,
    build_project_fact_ledger,
)
from src.db.session import run_isolated

logger = logging.getLogger(__name__)

REASON_PROJECT = "project"
REASON_SINGLE_NO_MEMBERSHIP = "single_no_membership"
REASON_DEGRADED_DB = "degraded_db_unavailable"
REASON_DEGRADED_MULTI = "degraded_multi_membership"
REASON_DEGRADED_MISSING = "degraded_missing_extraction"

# 所有降级 warning 的统一前缀；rebuild_artifact 据此跨次重建去重
FACT_LEDGER_WARNING_PREFIX = "项目事实台账降级："

_DB_WARNING = (
    f"{FACT_LEDGER_WARNING_PREFIX}归属数据库不可用或查询失败，已回退单文档事实表"
)


@dataclass(frozen=True)
class ProjectLedgerResult:
    """归属解析结果：台账、原因码与需写入 report.warnings 的降级信息。"""

    ledger: FactLedger
    reason: str
    warnings: tuple[str, ...]


def _load_memberships(doc_id: str) -> list[dict[str, Any]] | None:
    """默认归属加载器：经 run_isolated 同步驱动异步仓储。

    None 表示持久层不可用/查询失败（run_isolated 统一失败信号）；
    空列表表示健康无归属，二者语义不同，不得合并。
    """
    from src.db import repository

    return run_isolated(repository.list_document_projects(doc_id))


def _load_extraction(doc_id: str) -> Any:
    """默认抽取加载器：复用 pipeline 磁盘读取，缺结果抛 BidWriteError。"""
    from src.pipeline import load_extraction

    return load_extraction(doc_id)


def _single(
    reason: str, tender: Any, warning: str | None = None
) -> ProjectLedgerResult:
    """构造与现状严格一致的单文档降级结果。"""
    warnings = (warning,) if warning else ()
    return ProjectLedgerResult(
        ledger=build_fact_ledger(tender), reason=reason, warnings=warnings
    )


def resolve_project_fact_ledger(
    doc_id: str,
    tender: Any,
    *,
    membership_loader: Callable[[str], list[dict[str, Any]] | None] | None = None,
    extraction_loader: Callable[[str], Any] | None = None,
) -> ProjectLedgerResult:
    """解析文档项目归属并构建事实台账，任何异常路径都软退化单文档。

    降级矩阵见 T-104 规格 §3.3：DB 不可用/查询失败、多项目归属、兄弟文档
    缺抽取结果均回退单文档并带前缀 warning；健康无归属回退单文档但不告警
    （对齐 T-100 空作用域非故障口径）。
    """
    loader = membership_loader or _load_memberships
    extract = extraction_loader or _load_extraction

    try:
        rows = loader(doc_id)
    except Exception as exc:  # noqa: BLE001 - 归属加载失败不阻断写作链路
        logger.warning("项目归属加载失败，回退单文档事实表：%s", exc)
        return _single(REASON_DEGRADED_DB, tender, _DB_WARNING)

    if rows is None:
        return _single(REASON_DEGRADED_DB, tender, _DB_WARNING)
    if not rows:
        return _single(REASON_SINGLE_NO_MEMBERSHIP, tender)

    project_ids = sorted({int(row["project_id"]) for row in rows})
    if len(project_ids) > 1:
        ids_text = "、".join(f"project_id={pid}" for pid in project_ids)
        warning = (
            f"{FACT_LEDGER_WARNING_PREFIX}文档同时归属多个项目（{ids_text}），"
            "不静默择一，已回退单文档事实表"
        )
        return _single(REASON_DEGRADED_MULTI, tender, warning)

    sourced: list[SourcedTender] = []
    for row in rows:
        member_doc_id = str(row["doc_id"])
        try:
            # 当前文档复用入参 tender，避免同一份 extraction.json 重复读盘
            member_tender = tender if member_doc_id == str(doc_id) else extract(
                member_doc_id
            )
            sourced.append(
                SourcedTender(
                    doc_id=member_doc_id,
                    bundle_role=str(row["bundle_role"]),
                    version_index=int(row["version_index"]),
                    tender=member_tender,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 整体降级，避免部分合并漏过滤
            logger.warning(
                "归属文档 %s 抽取结果缺失，回退单文档事实表：%s",
                member_doc_id,
                exc,
            )
            warning = (
                f"{FACT_LEDGER_WARNING_PREFIX}归属文档 {member_doc_id} "
                "缺少结构化抽取结果，已回退单文档事实表"
            )
            return _single(REASON_DEGRADED_MISSING, tender, warning)

    # 局部导入：multidoc 仅项目分支需要，避免包级硬耦合
    from src.extraction.multidoc import (
        build_effective_view,
        clauses_from_tender_document,
    )

    bundles = [
        clauses_from_tender_document(
            item.tender, item.bundle_role, item.version_index
        )
        for item in sourced
    ]
    view = build_effective_view(bundles)
    ledger = build_project_fact_ledger(sourced, view)
    return ProjectLedgerResult(
        ledger=ledger, reason=REASON_PROJECT, warnings=()
    )
