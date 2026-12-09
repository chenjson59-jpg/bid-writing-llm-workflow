"""流水线编排（A22 部分）测试。"""
import hashlib
import json
from pathlib import Path

import pymupdf
import pytest

from src import pipeline
from src.parsing.models import Section


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """把 upload 目录重定向到临时目录，隔离真实产物。"""
    monkeypatch.setattr(pipeline, "FILES_DIR", tmp_path / "upload" / "files")
    monkeypatch.setattr(pipeline, "PARSED_DIR", tmp_path / "upload" / "parsed")
    monkeypatch.setattr(pipeline, "IMAGES_DIR", tmp_path / "upload" / "images")
    return tmp_path


def _make_pdf(path, with_toc: bool = True):
    doc = pymupdf.open()
    for i in range(2):
        page = doc.new_page()
        page.insert_text((72, 72), f"第{i + 1}页正文内容")
    if with_toc:
        doc.set_toc([[1, "第一章 投标邀请", 1], [1, "第二章 评标办法", 2]])
    doc.save(path)
    doc.close()


def test_safe_filename_sanitizes():
    assert pipeline._safe_filename("a/b?.pdf") == "b_.pdf"
    assert pipeline._safe_filename("normal.pdf") == "normal.pdf"
    assert pipeline._safe_filename("") == "document"


def test_sha256_stable(tmp_path):
    path = tmp_path / "f.txt"
    path.write_text("hello", encoding="utf-8")
    assert pipeline._sha256(path) == hashlib.sha256(b"hello").hexdigest()


def test_restore_section_texts():
    markdown = (
        "## 第一章 投标邀请\n\n正文一\n\n## 第二章 评标办法\n\n正文二"
    )
    sections = [
        Section(index=0, level=1, number="第一章", title="第一章 投标邀请",
                path=[], page_start=1, page_end=1, text=""),
        Section(index=1, level=1, number="第二章", title="第二章 评标办法",
                path=[], page_start=2, page_end=2, text=""),
    ]

    pipeline._restore_section_texts(markdown, sections)

    assert sections[0].text == "正文一"
    assert sections[1].text == "正文二"


# ---- run_parse ----


def test_run_parse_local(workspace):
    pdf = workspace / "test.pdf"
    _make_pdf(pdf)

    doc = pipeline.run_parse(pdf, parser="local")

    assert doc.doc_id
    assert len(doc.doc_id) == 16
    assert doc.parser == "local"
    assert doc.pages == 2
    assert len(doc.sections) == 2
    assert doc.parser_meta["structure_source"] == "bookmark"
    # 产物落盘
    assert doc.markdown_path and doc.markdown
    assert (workspace / "upload" / "parsed" / doc.doc_id / "manifest.json").exists()


def test_run_parse_reuses_cache(workspace):
    pdf = workspace / "test.pdf"
    _make_pdf(pdf)

    first = pipeline.run_parse(pdf, parser="local")
    # 第二次 run_parse 应复用已存在产物
    second = pipeline.run_parse(pdf, parser="local")

    assert first.doc_id == second.doc_id
    assert second.sections
    # 复用后仍恢复章节正文
    assert second.sections[0].text == first.sections[0].text


def test_run_parse_unknown_parser_raises(workspace):
    pdf = workspace / "test.pdf"
    _make_pdf(pdf)
    with pytest.raises(pipeline.ConfigError):
        pipeline.run_parse(pdf, parser="bogus")


def test_run_parse_missing_file_raises(workspace):
    with pytest.raises(pipeline.ParseError):
        pipeline.run_parse(workspace / "nope.pdf", parser="local")


# ---- run_extract ----


class _FakeCaller:
    def __init__(self):
        self.calls = 0

    def generate(self, messages, json_mode):
        self.calls += 1
        return {
            "content": json.dumps(
                {
                    "basic": {"project_name": "测试项目"},
                    "evaluation": {"factors": [], "preliminary_review": [], "score_table": []},
                    "qualification": {"items": []},
                    "bid_format": {"items": []},
                    "contract": {"highlights": []},
                    "tech": {"requirements": []},
                },
                ensure_ascii=False,
            ),
            "finish_reason": "stop",
            "json_mode_used": True,
        }


def test_run_extract_from_pdf(workspace):
    pdf = workspace / "test.pdf"
    _make_pdf(pdf)
    caller = _FakeCaller()

    result = pipeline.run_extract(pdf, parser="local", caller=caller)

    assert result.project_name == "测试项目"
    assert result.doc_id
    assert result.extraction_meta["calls"] == caller.calls


def test_run_extract_from_doc_id(workspace):
    pdf = workspace / "test.pdf"
    _make_pdf(pdf)
    parsed = pipeline.run_parse(pdf, parser="local")

    result = pipeline.run_extract(parsed.doc_id, caller=_FakeCaller())

    assert result.doc_id == parsed.doc_id


def test_run_extract_missing_doc_id_raises(workspace):
    with pytest.raises(pipeline.ParseError):
        pipeline.run_extract("nonexistent_id", caller=_FakeCaller())


# ---- run_ingest ----


def test_run_ingest_returns_summary(workspace, monkeypatch):
    pdf = workspace / "test.pdf"
    _make_pdf(pdf)

    captured = {}

    def fake_ingest(doc, project_name=""):
        captured["project_name"] = project_name
        captured["doc_id"] = doc.doc_id
        return pipeline.IngestSummary(
            collection="tender_document",
            added=2,
            updated=0,
            deleted=0,
            unchanged=0,
            total=2,
        )

    monkeypatch.setattr(pipeline, "ingest_document", fake_ingest)

    summary = pipeline.run_ingest(pdf, parser="local", caller=_FakeCaller())

    assert summary.added == 2
    assert captured["doc_id"]
    assert captured["project_name"] == "测试项目"

# ---- 云端失败后的降级/失败语义（T-026 回归锁：重试耗尽后行为不变）----


def _boom_cloud(*args, **kwargs):
    raise RuntimeError("cloud down")


def test_run_parse_auto_falls_back_when_cloud_fails(workspace, monkeypatch):
    pdf = workspace / "auto.pdf"
    _make_pdf(pdf)
    monkeypatch.setattr(pipeline, "parse_cloud", _boom_cloud)

    doc = pipeline.run_parse(pdf, parser="auto", api_key="test-key")

    assert doc.parser == "local"
    assert any("回退本地解析" in w for w in doc.warnings)


def test_run_parse_cloud_mode_raises_parse_error(workspace, monkeypatch):
    pdf = workspace / "cloud.pdf"
    _make_pdf(pdf)
    monkeypatch.setattr(pipeline, "parse_cloud", _boom_cloud)

    with pytest.raises(pipeline.ParseError, match="云端解析失败"):
        pipeline.run_parse(pdf, parser="cloud", api_key="test-key")

# ---- T-051：同秒产物目录防碰撞 ----


def test_next_bid_output_dir_no_conflict(tmp_path):
    from datetime import datetime

    from src.pipeline import next_bid_output_dir

    now = datetime(2026, 11, 21, 22, 0, 0)
    path = next_bid_output_dir(tmp_path, "0123456789abcdef", now)
    assert path == tmp_path / "0123456789abcdef-20261121-220000"
    assert not path.exists()  # 只计算路径，不创建目录


def test_next_bid_output_dir_appends_suffix_on_collision(tmp_path):
    from datetime import datetime

    from src.pipeline import next_bid_output_dir

    now = datetime(2026, 11, 21, 22, 0, 0)
    base = tmp_path / "0123456789abcdef-20261121-220000"
    base.mkdir(parents=True)
    second = next_bid_output_dir(tmp_path, "0123456789abcdef", now)
    assert second == tmp_path / "0123456789abcdef-20261121-220000-2"
    second.mkdir(parents=True)
    third = next_bid_output_dir(tmp_path, "0123456789abcdef", now)
    assert third == tmp_path / "0123456789abcdef-20261121-220000-3"


def test_run_bid_writer_degrades_when_membership_db_unavailable(workspace, monkeypatch):
    """T-104：首次生成链路接入项目台账，DB 不可用时显式降级、不阻断产物。"""
    from src.bid_writer import docx_export, graph, project_facts, workflow
    from src.bid_writer import sections as sections_mod
    from src.extraction.schema import TenderDocument
    from src.vectorstore import retrieval

    monkeypatch.setattr(pipeline, "BIDS_DIR", workspace / "upload" / "bids")
    tender = TenderDocument(
        doc_id="0123456789abcdef",
        doc_type="tender_file",
        project_name="测试项目",
        tender_no="T-001",
    )
    monkeypatch.setattr(pipeline, "load_extraction", lambda doc_id: tender)
    monkeypatch.setattr(project_facts, "_load_memberships", lambda doc_id: None)
    monkeypatch.setattr(workflow, "plan_sections", lambda *args, **kwargs: [])
    monkeypatch.setattr(graph, "run_write_pipeline", lambda *args, **kwargs: [])
    monkeypatch.setattr(docx_export, "markdown_to_docx", lambda *args, **kwargs: None)
    monkeypatch.setattr(sections_mod, "write_sections", lambda *args, **kwargs: None)

    class _EmptyRetriever:
        def __init__(self, *_args, **_kwargs):
            pass

        degraded = False

        def search(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(retrieval, "ChromaRetriever", _EmptyRetriever)

    class _SilentCaller:
        def generate(self, messages, json_mode):
            raise AssertionError("空计划不应触发模型调用")

    report = pipeline.run_bid_writer(
        "0123456789abcdef",
        profile={"company_name": "测试公司"},
        caller=_SilentCaller(),
    )

    assert any(
        w.startswith(project_facts.FACT_LEDGER_WARNING_PREFIX) for w in report.warnings
    )
    output_dir = Path(report.output_dir)
    assert (output_dir / "report.json").is_file()
    assert (output_dir / "facts.json").is_file()
    assert (output_dir / "bid.md").is_file()
