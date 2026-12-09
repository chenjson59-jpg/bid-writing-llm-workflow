"""上传、任务查询与健康检查端点。"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile
from fastapi import Path as PathParam

from api import dispatch
from api.schemas import (
    BidAccepted,
    BidCreate,
    BidderProfileItem,
    BidderProfileUpsert,
    HealthResponse,
    JobAccepted,
    JobStatus,
    JobTraceResponse,
    MetricsResponse,
    ParseAccepted,
    PlaceholderFillRequest,
    PlaceholderFillResponse,
    ProjectCreate,
    ProjectDetail,
    ProjectDocumentAttach,
    ProjectDocumentItem,
    ProjectItem,
    ProjectUpdate,
    SectionDetail,
    SectionInfo,
    SectionRewriteRequest,
    SectionUpdate,
    TaskHistoryItem,
)
from src.config import settings
from src.db.profile_sanitize import sanitize_task_for_api
from src.db.repository import (
    attach_document,
    create_project,
    delete_document_memberships_sync,
    delete_profile,
    delete_project,
    detach_document,
    get_project,
    get_task,
    list_profiles,
    list_project_documents,
    list_projects,
    list_tasks,
    save_profile,
    update_profile,
    update_project,
)
from src.errors import BidWriteError, IngestError
from src.observability import job_trace
from src.observability import metrics as job_metrics
from src.pipeline import BIDS_DIR, FILES_DIR, PARSED_DIR, _safe_filename
from src.vectorstore.ingest import delete_document_vectors

router = APIRouter(prefix="/api")

_VERSION = "0.1.0"  # 与 pyproject.toml 保持同步
_PDF_HEADER = b"%PDF"
_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 流式落盘块大小 1 MiB，内存占用与文件大小解耦
_INCOMING = FILES_DIR / ".incoming"
_BID_ID_PATTERN = r"^[0-9a-f]{16}-\d{8}-\d{6}(-\d+)?$"


def _bid_dir_or_404(bid_id: str) -> Path:
    """产物目录必须存在且落在 `BIDS_DIR` 内，避免路径穿越。"""
    target = (BIDS_DIR / bid_id).resolve()
    if not target.is_relative_to(BIDS_DIR.resolve()) or not target.is_dir():
        raise HTTPException(404, "产物不存在")
    return target


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    backend = settings.task_backend
    broker_ok = dispatch.queue_available() if backend == "celery" else None
    return HealthResponse(
        status="ok",
        version=_VERSION,
        task_backend=backend,
        broker_ok=broker_ok,
        worker_ok=dispatch.worker_status(),
        queue_depth=dispatch.queue_depth(),
    )


async def _stream_upload_to_file(file: UploadFile, tmp: Path) -> str:
    """流式读取上传文件并写入临时文件，返回 doc_id（全文 SHA-256 前 16 位）。

    固定块大小读取，常驻内存只与块大小相关；增量哈希与整包哈希同值。
    校验失败或读取异常时清理临时文件后原样抛出。
    """
    max_bytes = settings.api_max_upload_mb * 1024 * 1024
    hasher = hashlib.sha256()
    total = 0
    first_chunk = True
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                # 错误优先级与旧实现一致：大小（413）先于文件头（400）
                if total > max_bytes:
                    raise HTTPException(
                        413, f"文件超过大小上限 {settings.api_max_upload_mb} MB"
                    )
                if first_chunk:
                    if not chunk.startswith(_PDF_HEADER):
                        raise HTTPException(400, "缺少 PDF 文件头")
                    first_chunk = False
                hasher.update(chunk)
                out.write(chunk)
        if first_chunk:
            raise HTTPException(400, "文件为空")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return hasher.hexdigest()[:16]


@router.post("/parse", response_model=ParseAccepted, status_code=202)
async def create_parse(
    file: Annotated[UploadFile, File()],
    parser: Literal["auto", "cloud", "local"] = "auto",
    force: bool = False,
    extract: bool = False,
    ingest: bool = False,
) -> ParseAccepted:
    filename = file.filename or ""
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(400, "仅支持 PDF 文件")

    # 流式落盘：固定块读取 + 增量哈希，避免整文件读入内存（T-018）
    _INCOMING.mkdir(parents=True, exist_ok=True)
    tmp = _INCOMING / f"{uuid.uuid4().hex}.pdf"
    doc_id = await _stream_upload_to_file(file, tmp)

    # 临时文件原子转正，避免残留半成品
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    dest = FILES_DIR / f"{doc_id}_{_safe_filename(filename)}"
    os.replace(tmp, dest)

    if not dispatch.queue_available():
        raise HTTPException(503, "任务队列不可用")
    if dispatch.queue_depth() >= settings.api_max_pending_jobs:
        raise HTTPException(429, "排队任务达到上限")

    options = {"parser": parser, "force": force, "extract": extract, "ingest": ingest}
    job_id = dispatch.submit_parse(str(dest), options, doc_id, filename)

    return ParseAccepted(
        job_id=job_id,
        doc_id=doc_id,
        kind="parse",
        status="pending",
        job_url=f"/api/jobs/{job_id}",
    )


@router.get("/jobs/{job_id}", response_model=JobStatus)
def get_job(job_id: str) -> JobStatus:
    job = dispatch.get_job(job_id)
    if job is None:
        raise HTTPException(404, "任务不存在或已过期")
    return JobStatus(**job)


@router.get("/jobs/{job_id}/trace", response_model=JobTraceResponse)
def get_job_trace(job_id: str) -> JobTraceResponse:
    """任务轨迹：各阶段耗时与终态异常，失败任务据此定位问题阶段。"""
    trace = job_trace(job_id)
    if trace is None:
        raise HTTPException(404, "任务轨迹不存在（任务未执行或日志已清理）")
    return JobTraceResponse(**trace)


@router.get("/metrics", response_model=MetricsResponse)
def get_metrics() -> MetricsResponse:
    """运行指标：队列深度、任务终态分布、平均耗时与最近失败。"""
    backend = settings.task_backend
    snapshot = job_metrics()
    return MetricsResponse(
        task_backend=backend,
        broker_ok=dispatch.queue_available() if backend == "celery" else None,
        worker_ok=dispatch.worker_status(),
        queue_depth=dispatch.queue_depth(),
        jobs_total=snapshot["jobs_total"],
        by_status=snapshot["by_status"],
        by_kind=snapshot["by_kind"],
        avg_duration_ms=snapshot["avg_duration_ms"],
        recent_failures=snapshot["recent_failures"],
    )


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, bool]:
    """取消尚未结束的任务；Celery 用 revoke，local 后端标记取消后丢弃结果。"""
    job = dispatch.get_job(job_id)
    if job is None:
        raise HTTPException(404, "任务不存在或已过期")
    if job.get("status") not in ("pending", "running"):
        raise HTTPException(409, "任务已结束，无法取消")
    if not dispatch.cancel_job(job_id):
        raise HTTPException(409, "任务已结束，无法取消")
    return {"cancelled": True}


@router.post("/jobs/{job_id}/retry", response_model=JobAccepted, status_code=202)
async def retry_job(job_id: str) -> JobAccepted:
    """失败任务带原参数重试，参数取自任务历史（库不可用或记录缺失返回 404）。"""
    task = await get_task(job_id)
    if task is None:
        raise HTTPException(404, "任务记录不存在（数据库不可用或记录已被清理）")
    if task.get("status") != "failed":
        raise HTTPException(409, "仅失败任务可重试")

    kind = task.get("kind") or "parse"
    doc_id = task.get("doc_id") or ""
    options = dict(task.get("options") or {})

    if not dispatch.queue_available():
        raise HTTPException(503, "任务队列不可用")
    if dispatch.queue_depth() >= settings.api_max_pending_jobs:
        raise HTTPException(429, "排队任务达到上限")

    if kind == "bid":
        if not (PARSED_DIR / doc_id / "extraction.json").is_file():
            raise HTTPException(404, "文档没有结构化抽取结果，请重新解析")
        profile = options.pop("profile", None)
        new_id = dispatch.submit_bid(doc_id, profile, options)
    elif kind == "supplement":
        bid_id = task.get("source_name") or ""
        if not (BIDS_DIR / bid_id / "report.json").is_file():
            raise HTTPException(404, "原产物已被清理，无法重试补写")
        new_id = dispatch.submit_supplement(bid_id, doc_id)
    elif kind == "rewrite":
        bid_id = task.get("source_name") or ""
        if not (BIDS_DIR / bid_id / "report.json").is_file():
            raise HTTPException(404, "原产物已被清理，无法重试章节重写")
        new_id = dispatch.submit_section_rewrite(
            bid_id, doc_id, options.get("section_ids")
        )
    else:
        source = None
        if doc_id:
            source = next(iter(sorted(FILES_DIR.glob(f"{doc_id}_*"))), None)
        if source is None:
            raise HTTPException(404, "原始 PDF 已被清理，请重新上传")
        new_id = dispatch.submit_parse(
            str(source), options, doc_id, task.get("source_name") or source.name
        )

    return JobAccepted(
        job_id=new_id,
        doc_id=doc_id,
        kind=kind,
        status="pending",
        job_url=f"/api/jobs/{new_id}",
    )


@router.post("/bids", response_model=BidAccepted, status_code=202)
def create_bid(body: BidCreate) -> BidAccepted:
    extraction = PARSED_DIR / body.doc_id / "extraction.json"
    if not extraction.is_file():
        raise HTTPException(404, "文档没有结构化抽取结果")

    if not dispatch.queue_available():
        raise HTTPException(503, "任务队列不可用")
    if dispatch.queue_depth() >= settings.api_max_pending_jobs:
        raise HTTPException(429, "排队任务达到上限")

    options = {
        "max_revisions": body.max_revisions,
        "min_score": body.min_score,
        "max_sections": body.max_sections,
        "export_word": body.export_word,
    }
    job_id = dispatch.submit_bid(body.doc_id, body.profile, options)

    return BidAccepted(
        job_id=job_id,
        doc_id=body.doc_id,
        kind="bid",
        status="pending",
        job_url=f"/api/jobs/{job_id}",
    )


@router.post("/bids/{bid_id}/supplement", response_model=BidAccepted, status_code=202)
def supplement_bid(
    bid_id: Annotated[str, PathParam(pattern=r"^[0-9a-f]{16}-\d{8}-\d{6}(-\d+)?$")],
) -> BidAccepted:
    """为未覆盖评分因素补写章节，生成新产物（不覆盖原产物）。"""
    from src.bid_writer.supplement import supplement_plan

    if not (BIDS_DIR / bid_id / "report.json").is_file():
        raise HTTPException(404, "产物不存在")
    try:
        factors = supplement_plan(bid_id)
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc
    if not factors:
        raise HTTPException(409, "该产物已覆盖全部评分因素")

    if not dispatch.queue_available():
        raise HTTPException(503, "任务队列不可用")
    if dispatch.queue_depth() >= settings.api_max_pending_jobs:
        raise HTTPException(429, "排队任务达到上限")

    doc_id = bid_id.split("-")[0]
    job_id = dispatch.submit_supplement(bid_id, doc_id)
    return BidAccepted(
        job_id=job_id,
        doc_id=doc_id,
        kind="supplement",
        status="pending",
        job_url=f"/api/jobs/{job_id}",
    )


@router.get("/tasks", response_model=list[TaskHistoryItem])
async def list_task_history(
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[TaskHistoryItem]:
    """任务历史：从数据库读，跨重启可查（尽力而为，库不可用返回空）。"""
    tasks = await list_tasks(limit=limit, offset=offset)
    # T-041：接口层剥离 options.profile 高敏快照；retry 用的 get_task 不经此路径
    return [TaskHistoryItem(**sanitize_task_for_api(item)) for item in tasks]


@router.get("/profiles", response_model=list[BidderProfileItem])
async def list_bidder_profiles(limit: int = 100) -> list[BidderProfileItem]:
    """投标人资料：编写任务提交时落库的公司资料。"""
    profiles = await list_profiles(limit=limit)
    return [BidderProfileItem(**item) for item in profiles]


@router.post("/profiles", response_model=BidderProfileItem, status_code=201)
async def create_bidder_profile(body: BidderProfileUpsert) -> BidderProfileItem:
    """新建资料。公司名已存在时覆盖最近一条（一次录入、多次复用）。"""
    company_name = body.company_name.strip()
    profile_id = await save_profile(company_name, body.data)
    if profile_id is None:
        raise HTTPException(503, "数据库不可用，资料未保存")
    return BidderProfileItem(id=profile_id, company_name=company_name, data=body.data)


@router.put("/profiles/{profile_id}", response_model=BidderProfileItem)
async def update_bidder_profile(
    profile_id: int, body: BidderProfileUpsert
) -> BidderProfileItem:
    company_name = body.company_name.strip()
    updated = await update_profile(profile_id, company_name, body.data)
    if updated is None:
        raise HTTPException(503, "数据库不可用")
    if not updated:
        raise HTTPException(404, "资料不存在")
    return BidderProfileItem(id=profile_id, company_name=company_name, data=body.data)


@router.delete("/profiles/{profile_id}")
async def delete_bidder_profile(profile_id: int) -> dict[str, bool]:
    deleted = await delete_profile(profile_id)
    if deleted is None:
        raise HTTPException(503, "数据库不可用")
    if not deleted:
        raise HTTPException(404, "资料不存在")
    return {"deleted": True}


# ---- 项目容器与项目-文档归属（T-098，同步 CRUD，不进异步任务后端） ----


@router.get("/projects", response_model=list[ProjectItem])
async def list_project_entries(limit: int = 100) -> list[ProjectItem]:
    """项目列表（id 倒序）；库不可用时仓储返回空列表，接口不返 503。"""
    projects = await list_projects(limit=limit)
    return [ProjectItem(**item) for item in projects]


@router.post("/projects", response_model=ProjectItem, status_code=201)
async def create_project_entry(body: ProjectCreate) -> ProjectItem:
    """创建项目。仓储返回 None 表示数据库不可用。"""
    project_id = await create_project(body.name, body.description)
    if project_id is None:
        raise HTTPException(503, "数据库不可用，项目未保存")
    return ProjectItem(
        id=project_id, name=body.name, description=body.description
    )


@router.get("/projects/{project_id}", response_model=ProjectDetail)
async def get_project_entry(project_id: int) -> ProjectDetail:
    """项目详情，含归属文档列表。"""
    project = await get_project(project_id)
    if project is None:
        raise HTTPException(404, "项目不存在")
    documents = await list_project_documents(project_id)
    return ProjectDetail(
        **project,
        documents=[ProjectDocumentItem(**item) for item in documents],
    )


@router.put("/projects/{project_id}", response_model=ProjectItem)
async def update_project_entry(
    project_id: int, body: ProjectUpdate
) -> ProjectItem:
    updated = await update_project(project_id, body.name, body.description)
    if updated is None:
        raise HTTPException(503, "数据库不可用")
    if not updated:
        raise HTTPException(404, "项目不存在")
    return ProjectItem(
        id=project_id, name=body.name, description=body.description
    )


@router.delete("/projects/{project_id}")
async def delete_project_entry(project_id: int) -> dict[str, bool]:
    """删除项目及其文档归属行。

    删除范围仅限 project / project_document 两表的数据库行，不删 upload/
    原始文件、解析产物或 Chroma 向量；文档与向量的生命周期由
    DELETE /api/documents/{doc_id} 链路负责。
    """
    deleted = await delete_project(project_id)
    if deleted is None:
        raise HTTPException(503, "数据库不可用")
    if not deleted:
        raise HTTPException(404, "项目不存在")
    return {"deleted": True}


@router.post(
    "/projects/{project_id}/documents",
    response_model=ProjectDocumentItem,
    status_code=201,
)
async def attach_project_document(
    project_id: int, body: ProjectDocumentAttach
) -> ProjectDocumentItem:
    """挂载已解析文档到项目。

    路由层先校验项目存在与 PARSED_DIR 下 manifest 存在（仓储层保持纯存储，
    不碰文件系统），再按 (project_id, doc_id) upsert 归属关系。
    """
    project = await get_project(project_id)
    if project is None:
        raise HTTPException(404, "项目不存在")
    if not (PARSED_DIR / body.doc_id / "manifest.json").is_file():
        raise HTTPException(404, "文档不存在或尚未解析")
    attached = await attach_document(
        project_id, body.doc_id, body.bundle_role, body.version_index
    )
    if attached is None:
        raise HTTPException(503, "数据库不可用")
    if not attached:
        raise HTTPException(404, "项目不存在")
    return ProjectDocumentItem(
        doc_id=body.doc_id,
        bundle_role=body.bundle_role,
        version_index=body.version_index,
    )


@router.delete("/projects/{project_id}/documents/{doc_id}")
async def detach_project_document(
    project_id: int,
    doc_id: Annotated[str, PathParam(pattern=r"^[0-9a-f]{16}$")],
) -> dict[str, bool]:
    """移除一条项目-文档归属（只删归属行，不删文档本身）。"""
    detached = await detach_document(project_id, doc_id)
    if detached is None:
        raise HTTPException(503, "数据库不可用")
    if not detached:
        raise HTTPException(404, "项目或文档归属不存在")
    return {"deleted": True}


@router.delete("/documents/{doc_id}")
@router.delete("/documents/{doc_id}")
def delete_document(
    doc_id: Annotated[str, PathParam(pattern=r"^[0-9a-f]{16}$")],
) -> dict[str, bool]:
    """删除文档的向量片段、项目归属行、解析结果与上传原件（T-016/T-103）。"""
    parsed = PARSED_DIR / doc_id
    originals = list(FILES_DIR.glob(f"{doc_id}_*")) if FILES_DIR.is_dir() else []
    if not parsed.is_dir() and not originals:
        raise HTTPException(404, "文档不存在")
    # 先清向量再删磁盘文件：向量失败时显式 503 且文件保留，可安全重试（AGENTS.md 5.3）
    try:
        delete_document_vectors(doc_id)
    except IngestError as exc:
        raise HTTPException(503, "向量索引清理失败，已保留文件，请稍后重试") from exc
    # 归属清理（T-103）：位于向量清理之后、磁盘删除之前；失败返 503 且文件保留，
    # 向量删除与归属 DELETE 均幂等，重试同一请求可收敛，不产生半删假成功。
    if delete_document_memberships_sync(doc_id) is None:
        raise HTTPException(503, "项目归属清理失败，已保留文件，请稍后重试")

    if parsed.is_dir():
        shutil.rmtree(parsed)
    for path in originals:
        path.unlink(missing_ok=True)
    return {"deleted": True}


@router.delete("/bids/{bid_id}")
def delete_bid(
    bid_id: Annotated[str, PathParam(pattern=r"^[0-9a-f]{16}-\d{8}-\d{6}(-\d+)?$")],
) -> dict[str, bool]:
    """删除一整套标书产物（只删产物目录，不动原始招标文件）。"""
    target = (BIDS_DIR / bid_id).resolve()
    if not target.is_relative_to(BIDS_DIR.resolve()) or not target.is_dir():
        raise HTTPException(404, "产物不存在")
    shutil.rmtree(target)
    return {"deleted": True}


# ---- 章节级编辑、重写与锁定（P1-2）----


@router.get("/bids/{bid_id}/sections", response_model=list[SectionInfo])
def list_bid_sections(
    bid_id: Annotated[str, PathParam(pattern=_BID_ID_PATTERN)],
) -> list[SectionInfo]:
    """章节列表：顺序、锁定状态、字数与占位符数量。"""
    from src.bid_writer.sections import section_infos

    bid_dir = _bid_dir_or_404(bid_id)
    try:
        infos = section_infos(bid_dir)
    except BidWriteError as exc:
        raise HTTPException(422, str(exc)) from exc
    return [SectionInfo(**info) for info in infos]


@router.get("/bids/{bid_id}/sections/{section_id}", response_model=SectionDetail)
def get_bid_section(
    bid_id: Annotated[str, PathParam(pattern=_BID_ID_PATTERN)],
    section_id: str,
) -> SectionDetail:
    """单章详情，供编辑弹窗回填正文。"""
    from src.bid_writer.sections import section_detail

    bid_dir = _bid_dir_or_404(bid_id)
    try:
        detail = section_detail(bid_dir, section_id)
    except BidWriteError as exc:
        raise HTTPException(404, str(exc)) from exc
    return SectionDetail(**detail)


@router.put("/bids/{bid_id}/sections/{section_id}")
def save_bid_section(
    bid_id: Annotated[str, PathParam(pattern=_BID_ID_PATTERN)],
    section_id: str,
    body: SectionUpdate,
) -> dict[str, Any]:
    """保存单章正文 / 切换锁定，并刷新整套产物（返回最新摘要）。"""
    from src.bid_writer.sections import save_section

    if body.markdown is None and body.locked is None:
        raise HTTPException(422, "markdown 与 locked 至少提供一个")
    bid_dir = _bid_dir_or_404(bid_id)
    try:
        report = save_section(bid_dir, section_id, body.markdown, locked=body.locked)
    except BidWriteError as exc:
        raise HTTPException(422, str(exc)) from exc
    return report.summary()


@router.get("/bids/{bid_id}/sections/{section_id}/file")
def download_bid_section(
    bid_id: Annotated[str, PathParam(pattern=_BID_ID_PATTERN)],
    section_id: str,
) -> Response:
    """导出单章 Markdown（附件下载）。"""
    from src.bid_writer.sections import section_detail

    bid_dir = _bid_dir_or_404(bid_id)
    try:
        detail = section_detail(bid_dir, section_id)
    except BidWriteError as exc:
        raise HTTPException(404, str(exc)) from exc
    filename = f"{detail['order']:02d}-{detail['title']}.md".replace("/", "_")
    return Response(
        detail["markdown"],
        media_type="text/markdown",
        headers={
            # 中文文件名需按 RFC 5987 编码，否则响应头 latin-1 编码会报错
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        },
    )


@router.post("/bids/{bid_id}/sections/rewrite", response_model=BidAccepted, status_code=202)
def rewrite_bid_sections(
    bid_id: Annotated[str, PathParam(pattern=_BID_ID_PATTERN)],
    body: SectionRewriteRequest,
) -> BidAccepted:
    """重写指定章节（默认全部未锁定章节），锁定章节保持不变。"""
    if not (BIDS_DIR / bid_id / "report.json").is_file():
        raise HTTPException(404, "产物不存在")
    if not dispatch.queue_available():
        raise HTTPException(503, "任务队列不可用")
    if dispatch.queue_depth() >= settings.api_max_pending_jobs:
        raise HTTPException(429, "排队任务达到上限")

    doc_id = bid_id.split("-")[0]
    job_id = dispatch.submit_section_rewrite(bid_id, doc_id, body.section_ids)
    return BidAccepted(
        job_id=job_id,
        doc_id=doc_id,
        kind="rewrite",
        status="pending",
        job_url=f"/api/jobs/{job_id}",
    )


@router.post(
    "/bids/{bid_id}/sections/fill-placeholders",
    response_model=PlaceholderFillResponse,
)
def fill_bid_placeholders(
    bid_id: Annotated[str, PathParam(pattern=_BID_ID_PATTERN)],
    body: PlaceholderFillRequest,
) -> PlaceholderFillResponse:
    """标书级占位符批量回填：一次请求逐章替换，只重建一次整套产物。"""
    from src.bid_writer.sections import fill_placeholders

    bid_dir = _bid_dir_or_404(bid_id)
    try:
        result = fill_placeholders(
            bid_dir,
            [item.model_dump() for item in body.items],
            lock=body.lock,
        )
    except BidWriteError as exc:
        raise HTTPException(422, str(exc)) from exc
    return PlaceholderFillResponse(**result)
