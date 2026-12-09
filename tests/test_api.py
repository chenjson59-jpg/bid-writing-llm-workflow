"""接口层测试：状态映射、进度节流、上传校验与端点。"""
import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import dispatch
from api.jobs import map_state
from src import tasks
from src.bid_writer.schema import BidReport

# ---- 状态映射（A22）----


def test_map_state():
    assert map_state("PENDING") == "pending"
    assert map_state("RECEIVED") == "pending"
    assert map_state("STARTED") == "running"
    assert map_state("PROGRESS") == "running"
    assert map_state("RETRY") == "running"
    assert map_state("SUCCESS") == "succeeded"
    assert map_state("FAILURE") == "failed"
    assert map_state("REVOKED") == "failed"
    assert map_state("未知") == "running"


# ---- 进度节流（A22）----


def test_progress_reporter_throttle(monkeypatch):
    calls: list[list[str]] = []
    reporter = tasks.ProgressReporter(calls.append)
    clock = [0.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])

    reporter.report("a")  # 0.0 - 0.0 < 0.5，不 flush
    assert calls == []

    clock[0] = 0.6
    reporter.report("b")  # 0.6 - 0.0 >= 0.5，flush
    assert calls == [["a", "b"]]
    assert reporter.snapshot() == ["a", "b"]


def test_progress_reporter_swallows_sink_error(monkeypatch):
    def boom(_messages):
        raise RuntimeError("上报失败")

    reporter = tasks.ProgressReporter(boom)
    clock = [1.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])
    reporter.report("x")  # 不抛异常，主任务继续
    assert reporter.snapshot() == ["x"]


# ---- 上传校验 ----


def test_parse_rejects_non_pdf(client):
    resp = client.post(
        "/api/parse", files={"file": ("a.txt", b"%PDF-1.4", "text/plain")}
    )
    assert resp.status_code == 400


def test_parse_rejects_empty(client):
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"", "application/pdf")}
    )
    assert resp.status_code == 400


def test_parse_rejects_bad_header(client):
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"not a pdf", "application/pdf")}
    )
    assert resp.status_code == 400


def test_parse_rejects_oversize(client, monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "api_max_upload_mb", 0)
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    assert resp.status_code == 413


def test_parse_missing_file(client):
    resp = client.post("/api/parse")
    assert resp.status_code == 422


# ---- 流式落盘（T-018）----


def _incoming_pdf_residue() -> list:
    from api import routes

    return list(routes._INCOMING.glob("*.pdf"))


def test_parse_streams_multichunk_large_file(client, monkeypatch):
    from api import routes

    monkeypatch.setattr(tasks, "run_parse", lambda *a, **k: _FakeDoc())
    # 超过 1 MiB 的流式读取块大小，强制 read 循环至少两轮
    content = b"%PDF-1.4" + b"x" * (1024 * 1024 + 128)
    resp = client.post(
        "/api/parse", files={"file": ("big.pdf", content, "application/pdf")}
    )
    assert resp.status_code == 202
    data = resp.json()
    # 增量哈希必须与整包哈希逐字节一致
    assert data["doc_id"] == hashlib.sha256(content).hexdigest()[:16]

    dests = list(routes.FILES_DIR.glob("*.pdf"))
    assert len(dests) == 1
    assert dests[0].read_bytes() == content
    assert _incoming_pdf_residue() == []


def test_parse_oversize_mid_stream_cleans_tmp(client, monkeypatch):
    from api import routes
    from src.config import settings

    monkeypatch.setattr(settings, "api_max_upload_mb", 1)
    # 首块 1 MiB 不超限，第二块累计超限，覆盖中途中止路径
    content = b"%PDF-1.4" + b"x" * (1024 * 1024 + 256)
    resp = client.post(
        "/api/parse", files={"file": ("big.pdf", content, "application/pdf")}
    )
    assert resp.status_code == 413
    assert _incoming_pdf_residue() == []
    assert list(routes.FILES_DIR.glob("*.pdf")) == []
    # 超限时不得提交任务
    assert client.get("/api/metrics").json()["jobs_total"] == 0


def test_parse_bad_header_cleans_tmp(client):
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"not a pdf", "application/pdf")}
    )
    assert resp.status_code == 400
    assert _incoming_pdf_residue() == []


def test_parse_empty_cleans_tmp(client):
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"", "application/pdf")}
    )
    assert resp.status_code == 400
    assert _incoming_pdf_residue() == []


def test_parse_never_reads_whole_file_at_once(client, monkeypatch):
    """回归守卫：上传处理禁止整文件 read，只允许固定块大小的定长 read。"""
    from starlette.datastructures import UploadFile

    orig_read = UploadFile.read

    async def guarded_read(self, size: int = -1):
        if size is None or size < 0:
            raise AssertionError("上传处理禁止整文件 read，必须固定块大小流式读取")
        return await orig_read(self, size)

    monkeypatch.setattr(UploadFile, "read", guarded_read)
    monkeypatch.setattr(tasks, "run_parse", lambda *a, **k: _FakeDoc())

    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    assert resp.status_code == 202


# ---- 提交与轮询 ----


@dataclass
class _FakeDoc:
    doc_id: str = "0123456789abcdef"
    doc_type: str = "tender_file"
    parser: str = "local"
    pages: int = 1
    sections: list = field(default_factory=list)
    source_name: str = "a.pdf"


def test_parse_submit_and_poll(client, monkeypatch):
    monkeypatch.setattr(tasks, "run_parse", lambda *a, **k: _FakeDoc())

    content = b"%PDF-1.4 test"
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", content, "application/pdf")}
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["kind"] == "parse"
    assert data["doc_id"] == hashlib.sha256(content).hexdigest()[:16]
    assert data["job_url"] == f"/api/jobs/{data['job_id']}"

    job = _poll(client, data["job_id"])
    assert job["status"] == "succeeded"
    assert job["result"]["doc_id"] == "0123456789abcdef"


def test_parse_task_failure(client, monkeypatch):
    def boom(*a, **k):
        raise ValueError("解析失败")

    monkeypatch.setattr(tasks, "run_parse", boom)
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    assert resp.status_code == 202

    job = _poll(client, resp.json()["job_id"])
    assert job["status"] == "failed"
    assert job["error_type"] == "ValueError"


def _poll(client: TestClient, job_id: str) -> dict:
    for _ in range(200):
        resp = client.get(f"/api/jobs/{job_id}")
        data = resp.json()
        if data["status"] in ("succeeded", "failed"):
            return data
        time.sleep(0.01)
    return data


def test_get_job_not_found(client):
    resp = client.get("/api/jobs/0000000000000000")
    assert resp.status_code == 404


# ---- 健康检查 ----


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["task_backend"] == "local"
    assert data["broker_ok"] is None
    # local 后端无独立 worker，健康检查按「就绪」返回，前端据此显示绿点
    assert data["worker_ok"] is True
    assert data["queue_depth"] == 0


# ---- 投标人资料库 ----


def test_profile_create_update_delete(client, monkeypatch):
    from api import routes

    async def fake_save(company_name, data):
        assert company_name == "示例公司"  # 服务端会 strip
        return 7

    async def fake_update(profile_id, company_name, data):
        return profile_id == 7

    async def fake_delete(profile_id):
        return profile_id == 7

    monkeypatch.setattr(routes, "save_profile", fake_save)
    monkeypatch.setattr(routes, "update_profile", fake_update)
    monkeypatch.setattr(routes, "delete_profile", fake_delete)

    resp = client.post(
        "/api/profiles", json={"company_name": " 示例公司 ", "data": {"address": "北京"}}
    )
    assert resp.status_code == 201
    assert resp.json()["id"] == 7
    assert resp.json()["company_name"] == "示例公司"

    assert client.put(
        "/api/profiles/7", json={"company_name": "示例公司", "data": {}}
    ).status_code == 200
    assert client.put(
        "/api/profiles/8", json={"company_name": "示例公司", "data": {}}
    ).status_code == 404

    resp = client.delete("/api/profiles/7")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    assert client.delete("/api/profiles/8").status_code == 404


def test_profile_empty_company_name(client):
    resp = client.post("/api/profiles", json={"company_name": "  ", "data": {}})
    assert resp.status_code == 422


def test_profile_db_unavailable(client, monkeypatch):
    from api import routes

    async def broken_save(company_name, data):
        return None

    monkeypatch.setattr(routes, "save_profile", broken_save)
    resp = client.post("/api/profiles", json={"company_name": "示例公司", "data": {}})
    assert resp.status_code == 503


# ---- 文档库与预览 ----


def test_documents_empty(client):
    resp = client.get("/api/documents")
    assert resp.status_code == 200
    assert resp.json() == []


def test_markdown_invalid_doc_id(client):
    resp = client.get("/api/documents/xyz/markdown")
    assert resp.status_code == 422


def test_markdown_not_found(client):
    resp = client.get("/api/documents/0123456789abcdef/markdown")
    assert resp.status_code == 404


# ---- 抽取结果人工校正（P1-10）----

_REVIEW_DOC = "0123456789abcdef"


def _write_extraction(backend) -> None:
    """写入一份可编辑的解析产物与 manifest，供文档库与抽取接口使用。"""
    parsed = backend / "upload" / "parsed" / _REVIEW_DOC
    parsed.mkdir(parents=True)
    (parsed / "manifest.json").write_text(
        json.dumps(
            {
                "source_name": "招标文件.pdf",
                "doc_type": "招标文件",
                "parser": "local",
                "pages": 2,
                "sections": [{"title": "第一章 投标邀请"}],
                "parsed_at": "2026-10-22T00:00:00+00:00",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (parsed / "extraction.json").write_text(
        json.dumps(
            {
                "project_name": "测试项目",
                "tender_no": "TEST-001",
                "evaluation_factors": [
                    {"name": "投标报价", "category": "报价", "score": 30, "source_quote": ""}
                ],
                "qualifications": [],
                "bid_format_items": [{"title": "投标函", "content": ""}],
                "extraction_meta": {"model": "fake", "calls": 1},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_extraction_invalid_doc_id(client):
    assert client.get("/api/documents/xyz/extraction").status_code == 422


def test_extraction_not_found(client):
    assert client.get(f"/api/documents/{_REVIEW_DOC}/extraction").status_code == 404


def test_extraction_save_marks_reviewed(client, local_backend):
    _write_extraction(local_backend)
    detail = client.get(f"/api/documents/{_REVIEW_DOC}/extraction").json()
    assert detail["reviewed_at"] is None
    assert detail["basic"]["project_name"] == "测试项目"
    assert client.get("/api/documents").json()[0]["extraction_reviewed"] is False

    body = {
        "basic": {"project_name": "测试项目（已核对）", "tender_no": "TEST-001"},
        "evaluation_factors": [
            {"category": "技术类", "name": " 技术方案 ", "score": 20, "source_quote": "第二章"}
        ],
        "qualification_items": [],
        "bid_format_items": [{"title": "投标函", "content": ""}],
    }
    resp = client.put(f"/api/documents/{_REVIEW_DOC}/extraction", json=body)
    assert resp.status_code == 200
    saved = resp.json()
    assert saved["reviewed_at"]
    # 类别归一化 + 名称去空白
    assert saved["evaluation_factors"][0]["category"] == "技术"
    assert saved["evaluation_factors"][0]["name"] == "技术方案"
    assert saved["basic"]["project_name"] == "测试项目（已核对）"
    # 未编辑的抽取信息原样保留
    assert saved["extraction_meta"]["model"] == "fake"
    assert client.get("/api/documents").json()[0]["extraction_reviewed"] is True


def test_extraction_rejects_empty_name(client, local_backend):
    _write_extraction(local_backend)
    body = {
        "basic": {},
        "evaluation_factors": [{"category": "技术", "name": "   ", "score": 10}],
        "qualification_items": [],
        "bid_format_items": [],
    }
    assert client.put(f"/api/documents/{_REVIEW_DOC}/extraction", json=body).status_code == 422


def test_extraction_too_many_items(client, local_backend):
    _write_extraction(local_backend)
    body = {
        "basic": {},
        "evaluation_factors": [
            {"category": "技术", "name": f"因素{i}", "score": 1} for i in range(201)
        ],
        "qualification_items": [],
        "bid_format_items": [],
    }
    assert client.put(f"/api/documents/{_REVIEW_DOC}/extraction", json=body).status_code == 422


# ---- 投标编写 ----

def test_bids_requires_extraction(client):
    resp = client.post("/api/bids", json={"doc_id": "0123456789abcdef"})
    assert resp.status_code == 404


def test_bids_invalid_doc_id(client):
    resp = client.post("/api/bids", json={"doc_id": "xyz"})
    assert resp.status_code == 422


def test_bids_submit_and_poll(client, monkeypatch, local_backend):
    parsed = local_backend / "upload" / "parsed" / "0123456789abcdef"
    parsed.mkdir(parents=True)
    (parsed / "extraction.json").write_text("{}", encoding="utf-8")

    def fake_run_bid_writer(doc_id, profile=None, options=None, report=None):
        return BidReport(
            doc_id=doc_id,
            project_name="测试项目",
            bidder="测试公司",
            generated_at="2026-10-22T00:00:00+08:00",
            total_sections=1,
            total_words=100,
        )

    monkeypatch.setattr(tasks, "run_bid_writer", fake_run_bid_writer)

    resp = client.post(
        "/api/bids",
        json={"doc_id": "0123456789abcdef", "profile": {"company_name": "测试公司"}},
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["kind"] == "bid"
    assert data["doc_id"] == "0123456789abcdef"

    job = _poll(client, data["job_id"])
    assert job["status"] == "succeeded"
    assert job["bid"]["project_name"] == "测试项目"
    assert job["bid"]["bidder"] == "测试公司"


def test_bids_history(client, local_backend):
    bids_dir = local_backend / "upload" / "bids"
    bid_dir = bids_dir / "0123456789abcdef-20261022-120000"
    bid_dir.mkdir(parents=True)
    report = BidReport(
        doc_id="0123456789abcdef",
        project_name="测试项目",
        bidder="测试公司",
        generated_at="2026-10-22T12:00:00+08:00",
        total_sections=1,
        total_words=100,
        output_dir=str(bid_dir),
        markdown_path=str(bid_dir / "bid.md"),
    )
    (bid_dir / "report.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False), encoding="utf-8"
    )

    resp = client.get("/api/bids")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["bid_id"] == "0123456789abcdef-20261022-120000"
    assert data[0]["summary"]["project_name"] == "测试项目"


def test_bids_file_download(client, local_backend):
    bids_dir = local_backend / "upload" / "bids"
    bid_dir = bids_dir / "0123456789abcdef-20261022-120000"
    bid_dir.mkdir(parents=True)
    (bid_dir / "bid.md").write_text("# 标题", encoding="utf-8")

    resp = client.get("/api/bids/0123456789abcdef-20261022-120000/files/bid.md")
    assert resp.status_code == 200
    assert resp.text == "# 标题"

    resp = client.get("/api/bids/0123456789abcdef-20261022-120000/files/hack.exe")
    assert resp.status_code == 404

    resp = client.get("/api/bids/xyz/files/bid.md")
    assert resp.status_code == 422


# ---- 补写未覆盖评分因素（P1-1）----

_SUPPLEMENT_BID = "0123456789abcdef-20261022-120000"


def _write_coverage(bids_dir, *, covered: bool) -> None:
    bid_dir = bids_dir / _SUPPLEMENT_BID
    bid_dir.mkdir(parents=True)
    report = {
        "doc_id": "0123456789abcdef",
        "project_name": "示例项目",
        "bidder": "测试公司",
        "evaluation_coverage": [
            {
                "name": "财务状况",
                "category": "商务",
                "score": 5,
                "covered": covered,
                "section_id": "section_1" if covered else None,
            }
        ],
    }
    (bid_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )


def test_supplement_unknown_bid(client):
    resp = client.post(f"/api/bids/{_SUPPLEMENT_BID}/supplement")
    assert resp.status_code == 404


def test_supplement_fully_covered(client, local_backend):
    _write_coverage(local_backend / "upload" / "bids", covered=True)
    resp = client.post(f"/api/bids/{_SUPPLEMENT_BID}/supplement")
    assert resp.status_code == 409
    assert "已覆盖全部评分因素" in resp.json()["detail"]


def test_supplement_submits_job(client, local_backend, monkeypatch):
    _write_coverage(local_backend / "upload" / "bids", covered=False)
    monkeypatch.setattr(dispatch, "submit_supplement", lambda bid_id, doc_id: "job-supp")
    resp = client.post(f"/api/bids/{_SUPPLEMENT_BID}/supplement")

    assert resp.status_code == 202
    body = resp.json()
    assert body["job_id"] == "job-supp"
    assert body["kind"] == "supplement"
    assert body["doc_id"] == "0123456789abcdef"


# ---- 任务取消与重试（P1-4）----

_DOC_ID = "0123456789abcdef"
_OLD_JOB = "0123456789abcdef0123456789abcdef"


def test_cancel_unknown_job(client):
    resp = client.post("/api/jobs/0000000000000000/cancel")
    assert resp.status_code == 404


def test_cancel_finished_job(client, monkeypatch):
    monkeypatch.setattr(tasks, "run_parse", lambda *a, **k: _FakeDoc())
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    job_id = resp.json()["job_id"]
    _poll(client, job_id)

    resp = client.post(f"/api/jobs/{job_id}/cancel")
    assert resp.status_code == 409
    assert "已结束" in resp.json()["detail"]


def test_cancel_running_job(client, monkeypatch):
    def slow(*a, **k):
        time.sleep(0.3)
        return _FakeDoc()

    monkeypatch.setattr(tasks, "run_parse", slow)
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    job_id = resp.json()["job_id"]

    resp = client.post(f"/api/jobs/{job_id}/cancel")
    assert resp.status_code == 200
    assert resp.json()["cancelled"] is True

    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert job["error"] == "任务已取消"

    # 后台线程跑完后不得把状态覆盖回 succeeded
    time.sleep(0.5)
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed"


def _failed_task(**overrides) -> dict:
    task = {
        "job_id": _OLD_JOB,
        "kind": "parse",
        "doc_id": _DOC_ID,
        "source_name": "a.pdf",
        "status": "failed",
        "options": {"parser": "local", "force": False, "extract": False, "ingest": False},
        "summary": None,
        "error": "解析失败",
        "created_at": None,
        "finished_at": None,
    }
    task.update(overrides)
    return task


def test_retry_unknown_task(client, monkeypatch):
    from api import routes

    async def missing(job_id):
        return None

    monkeypatch.setattr(routes, "get_task", missing)
    assert client.post(f"/api/jobs/{_OLD_JOB}/retry").status_code == 404


def test_retry_requires_failed_status(client, monkeypatch):
    from api import routes

    async def finished(job_id):
        return _failed_task(status="succeeded")

    monkeypatch.setattr(routes, "get_task", finished)
    resp = client.post(f"/api/jobs/{_OLD_JOB}/retry")
    assert resp.status_code == 409
    assert "仅失败任务可重试" in resp.json()["detail"]


def test_retry_parse_resubmits(client, monkeypatch, local_backend):
    from api import routes

    async def failed(job_id):
        return _failed_task()

    monkeypatch.setattr(routes, "get_task", failed)
    monkeypatch.setattr(tasks, "run_parse", lambda *a, **k: _FakeDoc())
    files = local_backend / "upload" / "files"
    files.mkdir(parents=True)
    (files / f"{_DOC_ID}_a.pdf").write_bytes(b"%PDF-1.4")

    resp = client.post(f"/api/jobs/{_OLD_JOB}/retry")
    assert resp.status_code == 202
    body = resp.json()
    assert body["kind"] == "parse"
    assert body["job_id"] != _OLD_JOB
    assert _poll(client, body["job_id"])["status"] == "succeeded"


def test_retry_parse_source_missing(client, monkeypatch):
    from api import routes

    async def failed(job_id):
        return _failed_task()

    monkeypatch.setattr(routes, "get_task", failed)
    resp = client.post(f"/api/jobs/{_OLD_JOB}/retry")
    assert resp.status_code == 404
    assert "重新上传" in resp.json()["detail"]


# ---- 删除文档与产物（P1-7）----


def test_delete_document(client, local_backend, monkeypatch):
    from api import routes

    vector_calls: list[str] = []

    def fake_delete_vectors(doc_id: str) -> int:
        vector_calls.append(doc_id)
        return 2

    monkeypatch.setattr(routes, "delete_document_vectors", fake_delete_vectors)

    parsed = local_backend / "upload" / "parsed" / _DOC_ID
    parsed.mkdir(parents=True)
    (parsed / "content.md").write_text("# 内容", encoding="utf-8")
    files = local_backend / "upload" / "files"
    files.mkdir(parents=True)
    original = files / f"{_DOC_ID}_a.pdf"
    original.write_bytes(b"%PDF-1.4")

    resp = client.delete(f"/api/documents/{_DOC_ID}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    assert not parsed.exists()
    assert not original.exists()
    # 删文档必须先级联清向量，且只调用一次
    assert vector_calls == [_DOC_ID]

    # 重复删除 404 在向量清理之前短路；非法 id 422 不进入删除逻辑
    assert client.delete(f"/api/documents/{_DOC_ID}").status_code == 404
    assert client.delete("/api/documents/xyz").status_code == 422
    assert vector_calls == [_DOC_ID]


def test_delete_document_vector_failure_keeps_files(client, local_backend, monkeypatch):
    from api import routes
    from src.errors import IngestError

    def broken_delete_vectors(doc_id: str) -> int:
        raise IngestError("chroma 持久化目录不可用")

    monkeypatch.setattr(routes, "delete_document_vectors", broken_delete_vectors)

    parsed = local_backend / "upload" / "parsed" / _DOC_ID
    parsed.mkdir(parents=True)
    (parsed / "content.md").write_text("# 内容", encoding="utf-8")
    files = local_backend / "upload" / "files"
    files.mkdir(parents=True)
    original = files / f"{_DOC_ID}_a.pdf"
    original.write_bytes(b"%PDF-1.4")

    resp = client.delete(f"/api/documents/{_DOC_ID}")
    assert resp.status_code == 503
    # 向量失败时磁盘文件必须保留，允许用户重试
    assert parsed.is_dir()
    assert original.is_file()


def test_delete_document_cascades_project_memberships(
    client, local_backend, monkeypatch, tmp_path
):
    """T-103：删文档后该 doc_id 的全部 project_document 归属行必须级联消失。"""
    from datetime import UTC, datetime

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from api import routes
    from src.config import settings
    from src.db import Base
    from src.db.models import ProjectDocument

    db_file = tmp_path / "membership.db"
    url = f"sqlite+aiosqlite:///{db_file}"
    now = datetime.now(UTC)
    other_doc = "fedcba9876543210"

    async def _seed() -> None:
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add_all(
                [
                    ProjectDocument(
                        project_id=1,
                        doc_id=_DOC_ID,
                        bundle_role="main_tender",
                        version_index=0,
                        created_at=now,
                    ),
                    ProjectDocument(
                        project_id=2,
                        doc_id=_DOC_ID,
                        bundle_role="addendum",
                        version_index=1,
                        created_at=now,
                    ),
                    ProjectDocument(
                        project_id=1,
                        doc_id=other_doc,
                        bundle_role="bill_of_quantities",
                        version_index=0,
                        created_at=now,
                    ),
                ]
            )
            await session.commit()
        await engine.dispose()

    asyncio.run(_seed())
    # conftest 默认清空 database_url；本用例接入临时 SQLite 验证真实仓储链路
    monkeypatch.setattr(settings, "database_url", url)

    parsed = local_backend / "upload" / "parsed" / _DOC_ID
    parsed.mkdir(parents=True)
    (parsed / "content.md").write_text("# 内容", encoding="utf-8")
    files = local_backend / "upload" / "files"
    files.mkdir(parents=True)
    original = files / f"{_DOC_ID}_a.pdf"
    original.write_bytes(b"%PDF-1.4")

    vector_calls: list[str] = []
    monkeypatch.setattr(
        routes,
        "delete_document_vectors",
        lambda doc_id: vector_calls.append(doc_id) or 0,
    )

    resp = client.delete(f"/api/documents/{_DOC_ID}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    assert vector_calls == [_DOC_ID]
    assert not parsed.exists()
    assert not original.exists()

    async def _remaining() -> list[tuple[int, str]]:
        engine = create_async_engine(url)
        try:
            async with engine.connect() as conn:
                result = await conn.execute(
                    text("SELECT project_id, doc_id FROM project_document ORDER BY id")
                )
                return [(row[0], row[1]) for row in result.all()]
        finally:
            await engine.dispose()

    # 目标 doc_id 两行（跨项目）消失，其他 doc_id 行保留
    assert asyncio.run(_remaining()) == [(1, other_doc)]


def test_delete_document_order_vectors_memberships_then_disk(
    client, local_backend, monkeypatch
):
    """T-103：删除顺序固定为向量 → 归属 → 磁盘；归属清理执行时文件必须仍在。"""
    from api import routes

    sequence: list[str] = []
    monkeypatch.setattr(
        routes,
        "delete_document_vectors",
        lambda doc_id: sequence.append("vectors") or 2,
    )

    parsed = local_backend / "upload" / "parsed" / _DOC_ID
    parsed.mkdir(parents=True)
    (parsed / "content.md").write_text("# 内容", encoding="utf-8")

    def _cleanup_memberships(doc_id: str) -> int:
        sequence.append("memberships")
        # 归属清理严格先于磁盘删除：此刻解析目录必须仍存在
        assert parsed.is_dir()
        return 1

    monkeypatch.setattr(routes, "delete_document_memberships_sync", _cleanup_memberships)

    resp = client.delete(f"/api/documents/{_DOC_ID}")
    assert resp.status_code == 200
    assert sequence == ["vectors", "memberships"]
    assert not parsed.exists()


def test_delete_document_membership_failure_keeps_files(
    client, local_backend, monkeypatch
):
    """T-103：归属清理失败返回 503，磁盘文件保留；向量步骤已执行，凭幂等可重试。"""
    from api import routes

    vector_calls: list[str] = []
    monkeypatch.setattr(
        routes,
        "delete_document_vectors",
        lambda doc_id: vector_calls.append(doc_id) or 1,
    )
    monkeypatch.setattr(
        routes, "delete_document_memberships_sync", lambda doc_id: None
    )

    parsed = local_backend / "upload" / "parsed" / _DOC_ID
    parsed.mkdir(parents=True)
    (parsed / "content.md").write_text("# 内容", encoding="utf-8")
    files = local_backend / "upload" / "files"
    files.mkdir(parents=True)
    original = files / f"{_DOC_ID}_a.pdf"
    original.write_bytes(b"%PDF-1.4")

    resp = client.delete(f"/api/documents/{_DOC_ID}")
    assert resp.status_code == 503
    assert "归属" in resp.json()["detail"]
    assert vector_calls == [_DOC_ID]
    # 归属失败时磁盘现场完整保留，允许重试同一请求
    assert parsed.is_dir()
    assert original.is_file()


def test_delete_document_route_registered_once():
    """T-106：DELETE /api/documents/{doc_id} 只能注册一次，杜绝重复装饰器。"""
    from api.routes import router

    matches = [
        route
        for route in router.routes
        if getattr(route, "path", None) == "/api/documents/{doc_id}"
        and "DELETE" in getattr(route, "methods", set())
    ]
    assert len(matches) == 1
    assert matches[0].name == "delete_document"


def test_delete_bid(client, local_backend):
    bid_dir = local_backend / "upload" / "bids" / _SUPPLEMENT_BID
    bid_dir.mkdir(parents=True)
    (bid_dir / "bid.md").write_text("# 标题", encoding="utf-8")

    resp = client.delete(f"/api/bids/{_SUPPLEMENT_BID}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    assert not bid_dir.exists()

    assert client.delete(f"/api/bids/{_SUPPLEMENT_BID}").status_code == 404
    assert client.delete("/api/bids/xyz").status_code == 422


# ---- 章节级编辑、重写与锁定（P1-2）----

_SECTION_BID = "0123456789abcdef-20261022-120000"


@pytest.fixture
def section_artifact(local_backend, monkeypatch):
    """构造一份旧版产物（无 sections/），并隔离抽取结果与 Word 导出。"""
    from src.bid_writer import sections as sections_module
    from src.extraction.schema import TenderDocument

    bids = local_backend / "upload" / "bids"
    bid_dir = bids / _SECTION_BID
    bid_dir.mkdir(parents=True)
    outline = [
        {
            "id": "section_1",
            "title": "施工组织设计",
            "order": 1,
            "strategy": "generate",
            "target_words": 100,
            "scoring_factors": [],
            "requirements": "",
            "retrieval_query": "施工组织设计",
        }
    ]
    report = {
        "doc_id": _DOC_ID,
        "project_name": "示例项目",
        "bidder": "测试公司",
        "generated_at": "2026-10-22T12:00:00+08:00",
        "total_sections": 1,
        "total_words": 6,
        "sections": [{"id": "section_1", "score_before": 80, "score_after": 85}],
        "format_coverage": [],
        "evaluation_coverage": [],
        "placeholders": [],
        "missing_profile_fields": [],
        "warnings": [],
    }
    markdown = (
        "# 示例项目\n\n**投标人：测试公司**\n**日期：2026年10月22日**\n\n---\n\n"
        "## 目录\n1. 施工组织设计\n\n"
        "## 施工组织设计\n\n原始正文\n"
    )
    (bid_dir / "bid.md").write_text(markdown, encoding="utf-8")
    (bid_dir / "outline.json").write_text(
        json.dumps(outline, ensure_ascii=False), encoding="utf-8"
    )
    (bid_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )

    monkeypatch.setattr(sections_module, "BIDS_DIR", bids)
    monkeypatch.setattr(
        sections_module,
        "load_extraction",
        lambda doc_id: TenderDocument(
            doc_id=_DOC_ID,
            doc_type="tender_file",
            project_name="示例项目",
            evaluation_factors=[],
            bid_format_items=[],
        ),
    )
    monkeypatch.setattr(
        sections_module, "markdown_to_docx", lambda md, path: path.write_bytes(b"docx")
    )
    return bid_dir


def test_list_bid_sections(client, section_artifact):
    resp = client.get(f"/api/bids/{_SECTION_BID}/sections")
    assert resp.status_code == 200
    data = resp.json()
    assert [item["id"] for item in data] == ["section_1"]
    assert data[0]["locked"] is False
    assert data[0]["word_count"] > 0


def test_get_bid_section_detail(client, section_artifact):
    resp = client.get(f"/api/bids/{_SECTION_BID}/sections/section_1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["title"] == "施工组织设计"
    assert "原始正文" in body["markdown"]

    assert client.get(f"/api/bids/{_SECTION_BID}/sections/nope").status_code == 404


def test_save_bid_section_markdown(client, section_artifact):
    resp = client.put(
        f"/api/bids/{_SECTION_BID}/sections/section_1",
        json={"markdown": "人工改写后的正文"},
    )
    assert resp.status_code == 200
    assert resp.json()["total_words"] > 0
    assert "人工改写后的正文" in (section_artifact / "bid.md").read_text(encoding="utf-8")

    # 空请求体（markdown 与 locked 都未提供）应被拒绝
    assert (
        client.put(f"/api/bids/{_SECTION_BID}/sections/section_1", json={}).status_code
        == 422
    )


def test_lock_bid_section(client, section_artifact):
    resp = client.put(
        f"/api/bids/{_SECTION_BID}/sections/section_1", json={"locked": True}
    )
    assert resp.status_code == 200
    assert client.get(f"/api/bids/{_SECTION_BID}/sections").json()[0]["locked"] is True


def test_download_bid_section(client, section_artifact):
    resp = client.get(f"/api/bids/{_SECTION_BID}/sections/section_1/file")
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    assert "原始正文" in resp.text


def test_rewrite_bid_sections(client, section_artifact, monkeypatch):
    monkeypatch.setattr(
        dispatch, "submit_section_rewrite", lambda bid_id, doc_id, ids: "job-rewrite"
    )
    resp = client.post(f"/api/bids/{_SECTION_BID}/sections/rewrite", json={"section_ids": ["section_1"]})
    assert resp.status_code == 202
    body = resp.json()
    assert body["kind"] == "rewrite"
    assert body["job_id"] == "job-rewrite"

    assert (
        client.post(
            "/api/bids/0123456789abcdef-20261022-130000/sections/rewrite", json={}
        ).status_code
        == 404
    )


# ---- T-039 标书级占位符批量回填 ----

_FILL_MARKER = "【待填写：投标报价】"


def _seed_fill_artifact(bid_dir: Path) -> Path:
    """在单章产物中写入含两个同标记实例的正文，返回章节文件路径。"""
    from src.bid_writer import sections as sections_module

    sections_module.ensure_sections(bid_dir)
    body_path = bid_dir / "sections" / "01-section_1.md"
    body_path.write_text(
        f"# 施工组织设计\n\n报价：{_FILL_MARKER}{_FILL_MARKER}\n",
        encoding="utf-8",
    )
    return body_path


def test_fill_bid_placeholders_success(client, section_artifact, monkeypatch):
    from src.bid_writer import sections as sections_module

    body_path = _seed_fill_artifact(section_artifact)
    monkeypatch.setattr(
        sections_module,
        "markdown_to_docx",
        lambda markdown, path, **kwargs: Path(path).write_bytes(b"docx"),
    )

    resp = client.post(
        f"/api/bids/{_SECTION_BID}/sections/fill-placeholders",
        json={
            "items": [
                {"marker": _FILL_MARKER, "value": "  壹佰万元整  ", "section_ids": None}
            ],
            "lock": True,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == {
        "summary",
        "filled",
        "skipped_locked",
        "remaining_placeholder_count",
    }
    assert data["filled"][0]["marker"] == _FILL_MARKER
    assert data["filled"][0]["replacements"] == 2
    assert data["filled"][0]["section_ids"] == ["section_1"]
    assert data["skipped_locked"] == []
    assert data["remaining_placeholder_count"] == 0
    assert data["summary"]["placeholder_count"] == 0
    assert "壹佰万元整" in (section_artifact / "bid.md").read_text(encoding="utf-8")
    assert _FILL_MARKER not in body_path.read_text(encoding="utf-8")
    # lock=true：实际写入章节被加锁
    assert client.get(f"/api/bids/{_SECTION_BID}/sections").json()[0]["locked"] is True


def test_fill_bid_placeholders_validation_errors(client, section_artifact):
    _seed_fill_artifact(section_artifact)
    url = f"/api/bids/{_SECTION_BID}/sections/fill-placeholders"

    # items 为空（Schema 1..100 约束）
    assert client.post(url, json={"items": []}).status_code == 422
    # marker 不符合同源正则
    assert client.post(
        url, json={"items": [{"marker": "../evil", "value": "x"}]}
    ).status_code == 422
    # value 纯空白
    assert client.post(
        url, json={"items": [{"marker": _FILL_MARKER, "value": "   "}]}
    ).status_code == 422
    # value 含占位符
    assert client.post(
        url, json={"items": [{"marker": _FILL_MARKER, "value": "【待填写：x】"}]}
    ).status_code == 422
    # section_id 不存在
    assert client.post(
        url,
        json={"items": [{"marker": _FILL_MARKER, "value": "x", "section_ids": ["nope"]}]},
    ).status_code == 422
    # 同一请求 marker 重复
    assert client.post(
        url,
        json={
            "items": [
                {"marker": _FILL_MARKER, "value": "a"},
                {"marker": _FILL_MARKER, "value": "b"},
            ]
        },
    ).status_code == 422
    # marker 在产物中不存在
    assert client.post(
        url, json={"items": [{"marker": "【待填写：不存在】", "value": "x"}]}
    ).status_code == 422


def test_fill_bid_placeholders_all_locked_returns_422(client, section_artifact):
    _seed_fill_artifact(section_artifact)
    lock_resp = client.put(
        f"/api/bids/{_SECTION_BID}/sections/section_1", json={"locked": True}
    )
    assert lock_resp.status_code == 200

    resp = client.post(
        f"/api/bids/{_SECTION_BID}/sections/fill-placeholders",
        json={"items": [{"marker": _FILL_MARKER, "value": "壹佰万"}]},
    )
    assert resp.status_code == 422
    assert "锁定" in resp.json()["detail"]


def test_fill_bid_placeholders_404_and_bad_bid_id(client, section_artifact):
    _seed_fill_artifact(section_artifact)
    payload = {"items": [{"marker": _FILL_MARKER, "value": "x"}]}

    # bid_id 格式合法但产物目录不存在 → 404
    resp = client.post(
        "/api/bids/0123456789abcdef-20261022-130000/sections/fill-placeholders",
        json=payload,
    )
    assert resp.status_code == 404
    # bid_id 不符路由正则 → 422
    bad = client.post("/api/bids/xyz/sections/fill-placeholders", json=payload)
    assert bad.status_code == 422


# ---- 可观测性：任务轨迹与指标（P1-9）----


def test_job_trace_locates_failure(client, monkeypatch):
    def boom(*a, **k):
        raise ValueError("解析失败")

    monkeypatch.setattr(tasks, "run_parse", boom)
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    job_id = resp.json()["job_id"]
    _poll(client, job_id)

    # 任务视图直接给出阶段，失败原因仍保留在 error 字段
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert job["stage"] == "解析文档"
    assert job["error"] == "解析失败"

    trace = client.get(f"/api/jobs/{job_id}/trace")
    assert trace.status_code == 200
    data = trace.json()
    assert data["status"] == "failed"
    assert data["stage"] == "解析文档"
    assert data["error_type"] == "ValueError"
    assert data["duration_ms"] is not None
    assert [s["name"] for s in data["stages"]] == ["解析文档"]


def test_job_trace_not_found(client):
    assert client.get("/api/jobs/0000000000000000/trace").status_code == 404


def test_metrics_endpoint(client):
    resp = client.get("/api/metrics")
    assert resp.status_code == 200
    data = resp.json()
    assert data["task_backend"] == "local"
    assert data["queue_depth"] == 0
    assert data["jobs_total"] == 0
    assert data["recent_failures"] == []


def test_metrics_counts_successful_parse(client, monkeypatch):
    monkeypatch.setattr(tasks, "run_parse", lambda *a, **k: _FakeDoc())
    resp = client.post(
        "/api/parse", files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    )
    _poll(client, resp.json()["job_id"])

    data = client.get("/api/metrics").json()
    assert data["by_status"] == {"succeeded": 1}
    assert data["by_kind"] == {"parse": 1}
    assert data["avg_duration_ms"]["parse"] >= 0

# ---- T-051：带序号后缀 bid_id 兼容与 /tasks 分页上限 ----


def test_bid_id_with_suffix_passes_route_validation(client, local_backend):
    suffix_id = "0123456789abcdef-20261022-120000-2"
    # 正则放行为前置：产物不存在时应 404，而不是 422
    assert client.get(f"/api/bids/{suffix_id}").status_code == 404
    assert client.get(f"/api/bids/{suffix_id}/sections").status_code == 404
    assert client.get(f"/api/bids/{suffix_id}/files/report.json").status_code == 404


def test_tasks_pagination_bounds(client):
    assert client.get("/api/tasks?limit=201").status_code == 422
    assert client.get("/api/tasks?limit=0").status_code == 422
    assert client.get("/api/tasks?offset=-1").status_code == 422
    assert client.get("/api/tasks?limit=200").status_code == 200
    assert client.get("/api/tasks?limit=1&offset=0").status_code == 200


def test_legacy_bid_id_without_suffix_still_valid(client, local_backend):
    legacy_id = "0123456789abcdef-20261022-120000"
    # 旧格式 ID 依然通过正则：缺产物时 404 而非 422
    assert client.get(f"/api/bids/{legacy_id}").status_code == 404
