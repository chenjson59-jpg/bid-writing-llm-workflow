"""持久化操作：任务历史与投标人资料的读写（尽力而为，失败不阻断主流程）。

数据库是增强能力而非主链路依赖：写库失败仅记日志，解析/编写不受影响。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select

from src.db.models import BidderProfile, Project, ProjectDocument, TaskHistory
from src.db.session import get_session_factory, run_isolated

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _run_async(coro) -> None:
    """在独立事件循环里运行协程（不与 FastAPI 主循环共享连接）。"""
    run_isolated(coro)


def parse_summary(result: dict[str, Any]) -> dict[str, Any]:
    """从解析任务结果提取历史摘要。"""
    return {
        "doc_id": result.get("doc_id"),
        "doc_type": result.get("doc_type"),
        "pages": result.get("pages"),
        "sections": result.get("sections"),
    }


def bid_summary(bid: dict[str, Any]) -> dict[str, Any]:
    """从编写任务结果提取历史摘要。"""
    return {
        "project_name": bid.get("project_name"),
        "bidder": bid.get("bidder"),
        "total_sections": bid.get("total_sections"),
        "total_words": bid.get("total_words"),
    }


async def upsert_task(
    *,
    job_id: str,
    kind: str,
    doc_id: str | None,
    source_name: str | None,
    status: str,
    options: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    """按 job_id 幂等写入任务记录。"""
    try:
        async with get_session_factory()() as session:
            task = await session.get(TaskHistory, job_id)
            if task is None:
                session.add(
                    TaskHistory(
                        job_id=job_id,
                        kind=kind,
                        doc_id=doc_id,
                        source_name=source_name,
                        status=status,
                        options=options or {},
                        summary=summary,
                        error=error,
                        created_at=_now(),
                    )
                )
            else:
                task.status = status
                if summary is not None:
                    task.summary = summary
                if error is not None:
                    task.error = error
                if status in ("succeeded", "failed"):
                    task.finished_at = _now()
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("任务历史写入失败: %s", exc)


async def finish_task(
    job_id: str,
    status: str,
    summary: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    """任务进入终态时更新记录。"""
    try:
        async with get_session_factory()() as session:
            task = await session.get(TaskHistory, job_id)
            if task is None:
                return
            task.status = status
            task.finished_at = _now()
            if summary is not None:
                task.summary = summary
            if error is not None:
                task.error = error
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("任务历史更新失败: %s", exc)


async def save_profile(company_name: str, data: dict[str, Any]) -> int | None:
    """保存一份投标人资料：同公司名覆盖最近一条，避免每次编写都新增重复记录。

    返回资料 id；数据库不可用时返回 None（调用方据此给出 503 而不是伪装成功）。
    """
    try:
        async with get_session_factory()() as session:
            existing = await session.execute(
                select(BidderProfile)
                .where(BidderProfile.company_name == company_name)
                .order_by(BidderProfile.id.desc())
                .limit(1)
            )
            profile = existing.scalars().first()
            if profile is None:
                profile = BidderProfile(
                    company_name=company_name, data=data, created_at=_now()
                )
                session.add(profile)
            else:
                profile.data = data
            await session.commit()
            return profile.id
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("投标人资料保存失败: %s", exc)
        return None


async def update_profile(profile_id: int, company_name: str, data: dict[str, Any]) -> bool | None:
    """按 id 覆盖资料。True 已更新 / False 不存在 / None 数据库不可用。"""
    try:
        async with get_session_factory()() as session:
            profile = await session.get(BidderProfile, profile_id)
            if profile is None:
                return False
            profile.company_name = company_name
            profile.data = data
            await session.commit()
            return True
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("投标人资料更新失败: %s", exc)
        return None


async def delete_profile(profile_id: int) -> bool | None:
    """按 id 删除资料。True 已删除 / False 不存在 / None 数据库不可用。"""
    try:
        async with get_session_factory()() as session:
            profile = await session.get(BidderProfile, profile_id)
            if profile is None:
                return False
            await session.delete(profile)
            await session.commit()
            return True
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("投标人资料删除失败: %s", exc)
        return None


def _task_to_dict(task: TaskHistory) -> dict[str, Any]:
    return {
        "job_id": task.job_id,
        "kind": task.kind,
        "doc_id": task.doc_id,
        "source_name": task.source_name,
        "status": task.status,
        "options": task.options,
        "summary": task.summary,
        "error": task.error,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }


def _profile_to_dict(profile: BidderProfile) -> dict[str, Any]:
    return {
        "id": profile.id,
        "company_name": profile.company_name,
        "data": profile.data,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
    }


async def list_tasks(limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    """按创建时间倒序返回任务历史。"""
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                select(TaskHistory)
                .order_by(TaskHistory.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
            return [_task_to_dict(t) for t in result.scalars()]
    except Exception as exc:  # noqa: BLE001 - 查询失败返回空，不阻断
        logger.warning("任务历史查询失败: %s", exc)
        return []


async def get_task(job_id: str) -> dict[str, Any] | None:
    """按 job_id 读任务记录（重试时据此还原原参数）。库不可用返回 None。"""
    try:
        async with get_session_factory()() as session:
            task = await session.get(TaskHistory, job_id)
            return _task_to_dict(task) if task is not None else None
    except Exception as exc:  # noqa: BLE001 - 查询失败按不存在处理
        logger.warning("任务记录查询失败: %s", exc)
        return None


async def list_profiles(limit: int = 100) -> list[dict[str, Any]]:
    """按录入倒序返回投标人资料。"""
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                select(BidderProfile).order_by(BidderProfile.id.desc()).limit(limit)
            )
            return [_profile_to_dict(p) for p in result.scalars()]
    except Exception as exc:  # noqa: BLE001 - 查询失败返回空，不阻断
        logger.warning("投标人资料查询失败: %s", exc)
        return []


# ---- 项目容器与项目-文档归属（T-098，失败口径与 profiles 一致） ----


def _project_to_dict(project: Project) -> dict[str, Any]:
    return {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "updated_at": project.updated_at.isoformat() if project.updated_at else None,
    }


def _project_doc_to_dict(doc: ProjectDocument) -> dict[str, Any]:
    return {
        "id": doc.id,
        "project_id": doc.project_id,
        "doc_id": doc.doc_id,
        "bundle_role": doc.bundle_role,
        "version_index": doc.version_index,
        "created_at": doc.created_at.isoformat() if doc.created_at else None,
    }


async def create_project(
    name: str, description: str | None = None
) -> int | None:
    """创建项目，返回新 id；数据库不可用时返回 None。"""
    try:
        async with get_session_factory()() as session:
            project = Project(
                name=name, description=description, created_at=_now()
            )
            session.add(project)
            await session.commit()
            return project.id
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("项目创建失败: %s", exc)
        return None


async def get_project(project_id: int) -> dict[str, Any] | None:
    """按 id 读项目；不存在或库不可用均返回 None（同 get_task 口径）。"""
    try:
        async with get_session_factory()() as session:
            project = await session.get(Project, project_id)
            return _project_to_dict(project) if project is not None else None
    except Exception as exc:  # noqa: BLE001 - 查询失败按不存在处理
        logger.warning("项目查询失败: %s", exc)
        return None


async def list_projects(limit: int = 100) -> list[dict[str, Any]]:
    """按 id 倒序返回项目；查询失败返回空列表。"""
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                select(Project).order_by(Project.id.desc()).limit(limit)
            )
            return [_project_to_dict(p) for p in result.scalars()]
    except Exception as exc:  # noqa: BLE001 - 查询失败返回空，不阻断
        logger.warning("项目列表查询失败: %s", exc)
        return []


async def update_project(
    project_id: int, name: str, description: str | None = None
) -> bool | None:
    """按 id 更新项目名称/描述并刷新 updated_at。True / False 不存在 / None 库不可用。"""
    try:
        async with get_session_factory()() as session:
            project = await session.get(Project, project_id)
            if project is None:
                return False
            project.name = name
            project.description = description
            project.updated_at = _now()
            await session.commit()
            return True
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("项目更新失败: %s", exc)
        return None


async def delete_project(project_id: int) -> bool | None:
    """同事务删除项目及其全部归属行。

    仅删 project / project_document 两表数据库行，不碰 upload/ 文件、解析产物
    与 Chroma 向量（文档生命周期由 DELETE /api/documents 链路负责）。
    True 已删除 / False 不存在 / None 库不可用。
    """
    try:
        async with get_session_factory()() as session:
            project = await session.get(Project, project_id)
            if project is None:
                return False
            await session.execute(
                delete(ProjectDocument).where(
                    ProjectDocument.project_id == project_id
                )
            )
            await session.delete(project)
            await session.commit()
            return True
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("项目删除失败: %s", exc)
        return None


async def attach_document(
    project_id: int,
    doc_id: str,
    bundle_role: str,
    version_index: int = 0,
) -> bool | None:
    """挂载文档到项目：(project_id, doc_id) 已存在则 upsert 角色/版本，不插重复行。

    True 成功 / False 项目不存在 / None 库不可用。仓储层不做文件系统校验。
    """
    try:
        async with get_session_factory()() as session:
            project = await session.get(Project, project_id)
            if project is None:
                return False
            result = await session.execute(
                select(ProjectDocument).where(
                    ProjectDocument.project_id == project_id,
                    ProjectDocument.doc_id == doc_id,
                )
            )
            doc = result.scalars().first()
            if doc is None:
                session.add(
                    ProjectDocument(
                        project_id=project_id,
                        doc_id=doc_id,
                        bundle_role=bundle_role,
                        version_index=version_index,
                        created_at=_now(),
                    )
                )
            else:
                doc.bundle_role = bundle_role
                doc.version_index = version_index
            await session.commit()
            return True
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("文档挂载失败: %s", exc)
        return None


async def detach_document(project_id: int, doc_id: str) -> bool | None:
    """移除一条项目-文档归属。True 成功 / False 归属不存在 / None 库不可用。"""
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                select(ProjectDocument).where(
                    ProjectDocument.project_id == project_id,
                    ProjectDocument.doc_id == doc_id,
                )
            )
            doc = result.scalars().first()
            if doc is None:
                return False
            await session.delete(doc)
            await session.commit()
            return True
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("文档卸载失败: %s", exc)
        return None


async def list_project_documents(project_id: int) -> list[dict[str, Any]]:
    """按 id 正序列出项目下的归属文档；查询失败返回空列表。"""
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                select(ProjectDocument)
                .where(ProjectDocument.project_id == project_id)
                .order_by(ProjectDocument.id)
            )
            return [_project_doc_to_dict(d) for d in result.scalars()]
    except Exception as exc:  # noqa: BLE001 - 查询失败返回空，不阻断
        logger.warning("项目文档查询失败: %s", exc)
        return []


async def list_document_projects(doc_id: str) -> list[dict[str, Any]]:
    """按 id 正序列出某文档的全部项目归属行；未知文档返回空列表。

    与其他仓储函数不同，本函数不内部吞异常：同步写作链路经
    ``run_isolated`` 调用（T-104），连接/查询失败由 run_isolated 统一
    收敛为 None，使「持久层不可用」区别于健康空结果，支撑显式降级。
    """
    async with get_session_factory()() as session:
        result = await session.execute(
            select(ProjectDocument)
            .where(ProjectDocument.doc_id == doc_id)
            .order_by(ProjectDocument.id)
        )
        return [_project_doc_to_dict(d) for d in result.scalars()]


async def delete_document_memberships(doc_id: str) -> int | None:
    """按 doc_id 删除全部项目-文档归属行（T-103），返回删除行数。

    - 单事务 DELETE ... WHERE doc_id = :doc_id，可跨项目删除该文档的全部归属，
      不触碰 project 行、文件系统与向量库；
    - 无匹配行返回 0，天然幂等，重复调用不报错；
    - 失败口径与 profiles/项目仓储一致：try/except + warning 不抛出，
      库不可用返回 None（区别于健康的 0 行）。
    """
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                delete(ProjectDocument).where(ProjectDocument.doc_id == doc_id)
            )
            await session.commit()
            return result.rowcount
    except Exception as exc:  # noqa: BLE001 - 持久化失败不阻断主流程
        logger.warning("项目归属清理失败: %s", exc)
        return None


# ---- 同步包装：供 Celery worker / 线程池 / 同步端点调用 ----

def upsert_task_sync(**kwargs: Any) -> None:
    _run_async(upsert_task(**kwargs))


def finish_task_sync(
    job_id: str,
    status: str,
    summary: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    _run_async(finish_task(job_id, status, summary, error))


def save_profile_sync(company_name: str, data: dict[str, Any]) -> None:
    _run_async(save_profile(company_name, data))


def list_profiles_sync(limit: int = 100) -> list[dict[str, Any]]:
    return run_isolated(list_profiles(limit=limit)) or []


def delete_document_memberships_sync(doc_id: str) -> int | None:
    """同步上下文归属清理（T-103）：路由线程池与 cleanup 脚本的唯一共用入口。

    未配置 database_url 时不可能存在归属行，直接返回 0（无库降级是受支持形态，
    不得误报为故障）；配置库后经 run_isolated 在独立事件循环/引擎中执行，
    故障由 run_isolated 统一收敛为 None。
    """
    from src.config import settings

    if not settings.database_url:
        return 0
    return run_isolated(delete_document_memberships(doc_id))
